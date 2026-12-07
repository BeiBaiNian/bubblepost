"""Offline regressions for article visibility, request ownership and durable QQ delivery."""
from __future__ import annotations

import asyncio
import http.client
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing, suppress
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bubblepost_pet.adapters import OneBotAdapter
from smoke_content import FakeBrain
from bubblepost_pet.config import Config
from bubblepost_pet.content import ContentChunk, ExtractedContent
from bubblepost_pet.content_store import ContentStore
from bubblepost_pet.inbox import InboxBusy
from bubblepost_pet.legacy_audit import (
    LegacyReviewRequired, archived_record, archived_records, audit_legacy_db, classify_archived, prepare_legacy_copy,
)
from bubblepost_pet.life import Pet
from bubblepost_pet.memory_compression import MemoryCompression
from bubblepost_pet.restore_readings import export_erasures, restore_copy
from bubblepost_pet.store import Store


def ready(db, url, conv, title, chunks, *, kind="webpage", route="onebot:700", parent="", source_scope="anonymous"):
    item, _ = db.enqueue(url, conv, route=route, parent_id=parent, source_scope=source_scope)
    task = db.claim_item(parent)
    assert task["id"] == item["id"]
    db.save_fetched(item["id"], platform="web", title=title, author="", text="\n".join(c.text for c in chunks),
                    content_kind=kind, content_hash="fixture", chunks=chunks, expected_generation=task["generation"])
    db.mark_ready(item["id"], "样本摘要", "", [], task["generation"])
    return item["id"]


