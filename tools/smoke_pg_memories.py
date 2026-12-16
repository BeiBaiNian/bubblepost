"""Exercise encrypted memory retrieval on a disposable PG. --model-dir runs the independent BGE questions."""
from __future__ import annotations

import argparse
from array import array
import asyncio
from contextlib import closing
import json
from pathlib import Path
import statistics
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bubblepost_pet.__main__ import _make, main_async
from bubblepost_pet.article_encoder import ModelUnavailable
from bubblepost_pet.brain import _format_ts, build_reply_messages
from bubblepost_pet.config import Config
from bubblepost_pet.content import ContentChunk
from bubblepost_pet.memory_compression import MemoryCompression
from bubblepost_pet.pg_memory_index import PgMemoryIndex
from bubblepost_pet.pg_records import SCHEMA
from bubblepost_pet.pg_store import PgStore, memory_scope_filter
from smoke_memory_compression import Model
from smoke_pg_panel import fixture_config
from smoke_rag_transition import ready

DDL = Path(__file__).resolve().parents[1] / "deploy" / "01_init.sql"
GROUP, OTHER, PRIVATE = "group:onebot:700:42", "group:onebot:701:42", "private:onebot:700:42"


class Encoder:
    profile = "fixture/1"
    dimension = 4

    def passages(self, text):
        end = 0
        for part in text.split("|"):
            if part:
                yield end, end + len(part), part
            end += len(part) + 1

    def encode(self, texts, *, query=False):
        def vector(text):
            terms = (("cobalt", "azure"), ("haystack",), ("amber",))
            axis = next((i for i, words in enumerate(terms) if any(w in text for w in words)), 3)
            return array("f", (float(i == axis) for i in range(self.dimension)))
        return [vector(t) for t in texts]

    def token_count(self, text):
        return len(text)


def drain(index):
    while index.build_batch():
        pass
    assert not (index.queue_counts().keys() - {"ready"})


def texts(store, query, conv=GROUP, limit=6):
    return [t for _, t in store.recall_timed(query, limit, conv)]


def record_id(db, text):
    with db:
        records = db.query(f"SELECT * FROM {SCHEMA}.memory ORDER BY id DESC")
    return next(r["id"] for r in records if db.keys.open("memory", r)["text"] == text)


