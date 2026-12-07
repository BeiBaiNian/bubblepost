"""站点授权状态机、加密凭据、任务恢复和面板接口的离线冒烟测试。"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bubblepost_pet.admin import AdminServer  # noqa: E402
from smoke_content import FakeBrain
from bubblepost_pet.config import Config  # noqa: E402
from bubblepost_pet.content import (  # noqa: E402
    ContentChunk, ContentError, ExtractedContent, detect_access_challenge,
    detect_bilibili_api_challenge,
)
from bubblepost_pet.content_auth import AuthError, AuthProvider, EncryptedCredentialStore  # noqa: E402
from bubblepost_pet.life import Pet  # noqa: E402
from bubblepost_pet.store import Store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, note: str = "") -> None:
    CHECKS.append((name, bool(ok), note))


class MemorySecrets:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.counter = 0

    def save(self, payload: dict) -> str:
        self.counter += 1
        credential_id = f"{self.counter:048x}"
        self.rows[credential_id] = payload
        return credential_id

    def load(self, credential_id: str) -> dict:
        if credential_id not in self.rows:
            raise AuthError("测试凭据不存在")
        return self.rows[credential_id]

    def delete(self, credential_id: str) -> None:
        self.rows.pop(credential_id, None)


class FakeWorker:
    instances: list["FakeWorker"] = []

    def __init__(self, service, session, provider) -> None:
        self.service = service
        self.session = session
        self.provider = provider
        self.actions: list[tuple[str, dict]] = []
        self.cancelled = False
        FakeWorker.instances.append(self)

    def start(self) -> None:
        self.service.session_status(self.session["id"], "waiting_for_scan")
        self.service.session_screenshot(self.session["id"], b"fake-jpeg")

    def action(self, action: str, values: dict) -> None:
        self.actions.append((action, values))

    def cancel(self) -> None:
        self.cancelled = True


def make_pet(tmp: str):
    cfg = Config()
    cfg.db_path = os.path.join(tmp, "auth.db")
    cfg.api_key = ""
    cfg.owner_ids = ("10001",)
    cfg.quiet_hours = (3.0, 4.0)
    cfg.go_usage_probe = False
    cfg.content_auth_enabled = True
    cfg.content_auth_session_seconds = 60
    cfg.content_auth_key_file = os.path.join(tmp, "master.key")
    store = Store(cfg.db_path)
    sent: list[tuple[str, str]] = []

    async def send(_text: str) -> None:
        return None

    async def send_conv(text: str, conv: str) -> bool:
        sent.append((conv, text))
        return True

    pet = Pet(cfg, store, FakeBrain(cfg), send)
    pet.conv_sender = send_conv
    pet.content.auth.secrets = MemorySecrets()
    pet.content.auth.worker_factory = FakeWorker
    pet.content.auth.availability = lambda: (True, "")
    return cfg, store, pet, sent


async def offline_checks() -> None:
    tmp = tempfile.mkdtemp(prefix="bubblepost-auth-")
    legacy_path = os.path.join(tmp, "legacy-auth.db")
    legacy = sqlite3.connect(legacy_path)
    legacy.executescript("""
        CREATE TABLE content_auth_account (
            id INTEGER PRIMARY KEY AUTOINCREMENT,provider TEXT NOT NULL UNIQUE,domain_scope TEXT NOT NULL,
            auth_method TEXT NOT NULL DEFAULT 'browser',status TEXT NOT NULL DEFAULT 'unauthorized',
            credential_id TEXT NOT NULL DEFAULT '',created_at REAL NOT NULL,updated_at REAL NOT NULL,
            expires_at REAL NOT NULL DEFAULT 0,last_error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE content_auth_session (
            id TEXT PRIMARY KEY,account_id INTEGER NOT NULL,provider TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',created_at REAL NOT NULL,updated_at REAL NOT NULL,
            expires_at REAL NOT NULL,last_error TEXT NOT NULL DEFAULT ''
        );
    """)
    legacy.close()
    migrated = Store(legacy_path)
    account_cols = {r["name"] for r in migrated.db.execute("PRAGMA table_info(content_auth_account)")}
    session_cols = {r["name"] for r in migrated.db.execute("PRAGMA table_info(content_auth_session)")}
    check("老授权表可重复迁移新元数据", {"platform", "last_authorized_at", "last_verified_at"}.issubset(account_cols)
          and "auth_url" in session_cols)
    migrated.db.close()

    cfg, store, pet, sent = make_pet(tmp)
    service = pet.content
    auth = service.auth
    db = service.db

    tables = {r["name"] for r in store.db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'content_auth_%'"
    )}
    check("授权表自动创建", tables == {"content_auth_account", "content_auth_session"}, str(tables))
    check("平台列表包含哔哩哔哩", any(a["provider"] == "bilibili" for a in auth.accounts()))
    check("默认配置不开启真实授权", not Config().content_auth_enabled)
    check("普通登录链接不误判", detect_access_challenge(
        "https://example.com/articles/a", "<title>文章</title><p>正文</p><a href='/login'>登录</a>"
    ) is None)
    check("登录墙识别", (detect_access_challenge("https://example.com/login", "<title>登录</title>") or ContentError("", "")).code == "auth_required")
    check("人工验证识别", (detect_access_challenge(
        "https://example.com/challenge/", "<title>安全验证</title><p>请完成安全验证</p>"
    ) or ContentError("", "")).code == "manual_verification_required")
    check("401识别为授权", (detect_access_challenge("https://example.com/a", "", 401) or ContentError("", "")).code == "auth_required")
    check("429识别为限流", (detect_access_challenge("https://example.com/a", "", 429) or ContentError("", "")).code == "rate_limited")
    check("哔哩哔哩未登录业务码识别", (detect_bilibili_api_challenge({"code": -101}) or ContentError("", "")).code == "auth_required")
    check("哔哩哔哩其他业务码不误判授权", detect_bilibili_api_challenge({"code": -404}) is None)
    with mock.patch("bubblepost_pet.content_auth._resolve_public_url", return_value=("auth.test", 443, "8.8.8.8")):
        check("授权浏览器允许白名单公网地址", auth.providers["bilibili"].allows_browser_url(
            "https://passport.bilibili.com/login", True))
    with mock.patch("bubblepost_pet.content_auth._resolve_public_url", side_effect=ContentError("私网", "private_url")):
        check("授权浏览器拒绝解析到私网地址", not auth.providers["bilibili"].allows_browser_url(
            "https://passport.bilibili.com/login", True))
    check("授权浏览器拒绝非白名单域名", not auth.providers["bilibili"].allows_browser_url(
        "https://example.com/login", True))
    from bubblepost_pet.content_auth_browser import BrowserAuthWorker
    cookie_worker = BrowserAuthWorker(auth, {"id": "offline-cookie-check"}, auth.providers["bilibili"])
    valid_cookie = {"name": "SESSDATA", "value": "offline-valid", "domain": ".bilibili.com",
                    "path": "/", "secure": True, "expires": time.time() + 3600}
    check("有效站点Cookie才判定授权成功", len(cookie_worker._authorized_cookies([valid_cookie])) == 1)
    check("空Cookie不误判授权成功", not cookie_worker._authorized_cookies([dict(valid_cookie, value="")]))
    check("过期Cookie不误判授权成功", not cookie_worker._authorized_cookies([
        dict(valid_cookie, expires=time.time() - 1)
    ]))
    check("其他域名Cookie不误判授权成功", not cookie_worker._authorized_cookies([
        dict(valid_cookie, domain="example.com")
    ]))

    # 真实内容任务进入授权阻塞，不消耗失败次数，并给原会话一次明确提示。
    url = "https://www.bilibili.com/video/BV1AUTH"
    item, _ = db.enqueue(url, "private:10001", "user", "bilibili", "看看这个视频")
    claimed = db.claim_item()
    import bubblepost_pet.content_service as service_module
    original_extract = service_module.extract_content
    service_module.extract_content = lambda *_a, **_k: (_ for _ in ()).throw(
        ContentError("网站需要本人登录授权", "auth_required")
    )
    service._process_claimed(claimed, pet)
    blocked = db.get(int(item["id"]))
    check("内容进入等待授权", blocked["status"] == "auth_required", blocked["status"])
    check("授权阻塞不消耗失败次数", int(blocked["attempts"]) == 0)
    check("等待授权不被自动认领", db.claim_item() is None)
    notice = db.claim_notification()
    text = service.render_notification(notice)
    check("授权提示指向站点授权", "站点授权" in text and "本人" in text)
    check("主人私聊提示具体站点", "哔哩哔哩" in text and "bilibili.com" in text)
    check("授权通知不包含秘密", "secret-session" not in text and "csrf-value" not in text)
    db.finish_notification(int(item["id"]), "private:10001", True,
                           expected_request_generation=int(notice["request_generation"]))

    manual_item, _ = db.enqueue(
        "https://www.bilibili.com/video/BV1MANUAL", "group:20002", "user", "bilibili", "看看这个视频",
    )
    manual_claimed = db.claim_item()
    service_module.extract_content = lambda *_a, **_k: (_ for _ in ()).throw(
        ContentError("网站需要本人完成安全验证", "manual_verification_required")
    )
    service._process_claimed(manual_claimed, pet)
    manual_blocked = db.get(int(manual_item["id"]))
    check("人工验证内容进入阻塞", manual_blocked["status"] == "manual_verification_required")
    check("人工验证不消耗失败次数", int(manual_blocked["attempts"]) == 0)
    check("人工验证不被自动认领", db.claim_item() is None)
    manual_notice = db.claim_notification()
    manual_text = service.render_notification(manual_notice)
    check("人工验证通知原群并指向人工处理", manual_notice["binding_conv"] == "group:20002"
          and "站点授权" in manual_text and "安全验证" in manual_text)
    check("群通知不包含具体站点域名", "bilibili.com" not in manual_text and "b23.tv" not in manual_text)
    db.finish_notification(int(manual_item["id"]), "group:20002", True,
                           expected_request_generation=int(manual_notice["request_generation"]))

    session = auth.start("bilibili")
    check("授权会话开始", session["status"] == "pending", session["status"])
    check("授权截图只在运行内存", auth.screenshot(session["id"]) == b"fake-jpeg")
    auth.action(session["id"], "click", {"x": 10, "y": 20})
    check("面板动作进入隔离Worker", FakeWorker.instances[-1].actions[-1][0] == "click")
    auth.session_status(session["id"], "manual_verification_required", "请本人完成安全验证")
    check("人工验证同步账户状态", auth.db.account("bilibili")["status"] == "manual_verification_required")

    cookies = [
        {"name": "SESSDATA", "value": "secret-session", "domain": ".bilibili.com", "path": "/",
         "secure": True, "expires": time.time() + 3600},
        {"name": "bili_jct", "value": "csrf-value", "domain": ".bilibili.com", "path": "/",
         "secure": True, "expires": time.time() + 3600},
    ]
    auth.session_succeeded(session["id"], cookies)
    account = auth.db.account("bilibili")
    check("授权成功保存账户状态", account["status"] == "authorized" and bool(account["credential_id"]))
    check("授权账户记录平台与授权验证时间", account["platform"] == "bilibili"
          and float(account["last_authorized_at"]) > 0 and float(account["last_verified_at"]) > 0)
    check("临时会话记录官方授权地址", auth.session(session["id"])["auth_url"] == auth.providers["bilibili"].login_url)
    check("授权成功立即清理登录画面", auth.screenshot(session["id"]) == b"")
    check("授权成功恢复原内容任务", db.get(int(item["id"]))["status"] == "queued")
    check("授权成功恢复人工验证任务", db.get(int(manual_item["id"]))["status"] == "queued")
    cookie_header = auth.headers_for("https://api.bilibili.com/x/player/v2").get("Cookie", "")
    check("会话按平台域名注入", "SESSDATA=secret-session" in cookie_header and "bili_jct=" in cookie_header)
    check("会话不发送到其他网站", "Cookie" not in auth.headers_for("https://example.com/private"))
    check("Secure会话不通过HTTP发送", "Cookie" not in auth.headers_for("http://www.bilibili.com/video/x"))
    database_bytes = b""
    for suffix in ("", "-wal"):
        path = cfg.db_path + suffix
        if os.path.exists(path):
            with open(path, "rb") as database_file:
                database_bytes += database_file.read()
    check("数据库及WAL不保存Cookie明文", b"secret-session" not in database_bytes and b"csrf-value" not in database_bytes)

    def public_extract(target: str, max_chars: int, allowed=None, fetcher=None):
        text = "授权后读取到的公开正文，包含完整结论。"
        return ExtractedContent(target, "bilibili", "授权内容", "作者", text, "subtitle", [ContentChunk(0, text)])

    service_module.extract_content = public_extract
    for _ in range(4):
        await service.run_once(pet)
    destinations = {conv for conv, _text in sent}
    check("恢复后完成阅读并通知原会话", db.get(int(item["id"]))["status"] == "ready"
          and db.get(int(manual_item["id"]))["status"] == "ready"
          and {"private:10001", "group:20002"}.issubset(destinations), str(sent))
    check("所有已发送通知均无授权秘密", all(
        "secret-session" not in message and "csrf-value" not in message for _conv, message in sent
    ))
    service_module.extract_content = original_extract

    auth.db.update_account(int(account["id"]), "authorized", expires_at=time.time() - 1, error="测试过期")
    check("账户列表及时识别凭据过期", auth.accounts()[0]["status"] == "expired")
    check("过期后不再注入站点会话", "Cookie" not in auth.headers_for("https://www.bilibili.com/video/x"))
    renewed = auth.start("bilibili")
    auth.session_succeeded(renewed["id"], cookies)
    account = auth.db.account("bilibili")
    check("过期后可以重新授权", account["status"] == "authorized" and bool(account["credential_id"]))
    check("重新授权更新验证时间", float(account["last_verified_at"]) >= float(account["last_authorized_at"]))

    def stale_request_during(rotation):
        old_credential = str(auth.db.account("bilibili")["credential_id"])
        load_entered = threading.Event()
        load_release = threading.Event()
        original_load = auth.secrets.load
        errors: list[Exception] = []

        def delayed_load(credential_id):
            if credential_id == old_credential:
                load_entered.set()
                load_release.wait(2)
            return original_load(credential_id)

        def stale_request():
            try:
                auth.begin_request()
                auth.headers_for("https://www.bilibili.com/video/BV1STALE")
                auth.note_access_error(
                    "https://www.bilibili.com/video/BV1STALE", "auth_required", "旧请求返回未登录",
                )
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(auth.secrets, "load", side_effect=delayed_load):
            thread = threading.Thread(target=stale_request)
            thread.start()
            check("旧请求已进入凭据读取交错测试", load_entered.wait(2))
            rotation()
            load_release.set()
            thread.join(3)
        return old_credential, thread, errors

    renewed_again = auth.start("bilibili")
    old_before_rotation, rotation_thread, rotation_errors = stale_request_during(
        lambda: auth.session_succeeded(renewed_again["id"], cookies)
    )
    account = auth.db.account("bilibili")
    check("旧读取失败不覆盖重新授权的新凭据", not rotation_thread.is_alive() and not rotation_errors
          and account["status"] == "authorized" and account["credential_id"] != old_before_rotation)
    check("旧未登录响应不把新凭据判过期", account["status"] == "authorized"
          and "SESSDATA=secret-session" in auth.headers_for("https://www.bilibili.com/video/x").get("Cookie", ""))

    credential_path = os.path.join(tmp, "content-auth", account["credential_id"] + ".bin")
    _old_before_revoke, revoke_thread, revoke_errors = stale_request_during(lambda: auth.revoke("bilibili"))
    check("旧读取和未登录响应不覆盖撤销状态", not revoke_thread.is_alive() and not revoke_errors
          and auth.db.account("bilibili")["status"] == "revoked")
    check("撤销后不再发送会话", "Cookie" not in auth.headers_for("https://www.bilibili.com/video/x"))
    check("撤销清理凭据引用", auth.db.account("bilibili")["credential_id"] == "")
    check("内存凭据已删除", not auth.secrets.rows and not os.path.exists(credential_path))

    second = auth.start("bilibili")
    save_entered = threading.Event()
    save_release = threading.Event()
    original_save = auth.secrets.save
    callback_errors: list[Exception] = []

    def delayed_save(payload):
        save_entered.set()
        save_release.wait(2)
        return original_save(payload)

    def racing_success():
        try:
            auth.session_succeeded(second["id"], cookies)
        except Exception as exc:
            callback_errors.append(exc)

    with mock.patch.object(auth.secrets, "save", side_effect=delayed_save):
        callback = threading.Thread(target=racing_success)
        callback.start()
        check("授权成功回调已进入临界测试", save_entered.wait(2))
        auth.cancel(second["id"])
        save_release.set()
        callback.join(3)
    check("取消关闭授权会话", auth.session(second["id"])["status"] == "cancelled"
          and FakeWorker.instances[-1].cancelled)
    check("进行中的成功回调不能越过取消", not callback.is_alive() and not callback_errors
          and auth.session(second["id"])["status"] == "cancelled"
          and auth.db.account("bilibili")["status"] == "unauthorized" and not auth.secrets.rows)
    auth.session_succeeded(second["id"], cookies)
    check("取消后的旧成功回调不能重新授权", auth.session(second["id"])["status"] == "cancelled"
          and auth.db.account("bilibili")["status"] == "unauthorized" and not auth.secrets.rows)
    auth.session_screenshot(second["id"], b"late-login-screen")
    check("取消后的迟到截图不会重新留在内存", auth.screenshot(second["id"]) == b"")

    revoked_session = auth.start("bilibili")
    auth.revoke("bilibili")
    auth.session_succeeded(revoked_session["id"], cookies)
    check("撤销后的旧成功回调不能重新授权", auth.db.account("bilibili")["status"] == "revoked"
          and auth.session(revoked_session["id"])["status"] == "cancelled" and not auth.secrets.rows)

    timed_out = auth.start("bilibili")
    with store._lock, store.db:
        store.db.execute("UPDATE content_auth_session SET expires_at=? WHERE id=?", (time.time() - 1, timed_out["id"]))
    check("授权会话超时状态明确", auth.session(timed_out["id"])["status"] == "expired")
    auth.session_succeeded(timed_out["id"], cookies)
    check("超时后的旧成功回调不保存凭据", auth.session(timed_out["id"])["status"] == "expired"
          and not auth.secrets.rows)

    class FailingWorker(FakeWorker):
        def start(self) -> None:
            raise RuntimeError("offline startup failure")

    auth.worker_factory = FailingWorker
    startup_failed = False
    try:
        auth.start("bilibili")
    except AuthError:
        startup_failed = True
    failed_session = auth.db.latest_session(int(auth.db.account("bilibili")["id"]))
    check("Worker启动失败状态明确", startup_failed
          and failed_session["status"] == "failed", f"raised={startup_failed} session={failed_session}")
    auth.session_status(failed_session["id"], "authorized")
    check("失败终态不能被旧状态回调覆盖", auth.session(failed_session["id"])["status"] == "failed",
          str(auth.session(failed_session["id"])))
    auth.worker_factory = FakeWorker

    cfg.content_auth_enabled = False
    check("关闭功能后不注入已有会话", "Cookie" not in auth.headers_for("https://www.bilibili.com/video/x"))
    with mock.patch.object(auth, "availability", side_effect=lambda: type(auth).availability(auth)):
        disabled_notice = service.render_notification({
            "title": "需要登录的视频", "canonical_url": "https://www.bilibili.com/video/BV1OFF",
            "status": "auth_required", "binding_conv": "private:10001",
        })
    check("关闭功能后通知不引导到不可用授权按钮", "未启用" in disabled_notice
          and "不要发送账号密码或 Cookie" in disabled_notice)
    rollback_item, _ = db.enqueue("https://example.com/public-after-rollback", "private:10001", "user", "web", "看看")
    rollback_claimed = db.claim_item()
    service_module.extract_content = public_extract
    service._process_claimed(rollback_claimed, pet)
    check("关闭功能后公开内容读取不回归", db.get(int(rollback_item["id"]))["status"] == "ready")
    service_module.extract_content = original_extract
    cfg.content_auth_enabled = True

    panel_blocked, _ = db.enqueue("https://www.bilibili.com/video/BV1PANEL", "private:10001", "user", "bilibili", "看看")
    db.mark_blocked(int(panel_blocked["id"]), "auth_required", "测试授权入口", int(panel_blocked["generation"]))

    # 管理面板和截图/状态/操作接口使用同一管理员鉴权。
    sock = socket.socket(); sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]; sock.close()
    cfg.admin_enabled = True
    cfg.admin_host = "127.0.0.1"
    cfg.admin_port = port
    cfg.admin_token = "auth-test-token"
    AdminServer(cfg, store, pet).start()
    time.sleep(0.2)
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/content?token=auth-test-token", timeout=5) as resp:
        content_page = resp.read().decode("utf-8")
    check("内容记录提供去授权入口", "去授权" in content_page and "BV1PANEL" in content_page)
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/content/auth?token=auth-test-token", timeout=5) as resp:
        page = resp.read().decode("utf-8")
    check("站点授权页面可用", "站点授权" in page and "哔哩哔哩" in page and "重新授权" in page)
    check("授权页面展示精确站点范围", "bilibili.com,b23.tv" in page)
    check("授权页面不泄露测试秘密", "secret-session" not in page and "csrf-value" not in page)
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/content/auth/start?token=auth-test-token",
        data=b"provider=bilibili", method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        page = resp.read().decode("utf-8")
    check("面板可发起本人授权", "本人授权" in page and "data-auth-view" in page)
    check("面板显示授权有效期和剩余时间", "本次授权有效期" in page and "剩余时间" in page
          and "data-auth-remaining" in page)
    latest = auth.db.active_for_account(int(auth.db.account("bilibili")["id"]))
    check("面板授权会话已入库", latest is not None)
    session_id = latest["id"]
    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}/content/auth/screen?id={urllib.parse.quote(session_id)}&token=auth-test-token", timeout=5
    ) as resp:
        check("授权截图接口鉴权后可用", resp.read() == b"fake-jpeg" and resp.headers["Content-Type"] == "image/jpeg")
    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}/content/auth/status?id={urllib.parse.quote(session_id)}&token=auth-test-token", timeout=5
    ) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    check("授权状态接口不返回凭据", payload["active"] and "cookie" not in json.dumps(payload).lower()
          and "secret-session" not in json.dumps(payload) and "csrf-value" not in json.dumps(payload))
    check("授权状态接口返回有效期", float(payload["expires_at"]) > time.time()
          and 0 <= int(payload["remaining_seconds"]) <= cfg.content_auth_session_seconds)
    action_body = urllib.parse.urlencode({"session": session_id, "action": "key", "key": "Enter"}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/content/auth/action?token=auth-test-token", data=action_body, method="POST"
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        check("面板键盘操作成功", json.loads(resp.read().decode())["ok"])
    check("Worker收到面板键盘操作", FakeWorker.instances[-1].actions[-1][1]["key"] == "Enter")
    auth.db.recover()
    check("重启后未完成授权不能伪装在线", auth.session(session_id)["status"] == "failed"
          and auth.db.account("bilibili")["status"] == "unauthorized")

    if importlib.util.find_spec("cryptography") is not None:
        secrets_store = EncryptedCredentialStore(os.path.join(tmp, "real-secrets"), os.path.join(tmp, "real-master.key"))
        credential_id = secrets_store.save({"cookies": cookies})
        encrypted_path = os.path.join(tmp, "real-secrets", credential_id + ".bin")
        check("真实凭据文件不含Cookie明文", b"secret-session" not in open(encrypted_path, "rb").read())
        check("真实凭据可解密往返", secrets_store.load(credential_id)["cookies"][0]["name"] == "SESSDATA")
        check("主密钥与密文分离", os.path.isfile(os.path.join(tmp, "real-master.key")))
        master_path = os.path.join(tmp, "real-master.key")
        os.remove(master_path)
        fresh_store = EncryptedCredentialStore(os.path.join(tmp, "real-secrets"), master_path)
        lost_refused = False
        try:
            fresh_store.load(credential_id)
        except AuthError:
            lost_refused = True
        check("主密钥丢失时拒绝解密且不另起新密钥", lost_refused and not os.path.exists(master_path))
        save_refused = False
        try:
            fresh_store.save({"cookies": cookies})
        except AuthError:
            save_refused = True
        check("主密钥丢失时拒绝保存新凭据", save_refused and not os.path.exists(master_path))
        secrets_store.delete(credential_id)
        check("真实凭据文件撤销后确实删除", not os.path.exists(encrypted_path))
        recovered_id = fresh_store.save({"cookies": cookies})
        check("凭据全部撤销后可重新建立主密钥", os.path.isfile(master_path)
              and fresh_store.load(recovered_id)["cookies"][0]["name"] == "SESSDATA")
        fresh_store.delete(recovered_id)
    else:
        unavailable = False
        try:
            EncryptedCredentialStore(os.path.join(tmp, "none"), os.path.join(tmp, "none.key")).save({})
        except AuthError:
            unavailable = True
        check("缺少加密依赖时拒绝明文降级", unavailable)


async def browser_probe() -> None:
    """显式探针：只打开官方登录页并截图，不登录、不保存账号凭据。"""
    tmp = tempfile.mkdtemp(prefix="bubblepost-auth-browser-")
    _cfg, _store, pet, _sent = make_pet(tmp)
    auth = pet.content.auth
    auth.worker_factory = None
    auth.availability = lambda: (True, "")
    session = auth.start("bilibili")
    data = b""
    deadline = time.time() + 75
    while time.time() < deadline:
        data = auth.screenshot(session["id"])
        current = auth.session(session["id"])
        if data or current["status"] in ("failed", "expired"):
            break
        time.sleep(0.5)
    current = auth.session(session["id"])
    check("真实官方登录页可显示", bool(data) and current["status"] in (
        "waiting_for_scan", "waiting_for_user", "manual_verification_required"
    ), f"status={current['status']} bytes={len(data)} error={current.get('last_error') or ''}")
    auth.cancel(session["id"])


async def worker_probe() -> None:
    """真实 Chromium + 本地注入页面，验证 Worker 本身，不访问外部网站。"""
    if importlib.util.find_spec("playwright") is None:
        raise RuntimeError("worker 探针需要可选依赖 playwright")
    from bubblepost_pet.content_auth_browser import BrowserAuthWorker

    tmp = tempfile.mkdtemp(prefix="bubblepost-auth-worker-")
    _cfg, _store, pet, _sent = make_pet(tmp)
    auth = pet.content.auth
    auth.worker_factory = None
    provider = AuthProvider(
        provider_id="bilibili", label="离线授权页", platform="bilibili",
        domains=("auth.test",), cookie_domains=("auth.test",),
        login_url="https://auth.test/login", document_domains=("auth.test",),
        resource_domains=("auth.test",), success_cookies=("SESSDATA",),
    )
    auth.providers["bilibili"] = provider
    original_route = BrowserAuthWorker._route

    def local_route(_self, route, request):
        if request.resource_type == "document":
            route.fulfill(
                status=200, content_type="text/html; charset=utf-8",
                body="""<!doctype html><html><head><title>离线登录</title></head>
<body style='margin:0;background:#eef'><button id='login' style='position:absolute;left:40px;top:40px;width:240px;height:80px'
onclick=\"document.cookie='SESSDATA=offline-success;path=/;SameSite=Lax'\">本人登录</button></body></html>""",
            )
        else:
            route.abort()

    BrowserAuthWorker._route = local_route
    try:
        session = auth.start("bilibili")
        deadline = time.time() + 30
        data = b""
        while time.time() < deadline:
            data = auth.screenshot(session["id"])
            if data:
                break
            if auth.session(session["id"])["status"] == "failed":
                break
            time.sleep(0.2)
        current = auth.session(session["id"])
        check("真实Chromium生成授权画面", len(data) > 1000,
              f"status={current['status']} bytes={len(data)} {current.get('last_error') or ''}")
        auth.action(session["id"], "click", {"x": 100, "y": 80})
        while time.time() < deadline and auth.session(session["id"])["status"] != "authorized":
            time.sleep(0.2)
        check("真实Chromium点击并完成授权", auth.session(session["id"])["status"] == "authorized",
              str(auth.session(session["id"]).get("last_error") or ""))
        check("真实Worker导出站点Cookie", "SESSDATA=offline-success" in auth.headers_for("https://auth.test/private").get("Cookie", ""))
    finally:
        BrowserAuthWorker._route = original_route


async def main() -> int:
    if "--browser-probe" in sys.argv:
        await browser_probe()
    elif "--worker-probe" in sys.argv:
        await worker_probe()
    else:
        await offline_checks()
    ok_all = True
    for name, ok, note in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {note}")
        ok_all = ok_all and ok
    print(f"\n{len(CHECKS)} 项检查｜SMOKE: {'PASS' if ok_all else 'FAIL'}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
