"""记忆列表、详情与编辑表单的临时库 HTTP 回归。"""
from __future__ import annotations

import html
from http.server import ThreadingHTTPServer
import re
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import build_opener, ProxyHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bubblepost_pet.admin import AdminServer, PAGE_SIZE
from bubblepost_pet.brain import Brain
from bubblepost_pet.config import Config
from bubblepost_pet.life import Pet
from bubblepost_pet.store import Store


def attribute_link(markup, attribute, path):
    match = re.search(rf"""{attribute}=['"]({re.escape(path)}\?[^'"]*)['"]""", markup)
    if not match:
        raise AssertionError(f"未找到 {path} 的 {attribute}")
    return html.unescape(match[1])


class MemoryAdminTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Config()
        self.cfg.db_path = str(Path(tmp.name) / "panel.db")
        self.cfg.api_key = ""
        self.cfg.go_usage_probe = False
        self.cfg.admin_enabled = True
        self.cfg.admin_token = "offline+&test"
        self.cfg.admin_host = "127.0.0.1"
        self.cfg.admin_port = 0
        self.store = Store(self.cfg.db_path)
        self.addCleanup(self.store.db.close)

        async def send(_):
            pass

        def listen(address, handler):
            server = ThreadingHTTPServer(address, handler)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            self.base = f"http://127.0.0.1:{server.server_port}"
            return server

        pet = Pet(self.cfg, self.store, Brain(self.cfg), send)
        with patch("bubblepost_pet.admin.ThreadingHTTPServer", side_effect=listen):
            AdminServer(self.cfg, self.store, pet).start()
        self.client = build_opener(ProxyHandler({}))

    def fetch(self, path, data=None):
        body = None if data is None else urlencode(data).encode()
        with self.client.open(self.base + path, data=body, timeout=5) as response:
            return response.read().decode(), parse_qs(urlsplit(response.geturl()).query)

    def memory(self, **filters):
        return "/memory?" + urlencode(dict(filters, token=self.cfg.admin_token))

    def test_kind_and_legacy_range(self):
        for kind, conv in (("chat", "private:a"), ("chat", "group:b"), ("sticker", "private:a")):
            self.store.add_memory(kind, f"{kind} {conv}", conv=conv)
        view, _ = self.fetch(self.memory(kind="chat"))
        self.assertIn("共 2 条", view)
        self.assertEqual(view.count("class='mem-kind'><span class='chip chip-cyan'>聊天（chat）"), 2)
        view, _ = self.fetch(self.memory(kind="chat", conv="private:a"))
        self.assertIn("共 1 条", view)
        self.assertIn("chat private:a", view)
        view, _ = self.fetch(self.memory(type="private"))
        self.assertIn("共 2 条", view)
        self.assertIn("sticker private:a", view)
        self.assertNotIn("chat group:b", view)

    def test_filter_round_trip(self):
        kind = """读书&/"月刊'+%"""
        word = "虚构 &+ 月刊"
        today = time.strftime("%Y-%m-%d")
        filters = {"type": "private", "scope": "private", "conv": "private:A+1", "kind": kind,
                   "q": word, "from": today, "to": today}
        for i in range(PAGE_SIZE + 1):
            self.store.add_memory(kind, f"{word} {i}", conv=filters["conv"])
        self.store.add_memory(kind, "不匹配关键词", conv=filters["conv"])
        self.store.add_memory(kind, word, conv="private:B")
        first, _ = self.fetch(self.memory(**filters))
        self.assertIn(f"共 {PAGE_SIZE + 1} 条", first)
        next_link = html.unescape(re.search(r"<a href='([^']+)'>下一页</a>", first)[1])
        second, query = self.fetch(next_link)
        self.assertEqual(query, {k: [v] for k, v in dict(filters, token=self.cfg.admin_token, page="2").items()})
        detail, _ = self.fetch(attribute_link(second, "href", "/memory/detail"))
        self.assertIn(html.escape(kind), detail)
        back = html.unescape(re.search(r'<a href="([^"]+)"[^>]+>返回列表</a>', detail)[1])
        _, returned_query = self.fetch(back)
        self.assertEqual(returned_query, query)
        edit, _ = self.fetch(attribute_link(detail, "href", "/memory/edit"))
        self.assertIn(f"记忆类型 · {html.escape(kind)}", edit)
        mid = re.search(r'name="id" value="(\d+)"', edit)[1]
        values = {"id": mid, "conv": filters["conv"], "kind": kind, "text": word, "weight": "1"}
        _, returned_query = self.fetch(attribute_link(edit, "action", "/memory/update"), values)
        self.assertEqual(returned_query, query)
        _, returned_query = self.fetch(attribute_link(second, "action", "/memory/add"), values)
        self.assertEqual(returned_query, query)
        after, returned_query = self.fetch(attribute_link(second, "action", "/memory/batch-delete"), {"ids": mid})
        self.assertEqual(returned_query, query)
        self.assertIn(f"共 {PAGE_SIZE + 1} 条", after)

    def test_page_size_validation_and_navigation(self):
        for i in range(103):
            self.store.add_memory("chat", f"分页测试 {i}", conv="private:1")
        for size in (10, 20, 30, 50, 100, 101, -1, "xxx", "9" * 80):
            with self.subTest(size=size):
                view, _ = self.fetch(self.memory(page_size=size))
                expected = size if size in (10, 20, 30, 50, 100) else PAGE_SIZE
                self.assertEqual(view.count("class='mem-cb'"), expected)
                self.assertIn(f'<option value="{expected}" selected>', view)
        view, _ = self.fetch(self.memory(page_size=50, kind="chat", q="分页"))
        self.assertEqual(view.count("class='mem-cb'"), 50)
        next_link = html.unescape(re.search(r"<a href='([^']+)'>下一页</a>", view)[1])
        second, query = self.fetch(next_link)
        self.assertEqual(query["page_size"], ["50"])
        self.assertEqual(query["page"], ["2"])
        self.assertEqual(query["q"], ["分页"])
        detail, detail_query = self.fetch(attribute_link(second, "href", "/memory/detail"))
        self.assertEqual(detail_query["page_size"], ["50"])
        edit, _ = self.fetch(attribute_link(detail, "href", "/memory/edit"))
        self.assertIn("page_size=50", attribute_link(edit, "action", "/memory/update"))
        end, _ = self.fetch(self.memory(page_size=50, kind="chat", page=999))
        self.assertIn("第 3/3 页", end)
        self.assertEqual(end.count("class='mem-cb'"), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