def lifecycle(cfg):
    cfg.article_model_dir = "fixture"
    cfg.memory_semantic_sessions = (GROUP,)
    cfg.memory_shadow_sessions = (OTHER,)
    store, brain, pet, _ = _make(cfg)
    second = PgStore(cfg.pg_dsn, cfg.pg_keyring_file)
    with closing(store.db), closing(second.db):
        assert store.memory_index.encoder is pet.content.article_index.encoder
        index = store.memory_index = PgMemoryIndex(store.db, Encoder(), sessions=(GROUP,), shadow=(OTHER,))
        old = "cobalt 预约凭证 BP-812"
        with store.atomic():
            store.add_memory("chat", old, conv=GROUP)
            store.add_memory("chat", "cobalt second clue", conv=GROUP)
            for i in range(401):
                store.add_memory("chat", f"haystack {i}", conv=GROUP)
            assert "memory" not in store.db.original
        store.add_memory("chat", "cobalt other account", conv=OTHER)
        store.add_memory("chat", "cobalt private", conv=PRIVATE)
        store.add_memory("chat", "cobalt owner unknown", conv="group:42")
        store.add_memory("diary", "cobalt journal", conv="journal:onebot:700")
        store.add_memory("study", "cobalt route shared", conv="self:onebot:700")
        store.add_memory("chat", "cobalt hidden global", conv="self")
        store.add_memory("play", "cobalt safe global", conv="self")
        article = ready(pet.content.db, "https://example.invalid/memory", GROUP, "fixture",
                        [ContentChunk(0, "cobalt article")])
        with store.reading_from([article]):
            store.add_memory("chat", "cobalt reading dependency", conv=GROUP)
        assert old not in store.recall("BP-812", conv=GROUP)
        index.backfill()
        drain(index)
        index.backfill()
        assert not index.build_batch()
        counts = {}
        hits = index.search("azure", 6, GROUP, counts=counts)
        assert [t for _, t in hits] == [old, "cobalt second clue", "cobalt route shared", "cobalt safe global"]
        assert counts["decrypted_vectors"] == counts["candidates"] == 405, counts
        assert index.search("azure", 6, GROUP, counts=counts) == hits and counts["decrypted_vectors"] == 0
        assert texts(store, "BP-812")[0] == old and old not in texts(store, "BP-8129")
        assert texts(store, "amber") == [] and texts(store, "azure", limit=0) == []
        assert not index.mode("private:cli") and not index.mode(PRIVATE)
        assert texts(store, "azure", OTHER) == store.recall("azure", conv=OTHER)
        with store.atomic():
            for i in range(401):
                store.add_memory("chat", f"haystack backlog {i}", conv=GROUP)
        assert old in texts(store, "BP-812")
        drain(index)
        with patch.object(index.encoder, "encode", side_effect=ModelUnavailable("fixture")):
            assert texts(store, "azure") == store.recall("azure", conv=GROUP)
        brain.mock = False
        cfg.content_enabled = cfg.web_fetch_enabled = False
        with patch.object(brain, "chat", return_value="收到") as chat:
            asyncio.run(pet.reply("BP-812", scene="group", conv=GROUP))
            prompt = chat.call_args.args[0][0]["content"]
            assert old in prompt and "other account" not in prompt and "reading dependency" not in prompt

        mid = record_id(second.db, old)
        second.admin_update_memory(mid, GROUP, "group", "chat", 1, "amber updated PX-72")
        assert old not in texts(store, "azure") and "amber updated PX-72" in texts(store, "PX-72")
        drain(index)
        with second.atomic(), second.reading_from([article]):
            second.link_reading("memory", mid)
        assert "amber updated PX-72" not in texts(store, "PX-72")
        with second.db:
            second.db.query(f"DELETE FROM {SCHEMA}.content_dependency d USING {SCHEMA}.memory m "
                            "WHERE d.memory_object=m.object_id AND m.id=%s", (mid,))
        drain(index)
        assert "amber updated PX-72" in texts(store, "amber")

        # Commit a newer revision after a worker has claimed the old one.
        second.admin_update_memory(mid, GROUP, "group", "chat", 1, "amber stale")
        encode = index.encoder.encode
        def edit_while_building(batch, **kw):
            second.admin_update_memory(mid, GROUP, "group", "chat", 1, "amber current")
            return encode(batch, **kw)
        with patch.object(index.encoder, "encode", side_effect=edit_while_building):
            assert index.build_batch()
        with second.db:
            assert not second.db.query(f"SELECT 1 FROM {SCHEMA}.memory_vector WHERE memory_id=%s", (mid,))
        drain(index)
        assert "amber current" in texts(store, "amber")
        second.admin_delete_memories([mid])
        assert "amber current" not in texts(store, "amber")

        held = record_id(second.db, "cobalt owner unknown")
        second.review_context("memory", held, 1, "release", GROUP)
        drain(index)
        assert "cobalt owner unknown" in texts(store, "azure")
        def revoke_during_search(batch, **kw):
            second.review_context("memory", held, 2, "revoke")
            return encode(batch, **kw)
        with patch.object(index.encoder, "encode", side_effect=revoke_during_search):
            assert "cobalt owner unknown" not in texts(store, "azure")
        second.review_context("memory", held, 3, "release", GROUP)
        second.add_memory("chat", "cobalt second source", conv=GROUP)
        extra = record_id(second.db, "cobalt second source")
        model = Model()
        model.respond = lambda rows: {"summary": "cobalt merged"}
        compression = MemoryCompression(second, model)
        draft = compression.prepare([second.admin_memory(held), second.admin_memory(extra)], {})
        compression.start(draft)
        deadline = time.monotonic() + 10
        while compression.get(draft)["status"] == "running" and time.monotonic() < deadline:
            time.sleep(.01)
        group, = compression.get(draft)["groups"]
        assert compression.confirm(draft, group["summary"]) == {"removed": 2, "inserted": 1}
        drain(index)
        assert "cobalt merged" in texts(store, "azure") and "cobalt owner unknown" not in texts(store, "azure")
        merged = record_id(second.db, "cobalt merged")
        second.review_context("memory", merged, second.admin_memory(merged)["pg_version"], "revoke")
        assert "cobalt merged" not in texts(store, "azure")
        with second.db:
            assert not second.db.query(f"SELECT 1 FROM {SCHEMA}.memory_vector WHERE memory_id=ANY(%s::bigint[])",
                                       ([held, extra, merged, mid],))
        # The chosen window, including its displayed timestamp and section heading, must fit.
        tail = "cobalt long-tail clue"
        second.add_memory("chat", "haystack" * 120 + "|" + tail, conv=GROUP)
        drain(index)
        index.token_budget = 90
        result = store.recall_timed("azure", 6, GROUP)
        assert index.tokens(result) <= 90
        assert tail in texts(store, "azure", limit=1)
        # Simulate interruption, a missing derived row and an expired worker lease.
        last = record_id(second.db, "haystack" * 120 + "|" + tail)
        with second.db:
            second.db.query(f"DELETE FROM {SCHEMA}.memory_vector WHERE memory_id=%s", (last,))
        index.backfill()
        assert index.queue_counts()["pending"] == 1
        with second.db:
            second.db.query(f"UPDATE {SCHEMA}.memory_index SET status='building',lease=gen_random_uuid(),retry_at=0 "
                            "WHERE memory_id=%s", (last,))
        drain(index)
        assert tail in texts(store, "azure", limit=1)
        with second.db:
            second.db.query(f"DELETE FROM {SCHEMA}.memory_index WHERE memory_id=%s", (last,))
        with closing(second.db._connect()) as upgrade:
            upgrade.autocommit = True
            with upgrade.cursor() as cur:
                cur.execute(DDL.read_text(encoding="utf-8-sig"))
        assert index.queue_counts()["pending"] == 1
        drain(index)
        replacement = Encoder()
        replacement.profile = "fixture/2"
        newer = PgMemoryIndex(store.db, replacement)
        assert newer.search("azure", 6, GROUP) is None
        drain(newer)
        assert index.search("azure", 6, GROUP) is None
        with second.db:
            second.db.query(f"UPDATE {SCHEMA}.memory_vector SET ciphertext=decode('00','hex') WHERE memory_id=%s",
                            (last,))
        store.memory_index = PgMemoryIndex(store.db, replacement, sessions=(GROUP,))
        assert texts(store, "azure") == store.recall("azure", conv=GROUP)
        assert store.memory_index.queue_counts()["pending"] == 1
        drain(store.memory_index)
        fresh_conv = "private:onebot:700:10099"
        store.memory_index.sessions = frozenset((GROUP, fresh_conv))
        now_ts = time.time()
        with store.atomic():
            store.db.execute(
                "INSERT INTO memory(ts, kind, text, weight, scope, conv) VALUES(?,?,?,?,?,?)",
                (now_ts - 7 * 86400, "chat", "cobalt 一周前的旧待办", 1.0, "private", fresh_conv),
            )
            store.db.execute(
                "INSERT INTO memory(ts, kind, text, weight, scope, conv) VALUES(?,?,?,?,?,?)",
                (now_ts, "chat", "cobalt 今天已经办完啦", 1.0, "private", fresh_conv),
            )
        store.add_memory("say", "我主动说：cobalt 自言自语猜测", 0.9, conv=fresh_conv)
        store.memory_index.backfill()
        drain(store.memory_index)
        assert texts(store, "azure", fresh_conv, limit=1) == ["cobalt 今天已经办完啦"]
        assert "我主动说：cobalt 自言自语猜测" not in texts(store, "azure", fresh_conv, limit=10)
    print("PASS: PG memory queue, scoped cache, late revocation, compression, expiry of old vectors, budget and chat")


