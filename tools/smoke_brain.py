"""离线验证模型连接提示、真实回复恢复和阅读队列重试。"""
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bubblepost_pet.__main__ import _make
from bubblepost_pet.brain import Brain, BrainUnavailable, OFFLINE_REPLIES
from bubblepost_pet.config import Config
from bubblepost_pet.content import ContentChunk, ExtractedContent


def completion(text, **fields):
    return {"choices": [{"message": {"content": text, **fields}}]}


def response_error(status, body=b"private-upstream-detail"):
    return HTTPError("https://model.invalid/chat/completions", status, "fixture", {}, io.BytesIO(body))


class Transport(unittest.TestCase):
    def test_only_final_text_counts_as_an_answer(self):
        brain = Brain(Config(api_key="fixture"))
        thinking = completion("", reasoning_content="内部草稿")
        thinking["usage"] = {"completion_tokens": 10}
        final = completion([{"type": "text", "text": "接到了。"}])
        final["usage"] = {"total_tokens": "unknown"}
        with patch.object(brain, "_post", side_effect=[thinking, final]) as send:
            self.assertEqual(brain.chat([]), "接到了。")
            self.assertGreater(send.call_args_list[1].args[0]["max_tokens"], send.call_args_list[0].args[0]["max_tokens"])
        self.assertEqual(brain.last_usage["completion_tokens"], 10)

    def test_json_mode_retries_only_recoverable_errors(self):
        brain = Brain(Config(api_key="fixture", base_url="https://model.invalid"))
        ok = json.dumps(completion("收到")).encode()
        for status in (401, 403, 404):
            with (self.subTest(status=status),
                  patch("urllib.request.urlopen", side_effect=response_error(status)) as send,
                  self.assertRaises(BrainUnavailable) as caught):
                brain.chat([], json_mode=True)
            self.assertIn(str(status), str(caught.exception))
            self.assertNotIn("private-upstream-detail", str(caught.exception))
            send.assert_called_once()
        with (patch("urllib.request.urlopen", side_effect=[response_error(429), io.BytesIO(ok)]) as send,
              patch("bubblepost_pet.brain.time.sleep")):
            self.assertEqual(brain.chat([], json_mode=True), "收到")
            self.assertEqual(send.call_count, 2)
            self.assertIn("response_format", json.loads(send.call_args.args[0].data))
        unsupported = response_error(400, b"unsupported parameter: response_format")
        with patch("urllib.request.urlopen", side_effect=[unsupported, io.BytesIO(ok)]) as send:
            self.assertEqual(brain.chat([], json_mode=True), "收到")
            self.assertNotIn("response_format", json.loads(send.call_args.args[0].data))