class Articles(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Config(db_path=str(Path(tmp.name) / "test.db"), api_key="", owner_ids=("10",),
                          persona_file="", family_file="", content_auth_enabled=True)
        self.store = Store(self.cfg.db_path)
        self.addCleanup(self.store.db.close)
        self.pet = Pet(self.cfg, self.store, FakeBrain(self.cfg), AsyncMock())
        self.service = self.pet.content
        self.db = self.service.db

    def test_queue_capacity_dedup_and_interrupted_delivery(self):
        inbox, conv = self.pet.inbox, "private:onebot:700:10"
        with self.store.atomic():
            first, _ = inbox.accept("700", conv, "0", {})
            for i in range(1, 1024):
                self.assertTrue(inbox.accept("700", conv, str(i), {})[1])
        with self.assertRaisesRegex(InboxBusy, "queue_full"):
            inbox.accept("700", conv, "overflow", {})
        self.assertEqual(inbox.accept("700", conv, "0", {}), (first, False))
        self.assertTrue(inbox.start(first))
        inbox.prepare(first, "一条待发送的回复")
        self.assertIsNotNone(inbox.claim_send(first, "700"))
        pending = inbox.recover("700")
        self.assertEqual(len(pending), 1023)
        self.assertEqual(inbox.receipts(0)[0]["status"], "unknown")
        self.assertFalse(inbox.retry_failed(first))
        self.assertIsNone(inbox.claim_send(first, "700"))
        self.assertTrue(inbox.accept("700", conv, "overflow", {})[1])
        with self.assertRaisesRegex(ValueError, "核对说明"):
            inbox.reconcile_delivery("message", first, "sent", " ")
        record_event = self.store.record_event

        def fail_audit(kind, **fields):
            if kind == "delivery_reconciled":
                raise RuntimeError("audit fixture")
            record_event(kind, **fields)

        with patch.object(self.store, "record_event", side_effect=fail_audit):
            with self.assertRaisesRegex(RuntimeError, "audit fixture"):
                inbox.reconcile_delivery("message", first, "sent", "原会话已显示回复")
        self.assertEqual(inbox.receipts(0)[0]["status"], "unknown")
        self.assertEqual(inbox.reconcile_delivery("message", first, "sent", "原会话已显示回复"), "sent")
        self.assertIsNone(inbox.reconcile_delivery("message", first, "not_sent", "重复结案"))
        receipt = self.store.db.execute("SELECT status,payload,reply,sticker FROM message_receipt WHERE id=?",
                                        (first,)).fetchone()
        self.assertEqual(tuple(receipt), ("sent", "{}", "", ""))
        events = self.store.db.execute("SELECT kind,chars,detail FROM event ORDER BY id").fetchall()
        self.assertEqual([tuple(row) for row in events], [
            ("msg_out", len("一条待发送的回复"), ""),
            ("delivery_reconciled", 0, f"message {first} sent 原会话已显示回复"),
        ])

    async def test_prepared_reply_rechecks_the_cited_version_after_restart(self):
        conv = "group:onebot:700:41"
        item = ready(self.db, "https://example.invalid/notice", conv, "检修公告", [ContentChunk(0, "西门")])
        inbox = self.pet.inbox

        async def prepare(event):
            receipt, fresh = inbox.accept("700", conv, event, {})
            self.assertTrue(fresh and inbox.start(receipt))
            with patch.object(self.pet.brain, "chat", return_value="西门"):
                await self.pet.reply("检修公告讲了什么", "group", conv=conv, receipt=receipt)
            return receipt

        receipt = await prepare("1")
        self.assertIsNotNone(inbox.claim_send(receipt, "700"))
        inbox.finish(receipt, "unknown")
        self.db.update_item(item, title="检修公告", author="", summary="", reflection="", topics=[],
                            text="东门", chunks=[ContentChunk(0, "东门")])
        self.assertEqual(inbox.reconcile_delivery("message", receipt, "not_sent", "原群未收到回复"), "prepared")
        from bubblepost_pet.inbox import MessageInbox
        other = Store(self.cfg.db_path)
        with closing(other.db):
            restarted = MessageInbox(other)
            self.assertTrue(restarted.recover("700"))
            self.assertIsNone(restarted.claim_send(receipt, "700"))
            self.assertEqual(restarted.receipts(0)[0]["status"], "ignored")
        receipt = await prepare("2")
        self.db.db.execute("DELETE FROM content_binding WHERE item_id=? AND conv=?", (item, conv))
        self.db.db.commit()
        self.assertIsNone(inbox.claim_send(receipt, "700"))

        item = ready(self.db, "https://example.invalid/legacy-note", conv, "检修公告", [ContentChunk(0, "南门")])
        receipt = await prepare("3")
        with self.store.atomic():
            self.db.db.execute("UPDATE content_dependency SET evidence_generation=NULL WHERE target='message_receipt' "
                               "AND record_id=?", (str(receipt),))
        self.assertIsNone(inbox.claim_send(receipt, "700"))
        receipt = await prepare("4")
        self.assertIn("检修公告", inbox.claim_send(receipt, "700")["reply"])
        inbox.finish(receipt, "unknown")
        self.assertEqual(inbox.reconcile_delivery("message", receipt, "not_sent", "原群未收到回复"), "prepared")
        self.assertIn("检修公告", inbox.claim_send(receipt, "700")["reply"])
        inbox.finish(receipt, "unknown")
        self.assertTrue(self.db.delete(item))
        self.assertEqual(inbox.reconcile_delivery("message", receipt, "not_sent", "已删除引用原文"), "ignored")
        self.assertIsNone(inbox.claim_send(receipt, "700"))

    async def test_title_and_chunk_beyond_first_page(self):
        url = "https://example.org/river"
        chunks = [ContentChunk(i, "neutral") for i in range(513)]
        chunks[-1] = ContentChunk(512, "river_delta_unique")
        old = ready(self.db, url, "group:A", "河口调查", chunks)
        for i in range(130):
            ready(self.db, f"https://example.org/new-{i}", "group:A", f"后文{i}", [ContentChunk(0, "neutral")])
        current = self.db.current("group:A")["id"]
        hit = self.service.select_evidence("河口调查 river_delta_unique", "group:A", touch=False)
        self.assertEqual(hit.item_id, old)
        self.assertIn("原文分块 513", hit.citation)
        self.assertEqual(self.service.select_evidence("之前读过的河口调查讲了什么", "group:A", touch=False).item_id, old)
        self.assertEqual(self.db.current("group:A")["id"], current)
        self.assertFalse(self.service.select_evidence("你开心吗？", "group:A").context)
        self.assertNotIn("river_delta_unique", self.service.context_for_message("河口调查", "private:B"))
        self.assertFalse(self.service.evidence_for_item(old, "river_delta_unique", "private:B").context)
        ready(self.db, "https://example.org/sub", "group:A", "开场白", [ContentChunk(0, "欢迎登船", 0, 2300)],
              kind="subtitle")
        self.assertIn("00:00", self.service.select_evidence("开场白怎么欢迎登船", "group:A").citation)
        current = ready(self.db, "https://example.org/two", "group:A", "河口调查", [ContentChunk(0, "other")])
        choice = await self.pet.reply("河口调查讲了什么", "group", conv="group:A")
        self.assertIn(f"#{old}", choice)
        self.assertIn(f"#{current}", choice)
        self.service.select_evidence(f"河口调查 #{old}", "group:A", touch=False)
        self.assertEqual(self.db.current("group:A")["id"], current)
        meta = ready(self.db, "https://example.org/meta", "group:A", "风雨预告", [], kind="metadata")
        self.assertIn("只有标题和简介", self.service.evidence_for_item(meta, "天气", "group:A").direct)

    async def test_erasure_removes_answers_drafts_reports_and_replays_on_backup(self):
        conv, marker = "private:onebot:700:10", "RiverQuartz61D98"
        item = ready(self.db, "https://example.org/quartz", conv, "河口调查", [ContentChunk(0, marker)])
        other = ready(self.db, "https://example.org/other", conv, "另一篇", [ContentChunk(0, "unrelated")])
        prompts = []

        def reply(messages, **kwargs):
            prompts.append(str(messages))
            return marker if marker in prompts[-1] else "你好"

        self.store.add_memory("chat", "unrelated-memory", conv=conv)
        with patch.object(self.pet.brain, "chat", side_effect=reply):
            self.assertIn(marker, await self.pet.reply("河口调查讲了什么", conv=conv))
            receipt, _ = self.pet.inbox.accept("700", conv, "80", {"message": "河口调查讲了什么"})
            self.assertTrue(self.pet.inbox.start(receipt))
            await self.pet.reply("河口调查讲了什么", conv=conv, receipt=receipt)
            with self.store.reading_from([item]):
                self.store.add_diary(marker, conv)
            self.db.create_daily_report("fixture", [item, other], marker)
            self.db.create_share_report(item, marker)
            compression = MemoryCompression(self.store, self.pet.brain)
            rows = self.store.db.execute("SELECT * FROM memory ORDER BY id").fetchall()
            draft = compression.prepare(rows, {})
            groups = compression.get(draft)["groups"]
            group = next(g for g in groups if len(g["sources"]) == 2)
            group["proposals"] = [{"source_ids": [r["id"] for r in group["sources"]], "text": marker}]
            with self.store.atomic():
                self.store.db.execute("UPDATE memory_compression_draft SET status='ready',groups_json=? WHERE id=?",
                                      (json.dumps(groups), draft))
            self.assertEqual(compression.confirm(draft, [group["id"]])["inserted"], 1)
            compression.prepare(self.store.db.execute("SELECT * FROM memory").fetchall(), {})
            root = Path(self.cfg.db_path).parent
            snapshot, journal, restored = root / "backup.db", root / "deletions.json", root / "restored.db"
            with closing(sqlite3.connect(snapshot)) as backup:
                self.store.db.backup(backup)
            self.assertTrue(self.pet.inbox.claim_send(receipt, "700"))
            self.assertFalse(self.db.delete(item))
            self.pet.inbox.finish(receipt, "failed")
            self.assertTrue(self.db.delete(item))
            self.assertIsNone(self.db.enqueue_auto_new("https://example.org/quartz"))
            await self.pet.reply("打个招呼", conv=conv)
            self.assertNotIn(marker, prompts[-1])
            adapter = OneBotAdapter(self.cfg)
            adapter.self_id, adapter.pet = "700", self.pet
            quoted = {"message_type": "private", "sender": {"user_id": 700}, "target_id": 10, "message": marker}
            with patch.object(adapter, "_api", return_value={"data": quoted}):
                self.assertEqual(adapter._quoted_content("2", conv)[0], "")
                quoted.update(sender={"user_id": 10}, message="https://example.org/quartz")
                self.assertEqual(adapter._quoted_content("1", conv)[0], "")
                quoted["message"] = "普通引用"
                self.assertEqual(adapter._quoted_content("1", conv)[0], "普通引用")
                self.assertEqual(adapter._quoted_content("1", "private:onebot:700:12")[0], "")
            self.assertFalse(self.pet.inbox.retry_failed(receipt))
            self.assertIsNotNone(self.db.get(other))
            self.assertEqual(self.db.list_reports(), [])
            self.assertEqual(self.store.db.execute("SELECT count(*) FROM memory_compression_draft").fetchone()[0], 0)
            self.assertNotIn(marker, "\n".join(self.store.db.iterdump()))
            self.assertEqual(export_erasures(Path(self.cfg.db_path), journal), {"erased": 1})
            self.assertEqual(restore_copy(snapshot, journal, restored)["removed_from_snapshot"], 1)
            with closing(sqlite3.connect(restored)) as copy:
                dump = "\n".join(copy.iterdump())
                self.assertNotIn(marker, dump)
                self.assertIn("unrelated-memory", dump)
            reopened = Store(str(restored))
            with closing(reopened.db):
                self.assertIsNone(ContentStore(reopened).enqueue_auto_new("https://example.org/quartz"))
            with closing(sqlite3.connect(snapshot)) as backup:
                self.assertIn(marker, "\n".join(backup.iterdump()))
            with self.assertRaises(FileExistsError):
                restore_copy(snapshot, journal, restored)
            foreign = Store(str(root / "other.db"))
            foreign.db.close()
            with self.assertRaises(ValueError):
                restore_copy(Path(foreign.path), journal, root / "wrong.db")
            self.assertFalse((root / "wrong.db").exists())

    async def test_deleted_while_model_is_running(self):
        conv, marker = "group:onebot:700:42", "AmberRiver173"
        item = ready(self.db, "https://example.org/late", conv, "潮位记录", [ContentChunk(0, marker)])
        receipt, _ = self.pet.inbox.accept("700", conv, "3", {"message": "潮位记录讲了什么"})
        self.pet.inbox.start(receipt)
        entered, finish = threading.Event(), threading.Event()

        def delayed(*args, **kwargs):
            entered.set()
            finish.wait(5)
            return marker

        with patch.object(self.pet.brain, "chat", side_effect=delayed):
            task = asyncio.create_task(self.pet.reply("潮位记录讲了什么", conv=conv, receipt=receipt))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 4))
                self.assertTrue(self.db.delete(item))
            finally:
                finish.set()
            self.assertNotIn(marker, await task)
        self.assertIsNone(self.pet.inbox.claim_send(receipt, "700"))
        dump = "\n".join(self.store.db.iterdump())
        self.assertNotIn(marker, dump)
        self.assertNotIn("潮位记录", dump)

    async def test_same_url_questions_cli_and_recovery(self):
        url = "https://example.org/port"
        self.service.delivery_route = lambda: "onebot:700"
        self.service.submit_links(url + " 第一问", "group:A", "parent1")
        self.service.submit_links(url + " 第二问", "group:A", "parent2")
        self.service.submit_links(url + " 第一问", "group:A", "parent1")
        self.service.delivery_route = lambda: "cli"
        self.service.submit_links(url + " 终端提问", "private:cli", "cli1")
        item = self.db.claim_item("cli1")
        self.db.save_fetched(item["id"], platform="web", title="港口", author="", text="三个问题",
                             content_kind="webpage", content_hash="fixture", chunks=[ContentChunk(0, "三个问题")],
                             expected_generation=item["generation"])
        self.db.mark_ready(item["id"], "样本", "", [], item["generation"])
        sent = []

        async def deliver(text, conv):
            sent.append((conv, text))
            return True

        self.pet.conv_sender = deliver
        with patch.object(self.service, "render_notification", side_effect=lambda n: n["request_text"]):
            await self.service.run_once(self.pet, "cli1")
            self.assertEqual([c for c, _ in sent], ["private:cli"])
            rows = self.store.db.execute("SELECT status FROM content_request ORDER BY id").fetchall()
            self.assertEqual([row[0] for row in rows], ["pending", "pending", "sent"])
            self.service.delivery_route = lambda: "onebot:700"
            self.db.claim_notification("onebot:700", prepare=True)
            self.db.recover()
            await self.service.run_once(self.pet)
            await self.service.run_once(self.pet)
        self.assertEqual(sent[1:], [("group:A", url + " 第一问"), ("group:A", url + " 第二问")])
        self.assertIsNone(self.db.claim_notification("onebot:700"))
        self.db.create_share_report(item["id"], "旧账号的分享")
        self.service.delivery_route = lambda: "onebot:701"
        self.assertFalse(self.db.pending_reports())
        self.service.delivery_route = lambda: "onebot:700"
        self.cfg.owner_ids = ("20",)
        self.assertFalse(self.db.pending_reports())

    async def test_authenticated_copy_has_no_public_or_model_path(self):
        url = "https://www.bilibili.com/video/BVfixture"
        self.service.delivery_route = lambda: "onebot:700"
        owner, group = "private:onebot:700:10", "group:onebot:700:42"
        self.service.submit_links(url, owner, "owner")
        self.service.submit_links(url, group, "group")
        public = self.db.by_url(url)
        self.db.move_owner_requests(public, owner, "cred-one")
        account = {"status": "authorized", "credential_id": "cred-one", "expires_at": 0}
        credentials = []

        def extract(url, limit, *, allowed, fetcher):
            credentials.append(bool(fetcher.auth_headers))
            if fetcher.auth_headers:
                fetcher.auth_headers(url)
            body = "PRIVATE_SAMPLE" if fetcher.auth_headers else "OPEN_SAMPLE"
            return ExtractedContent(url, "bilibili", body, "", body, "subtitle", [ContentChunk(0, body, 0, 1)])

        with patch.object(self.service.auth.db, "account", return_value=account), \
                patch.object(self.service.auth, "headers_for", return_value={}) as headers, \
                patch("bubblepost_pet.content_service.extract_content", side_effect=extract):
            self.service._process_claimed(self.db.claim_item("group"))
            with patch.object(self.service.brain, "chat", side_effect=AssertionError("登录稿进入远程模型")):
                self.service._process_claimed(self.db.claim_item("owner"))
            headers.assert_called_once_with(url, "cred-one")
            self.assertEqual(credentials, [False, True])
            self.assertEqual([r["title"] for r in self.db.visible_titles(group)], ["OPEN_SAMPLE"])
            self.pet.conv_sender = AsyncMock(return_value=True)
            await self.service.run_once(self.pet, "owner")
            self.assertIn("PRIVATE_SAMPLE", self.pet.conv_sender.await_args.args[0])
            self.assertEqual(self.pet.conv_sender.await_args.args[1], owner)
        self.assertNotIn("PRIVATE_SAMPLE", str(self.store.history(20, owner)))
        self.assertNotIn("PRIVATE_SAMPLE", str(self.store.recall("PRIVATE_SAMPLE", conv=group)))