# The oldest facts fall beyond the keyword window. The last two represent recent turns.
FACTS = (
    "我骑车通勤遇上下雨，就改坐地铁二号线。",
    "备用钥匙藏在玄关的蓝色陶罐里。",
    "我对花生过敏，聚餐时请提前告诉餐厅。",
    "周四的游泳课改在晚上八点。",
    "我给新领养的小猫取名叫《栗子球》。",
    "上个月我还喝全糖奶茶。", "我现在喝奶茶改成无糖了。",
    "修相机的取件编号是 ZX-4067，单子放在书柜。",
    "小唐借给我的尤克里里已经还给他了。",
    "下周去牙医那儿复诊的时间是周三下午四点。",
)
QUESTIONS = (
    ("下大雨我还怎么去单位？", (0,)), ("进不了家门，另一把开门的东西收在哪儿？", (1,)),
    ("出去吃饭我有什么忌口？", (2,)), ("礼拜四几点下水训练？", (3,)), ("小猫叫什么名字？", (4,)),
    ("我喝奶茶的甜度以前和现在有什么变化？", (5, 6)), ("ZX-4067 是做什么用的？", (7,)),
    ("Where is my spare key?", (1,)), ("小唐的乐器还在我这里吗？", (8,)),
    ("下个礼拜哪天去看牙？", (9,)), ("海王星有几颗卫星？", ()),
)


