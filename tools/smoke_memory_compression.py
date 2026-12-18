"""记忆压缩临时库回归，全部使用虚构记忆和固定模型，不读取运行数据。"""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bubblepost_pet.brain import Brain, BrainIncomplete
from bubblepost_pet.config import Config
from bubblepost_pet.memory_compression import MAX_SUMMARY, CompressionError, MemoryCompression, recommended_chars
from bubblepost_pet.store import Store


class Model:
    cfg = SimpleNamespace(model="fixture")
    mock = False

    def __init__(self):
        self.calls = []
        self.respond = self.merge

    @staticmethod
    def merge(rows):
        return {"summary": "  喜爱虚构的月刊  "}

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

    def test_one_summary_for_100_records_and_manual_edit(self):
        for i in range(100):
            self.row(text=f"虚构第 {i} 件事", kind="chat" if i % 2 else "episodic")
        originals = self.sources()
        draft = self.prepare()
        data = self.generate(draft)
        self.assertEqual(self.sources(), originals)
        self.assertEqual(len(self.model.calls), 1)
        messages, options = self.model.calls[0]
        self.assertEqual([r["id"] for r in json.loads(messages[1]["content"])], list(range(1, 101)))
        self.assertTrue(options["json_mode"])
        self.assertEqual(options["conv"], "private:a")
        self.assertEqual(data["groups"][0]["summary"], "喜爱虚构的月刊")
        for text in ("", "   ", "很" * (MAX_SUMMARY + 1), None):
            with self.assertRaises(CompressionError):
                self.service.confirm(draft, text)
        self.assertEqual(self.service.confirm(draft, "手工修订"), {"removed": 100, "inserted": 1})
        row, = self.sources()
        self.assertEqual((row["kind"], row["conv"], row["weight"], row["text"]),
                         ("summary", "private:a", 1.2, "手工修订"))
        self.assertEqual(row["ts"], originals[-1]["ts"])
        restarted = MemoryCompression(self.store, self.model)
        self.assertEqual(restarted.confirm(draft, "重复提交"), {"removed": 100, "inserted": 1})
        self.assertEqual(self.sources(), [row])

    def test_reject_mixed_ownership_or_unbounded_input(self):
        self.row()
        for conv in ("private:b", "group:a", "self", "journal", "legacy"):
            self.row(conv)
            with self.assertRaises(CompressionError):
                self.service.prepare([self.sources()[0], self.sources()[-1]], {})
        for _ in range(101):
            self.row(text="甲" * 2000)
        for batch in (self.sources()[:1], self.sources()[-101:], self.sources()[-30:]):
            with self.assertRaises(CompressionError):
                self.service.prepare(batch, {})
        self.assertEqual(self.model.calls, [])

    def test_changed_source_aborts(self):
        self.row()
        self.row()
        draft = self.prepare()
        self.generate(draft)
        self.store.delete_memory(1)
        with self.assertRaises(CompressionError):
            self.service.confirm(draft, "改动")
        self.assertEqual(self.service.get(draft)["status"], "conflict")
        self.assertEqual(self.store.memory_count(), 1)

    def test_failed_draft_retries_frozen_sources(self):
        self.row()
        self.row()
        draft = self.prepare()
        self.model.respond = lambda rows: 1 / 0
        failed = self.generate(draft, "failed")
        self.assertNotIn("ZeroDivisionError", failed["error"])
        self.row(text="新增")
        self.model.respond = self.model.merge
        self.generate(draft)
        self.assertEqual(self.model.calls[0][0], self.model.calls[1][0])
        self.service.confirm(draft, "摘要")
        self.assertEqual([r["text"] for r in self.sources()], ["新增", "摘要"])

    def test_invalid_model_output(self):
        self.row()
        self.row()
        for bad in ("", {}, {"summary": []}, {"summary": " "}, {"summary": "甲" * (MAX_SUMMARY + 1)},
                    {"summary": "\ud800"}, {"proposals": []}, {"summary": "x", "ids": [1]}):
            self.model.respond = lambda rows: bad
            draft = self.prepare()
            self.generate(draft, "failed")
            with self.assertRaises(CompressionError):
                self.service.confirm(draft, "无效")
        self.assertEqual(len(self.sources()), 2)

    def test_size_estimate_and_soft_target(self):
        for i in range(50):
            self.row(text=f"记忆{i} " + "原文" * 90)
        rows = self.sources()
        estimate = recommended_chars(rows)
        self.assertTrue(400 < estimate < MAX_SUMMARY)
        self.assertLess(recommended_chars(rows[:5]), estimate)
        self.assertLess(recommended_chars([rows[0]] * 50), estimate)
        self.assertGreater(estimate, recommended_chars([{"text": "".join(r["text"] for r in rows)}]))
        draft = self.prepare()
        for invalid in (0, -1, 2001, 4.5, True):
            with self.assertRaises(CompressionError):
                self.service.start(draft, invalid)
        self.model.respond = lambda rows: {"summary": "甲" * 401}
        self.service.start(draft, 350)
        group, = self.wait_status(draft, "ready")["groups"]
        self.assertEqual(len(group["summary"]), 401)
        self.assertEqual(group["target_chars"], 350)
        messages, options = self.model.calls[0]
        self.assertIn("350 字", messages[0]["content"])
        self.assertEqual(len(json.loads(messages[1]["content"])), 50)
        self.assertEqual(options["max_tokens"], 2048)
        self.assertEqual(self.sources(), rows)
        # 转义后的 JSON 可以超过原先的 8192 字符限制。
        self.model.respond = lambda rows: json.dumps({"summary": "鱼" * 2000})
        draft = self.prepare()
        self.service.start(draft, 2000)
        self.wait_status(draft, "ready")
        self.assertTrue(2048 < self.model.calls[-1][1]["max_tokens"] < 8192)
        self.service.confirm(draft, "鱼" * 1998 + "\r\n尾")
        self.assertEqual(self.sources()[0]["text"], "鱼" * 1998 + "\n尾")

    def test_length_stop_retries_once_and_accounts_for_both_calls(self):
        for _ in range(2):
            self.row()
        brain = Brain(Config(api_key="fixture", timeout=13, memory_compression_timeout=197))
        self.service = MemoryCompression(self.store, brain)
        usage = []
        brain.usage_hook = lambda u, meta: usage.append((u["completion_tokens"], meta["purpose"]))

        def response(reason, text):
            choice = {"message": {"content": text}, "finish_reason": reason}
            return io.BytesIO(json.dumps({"choices": [choice], "usage": {"completion_tokens": 80}}).encode())

        # 即使 JSON 已闭合，模型显式报告截断时也不能进入 ready。
        cut = '{"summary":"只说了半句"}'
        ok = '{"summary":"完整。"}'
        with patch("urllib.request.urlopen", side_effect=[
                response("length", cut), response("stop", ok), response("stop", "普通聊天")]) as send:
            draft = self.prepare()
            self.service.start(draft, 2000)
            group, = self.wait_status(draft, "ready")["groups"]
            self.assertEqual(group["summary"], "完整。")
            self.assertEqual(usage, [(80, "memory_compression")] * 2)
            self.assertEqual(brain.chat([]), "普通聊天")
            self.assertEqual([call.kwargs["timeout"] for call in send.call_args_list], [197, 197, 13])
            first, retry, _ = [json.loads(call.args[0].data) for call in send.call_args_list]
            self.assertEqual(first["messages"], retry["messages"])
            self.assertLess(first["max_tokens"], retry["max_tokens"])
            self.assertEqual(retry["max_tokens"], 8192)
        for reason, text in (("length", cut), ("max_tokens", ""), (None, '{"summary":"断句')):
            with patch("urllib.request.urlopen", side_effect=lambda *a, **k: response(reason, text)) as send:
                failed = self.generate(self.prepare(), "failed")
                self.assertEqual(send.call_count, 2)
                self.assertIn("完整摘要", failed["error"])
                self.assertEqual(failed["groups"][0]["summary"], "")
        with patch("urllib.request.urlopen", return_value=response("content_filter", cut)) as send:
            self.generate(self.prepare(), "failed")
            send.assert_called_once()
        self.assertEqual(len(self.sources()), 2)

    def test_timeout_does_not_wait_three_times(self):
        self.row()
        self.row()
        self.service = MemoryCompression(self.store, Brain(Config(api_key="fixture")))
        for error in (TimeoutError(), URLError(TimeoutError())):
            with patch("urllib.request.urlopen", side_effect=error) as send:
                draft = self.prepare()
                self.service.start(draft, 700)
                failed = self.wait_status(draft, "failed")
                send.assert_called_once()
                self.assertEqual(send.call_args.kwargs["timeout"], 180)
                self.assertIn("超时", failed["error"])
                self.assertEqual(failed["groups"][0]["target_chars"], 700)
        self.assertEqual(len(self.sources()), 2)

    def test_retry_rechecks_quota_and_cancellation(self):
        self.row()
        self.row()
        for cancel in (False, True):
            draft = self.prepare()

            def interrupted(rows):
                if cancel:
                    self.service.cancel(draft)
                else:
                    self.guard = True
                raise BrainIncomplete("截断")

            self.guard = False
            self.model.respond = interrupted
            self.generate(draft, "cancelled" if cancel else "failed")
        self.assertEqual(len(self.model.calls), 2)
        self.assertEqual(len(self.sources()), 2)

    def test_model_quota_and_expiry(self):
        self.row()
        self.row()
        draft = self.prepare()
        self.model.mock = True
        with self.assertRaises(CompressionError):
            self.service.start(draft)
        self.model.mock = False
        self.guard = True
        self.generate(draft, "failed")
        self.assertFalse(self.model.calls)
        self.guard = False
        self.generate(draft)
        self.model.cfg = SimpleNamespace(model="changed")
        with self.assertRaises(CompressionError):
            self.service.confirm(draft, "修改")
        with self.store.db:
            self.store.db.execute("UPDATE memory_compression_draft SET expires_at=0")
        self.assertEqual(self.service.get(draft)["status"], "expired")
        self.assertEqual(len(self.sources()), 2)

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
            self.service.confirm(draft, "取消")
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
            self.service.confirm(draft, "摘要")
        self.assertEqual(self.sources(), before)
        self.assertEqual(self.service.get(draft)["status"], "ready")
        with self.store.db:
            self.store.db.execute("DROP TRIGGER stop_delete")
        with self.assertRaises(CompressionError):
            self.service.confirm(draft, [42])
        self.assertEqual(self.service.confirm(draft, "摘要"), {"removed": 4, "inserted": 1})


if __name__ == "__main__":
    unittest.main(verbosity=2)