class Upgrade(unittest.TestCase):
    def test_all_legacy_derivatives_remain_reviewable(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, destination = Path(tmp) / "source.db", Path(tmp) / "test.db"
            original = Store(str(source))
            with closing(original.db):
                original.add_history("assistant", "OLD_HISTORY", "private:15")
                original.add_memory("semantic", "OLD_COMPRESSED", conv="self")
                original.add_diary("OLD_DIARY")
                with original.atomic():
                    original.db.execute(
                        "INSERT INTO memory_compression_draft(id,status,model,expires_at,context,groups_json) "
                        "VALUES('old','ready','fixture',4000000000,'{}','[]')"
                    )
                ContentStore(original).create_daily_report("old", [], "OLD_REPORT")
            result = prepare_legacy_copy(source, destination)
            self.assertEqual(result, {"memory": 1, "history": 1, "diary": 1, "content_report": 1,
                                      "memory_compression_draft": 1})
            reviewed = Store(str(destination), isolation=False)
            with closing(reviewed.db):
                self.assertFalse(reviewed.history(conv="private:onebot:700:15"))
                self.assertFalse(reviewed.recent_diary())
                self.assertFalse(reviewed.recall("OLD_COMPRESSED", conv="group:B"))
                self.assertFalse(ContentStore(reviewed).list_reports())
                self.assertEqual(reviewed.db.execute("SELECT COUNT(*) FROM memory_compression_draft").fetchone()[0], 0)
                records = {r["source_table"]: r["id"] for r in archived_records(reviewed)}
                with self.assertRaises(ValueError):
                    archived_record(reviewed, records["content_report"], release=True)
                self.assertEqual(archived_record(reviewed, records["history"], release=False)["record"]["conv"], "private:15")
                with self.assertRaises(ValueError):
                    archived_record(reviewed, records["history"], release=True)
                archived_record(reviewed, records["history"], release=True, route="onebot:700")
                self.assertEqual(reviewed.history(conv="private:onebot:700:15")[0]["content"], "OLD_HISTORY")
                self.assertFalse(reviewed.history(conv="private:onebot:701:15"))

    def test_read_only_audit_and_source_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "old.db"
            with self.assertRaises(FileNotFoundError):
                audit_legacy_db(source)
            with closing(sqlite3.connect(source)) as old:
                old.execute("PRAGMA journal_mode=WAL")
                old.execute("PRAGMA wal_autocheckpoint=0")
                old.executescript("""
                    CREATE TABLE state(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                    CREATE TABLE history(id INTEGER PRIMARY KEY AUTOINCREMENT,ts REAL,role TEXT,text TEXT,conv TEXT);
                    CREATE TABLE memory(id INTEGER PRIMARY KEY AUTOINCREMENT,ts REAL,kind TEXT,text TEXT,
                                        weight REAL,scope TEXT,conv TEXT);
                    CREATE TABLE content_item(id INTEGER PRIMARY KEY AUTOINCREMENT,canonical_url TEXT UNIQUE,
                        title TEXT,status TEXT,text TEXT,created_at REAL,updated_at REAL,next_retry_at REAL,
                        fetched_at REAL,generation INTEGER);
                    INSERT INTO content_item VALUES(5,'https://example.org/past','旧稿','ready','OLD_MARK',1,1,0,1,2);
                    UPDATE sqlite_sequence SET seq=80 WHERE name='content_item';
                    INSERT INTO memory VALUES(1,1,'content','OLD_MARK',1,'self','self');
                """)
                inv = audit_legacy_db(source)
                self.assertEqual(inv["unknown_source_articles"], 1)
                self.assertEqual(inv["reading_memories"], 1)
                self.assertFalse(inv["sources_recorded"])
                self.assertNotIn("OLD_MARK", str(inv))
                self.assertFalse(old.execute("SELECT 1 FROM sqlite_master WHERE name='message_receipt'").fetchone())
                with self.assertRaises(LegacyReviewRequired):
                    Store(str(source))
                dest = Path(tmp) / "review.db"
                totals = prepare_legacy_copy(source, dest)
                self.assertEqual(totals, {"memory": 1})
                with self.assertRaises(FileExistsError):
                    prepare_legacy_copy(source, dest)
                self.assertEqual(old.execute("SELECT text FROM memory").fetchone()[0], "OLD_MARK")
                self.assertFalse(old.execute("SELECT 1 FROM sqlite_master WHERE name='message_receipt'").fetchone())
                store = Store(str(dest), isolation=False, legacy_recall=True)
                with closing(store.db):
                    db = ContentStore(store)
                    self.assertEqual(db.get(5)["source_scope"], "legacy")
                    self.assertFalse(db.retry(5))
                    item, new = db.enqueue("https://example.org/past", "group:B")
                    self.assertTrue(new)
                    self.assertGreater(item["id"], 80)
                    self.assertEqual(item["source_scope"], "anonymous")
                    self.assertIsNone(db.visible_item(5, "group:B"))
                    self.assertFalse(store.recall("OLD_MARK", conv="group:B"))
                    self.assertFalse(store.recent_memories())
                    rid = archived_records(store)[0]["id"]
                    self.assertEqual(archived_record(store, rid, release=False)["record"]["text"], "OLD_MARK")
                    self.assertFalse(db.delete(5))
                    with self.assertRaises(ValueError):
                        archived_record(store, rid, release=True, route="onebot:700")
                    classify_archived(store, rid, [5])
                    archived_record(store, rid, release=True, route="onebot:700")
                    archived_record(store, rid, release=True, route="onebot:700")
                    self.assertEqual(store.memory_count(), 1)
                    self.assertFalse(store.recall("OLD_MARK", conv="group:onebot:700:42"))
                    self.assertFalse(store.recall("OLD_MARK", conv="group:onebot:701:42"))
                    self.assertTrue(db.delete(5))
                    self.assertEqual(store.memory_count(), 0)
                    self.assertFalse(archived_records(store))
                    self.assertIsNotNone(db.get(item["id"]))


class OneBotDelivery(unittest.IsolatedAsyncioTestCase):
    async def test_switch_account_same_contact_and_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(db_path=str(root / "pet.db"), adapter="onebot", api_key="", owner_ids=("15",),
                         group_enabled=True, group_require_at=False, sticker_dir=str(root / "stickers"),
                         family_file="", persona_file="", face_chance=0, sticker_chance=0)
            (root / "stickers").mkdir()
            (root / "stickers" / "shared.png").write_bytes(b"fixture")
            store = Store(cfg.db_path, isolation=False, legacy_recall=True)
            try:
                prompts, sent = [], []
                class Capture(FakeBrain):
                    def chat(self, messages, **kwargs):
                        prompts.append((kwargs["conv"], str(messages)))
                        return "收到"
                pet = Pet(cfg, store, Capture(cfg), AsyncMock())
                adapter = OneBotAdapter(cfg)
                adapter.pet = pet
                live = ["701"]
                def api(action, payload):
                    if action == "get_login_info":
                        return {"data": {"user_id": live[0]}}
                    sent.append((live[0], action, payload))
                    return {"status": "ok", "retcode": 0}
                adapter._api = api
                pet.conv_sender = adapter.send_to_conv
                pet.content.delivery_route = adapter.delivery_route
                pet.owner_provider = adapter.owner_conv
                async def incoming(num, text, group=False):
                    event = {"self_id": live[0], "user_id": 15, "message_id": num, "message": text}
                    if group:
                        event["group_id"] = 42
                    await adapter._handle_message(pet, event)
                await incoming(1, "BOT_A_PRIVATE_MARK")
                await incoming(1, "BOT_A_GROUP_MARK", True)
                db = pet.content.db
                a_private, a_group = "private:onebot:701:15", "group:onebot:701:42"
                b_private, b_group = "private:onebot:702:15", "group:onebot:702:42"
                article = ready(db, "https://example.org/account", a_group, "河畔调查", [ContentChunk(0, "BOT_A_ARTICLE")])
                store.add_diary("BOT_A_DIARY", a_private)
                store.add_memory("content", "BOT_A_AUTO", conv="self:onebot:701")
                initial_bond = store.state()["bond"]
                live[0] = "702"
                await incoming(1, "你好")
                await incoming(1, "群里聊聊", True)
                self.assertEqual([conv for conv, _ in prompts[-2:]], [b_private, b_group])
                self.assertNotIn("BOT_A_", str(prompts[-2:]))
                self.assertFalse(db.visible_item(article, b_group))
                self.assertEqual(list(db.visible_titles(b_group)), [])
                self.assertNotIn("BOT_A_", str(store.recent_diary(10, b_private)))
                self.assertNotIn("BOT_A_", str(store.recall("BOT_A_", conv="private:cli")))
                self.assertFalse(await adapter.send_to_conv("wrong account", a_private))
                self.assertIn("shared.png", dict(pet.sticker_catalog()))
                self.assertGreater(store.state()["bond"], initial_bond)
                self.assertEqual(pet.owner_conv(), b_private)
                live[0] = "701"
                await incoming(2, "再聊聊")
                self.assertIn("BOT_A_PRIVATE_MARK", prompts[-1][1])
                self.assertNotIn("BOT_A_GROUP_MARK", prompts[-1][1])
                self.assertTrue(db.visible_item(article, a_group))
                self.assertEqual(len(sent), 5)
                self.assertEqual(store.db.execute("SELECT COUNT(*) FROM message_receipt WHERE status='sent'").fetchone()[0], 5)
            finally:
                store.db.close()

    async def test_fifo_receipts_pause_and_redelivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(db_path=str(Path(tmp) / "inbox.db"), adapter="onebot", onebot_token="fixture-token",
                         onebot_listen_port=0, api_key="", group_require_at=False, group_enabled=True,
                         owner_ids=("15",), sticker_dir=str(Path(tmp) / "stickers"), persona_file="", family_file="")
            store = Store(cfg.db_path)
            pet = Pet(cfg, store, FakeBrain(cfg), AsyncMock())
            account = ["700"]
            sent, outcomes = [], []
            listening = asyncio.get_running_loop().create_future()

            class Adapter(OneBotAdapter):
                def _serve(self):
                    server = super()._serve()
                    listening.set_result(server.server_port)
                    return server

                def _api(self, action, data):
                    if action == "get_login_info":
                        return {"data": {"user_id": account[0]}}
                    sent.append((action, data))
                    return outcomes.pop(0) if outcomes else {"status": "ok", "retcode": 0}

            adapter = Adapter(cfg)
            entered, release = asyncio.Event(), asyncio.Event()
            original = pet.reply

            async def slow(text, *args, **kwargs):
                if text == "慢问题":
                    entered.set()
                    await release.wait()
                return await original(text, *args, **kwargs)

            pet.reply = slow
            task = asyncio.create_task(adapter.run(pet))
            try:
                port = await asyncio.wait_for(listening, 5)

                def post(mid, message, group=False):
                    event = {"post_type": "message", "self_id": 700, "message_id": mid, "user_id": 15,
                             "message": message, "message_type": "group" if group else "private"}
                    if group:
                        event["group_id"] = 42
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request("POST", "/", json.dumps(event), {"Authorization": "Bearer fixture-token"})
                        reply = conn.getresponse()
                        reply.read()
                        return reply.status
                    finally:
                        conn.close()

                self.assertEqual(await asyncio.to_thread(post, 1, "慢问题", True), 200)
                await asyncio.wait_for(entered.wait(), 5)
                self.assertEqual(await asyncio.to_thread(post, 2, "/state", True), 200)
                self.assertEqual(await asyncio.to_thread(post, 3, "/state"), 200)
                for _ in range(100):
                    if sent:
                        break
                    await asyncio.sleep(.02)
                self.assertEqual([action for action, _ in sent], ["send_private_msg"])
                result = pet.inbox.maintenance("pause")
                self.assertEqual(result["last_accepted"], 3)
                self.assertEqual(await asyncio.to_thread(post, 4, "/state"), 503)
                self.assertEqual(await asyncio.to_thread(post, 1, "慢问题", True), 200)
                release.set()
                await asyncio.wait_for(adapter.queue.join(), 8)
                self.assertEqual([a for a, _ in sent], ["send_private_msg", "send_group_msg", "send_group_msg"])
                self.assertEqual(pet.inbox.maintenance("status")["in_flight"], 0)
                pet.inbox.maintenance("resume")
                outcomes.append({"status": "failed", "retcode": 23})
                await asyncio.to_thread(post, 4, "问候")
                await asyncio.wait_for(adapter.queue.join(), 5)
                self.assertEqual(pet.inbox.receipts(3)[0]["status"], "failed")
                count = store.db.execute("SELECT COUNT(*) FROM event WHERE kind='msg_out'").fetchone()[0]
                self.assertEqual(count, 3)
                history = store.history_count("private:onebot:700:15")
                self.assertGreater(history, 0)
                self.assertTrue(pet.inbox.retry_failed(4))
                account[0] = "701"
                pending = pet.inbox.recover("700")[0]
                await adapter._handle_message(pet, pending)
                self.assertEqual(pet.inbox.receipts(3)[0]["status"], "prepared")
                self.assertEqual(len(sent), 4)
                account[0] = "700"
                await adapter._handle_message(pet, pending)
                self.assertEqual(pet.inbox.receipts(3)[0]["status"], "sent")
                self.assertEqual(store.history_count("private:onebot:700:15"), history)
                self.assertEqual(len(sent), 5)
                # A fresh adapter (no in-memory dedup cache) sees the persisted receipt.
                fresh = Adapter(cfg)
                fresh.pet, fresh.self_id = pet, "700"
                _, reason = fresh._accept_message({"self_id":700, "user_id":15, "message_id":4})
                self.assertEqual(reason, "duplicate")
                outcomes.append({})
                await asyncio.to_thread(post, 5, "/state")
                await asyncio.wait_for(adapter.queue.join(), 5)
                receipt = pet.inbox.receipts(4)[0]
                self.assertEqual(receipt["status"], "unknown")
                self.assertFalse(pet.inbox.retry_failed(receipt["id"]))
            finally:
                release.set()
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                store.db.close()


if __name__ == "__main__":
    unittest.main()
