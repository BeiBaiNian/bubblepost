"""临时库中走完压缩的面板流程。加 --browser 可同时检查浏览器原生表单。"""
from __future__ import annotations

import json
import sys
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import build_opener, ProxyHandler, Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bubblepost_pet.admin import AdminServer
from bubblepost_pet.config import Config
from bubblepost_pet.store import Store


class FixtureModel:
    mock = False
    cfg = SimpleNamespace(model="本地固定模型")

    def __init__(self):
        self.calls = 0

    def chat(self, messages, **kwargs):
        rows = json.loads(messages[1]["content"])
        self.calls += 1
        return json.dumps({"summary": "虚构偏好 <月刊>"})


class PanelTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        for i in range(36):
            self.store.add_memory("chat", f"虚构读者的共同偏好 <月刊> {i}", conv="private:" + str(i % 2))
        self.store.add_memory("sticker", "另一类型", conv="private:0")
        self.cfg = Config()
        self.cfg.admin_enabled = True
        self.cfg.admin_host = "127.0.0.1"
        self.cfg.admin_port = 0
        self.cfg.admin_token = "fictional-panel"
        self.model = FixtureModel()
        self.admin = AdminServer(self.cfg, self.store, SimpleNamespace(brain=self.model))
        def listen(address, handler):
            server = ThreadingHTTPServer(address, handler)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            self.base = f"http://127.0.0.1:{server.server_port}"
            return server

        with patch("bubblepost_pet.admin.ThreadingHTTPServer", side_effect=listen):
            self.admin.start()
        self.query = "?" + urlencode({"token": self.cfg.admin_token, "kind": "chat", "page": 2})
        self.opener = build_opener(ProxyHandler({}))

    def request(self, action, form=None, *, auth=True, origin=True, csrf=True):
        url = self.base + "/memory/compress" + action + (self.query if auth else "")
        data = None
        headers = {}
        if form is not None:
            fields = dict(form)
            if csrf:
                fields["csrf"] = self.admin.panel_csrf
            if origin:
                headers["Origin"] = self.base
            data = urlencode(fields, doseq=True).encode()
        try:
            response = self.opener.open(Request(url, data=data, headers=headers), timeout=5)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, response.geturl(), response.read().decode()

    def test_authentication_and_explicit_selection(self):
        for overrides in ({"auth": False}, {"origin": False}, {"csrf": False}):
            self.assertEqual(self.request("/prepare", {"ids": [1, 3]}, **overrides)[0], 403)
        self.assertEqual(self.request("/prepare", {"ids": [1, "oops"]})[0], 409)
        self.assertEqual(self.request("/prepare", {"ids": [1, 37]})[0], 409)
        status, url, body = self.request("/prepare", {"ids": [1, 3]})
        self.assertEqual(status, 200)
        self.assertIn("勾选的记忆</b> · 2 条", body)
        self.assertIn("浓缩为一条", body)
        self.assertEqual(self.request("/prepare", {"ids": [1, 2]})[0], 409)
        self.assertEqual(self.model.calls, 0)
        draft = parse_qs(urlsplit(url).query)["draft"][0]
        self.assertEqual(self.request("/generate", {"draft": draft}, origin=False)[0], 403)
        self.assertEqual(self.request("/cancel", {"draft": draft})[0], 200)
        self.assertEqual(self.request("/confirm", {"draft": draft, "groups": 1})[0], 409)
        self.assertEqual(self.store.memory_count(), 37)

    def test_all_pages_preview_review_confirm_and_replay(self):
        self.assertEqual(self.request("/prepare", {})[0], 409)
        self.query += "&conv=private:0"
        status, url, body = self.request("/prepare", {})
        self.assertEqual(status, 200)
        self.assertIn("当前筛选结果（含所有页）</b> · 18 条", body)
        draft = parse_qs(urlsplit(url).query)["draft"][0]
        data = {"draft": draft}
        self.assertEqual(self.request("/generate", data)[0], 200)
        deadline = time.monotonic() + 5
        while self.admin.compression.get(draft)["status"] == "running" and time.monotonic() < deadline:
            time.sleep(.01)
        with self.opener.open(url) as response:
            preview = response.read().decode()
        self.assertIn("虚构偏好 &lt;月刊&gt;", preview)
        self.assertIn("核对 18 条原文", preview)
        self.assertEqual(self.request("/review", data)[0], 409)
        data["text"] = "修订后的月刊"
        self.assertIn("将用 1 条替换 18 条", self.request("/review", data)[2])
        self.assertEqual(self.store.memory_count(), 37)
        self.assertEqual(self.request("/confirm", data, csrf=False)[0], 403)
        for _ in range(2):
            status, url, result = self.request("/confirm", data)
            self.assertEqual(status, 200)
            query = parse_qs(urlsplit(url).query)
            self.assertEqual((query["kind"], query["page"]), (["chat"], ["2"]))
            self.assertIn("已用 1 条新记忆替换 18 条原记忆", result)
            self.assertEqual(self.store.memory_count(), 20)
        self.assertIn("修订后的月刊", self.store.recall("月刊", 100, conv="private:0"))

    def test_browser(self):
        if not BROWSER:
            self.skipTest("使用 --browser 检查浏览器")
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome" if sys.platform == "win32" else None)
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(self.base + "/memory" + self.query)
            page.locator(".mem-cb").nth(0).check()
            page.goto(self.base + "/memory" + self.query.replace("page=2", "page=1"))
            page.locator(".mem-cb").nth(0).check()
            self.assertIn("2 条", page.locator("#memory-selection").inner_text())
            page.get_by_role("button", name="浓缩为一条", exact=True).click()
            page.get_by_role("button", name="生成预览").click(timeout=5000)
            page.locator("#summary-text").fill("手工修改的摘要", timeout=10000)
            page.get_by_role("button", name="核对替换").click()
            self.assertTrue(page.get_by_text("将用 1 条替换 2 条").is_visible())
            page.get_by_role("button", name="确认替换", exact=True).click()
            self.assertTrue(page.get_by_role("status").get_by_text("已用 1 条", exact=False).is_visible())
            self.assertEqual(self.store.memory_count(), 36)
            self.assertIn("手工修改的摘要", self.store.recall("摘要", 100, conv="private:1"))
            self.store.onebot_route = "onebot:700"
            self.store.add_memory("chat", "有归属", conv="private:15")
            self.store.add_memory("chat", "旧记录", conv="legacy")
            self.store.add_memory("feed", "旧喂食记录", conv="private:15")
            page.goto(self.base + "/memory?" + urlencode({"token": self.cfg.admin_token, "conv": "legacy"}))
            page.locator(".mem-cb").check()
            page.locator("select[name=destination]").select_option("private:onebot:700:15")
            page.get_by_role("button", name="指派本页勾选项").click()
            page.get_by_role("button", name="确认指派").click(timeout=4000)
            self.assertIn("旧记录", self.store.recall("", conv="private:onebot:700:15"))
            page.goto(self.base + "/memory?" + urlencode({"token": self.cfg.admin_token, "type": "commands"}))
            page.get_by_role("button", name="核对并清理全部筛选结果").click()
            page.get_by_role("button", name="确认删除").click(timeout=4000)
            self.assertNotIn("旧喂食记录", self.store.recall("", conv="private:onebot:700:15"))
            browser.close()


BROWSER = "--browser" in sys.argv
if __name__ == "__main__":
    if BROWSER:
        sys.argv.remove("--browser")
    unittest.main(verbosity=2)