def calibrate(encoder):
    facts = ["我参加了社区的陶艺班，每个星期六下午三点上课。", "我妹妹最爱吃芒果布丁。",
             "备用雨伞放在汽车后备箱。", "我出差去北京会坐高铁。", "我们订的民宿叫海盐小屋。",
             "每个月的工资到账就先转五百块到储蓄卡。", "今天泡泡又在鱼缸里数石子。",
             "我在学指弹吉他，想先练会小星星。"]
    questions = [("这周末捏泥巴几点开始？", 0), ("想给妹妹带份甜品，买哪一种？", 1),
                 ("下雨了，车子的什么位置能找到伞？", 2), ("去京城跑业务我通常怎么去？", 3),
                 ("上次定的那个住处叫什么？", 4), ("我每月领薪以后会先做什么？", 5),
                 ("What instrument am I learning?", 7), ("草履虫有几根纤毛？", -1),
                 ("电影院里哪一排观感最好？", -1), ("谁是冰球比赛的守门员？", -1), ("火星上的最高峰是哪座？", -1)]
    scores = encoder.encode([q for q, _ in questions], query=True) @ encoder.encode(facts).T
    grid = []
    for hundredths in range(40, 61, 2):
        threshold = hundredths / 100
        tp = fp = fn = 0
        for (_, gold), row in zip(questions, scores):
            hits = {int(i) for i in row.argsort()[::-1][:6] if row[i] >= threshold}
            tp += int(gold in hits)
            fp += len(hits - {gold})
            fn += int(gold >= 0 and gold not in hits)
        grid.append((2 * tp / (2 * tp + fp + fn), threshold))
    f1, threshold = max(grid)
    print(f"Separate memory calibration: cutoff={threshold:.2f} micro-F1={f1:.3f}")
    return threshold


def quality(cfg):
    cfg.memory_semantic_sessions = (GROUP,)
    cfg.persona_file = cfg.family_file = ""
    store, _, _, _ = _make(cfg)
    with closing(store.db):
        index = store.memory_index
        assert calibrate(index.encoder) == index.min_score
        for fact in FACTS[:8]:
            store.add_memory("chat", fact, conv=GROUP)
        with store.atomic():
            for i in range(405):
                store.add_memory("chat", f"泡泡今天在鱼缸里数了第{i}颗石子。", conv=GROUP)
        for fact in FACTS[8:]:
            store.add_memory("chat", fact, conv=GROUP)
        store.add_memory("chat", "另一把钥匙在红盒子里。", conv=OTHER)
        with patch.object(Config, "from_env", return_value=cfg):
            args = argparse.Namespace(index_memories=True)
            assert asyncio.run(main_async(args)) == asyncio.run(main_async(args)) == 0
        where, args = memory_scope_filter(store.db.keys, GROUP)
        with store.db:
            records = store.db.query(f"SELECT m.* FROM {SCHEMA}.indexable_memory m WHERE ({where}) "
                                     "ORDER BY m.ts DESC,m.id DESC", args)
        rows = [store.db.keys.open("memory", row) for row in records]
        metrics = {k: {"recall": [], "empty_correct": 0, "prompt_tokens": [], "english_hit": 0}
                   for k in ("keyword400", "keyword_all", "vector", "hybrid")}
        for query, labels in QUESTIONS:
            with patch.object(store, "_recall_candidates", return_value=rows):
                full = store._recall(query, 6, GROUP)
            variants = {"keyword400": store._recall(query, 6, GROUP),
                        "keyword_all": full,
                        "vector": index.search(query, 6, GROUP, exact=False),
                        "hybrid": store.recall_timed(query, 6, GROUP)}
            for name, hits in variants.items():
                results = {t for _, t in hits}
                assert "另一把钥匙在红盒子里。" not in results
                if labels:
                    coverage = len({FACTS[i] for i in labels} & results) / len(labels)
                    metrics[name]["recall"].append(coverage)
                    if query.isascii():
                        metrics[name]["english_hit"] = coverage
                else:
                    metrics[name]["empty_correct"] += int(not results)
                lines = [f"[{_format_ts(ts)}] {t}" for ts, t in hits]
                msgs = build_reply_messages(cfg, {}, lines, [], query, "group", message_ts=1700000000)
                metrics[name]["prompt_tokens"].append(sum(index.encoder.token_count(m["content"]) for m in msgs))
        report = {name: dict(recall_at_6=round(statistics.mean(m["recall"]), 3), english_hit=m["english_hit"],
                             empty_correct=m["empty_correct"], prompt_bge_median=statistics.median(m["prompt_tokens"]))
                  for name, m in metrics.items()}
        print("Memory holdout (10 positive, 1 unrelated):", json.dumps(report, sort_keys=True))
        assert report["hybrid"]["recall_at_6"] > report["keyword400"]["recall_at_6"]
        assert report["hybrid"]["empty_correct"] == 1
        assert report["hybrid"]["prompt_bge_median"] <= report["keyword400"]["prompt_bge_median"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path)
    args = parser.parse_args()
    with fixture_config(DDL) as config:
        lifecycle(config)
    if args.model_dir:
        with fixture_config(DDL, str(args.model_dir.resolve())) as config:
            quality(config)
