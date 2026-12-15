"""离线验证双渠道、在途请求、面板鉴权和按日花费。使用 --browser 时额外跑无头 Chromium。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bubblepost_pet.__main__ import _make
from bubblepost_pet.admin import AdminServer
from bubblepost_pet.brain import Brain, BrainUnavailable
from bubblepost_pet.config import Config
from bubblepost_pet.llm import BEIJING, ModelError, deepseek_prices, list_models
from bubblepost_pet.quota import spending

BROWSER = "--browser" in sys.argv
if BROWSER:
    sys.argv.remove("--browser")

GO = "fixture-go-key"
DS = "fixture-deepseek-key"


def config(root, **kwargs):
    opts = dict(opencode_api_key=GO, deepseek_api_key=DS, session_id="fixture-session", go_org_id="fixture-org",
                admin_token="panel+&token", admin_host="127.0.0.1", admin_port=0, admin_enabled=True,
                db_path=str(root / "test.db"), persona_file="", family_file="", sticker_dir=str(root / "stickers"))
    return Config(**{**opts, **kwargs})


def reply(payload):
    return io.BytesIO(json.dumps(payload).encode())


def balance(available=True, amount="12.50"):
    return {"is_available": available, "balance_infos": [
        {"currency": "CNY", "total_balance": amount, "granted_balance": "2.50", "topped_up_balance": "10"},
        {"currency": "USD", "total_balance": "1.50", "granted_balance": "0", "topped_up_balance": "1.50"}]}


DEEP_USAGE = {"prompt_tokens": 1000, "completion_tokens": 300, "prompt_cache_hit_tokens": 800,
              "prompt_cache_miss_tokens": 200, "completion_tokens_details": {"reasoning_tokens": 60}}
GO_USAGE = {"prompt_tokens": 30, "completion_tokens": 10, "opencode": {"allowance": 1.2, "billing_source": "go"}}


class Gateway:
    def __init__(self):
        self.calls = []
        self.funds = balance()
        self.block = False

    def __call__(self, request, timeout):
        url = request.full_url
        deep = url.startswith("https://api.deepseek.com/")
        assert deep or url.startswith("https://opencode.ai/")
        assert request.get_header("Authorization") == "Bearer " + (DS if deep else GO)
        assert request.get_header("X-opencode-session") == (None if deep else "fixture-session")
        assert request.get_header("X-opencode-org-id") == (None if deep else "fixture-org")
        self.calls.append((url, json.loads(request.data) if request.data else None))
        if self.block:
            raise HTTPError(url, 401, DS, {}, io.BytesIO(DS.encode()))
        if url.endswith("/models"):
            names = ["deepseek-flash", "deepseek-v4-pro", "new-model"] if deep else ["glm-5.3-flash", "glm-5.3"]
            return reply({"data": [{"id": n} for n in names + names] + [{"id": None}, {}]})
        if url.endswith("/user/balance"):
            return reply(self.funds)
        if url.endswith("/usage"):
            return reply({"usage": {k: {"percent": 20} for k in ("rolling", "weekly", "monthly")}})
        assert url.endswith("/chat/completions")
        return reply({"choices": [{"message": {"content": "完成"}}], "usage": DEEP_USAGE if deep else GO_USAGE})


class Providers(unittest.TestCase):
    def test_legacy_and_defaults(self):
        def load(**env):
            with patch.dict(os.environ, env, clear=True), patch("bubblepost_pet.config.load_dotenv"):
                return Config.from_env()
        self.assertEqual(load(OPENCODE_API_KEY=GO, DEEPSEEK_API_KEY=DS).api_key, GO)
        self.assertEqual(load(DEEPSEEK_API_KEY=DS).provider, "deepseek")
        self.assertEqual(load(OPENCODE_API_KEY=GO).provider, "opencode")
        self.assertEqual(load(LLM_API_KEY=DS).provider, "deepseek")
        self.assertEqual(load(DEEPSEEK_BASE_URL="https://opencode.ai.invalid", LLM_API_KEY=DS).provider, "deepseek")
        legacy = load(DEEPSEEK_BASE_URL="https://opencode.ai/zen/go/v1/", DEEPSEEK_MODEL="glm-5.3", LLM_API_KEY=GO)
        self.assertEqual((legacy.provider, legacy.model, legacy.deepseek_api_key), ("opencode", "glm-5.3", ""))
        self.assertNotIn(GO, repr(legacy))
        with self.assertRaises(BrainUnavailable):
            Brain(load()).chat([])
        with self.assertRaises(ModelError):
            list_models(load(), load().model_target())

    def test_rates_and_missing_prices(self):
        peak = datetime(2026, 12, 14, 10, tzinfo=BEIJING).timestamp()
        for offset, rate in ((0, 0.002832), (2 * 3600, 0.001416), (-86400, 0.001416)):
            usage = Brain.extract_usage({"usage": DEEP_USAGE}, "deepseek-flash", provider="deepseek", at=peak+offset)
            self.assertAlmostEqual(usage["cost"], rate)
            self.assertEqual((usage["total_tokens"], usage["cached_tokens"], usage["reasoning_tokens"]), (1300, 800, 60))
        holiday = datetime(2027, 1, 1, 11, tzinfo=BEIJING).timestamp()
        self.assertEqual(deepseek_prices("deepseek-v4-pro", holiday)[1], "4.5")
        usage = Brain.extract_usage({"usage": DEEP_USAGE}, "new-model", provider="deepseek")
        self.assertEqual(usage["billing_source"], "deepseek_unrated")


class Runtime(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.cfg = config(self.root)
        self.store, self.brain, self.pet, _ = _make(self.cfg)
        self.addCleanup(self.store.db.close)
        self.gateway = Gateway()
        mock = patch("urllib.request.urlopen", side_effect=self.gateway)
        self.upstream = mock.start()
        self.addCleanup(mock.stop)

    def values(self, **values):
        target = self.cfg.model_target()
        return dict(provider=target.provider, revision=target.revision, **values)

    def change(self, action, **values):
        return self.pet.models.change(action, self.values(**values))

    def test_switch_restore_and_removed_key(self):
        active = self.change("model", model="glm-5.3")
        self.assertEqual(active.model, "glm-5.3")
        self.brain.chat([])
        self.assertEqual(self.gateway.calls[-1][1]["model"], "glm-5.3")
        self.change("provider", target="deepseek")
        self.change("model", model="deepseek-v4-pro")
        self.brain.chat([])
        self.assertEqual(self.gateway.calls[-1][1]["model"], "deepseek-v4-pro")
        self.assertEqual(self.store.usage_summary(0, "deepseek")["calls"], 1)
        self.assertEqual(self.store.usage_windows()["month"]["calls"], 1)
        self.assertNotIn("llm_runtime", self.store.state())
        for key in (DS, GO):
            self.assertNotIn(key, self.store.state_value("llm_runtime"))
        for settings, expected in [({}, "deepseek-v4-pro"), ({"deepseek_api_key": ""}, "glm-5.3")]:
            cfg = config(self.root, **settings)
            store, _, _, _ = _make(cfg)
            self.addCleanup(store.db.close)
            self.assertEqual(cfg.model, expected)
        self.assertEqual(self.change("provider", target="opencode").model, "glm-5.3")
        self.assertNotIn("DeepSeek", self.pet.quota_text())
        self.assertNotIn("¥", self.pet.stats_text())

    def test_inflight_retries_and_stale_model_list(self):
        started, resume = threading.Event(), threading.Event()

        def wait(request, timeout):
            result = self.gateway(request, timeout)
            if not started.is_set():
                started.set()
                assert resume.wait(5)
                return reply({"choices": [{"message": {"content": ""}}], "usage": GO_USAGE})
            return result

        self.upstream.side_effect = wait
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.brain.chat, [])
            self.assertTrue(started.wait(5))
            previous = self.values(model="glm-5.3")
            self.change("provider", target="deepseek")
            resume.set()
            self.assertEqual(pending.result(5), "完成")
        self.assertEqual(self.store.usage_summary(0, "opencode")["calls"], 2)
        self.assertEqual(self.store.usage_summary(0, "deepseek")["calls"], 0)
        self.assertTrue(all("opencode.ai" in u and p["model"] == "glm-5.3-flash" for u, p in self.gateway.calls))
        with self.assertRaises(ModelError):
            self.pet.models.change("model", previous)

    def test_unavailable_provider_and_rejected_save(self):
        with patch.object(self.store, "set_state", side_effect=OSError("fixture")):
            with self.assertRaises(OSError):
                self.change("provider", target="deepseek")
        self.assertEqual(self.cfg.provider, "opencode")
        self.assertEqual(self.store.state_value("llm_runtime"), "")
        with patch.object(self.cfg, "deepseek_api_key", ""):
            with self.assertRaises(ModelError):
                self.change("provider", target="deepseek")
        self.change("provider", target="deepseek")
        for value in ("NaN", "-1", "Infinity", "", "1e300"):
            with self.assertRaises(ModelError):
                self.change("prices", hit=value, miss="1", output="1")
        self.assertFalse(self.cfg.model_target().prices)

    def test_redirected_public_list_and_versioned_base(self):
        self.change("provider", target="deepseek")
        redirected = reply({"data": [{"id": "public-model"}]})
        redirected.url = "https://example.invalid/public-models"
        with patch("urllib.request.urlopen", return_value=redirected):
            with self.assertRaisesRegex(ModelError, "重定向"):
                self.change("model", model="public-model")
        self.assertNotEqual(self.cfg.model, "public-model")
        cfg = Config(deepseek_api_key=DS, deepseek_base_url="https://api.deepseek.com/v1")
        self.pet.quota.balance(cfg.model_target())
        self.assertEqual(self.gateway.calls[-1][0], "https://api.deepseek.com/user/balance")

    def test_rates_guard_balance_and_reports(self):
        self.change("provider", target="deepseek")
        self.change("prices", hit="1", miss="2", output="3")
        self.brain.chat([], purpose="chat")
        self.change("prices", hit="3", miss="5", output="8")
        self.brain.chat([], purpose="diary")
        summary = self.store.usage_summary(0, "deepseek")
        self.assertAlmostEqual(summary["cost"], 0.0021 + 0.0058)
        self.assertEqual(self.pet.quota.report(allow_remote=False)["balance"], {})
        self.assertFalse(self.pet.quota_guard_tripped())
        self.gateway.funds = balance(amount="0.50")
        text = self.pet.quota_text()
        self.assertTrue(self.pet.quota_guard_tripped())
        for part in ("DeepSeek", "¥0.5", "$1.5", "今日", "本月", "¥0.0079"):
            self.assertIn(part, text)
        self.assertIn("¥0.0079", self.pet.stats_text())
        self.assertIn("¥0.0079", self.pet.describe())
        self.assertIn("DeepSeek", self.pet.try_quick_command("查额度"))
        self.gateway.funds = balance()
        self.assertEqual(text, self.pet.quota_text())
        self.assertIn("¥12.5", self.pet.quota_text(True))
        self.assertFalse(self.pet.quota_guard_tripped())
        self.gateway.funds = balance(False)
        self.pet.quota_text(True)
        self.assertTrue(self.pet.quota_guard_tripped())
        self.gateway.block = True
        text = self.pet.quota_text(True)
        self.assertIn("无效", text)
        self.assertNotIn(DS, text)
        self.assertIn("账户不可用", text)

    def test_period_and_channel_isolation(self):
        day = date.today()
        for ago in (0, 1, 4):
            stamp = datetime.combine(day - timedelta(days=ago), datetime.min.time()).timestamp()
            with patch("bubblepost_pet.store.time.time", return_value=stamp):
                for name in ("A", "B"):
                    self.store.record_usage(dict(model=name, billing_source="deepseek", prompt_tokens=100,
                                                 cached_tokens=20, completion_tokens=40, cost=.125), purpose="chat")
                self.store.record_usage(dict(billing_source="go", cost=999, allowance=1), purpose="go")
        result = spending(self.store, day - timedelta(days=2), day)
        self.assertEqual(result["total"]["calls"], 4)
        self.assertEqual(result["total"]["cost"], .5)
        self.assertEqual(result["daily"][(day - timedelta(days=2)).isoformat()]["calls"], 0)
        self.assertEqual(result["models"]["B"]["prompt_tokens"], 200)
        self.assertEqual(result["purposes"]["chat"]["cached_tokens"], 80)
        self.assertEqual(self.store.usage_summary(0, "opencode")["calls"], 3)
        with self.assertRaises(ValueError):
            spending(self.store, day, day - timedelta(days=1))

    def panel(self):
        self.admin = AdminServer(self.cfg, self.store, self.pet)
        server = self.admin.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.token = urlencode({"token": self.cfg.admin_token})
        self.client = build_opener(ProxyHandler({}))

    def fetch(self, path, form=None, *, status=200, token=None, origin=None):
        query = self.token if token is None else token
        request = Request(self.base + path + ("&" if "?" in path else "?") + query,
                          data=urlencode(form).encode() if form is not None else None,
                          headers={"Origin": origin or self.base})
        try:
            response = self.client.open(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            body = response.read().decode()
            self.assertEqual(response.status, status, body[:100])
        for key in (GO, DS):
            self.assertNotIn(key, body)
        return body

    def test_panel_switch_auth_and_validation(self):
        self.panel()
        self.assertIn("OpenCode Go 额度", self.fetch("/"))
        self.assertFalse(self.gateway.calls)
        self.fetch("/llm/models", token="token=bad", status=403)
        self.assertEqual(json.loads(self.fetch("/llm/models"))["models"], ["glm-5.3-flash", "glm-5.3"])
        form = self.values(model="glm-5.3", confirmed="yes", csrf=self.admin.panel_csrf)
        for path in ("/llm/model", "/llm/provider", "/llm/prices"):
            self.fetch(path, form, token="token=bad", status=403)
            self.fetch(path, form, origin="https://wrong.invalid", status=403)
            self.fetch(path, {**form, "csrf": "bad"}, status=403)
            self.fetch(path, {**form, "confirmed": "no"}, status=400)
        self.fetch("/llm/model", {**form, "model": "forged"}, status=400)
        self.gateway.block = True
        self.fetch("/llm/model", form, status=400)
        self.gateway.block = False
        self.assertEqual(self.cfg.model, "glm-5.3-flash")
        self.fetch("/llm/model", form)
        self.assertEqual(self.cfg.model, "glm-5.3")
        self.fetch("/llm/provider", self.values(target="deepseek", confirmed="yes", csrf=self.admin.panel_csrf))
        self.fetch("/llm/model", form, status=400)
        self.gateway.calls.clear()
        self.fetch("/llm/models?revision=initial", status=400)
        self.fetch("/quota/summary?revision=initial", status=409)
        overview = self.fetch("/")
        self.assertIn("DeepSeek 额度", overview)
        self.assertNotIn("OpenCode Go 额度", overview)
        self.assertFalse(self.gateway.calls)
        self.assertIn("CNY", self.fetch("/quota/summary"))
        self.assertIn("日期顺序", self.fetch("/quota?start=2026-02-30"))
        self.assertIn("按日花费", self.fetch("/quota"))
        self.assertEqual(len(self.gateway.calls), 1)
        self.fetch("/quota?refresh=1")
        self.assertEqual(len(self.gateway.calls), 2)

    @unittest.skipUnless(BROWSER, "使用 --browser 执行桌面与窄屏测试")
    def test_browser(self):
        from playwright.sync_api import sync_playwright
        self.panel()
        day = date.today()
        for i in range(30):
            at = datetime.combine(day - timedelta(days=i), datetime.min.time()).timestamp()
            with patch("bubblepost_pet.store.time.time", return_value=at):
                for model in ("deepseek-flash", "deepseek-v4-pro"):
                    self.store.record_usage(dict(model=model, billing_source="deepseek", prompt_tokens=8000,
                                                 completion_tokens=1000, cached_tokens=4200, cost=.031*(i % 6 + 1)),
                                            purpose="chat" if i % 3 else "diary")
        options = {}
        browser_bin = shutil.which("chromium") or r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        if Path(browser_bin).is_file():
            options["executable_path"] = browser_bin
        with sync_playwright() as pw, pw.chromium.launch(**options) as browser:
            page = browser.new_page(viewport={"width": 1366, "height": 980})
            page.set_default_timeout(6000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(self.base + "/?" + self.token)
            page.locator("[data-load-models]").click()
            page.locator("select[name=model]").select_option("glm-5.3")
            switch = page.locator("[data-llm=model] button[type=submit]")
            switch.click()
            page.locator("#llm-confirm [data-cancel]").click()
            self.assertEqual(self.cfg.model, "glm-5.3-flash")
            switch.click()
            with page.expect_navigation():
                page.locator("#llm-confirm [data-accept]").click()
            self.assertEqual(self.cfg.model, "glm-5.3")
            page.goto(self.base + "/quota?" + self.token)
            page.locator("[data-llm=provider] button").click()
            with page.expect_navigation():
                page.locator("#llm-confirm [data-accept]").click()
            self.assertEqual(self.cfg.provider, "deepseek")
            page.get_by_text("近 30 天", exact=True).click()
            self.assertEqual(page.locator("[data-day]").count(), 30)
            for width in (1366, 390, 320):
                page.set_viewport_size({"width": width, "height": 940})
                page.evaluate("document.body.classList.toggle('light', innerWidth < 400)")
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                self.assertTrue(page.locator(".llm-scroll").first.evaluate("e => e.scrollWidth <= e.clientWidth"))
                page.locator("[data-day]").last.click()
                self.assertIn("16,000", page.locator("#llm-day").inner_text())
                self.assertIn("52.5%", page.locator(".llm-metrics").inner_text())
                if folder := os.getenv("BP_TEST_SCREENSHOTS"):
                    page.evaluate("scrollTo(0,0)")
                    page.screenshot(path=str(Path(folder) / f"quota-{width}.png"), full_page=True)
            page.locator("[name=start]").fill(day.isoformat())
            page.locator(".llm-dates button").click()
            self.assertEqual(page.locator("[data-day]").count(), 1)
            page.locator(".llm-card summary").click()
            page.locator("[name=hit]").fill("1")
            page.locator("[data-llm=prices] button[type=submit]").first.click()
            with page.expect_navigation():
                page.locator("#llm-confirm [data-accept]").click()
            self.assertEqual(self.cfg.model_target().prices[0], "1")
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
