"""Run encrypted article-index regressions in a disposable PG database. Optional local BGE quality run."""
from __future__ import annotations

from array import array
import argparse
import asyncio
from contextlib import closing
import html
import json
import os
from pathlib import Path
import statistics
import sys
import time
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bubblepost_pet.__main__ import _make, main_async
from bubblepost_pet.admin import AdminServer
from bubblepost_pet.article_encoder import ModelUnavailable
from bubblepost_pet.content import ContentChunk, FetchResult, SafeFetcher
from bubblepost_pet.pg_article_index import PgArticleIndex
from bubblepost_pet.store import _tokens
from smoke_pg_panel import fixture_config
from smoke_rag_transition import ready


SCHEMA = Path(__file__).resolve().parents[1] / "deploy" / "01_init.sql"
GROUP, PRIVATE = "group:onebot:700:41", "private:onebot:700:42"


class FixtureEncoder:
    """Two deterministic dimensions for storage/lifecycle tests, independent of ML packages."""
    dimension = 2
    profile = "synthetic/two-dimensions/v1"

    def passages(self, text):
        if text:
            yield 0, len(text), text

    def encode(self, texts, *, query=False):
        return [array("f", [1, 0] if "cobalt" in text else [0, 1]) for text in texts]


def lifecycle(cfg):
    store, _, pet, _ = _make(cfg)
    with closing(store.db):
        service = pet.content
        index = service.article_index = PgArticleIndex(store.db, FixtureEncoder(), min_score=0.8)
        public = ready(service.db, "https://example.invalid/a", GROUP, "北船", [ContentChunk(0, "cobalt 青色")])
        hidden = ready(service.db, "https://example.invalid/b", PRIVATE, "南船", [ContentChunk(0, "cobalt 白色")])
        with store.db:
            # Reapplying the same deploy SQL to existing data backfills a missing job.
            store.db.query("DELETE FROM bubblepost_v1.article_index WHERE item_id=%s", (public,))
        with closing(store.db._connect()) as upgrade:
            upgrade.autocommit = True
            with upgrade.cursor() as sql:
                sql.execute(SCHEMA.read_text(encoding="utf-8-sig"))
        assert index.status(public) == "排队中" and index.build_one() and index.build_one()
        assert not index.build_one()
        meta = ready(service.db, "https://example.invalid/meta", GROUP, "简介卡片",
                     [ContentChunk(0, "cobalt 只有简介")], kind="metadata")
        login = ready(service.db, "https://example.invalid/limited", PRIVATE, "授权摘录",
                      [ContentChunk(0, "cobalt 登录资料")], source_scope="login:fixture:" + PRIVATE)
        assert index.build_one() and not index.build_one()
        with store.db:
            assert not store.db.query("SELECT 1 FROM bubblepost_v1.article_index WHERE item_id IN (%s,%s)", (meta, login))
        question = "哪一份有 cobalt 记录？"
        evidence = service.select_evidence(question, GROUP, touch=False)
        assert not evidence.context
        service.set_semantic_sessions(GROUP)
        evidence = service.select_evidence(question, GROUP, touch=False)
        assert evidence.item_id == public and "青色" in evidence.context and "白色" not in evidence.context
        assert not service.select_evidence(question, PRIVATE, touch=False).context
        service.set_semantic_sessions(f"{GROUP}\n{PRIVATE}")
        assert service.select_evidence(question, PRIVATE, touch=False).item_id == hidden
        assert not index.search(question, "group:onebot:701:41")
        with store.db:
            record, = store.db.query("SELECT * FROM bubblepost_v1.article_vector WHERE item_id=%s", (public,))
            raw = FixtureEncoder().encode(["cobalt"])[0].tobytes()
            assert raw != bytes(record["ciphertext"]) and store.db.keys.open("article_vector", record)["vector"] == raw
        # Change the version between ranking and excerpt read.
        original_encoder = index.encoder.encode
        def edit_during_query(texts, *, query=False):
            service.db.update_item(public, title="新版北船", author="", summary="", reflection="", topics=[],
                                   text="cobalt 改为蓝色", chunks=[ContentChunk(0, "cobalt 改为蓝色")])
            return original_encoder(texts, query=query)
        with patch.object(index.encoder, "encode", side_effect=edit_during_query):
            assert not index.search(question, GROUP)
        assert index.status(public) == "排队中" and not service.still_visible(evidence, GROUP)
        # Reclaim an interrupted batch on the same version, then edit while its new lease is active.
        item_id, old_rev, lease = index._claim()
        assert index._write_batch(item_id, old_rev, lease, [(0, 0, 6, "cobalt")])
        assert not index.search(question, GROUP)
        with store.db:
            store.db.query("UPDATE bubblepost_v1.article_index SET retry_at=0 WHERE item_id=%s", (item_id,))
        _, same_rev, replacement = index._claim()
        assert same_rev == old_rev and replacement != lease
        assert not index._write_batch(item_id, old_rev, lease, [(0, 0, 6, "cobalt")])
        service.db.update_item(public, title="港口修订", author="", summary="", reflection="", topics=[],
                               text="cobalt 改为绿色", chunks=[ContentChunk(0, "cobalt 改为绿色")])
        assert not index._write_batch(item_id, old_rev, replacement, [(0, 0, 6, "cobalt")])
        assert index.build_one() and "绿色" in service.select_evidence(question, GROUP, touch=False).context
        dupe = ready(service.db, "https://example.invalid/ambiguous", GROUP, "另一份记录", [ContentChunk(0, "cobalt")])
        assert index.build_one() and not index.search(question, GROUP)
        with patch.object(index, "candidate_limit", 1), patch.object(
                index.encoder, "encode", side_effect=AssertionError("oversized search reached model")):
            assert index.search(question, GROUP) is None
        assert service.db.delete(dupe)
        with patch.object(index.encoder, "encode", side_effect=ModelUnavailable("fixture")):
            assert index.search(question, GROUP) is None
            assert "绿色" in service.select_evidence("港口修订 cobalt", GROUP, touch=False).context
        # Revoke only the binding, leaving the article and its ciphertext intact.
        try:
            with store.atomic():
                store.db.execute("DELETE FROM content_binding WHERE item_id=? AND conv=?", (public, GROUP))
                assert service.db.visible_item(public, GROUP) is None
                assert not service.db.search_chunks(public, "cobalt", conv=GROUP)
                raise ValueError("rollback binding fixture")
        except ValueError as error:
            assert str(error) == "rollback binding fixture"
        assert service.db.visible_item(public, GROUP)
        with store.atomic():
            store.db.execute("DELETE FROM content_binding WHERE item_id=? AND conv=?", (public, GROUP))
        assert not index.search(question, GROUP) and not service.still_visible(evidence, GROUP)
        assert service.db.delete(hidden)
        with store.db:
            assert not store.db.query("SELECT 1 FROM bubblepost_v1.article_vector WHERE item_id=%s", (hidden,))
            assert not store.db.query("SELECT 1 FROM bubblepost_v1.article_index WHERE item_id=%s", (hidden,))
        assert not Path(cfg.db_path).exists()
    print("PASS: durable encrypted index, schema backfill, session scope, stale worker, edit, revoke, delete and fallback")