class Interactions(unittest.IsolatedAsyncioTestCase):
    conv = "private:onebot:700:10"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg = Config(api_key="", base_url="https://model.invalid", db_path=str(root / "pet.db"),
                     persona_file="", family_file="", face_chance=0, sticker_chance=1,
                     sticker_dir=str(root / "stickers"), go_usage_probe=False)
        self.store, self.brain, self.pet, self.sent = _make(cfg)
        self.addCleanup(self.store.db.close)
        Path(cfg.sticker_dir).mkdir()
        (Path(cfg.sticker_dir) / "fish.png").write_bytes(b"fixture")
        self.pet.image_sender = AsyncMock()

    async def test_no_key_uses_local_lines_and_preserves_local_commands(self):
        self.store.set_state({"pending_reply": 1, "ignored_streak": 3})
        before = self.store.state()
        with patch("urllib.request.urlopen") as send:
            with patch("bubblepost_pet.brain.random.choice", side_effect=lambda lines: lines[-1]) as choose:
                self.assertEqual(await self.pet.reply("看 https://example.org/river", conv=self.conv), OFFLINE_REPLIES[-1])
                choose.assert_called_once_with(OFFLINE_REPLIES)
            self.assertIn(await self.pet.reply("", conv=self.conv, image_urls=["https://example.org/fish"]), OFFLINE_REPLIES)
            await self.pet.send_reply_sticker(self.conv)
            self.pet.image_sender.assert_not_awaited()
            self.assertIn(await self.pet.play(conv=self.conv), OFFLINE_REPLIES)
            self.assertIn(await self.pet.write_diary(self.conv), OFFLINE_REPLIES)
            self.assertIn((await self.pet.think_and_act())["action"], ("sleep", "idle"))
            send.assert_not_called()
        self.assertFalse(self.sent)
        self.assertEqual(self.pet.content.db.counts()["total"], 0)
        self.assertFalse(self.store.history_count(self.conv))
        self.assertFalse(self.store.memory_scopes())
        self.assertFalse(self.store.recent_diary(1, self.conv))
        after = self.store.state()
        self.assertEqual(after["xp"], before["xp"])
        self.assertEqual((after["pending_reply"], after["ignored_streak"]), (0, 0))
        self.assertGreater(after["last_user_msg"], before["last_user_msg"])
        self.assertIn("大白饭", self.pet.try_quick_command("吃大白饭", self.conv))
        self.assertIn("当前饥饿", self.pet.try_quick_command("显示饥饿度", self.conv))
        self.assertGreater(self.store.state()["hunger"], after["hunger"])

    async def test_failed_call_then_recovery(self):
        self.brain.mock = False
        xp = self.store.state()["xp"]
        with (patch("urllib.request.urlopen", side_effect=response_error(401)) as send,
              self.assertLogs("bubblepost_pet.life", level="WARNING")):
            self.assertIn(await self.pet.reply("听得到吗", conv=self.conv), OFFLINE_REPLIES)
            send.assert_called_once()
        self.assertIn("401", self.store.state_value("model_reply_status"))
        with (patch("urllib.request.urlopen", side_effect=TimeoutError) as send,
              patch("bubblepost_pet.brain.time.sleep"), self.assertLogs("bubblepost_pet.life", level="WARNING")):
            self.assertIn(await self.pet.reply("还在吗", conv=self.conv), OFFLINE_REPLIES)
            self.assertEqual(send.call_count, 3)
        with (patch.object(self.brain, "_post", return_value=completion("  ", reasoning_content="内部草稿")) as send,
              self.assertLogs("bubblepost_pet.life", level="WARNING")):
            self.assertIn(await self.pet.reply("再试一次", conv=self.conv), OFFLINE_REPLIES)
            self.assertEqual(send.call_count, 2)
        self.assertEqual(self.store.state()["xp"], xp)
        self.assertFalse(self.store.history_count(self.conv))
        self.assertFalse(self.store.memory_scopes())
        await self.pet.send_reply_sticker(self.conv)
        self.pet.image_sender.assert_not_awaited()
        with patch.object(self.brain, "_post", return_value=completion("接到啦。")):
            self.assertEqual(await self.pet.reply("这回呢", conv=self.conv), "接到啦。")
        self.assertIn("已接通", self.store.state_value("model_reply_status"))
        self.assertEqual(self.store.history_count(self.conv), 2)
        self.assertEqual(self.store.state()["xp"], xp + 3)
        await self.pet.send_reply_sticker(self.conv)
        self.pet.image_sender.assert_awaited_once()

    async def test_redelivery_reuses_the_original_line(self):
        inbox = self.pet.inbox
        receipt, _ = inbox.accept("700", self.conv, "upstream", {})
        self.assertTrue(inbox.start(receipt))
        line = await self.pet.reply("在吗", conv=self.conv, receipt=receipt)
        self.assertIn(line, OFFLINE_REPLIES)
        prepared = {"conv": self.conv, "reply": line, "sticker": ""}
        self.assertEqual(inbox.claim_send(receipt, "700"), prepared)
        inbox.finish(receipt, "failed")
        self.assertTrue(inbox.retry_failed(receipt))
        self.assertEqual(inbox.claim_send(receipt, "700"), prepared)
        inbox.finish(receipt, "sent")
        self.assertFalse(inbox.accept("700", self.conv, "upstream", {})[1])
        self.assertFalse(self.store.history_count(self.conv))

    async def test_reading_waits_for_usable_results(self):
        url = "https://example.org/river"
        service = self.pet.content
        service.delivery_route = lambda: "onebot:700"
        self.pet.conv_sender = AsyncMock(return_value=True)
        item = service.submit_links(url + " 河口的水位如何", self.conv, "article")[0]
        item_id = item["id"]
        self.assertFalse(await service.run_once(self.pet, "article"))
        self.assertEqual(service.db.get(item_id)["attempts"], 0)
        article = ExtractedContent(url, "web", "河口水位", "", "水位三米。", "webpage", [ContentChunk(0, "水位三米。")])
        self.brain.mock = False
        with (patch.object(service, "_fetch_extracted", return_value=article) as fetch,
              patch.object(self.brain, "_post", side_effect=BrainUnavailable("模型连接超时"))):
            self.assertTrue(await service.run_once(self.pet, "article"))
            fetch.assert_called_once()
        row = service.db.get(item_id)
        self.assertEqual((row["status"], row["summary"], row["attempts"]), ("fetched", "", 0))
        self.assertGreater(row["next_retry_at"], time.time())
        with self.store.db:
            self.store.db.execute("UPDATE content_item SET next_retry_at=0 WHERE id=?", (item_id,))
        with patch.object(self.brain, "_post", side_effect=[completion("水位三米。"), completion('{"summary":"水位三米。"}')]):
            self.assertTrue(await service.run_once(self.pet, "article"))
        self.assertEqual(service.db.get(item_id)["summary"], "水位三米。")
        with (patch.object(self.brain, "_post", side_effect=BrainUnavailable("模型连接超时")),
              self.assertLogs("bubblepost_pet.life", level="WARNING")):
            self.assertIn(await self.pet.reply("河口水位讲了什么", conv=self.conv), OFFLINE_REPLIES)
            self.assertTrue(await service.run_once(self.pet, "article"))
        self.pet.conv_sender.assert_not_awaited()
        self.assertFalse(self.store.history_count(self.conv))
        with self.store.db:
            row = self.store.db.execute("SELECT status,attempts FROM content_request WHERE item_id=?", (item_id,)).fetchone()
            self.assertEqual(tuple(row), ("pending", 0))
            self.store.db.execute("UPDATE content_request SET next_notify_at=0 WHERE item_id=?", (item_id,))
        with patch.object(self.brain, "_post", return_value=completion("水位三米。")):
            self.assertTrue(await service.run_once(self.pet, "article"))
        answer, conv = self.pet.conv_sender.await_args.args
        self.assertEqual(conv, self.conv)
        self.assertIn("水位三米。", answer)
        self.assertIn("原文分块", answer)


if __name__ == "__main__":
    unittest.main()
