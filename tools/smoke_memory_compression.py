"""记忆压缩临时库回归，全部使用虚构记忆和固定模型，不读取运行数据。"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bubblepost_pet.memory_compression import CompressionError, MemoryCompression
from bubblepost_pet.store import Store


class Model:
    cfg = SimpleNamespace(model="fixture")
    mock = False

    def __init__(self):
        self.calls = []
        self.respond = self.merge

    @staticmethod
    def merge(rows):
        ids = [r["id"] for r in rows if r["text"].startswith("虚构重复偏好")]
        return {"proposals": [{"source_ids": ids, "text": "  喜爱虚构的月刊  "}] if len(ids) > 1 else []}

    def chat(self, messages, **options):
        self.calls.append((messages, options))
        rows = json.loads(messages[1]["content"])
        reply = self.respond(rows)
        return reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)


class CompressionTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.model = Model()
        self.guard = False
        self.service = MemoryCompression(self.store, self.model, lambda: self.guard)

    def row(self, conv="private:a", text="虚构重复偏好：喜欢月刊", kind="chat", weight=1):
        self.store.add_memory(kind, text, weight, conv)

    def sources(self):
        with self.store._lock:
            return [dict(r) for r in self.store.db.execute("SELECT * FROM memory ORDER BY id")]

    def prepare(self):
        return self.service.prepare(self.sources(), {"page": "2", "kind": "chat"})

    def generate(self, draft, status="ready"):
        self.service.start(draft)
        return self.wait_status(draft, status)

    def wait_status(self, draft, status):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            data = self.service.get(draft)
            if data["status"] != "running":
                self.assertEqual(data["status"], status, data["error"])
                return data
            time.sleep(0.005)
        self.fail("后台生成未完成")

    def test_groups_validated_atomic_receipt(self):
        for conv in ("private:a", "private:b", "group:x", "self", "legacy", "journal"):
            self.row(conv, weight=3)
            self.row(conv, weight=1)
        self.row(text="后来改为只读虚构年刊")
        self.row(kind="sticker")
        with self.store._lock, self.store.db:
            self.store.db.execute("UPDATE memory SET ts=id+1700000000")
        before = self.sources()
        draft = self.prepare()
        self.assertEqual(self.model.calls, [])
        data = self.generate(draft)
        self.assertEqual(self.sources(), before)
        self.assertEqual(len(data["groups"]), 7)
        all_rows = {r["id"]: r for r in before}
        for messages, options in self.model.calls:
            rows = [all_rows[r["id"]] for r in json.loads(messages[1]["content"])]
            self.assertEqual({(r["conv"], r["scope"]) for r in rows}, {(options["conv"], options["scene"])})
            self.assertEqual({r["kind"] for r in rows}, {"chat"})
            self.assertEqual(options["purpose"], "memory_compression")
            self.assertTrue(options["json_mode"])
        selected = next(g for g in data["groups"] if g["conv"] == "private:a" and g["kind"] == "chat")
        self.row(text="并发新增的虚构记录")
        proposed = selected["proposals"][0]
        self.assertEqual(proposed["source_ids"], [1, 2])
        self.assertEqual(self.service.confirm(draft, [selected["id"]]), {"removed": 2, "inserted": 1})
        after = self.sources()
        self.assertEqual(after[:-2], before[2:])
        self.assertEqual(after[-2]["text"], "并发新增的虚构记录")
        self.assertEqual(after[-1], {**before[1], "id": after[-1]["id"], "weight": 3,
                                     "text": proposed["text"]})
        self.assertIn(proposed["text"], self.store.recall("月刊", 100, conv="private:a"))
        self.assertNotIn(proposed["text"], self.store.recall("月刊", 100, conv="private:b"))
        self.assertEqual(self.service.confirm(draft, [selected["id"]]), {"removed": 2, "inserted": 1})
        self.assertEqual(after, self.sources())
        # 模拟服务重启，重复确认读取事务一起保存的回执。
        restarted = MemoryCompression(self.store, self.model)
        self.assertEqual(restarted.confirm(draft, [selected["id"]]), {"removed": 2, "inserted": 1})

    def test_changed_source_aborts_all_groups(self):
        for change in ("text='更正'", "conv='private:c'", "scope='journal'", "kind='say'", "ts=1", "weight=7", "delete"):
            with self.subTest(change=change):
                with self.store.db:
                    self.store.db.execute("DELETE FROM memory")
                for conv in ("private:a", "private:b"):
                    self.row(conv)
                    self.row(conv)
                draft = self.prepare()
                groups = self.generate(draft)["groups"]
                changed_id = groups[-1]["sources"][0]["id"]
                with self.store._lock, self.store.db:
                    if change == "delete":
                        self.store.db.execute("DELETE FROM memory WHERE id=?", (changed_id,))
                    else:
                        self.store.db.execute(f"UPDATE memory SET {change} WHERE id=?", (changed_id,))
                before = self.sources()
                with self.assertRaisesRegex(CompressionError, "来源"):
                    self.service.confirm(draft, [groups[0]["id"]])
                self.assertEqual(self.sources(), before)
                self.assertEqual(self.service.get(draft)["status"], "conflict")

    def test_bounded_batches_and_late_batch_failure(self):
        for _ in range(85):
            self.row(text="虚构重复偏好：" + "月刊" * 300)
        before = self.sources()
        draft = self.prepare()
        data = self.generate(draft)
        self.assertGreater(len(self.model.calls), 2)
        self.assertEqual(len(data["groups"]), 1)
        for messages, options in self.model.calls:
            self.assertLessEqual(len(messages[-1]["content"]), 12000)
            self.assertLessEqual(options["max_tokens"], 2000)
        self.assertEqual(self.sources(), before)
        draft = self.prepare()
        self.model.calls.clear()

        def fail_later(rows):
            if len(self.model.calls) == 3:
                raise TimeoutError("私有网关消息")
            return Model.merge(rows)

        self.model.respond = fail_later
        error = self.generate(draft, "failed")["error"]
        self.assertIn("第 3 批", error)
        self.assertNotIn("私有网关", error)
        with self.assertRaises(CompressionError):
            self.service.confirm(draft, [1])
        self.assertEqual(self.sources(), before)

    def test_failed_draft_retries_frozen_sources(self):
        for _ in range(30):
            self.row()
        draft = self.prepare()
        frozen = self.sources()
        self.model.respond = lambda rows: self.model.merge(rows) if len(self.model.calls) == 1 else ""
        failed = self.generate(draft, "failed")
        self.assertEqual(failed["groups"][0]["proposals"], [])
        self.row(text="在失败草稿之后新增")
        self.model.respond = self.model.merge
        retried = self.generate(draft)
        self.assertEqual(retried["groups"][0]["sources"], frozen)
        self.assertEqual(len(retried["groups"][0]["proposals"]), 2)
        self.assertEqual(self.sources()[:-1], frozen)
        with self.store.db:
            self.store.db.execute("UPDATE memory_compression_draft SET expires_at=0 WHERE id=?", (draft,))
        with self.assertRaises(CompressionError):
            self.service.start(draft)
        self.assertEqual(self.service.get(draft)["status"], "expired")
        with self.assertRaises(CompressionError):
            self.service.get(draft)

    def test_invalid_model_output(self):
        self.row()
        self.row()
        self.row("group:other")
        before = self.sources()
        for bad in ("", {}, {"proposals": None}, {"proposals": ["x"]},
                    {"proposals": [{"source_ids": [1, 2], "text": "合并"}, {"source_ids": [1], "text": "重复"}]},
                    *({"proposals": [{"source_ids": ids, "text": body}]} for ids, body in [
                        ([1, 3], "跨组"), ([1, 999], "越界"), ([1, 1], "重复"), ([True, 2], "布尔"),
                        ([], "空列表"), ([1, 2], ""), ([1, 2], "长" * 2001),
                    ])):
            self.model.respond = lambda rows: bad
            draft = self.prepare()
            data = self.generate(draft, "failed")
            self.assertIn("来源编号", data["error"])
            self.assertEqual(self.sources(), before)
            with self.assertRaises(CompressionError):
                self.service.confirm(draft, [1])

    def test_no_benefit_no_model_quota_expiry(self):
        self.row()
        self.row()
        before = self.sources()
        for response in ({"proposals": []}, {"proposals": [{"source_ids": [1], "text": "短"}]},
                         {"proposals": [{"source_ids": [1, 2], "text": "较长" * 80}]}):
            self.model.respond = lambda rows: response
            draft = self.prepare()
            self.assertFalse(self.generate(draft)["groups"][0]["proposals"])
            with self.assertRaises(CompressionError):
                self.service.confirm(draft, [1])
        self.model.mock = True
        draft = self.prepare()
        self.assertEqual(self.service.get(draft)["model"], "")
        with self.assertRaisesRegex(CompressionError, "配置模型"):
            self.service.start(draft)
        self.model.mock = False
        self.guard = True
        draft = self.prepare()
        self.assertIn("额度", self.generate(draft, "failed")["error"])
        self.guard = False
        self.model.respond = self.model.merge
        draft = self.prepare()
        self.generate(draft)
        with self.store.db:
            self.store.db.execute("UPDATE memory_compression_draft SET expires_at=0 WHERE id=?", (draft,))
        self.assertEqual(self.service.get(draft)["status"], "expired")
        with self.assertRaises(CompressionError):
            self.service.confirm(draft, [1])
        self.assertEqual(self.sources(), before)

    def test_cancel_while_call_in_flight(self):
        for _ in range(50):
            self.row()
        entered, release = threading.Event(), threading.Event()

        def slow(rows):
            entered.set()
            self.assertTrue(release.wait(5))
            return self.model.merge(rows)

        self.model.respond = slow
        draft = self.prepare()
        self.service.start(draft)
        self.assertTrue(entered.wait(5))
        worker = next(t for t in threading.enumerate() if t.name == "memory-compression")
        try:
            self.service.start(draft)
            self.row(text="模型等待期间新记忆")
            before = self.sources()
            self.service.cancel(draft)
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(self.service.get(draft)["status"], "cancelled")
        with self.assertRaises(CompressionError):
            self.service.confirm(draft, [1])
        self.assertEqual(self.sources(), before)

    def test_failed_sql_restores_rows_and_receipt(self):
        for _ in range(4):
            self.row()
        draft = self.prepare()
        self.generate(draft)
        before = self.sources()
        with self.store.db:
            self.store.db.execute("CREATE TRIGGER stop_delete BEFORE DELETE ON memory WHEN OLD.id=3 "
                                  "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaisesRegex(CompressionError, "回滚"):
            self.service.confirm(draft, [1])
        self.assertEqual(self.sources(), before)
        self.assertEqual(self.service.get(draft)["status"], "ready")
        with self.store.db:
            self.store.db.execute("DROP TRIGGER stop_delete")
        with self.assertRaises(CompressionError):
            self.service.confirm(draft, [42])
        self.assertEqual(self.service.confirm(draft, [1]), {"removed": 4, "inserted": 1})


if __name__ == "__main__":
    unittest.main(verbosity=2)