def real_model(cfg):
    store, _, pet, _ = _make(cfg)
    with closing(store.db):
        service = pet.content
        service.set_semantic_sessions(f"{GROUP}\n{PRIVATE}")
        index = service.article_index
        tail = ready(service.db, "https://example.invalid/port", GROUP, "芦港检修记录",
                     [ContentChunk(0, "当天巡查已登记。" * 160 + "退潮后取样用青纹瓶。")])
        twin = ready(service.db, "https://example.invalid/private", PRIVATE, "芦港检修记录",
                     [ContentChunk(0, "退潮后取样用白纹瓶。")])
        handoff = ready(service.db, "https://example.invalid/handoff", GROUP, "南栈交接簿",
                        [ContentChunk(0, "检修交接点是西侧木门。"), ContentChunk(1, "到场凭证是橙色工牌。")])
        audio = ready(service.db, "https://example.invalid/recording", GROUP, "起航录音",
                      [ContentChunk(0, "开场口令是听潮。", 0, 2300)], kind="subtitle")
        while index.build_one():
            pass
        assert all(index.status(i) == "索引就绪" for i in (tail, twin, handoff, audio))
        cases = [
            ("水位落下去以后，装样本该拿哪种容器？", tail, ("退潮后取样用青纹瓶。",), ("原文分块 1",)),
            ("修泵的人收工去哪里碰头，手里要带什么？", handoff, ("西侧木门", "橙色工牌"), ("原文分块 1", "原文分块 2")),
            ("刚开播时先报的那两个字是什么？", audio, ("听潮",), ("00:00",)),
        ]
        lexical = literal = 0
        for question, expected, _, _ in cases:
            with patch.object(service, "article_index", None):
                literal += service.select_evidence(question, GROUP, touch=False).item_id == expected
            terms = set(_tokens(question))
            ranks = []
            for item in service.db.visible_titles(GROUP):
                chunks = service.db.search_chunks(item["id"], question, conv=GROUP)
                score = max((len(terms.intersection(_tokens(c["text"]))) for c in chunks), default=0)
                ranks.append((score, item["id"]))
            ranks.sort(key=lambda pair: (-pair[0], pair[1]))
            lexical += ranks[0][0] > 0 and ranks[0][1] == expected
        print(f"Same 3 source questions: title route {literal}/3, highest chunk keyword overlap {lexical}/3")
        correct = supported = 0
        for question, expected, facts, locations in cases:
            result = service.select_evidence(question, GROUP, touch=False)
            hit = result.item_id == expected
            source = hit and all(s in result.context for s in facts) and all(s in result.citation for s in locations)
            correct += hit
            supported += source
            print(question, "article", hit, "supporting passages", source, result.citation)
            assert "白纹瓶" not in result.context
        print(f"REAL BGE: article top-1 {correct}/3, supporting passages in selected top-3 {supported}/3")
        assert not service.select_evidence("今天心情怎么样呀？", GROUP, touch=False).context
        assert service.select_evidence("芦港检修记录取样用什么瓶？", PRIVATE, touch=False).item_id == twin
        absent = service.select_evidence("办一个进门的证要付几块？", GROUP, touch=False)
        assert not absent.context and "费用说明" in absent.direct and not absent.citation
        print("PASS: unsupported price question returns no citation, ordinary chat bypasses retrieval")
        # Generation is mocked here; verify the normal chat entry point retains app-built citations.
        question = cases[2][0]
        source = service.select_evidence(question, GROUP, touch=False)
        with patch.object(pet.brain, "mock", False), patch.object(pet.brain, "chat", return_value="听潮") as generate:
            reply = asyncio.run(pet.reply(question, "group", conv=GROUP))
        assert source.citation in reply and "00:00" in reply
        prompt = str(generate.call_args.args)
        assert "开场口令是听潮。" in prompt and "白纹瓶" not in prompt
        panel = AdminServer(cfg, store, pet)
        listener = panel.start()
        try:
            base = f"http://127.0.0.1:{listener.server_port}"
            form = urlencode(dict(question=question, conv=GROUP, csrf=panel.panel_csrf)).encode()
            request = Request(base + "/content/preview?" + urlencode(dict(token=cfg.admin_token)),
                              data=form, headers={"Origin": base})
            with build_opener(ProxyHandler({})).open(request, timeout=10) as response:
                body = html.unescape(response.read().decode())
            assert "开场口令是听潮。" in body and source.citation in body and "白纹瓶" not in body
            settings = base + "/content/semantic-sessions?" + urlencode(dict(token=cfg.admin_token))
            for sessions in ("", PRIVATE, GROUP):
                data = urlencode(dict(sessions=sessions, csrf=panel.panel_csrf)).encode()
                with build_opener(ProxyHandler({})).open(Request(settings, data=data, headers={"Origin": base})) as r:
                    assert r.status == 200
                assert bool(service.select_evidence(question, GROUP, touch=False).citation) == (sessions == GROUP)
        finally:
            listener.shutdown()
            listener.server_close()
            panel.qq_channel.close()
        assert correct == supported == len(cases)


