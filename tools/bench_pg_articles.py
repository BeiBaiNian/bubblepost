"""Measure authorized retrieval in a disposable PG database, using repeated, real BGE vectors."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bubblepost_pet.__main__ import _make
from bubblepost_pet.article_encoder import ArticleEncoder
from bubblepost_pet.content import ContentChunk
from bubblepost_pet.pg_records import SCHEMA
from smoke_pg_articles import SCHEMA as DDL
from smoke_pg_panel import fixture_config
from smoke_rag_transition import ready

CHATS = ("group:onebot:700:41", "private:onebot:700:42", "group:onebot:700:43", "private:onebot:700:44")
OTHER = "group:onebot:701:41"
QUESTION = "图书馆还书用什么颜色的箱子？"
SENTENCE = "图书馆还书用蓝色还书箱。"


def peak_mib():
    if os.name == "nt":
        size = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", f"(Get-Process -Id {os.getpid()}).PeakWorkingSet64"],
            text=True, creationflags=subprocess.CREATE_NO_WINDOW)
        return round(int(size.strip()) / 1024**2, 1)
    import resource
    scale = 1024**2 if sys.platform == "darwin" else 1024
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale, 1)


def create_item(service, chats, url, text):
    item = ready(service.db, url, chats[0], "夜间服务",
                 [ContentChunk(i, text * 100) for i in range(100)])
    for chat in chats[1:]:
        service.db.enqueue(url, chat, route="onebot:700")
    return item


def add_candidates(index, item, text, start, stop):
    # Repeated occurrences have identical vectors. Only indexing is precomputed, queries use the real encoder.
    vector, = index.encoder.encode([text])
    db = index.db
    with db:
        revision = db.query(f"SELECT current_revision FROM {SCHEMA}.content_item WHERE id=%s", (item,))[0]["current_revision"]
        db.query(f"UPDATE {SCHEMA}.article_index SET profile=%s,status='ready' WHERE item_id=%s",
                 (index.encoder.profile, item))
        with db.raw.cursor() as cur:
            for batch_start in range(start, stop, 128):
                batch = []
                for number in range(batch_start, min(stop, batch_start + 128)):
                    seq, occurrence = divmod(number, 100)
                    left = occurrence * len(text)
                    meta = dict(item_id=item, revision=revision, profile=index.encoder.profile, seq=seq,
                                start_char=left, end_char=left + len(text))
                    row = db.keys.seal("article_vector", {"vector": vector.tobytes()}, meta)
                    batch.append(tuple(row.values()))
                sql = f"INSERT INTO {SCHEMA}.article_vector ({','.join(row)}) VALUES ({','.join(['%s'] * len(row))})"
                cur.executemany(sql, batch)


def measure(service, model, count, unrelated, workers, samples):
    local = threading.local()
    db = service.store.db
    open_record, query = db.keys.open, db.query

    def observe_open(table, record):
        if table == "article_vector":
            local.decryptions += 1
        return open_record(table, record)

    def observe_query(sql, args=(), **options):
        rows = query(sql, args, **options)
        if sql.startswith("SELECT count(*) AS candidates "):
            local.candidates += rows[0]["candidates"]
        return rows

    def retrieve(i):
        start = time.perf_counter()
        local.decryptions = local.candidates = 0
        hit = service.select_evidence(QUESTION, CHATS[i % workers], touch=False)
        elapsed = (time.perf_counter() - start) * 1000
        assert ("蓝色还书箱" in hit.context and bool(hit.citation)) == (count <= 1000)
        assert "其他会话" not in hit.context
        return elapsed, local.candidates, local.decryptions

    service.article_index.encoder = ArticleEncoder(model)
    with patch.object(db.keys, "open", observe_open), patch.object(db, "query", observe_query):
        cold, _, _ = retrieve(0)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            rows = list(pool.map(retrieve, range(samples)))
    times = sorted(r[0] for r in rows)
    assert {r[1] for r in rows} == {min(count, 1001)}
    assert {r[2] for r in rows} == {count if count <= 1000 else 0}
    print(json.dumps(dict(authorized=count, unrelated=unrelated, concurrency=workers, samples=samples,
                          cold_ms=round(cold), p50_ms=round(statistics.median(times)),
                          p95_ms=round(times[math.ceil(samples * .95)-1]), candidates=rows[0][1],
                          decrypted=rows[0][2], process_peak_mib=peak_mib())), flush=True)


def run(model):
    with fixture_config(DDL, str(model)) as cfg:
        store, _, pet, _ = _make(cfg)
        with closing(store.db):
            service = pet.content
            service.set_semantic_sessions(" ".join(CHATS))
            item = create_item(service, CHATS, "https://example.invalid/capacity", SENTENCE)
            other_text = "其他会话的桥梁资料。"
            hidden = create_item(service, [OTHER], "https://example.invalid/other-capacity", other_text)
            add_candidates(service.article_index, item, SENTENCE, 0, 100)
            measure(service, model, 100, 0, 1, 20)
            add_candidates(service.article_index, hidden, other_text, 0, 10000)
            previous = 100
            for count in (100, 1000, 10000):
                if count != previous:
                    add_candidates(service.article_index, item, SENTENCE, previous, count)
                for workers in (1, 2, 4):
                    measure(service, model, count, 10000, workers, 20)
                previous = count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    run(parser.parse_args().model)
