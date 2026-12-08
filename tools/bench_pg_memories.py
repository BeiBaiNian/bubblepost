"""Measure real CPU encoding, encrypted backfill and scoped PG recall on synthetic memories."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import math
from pathlib import Path
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bubblepost_pet.__main__ import _make
from bubblepost_pet.article_encoder import ArticleEncoder
from bubblepost_pet.pg_memory_index import PgMemoryIndex
from bench_pg_articles import peak_mib
from smoke_pg_memories import DDL, GROUP, OTHER, drain
from smoke_pg_panel import fixture_config

CHATS = [GROUP, "private:onebot:700:43", "group:onebot:700:44", "private:onebot:700:45"]
TARGET = "我把维修单 BP-7419 放在门厅的抽屉里。"


def fill(store, scope, first, stop):
    for start in range(first, stop, 128):
        with store.atomic():
            for n in range(start, min(stop, start + 128)):
                text = TARGET if n == 0 else f"今天给水草做了第{n}次记录。"
                store.add_memory("study", text, conv=scope)


def measure(store, model, count, unrelated, workers, samples):
    index = PgMemoryIndex(store.db, ArticleEncoder(model))

    def retrieve(i):
        counts = {}
        start = time.perf_counter()
        hits = index.search("BP-7419 放在哪里？", 6, CHATS[i % workers], counts=counts)
        elapsed = (time.perf_counter() - start) * 1000
        assert hits and any(text == TARGET for _, text in hits) and counts["candidates"] == count, counts
        return elapsed, counts["decrypted_vectors"]

    cold, decryptions = retrieve(0)
    assert decryptions == count
    with ThreadPoolExecutor(max_workers=workers) as pool:
        hot = list(pool.map(retrieve, range(samples)))
    assert all(decrypted == 0 for _, decrypted in hot)
    times = sorted(ms for ms, _ in hot)
    print(json.dumps(dict(authorized=count, unrelated=unrelated, workers=workers, samples=samples,
                          cold_ms=round(cold), hot_p50_ms=round(statistics.median(times)),
                          hot_p95_ms=round(times[math.ceil(samples * .95) - 1]), cold_decrypted=decryptions,
                          hot_decrypted=0, process_peak_mib=peak_mib())), flush=True)


def run(model):
    with fixture_config(DDL, str(model)) as cfg:
        cfg.memory_semantic_sessions = tuple(CHATS)
        store, _, _, _ = _make(cfg)
        with closing(store.db):
            previous = 0
            for count in (100, 1000, 10_000):
                fill(store, "self:onebot:700", previous, count)
                start = time.perf_counter()
                drain(store.memory_index)
                print(json.dumps(dict(backfilled=count - previous, seconds=round(time.perf_counter() - start, 2),
                                      process_peak_mib=peak_mib())), flush=True)
                if count == 100:
                    measure(store, model, count, 0, 1, 20)
                    fill(store, OTHER, 0, 10_000)
                    start = time.perf_counter()
                    drain(store.memory_index)
                    print(json.dumps(dict(backfilled=10_000, seconds=round(time.perf_counter() - start, 2),
                                          process_peak_mib=peak_mib())), flush=True)
                for workers in (1, 2, 4):
                    measure(store, model, count, 10_000, workers, 20)
                previous = count
            writes = []
            for _ in range(20):
                start = time.perf_counter()
                with store.atomic():
                    store.add_memory("chat", "独立的写入时延样本", conv=GROUP)
                    assert "memory" not in store.db.original
                writes.append((time.perf_counter() - start) * 1000)
            print(json.dumps(dict(atomic_memory_insert_p95_ms=round(sorted(writes)[18], 2))), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model_dir", type=Path)
    run(parser.parse_args().model_dir.resolve())