def held_out(cfg):
    # Fixed after choosing the encoder profile and thresholds. Never use these prompts to tune them.
    fixtures = (
        ("夜间借阅安排", "闭馆以后归还的书放进东侧蓝色还书箱。补办一张借书卡需要五元。",
         "图书馆打烊了，我该把借来的书塞到哪里？", "东侧蓝色还书箱"),
        ("雨天集市", "集市碰上下雨时，摊位转移到玻璃温室。",
         "如果赶集那天突然下雨，要去哪里找摊主？", "玻璃温室"),
        ("排练室布置", "排练厅的窗边挂着厚绒帘，用来吸收回声。",
         "练琴时声音来回反弹，靠窗放了什么来减轻这种情况？", "厚绒帘"),
    )
    store, _, pet, _ = _make(cfg)
    with closing(store.db):
        service = pet.content
        service.set_semantic_sessions(GROUP)
        ids = [ready(service.db, f"https://example.invalid/holdout-{i}", GROUP, title, [ContentChunk(0, text)])
               for i, (title, text, _, _) in enumerate(fixtures)]
        with patch("bubblepost_pet.config.Config.from_env", return_value=cfg):
            assert asyncio.run(main_async(argparse.Namespace(index_articles=True))) == 0
        correct = supported = 0
        for item_id, (_, _, question, fact) in zip(ids, fixtures):
            answer = service.select_evidence(question, GROUP, touch=False)
            hit = answer.item_id == item_id
            source = hit and fact in answer.context and "原文分块 1" in answer.citation
            correct += hit
            supported += source
            print("HELD OUT", question, "article", hit, "quoted fact", source, answer.citation)
        print(f"HELD OUT: article top-1 {correct}/3, supporting passages {supported}/3")
        assert correct == supported == len(fixtures)
        price = service.select_evidence("夜间借阅安排补办借书卡要多少钱？", GROUP, touch=False)
        assert price.item_id == ids[0] and "五元" in price.context and price.citation
        unknown = service.select_evidence("雨天集市摊位收费多少钱？", GROUP, touch=False)
        assert not unknown.context and not unknown.citation and "费用说明" in unknown.direct
        log = "巡检已签字，值班表已经归档。" * 110 + "断电时把冰柜温度记在红皮登记本上。"
        bridge = "维修单据已经逐份核对。" * 95 + "临时渡口的接送船刷成亮黄色。"
        bridge_end = "每次交班都核验物料。" * 100 + "候船的人在柳树下摇铜铃通知船工。"
        long_ids = [ready(service.db, "https://example.invalid/cold", GROUP, "夜班巡检规程", [ContentChunk(0, log)]),
                    ready(service.db, "https://example.invalid/boat", GROUP, "堤岸维修通告",
                          [ContentChunk(0, bridge), ContentChunk(1, bridge_end)])]
        while service.article_index.build_one():
            pass
        cases = [(long_ids[0], "冷库停电了，温度计读数该写进哪个本子？", ((0, log, "红皮登记本"),)),
                 (long_ids[1], "怎样认出摆渡的小船，在岸上怎么喊船工来接？",
                  ((0, bridge, "亮黄色"), (1, bridge_end, "摇铜铃")))]
        correct = supported = 0
        for expected, question, facts in cases:
            found = service.select_evidence(question, GROUP, touch=False)
            hit = found.item_id == expected
            source = hit and all(fact in found.context and f"原文分块 {seq+1}" in found.citation for seq, _, fact in facts)
            correct += hit
            supported += source
            print("LONG HELD OUT", question, "article", hit, "all facts", source, found.citation,
                  "gold", [(seq+1, txt.index(fact), txt.index(fact)+len(fact)) for seq, txt, fact in facts])
        print(f"LONG HELD OUT: article top-1 {correct}/2, all required originals {supported}/2")
        assert correct == supported == len(cases)
        # Token windows must preserve matches around the split in a single unpunctuated source.
        field = "甲" * 313 + "书架上层放访客登记本下层放借阅卡" + "乙" * 330
        spans = list(service.article_index.encoder.passages(field))
        assert len(spans) >= 3 and spans[1][0] < 313 < spans[0][1]
        assert "访客登记本下层放借阅卡" in spans[1][2] and all(field[a:b] == span for a, b, span in spans)
        # New model session in the same Python process. Timings end when the authorized excerpts are returned.
        encoder = service.article_index.encoder
        service.article_index.encoder = type(encoder)(encoder.directory)
        started = time.perf_counter()
        service.select_evidence(fixtures[0][2], GROUP, touch=False)
        cold = (time.perf_counter() - started) * 1000
        samples = []
        for i in range(20):
            started = time.perf_counter()
            service.select_evidence(fixtures[i % len(fixtures)][2], GROUP, touch=False)
            samples.append((time.perf_counter() - started) * 1000)
        print(f"Local retrieval, 5 public articles, fresh session {cold:.0f} ms; warm n=20 "
              f"median {statistics.median(samples):.0f} ms, p95 {sorted(samples)[18]:.0f} ms")


def project_documents(cfg):
    cfg.article_candidate_limit = 25
    root = SCHEMA.parents[1]
    paragraph = next(line for line in (root / "README.md").read_text(encoding="utf-8").splitlines()
                     if "BubblePost 的 UID/GID" in line)
    family = (root / "docs/family.example.md").read_text(encoding="utf-8")
    fixtures = [
        (GROUP, "运行手册", paragraph, "应用容器的用户和组编号是什么？", "10001:10001"),
        (PRIVATE, "资料填写说明", family, "家庭背景模板的四行要复制到哪里？", "data/family.md"),
    ]
    store, _, pet, _ = _make(cfg)
    with closing(store.db):
        service = pet.content
        assert service.article_index.candidate_limit == 25
        service.set_semantic_sessions(f"{GROUP}\n{PRIVATE}")
        service.delivery_route = lambda: "onebot:700"
        pet.conv_sender = AsyncMock(return_value=True)
        for i, (conv, title, paragraph, _, _) in enumerate(fixtures):
            url = f"https://example.invalid/public-document-{i}"
            page = f"<html><title>{title}</title><article><p>{html.escape(paragraph)}</p></article></html>"
            with (patch.object(SafeFetcher, "fetch", return_value=FetchResult(url, url, "text/html", page.encode())),
                  patch.object(pet.brain, "mock", False),
                  patch.object(pet.brain, "chat", side_effect=[paragraph, json.dumps({"summary": paragraph})])):
                asyncio.run(pet.reply(url, conv=conv))
                assert asyncio.run(service.run_once(pet))
                assert service.db.by_url(url)["status"] == "ready"
                assert asyncio.run(service.run_once(pet))
                assert pet.conv_sender.await_args.args[1] == conv
        while service.article_index.build_one():
            pass
        for i, (conv, _, _, question, expected) in enumerate(fixtures):
            hit = service.select_evidence(question, conv, touch=False)
            assert expected in hit.context and hit.citation and fixtures[1-i][4] not in hit.context, question
        print("PASS: public project documents, offline link intake, extraction, original-chat notification, "
              "BGE indexing and scoped citations in two fixture chats")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", default=os.environ.get("BP_TEST_ARTICLE_MODEL_DIR", ""))
    args = parser.parse_args()
    with fixture_config(SCHEMA) as config:
        lifecycle(config)
    if args.model_dir:
        with fixture_config(SCHEMA, args.model_dir) as config:
            real_model(config)
        with fixture_config(SCHEMA, args.model_dir) as config:
            held_out(config)
        with fixture_config(SCHEMA, args.model_dir) as config:
            project_documents(config)
