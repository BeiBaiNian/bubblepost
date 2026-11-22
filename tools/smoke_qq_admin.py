"""QQ 管理面板接口鉴权、登录操作与敏感信息隔离测试。"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bubblepost_pet.admin import AdminServer  # noqa: E402
from bubblepost_pet.brain import Brain  # noqa: E402
from bubblepost_pet.config import Config  # noqa: E402
from bubblepost_pet.life import Pet  # noqa: E402
from bubblepost_pet.qq_channel import QQChannel  # noqa: E402
from bubblepost_pet.store import Store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []
ADMIN_TOKEN = "admin-test-token"
NAPCAT_TOKEN = "never-render-this-token"
QR = "https://qrcode.example.invalid/login?ticket=current-login-only"


def check(name: str, ok: bool, note: str = "") -> None:
    CHECKS.append((name, bool(ok), note))


class FakeClient:
    def __init__(self) -> None:
        self.status = {
            "isLogin": False, "isOffline": False, "loginPhase": "waiting_qrcode",
            "qrLoginAccepted": False, "coreReady": False, "qrcodeurl": QR, "loginError": "",
        }
        self.quick_calls = []
        self.refresh_calls = 0

    def check_login_status(self):
        return dict(self.status)

    def get_qrcode(self):
        return QR

    def refresh_qrcode(self):
        self.refresh_calls += 1
        return {"qrcode": QR, "restarting": False}

    def quick_login_list(self):
        return [{"uin": "12345678", "nickName": "测试鱼", "isQuickLogin": True}]

    def auto_login_account(self):
        return "12345678"

    def set_auto_login_account(self, uin):
        self.auto_uin = uin

    def quick_login(self, uin):
        self.quick_calls.append(uin)

    def login_info(self):
        return {"uin": "12345678", "nick": "测试鱼", "online": True}

    def restart(self):
        self.restarts = getattr(self, "restarts", 0) + 1


def main() -> int:
    cfg = Config()
    cfg.db_path = os.path.join(tempfile.mkdtemp(prefix="bubblepost-qq-admin-"), "admin.db")
    cfg.api_key = ""
    cfg.go_usage_probe = False
    cfg.adapter = "onebot"
    cfg.napcat_managed = True
    cfg.napcat_webui_token = NAPCAT_TOKEN
    cfg.admin_enabled = True
    cfg.admin_host = "127.0.0.1"
    cfg.admin_token = ADMIN_TOKEN
    sock = socket.socket(); sock.bind(("127.0.0.1", 0)); cfg.admin_port = sock.getsockname()[1]; sock.close()
    store = Store(cfg.db_path)

    async def send(_text: str) -> None:
        return None

    pet = Pet(cfg, store, Brain(cfg), send)
    fake = FakeClient()
    channel = QQChannel(cfg, client=fake, onebot_probe=lambda: True)
    admin = AdminServer(cfg, store, pet, qq_channel=channel)
    admin.start()
    time.sleep(0.2)
    base = f"http://127.0.0.1:{cfg.admin_port}"
    token = urllib.parse.urlencode({"token": ADMIN_TOKEN})
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(path: str, values: dict[str, str] | None = None):
        data = urllib.parse.urlencode(values or {}).encode() if values is not None else None
        req = urllib.request.Request(base + path, data=data, method="POST" if data is not None else "GET")
        if data is not None:
            req.add_header("Origin", base)
            req.add_header("X-QQ-CSRF", admin.qq_csrf)
        try:
            with client.open(req, timeout=5) as response:
                return response.status, dict(response.headers), response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read().decode("utf-8")

    status, _, _ = request("/qq")
    check("QQ 管理页面未鉴权拒绝", status == 403)
    status, _, _ = request("/qq/status")
    check("状态接口未鉴权拒绝", status == 403)
    status, _, _ = request("/qq/action", {"action": "refresh"})
    check("写操作未鉴权拒绝", status == 403 and fake.refresh_calls == 0)

    status, headers, page = request("/qq?" + token)
    check("QQ 页面与本地渲染资源", status == 200 and "QQ 通道" in page
          and "/assets/qq_qr.js" in page and "cdn" not in page.lower())
    check("页面无 NapCat token", NAPCAT_TOKEN not in page)
    for path in ("/", "/memory", "/content", "/qq"):
        status, _, view = request(path + "?" + token)
        nav = view.split("<nav>")[1].split("</nav>")[0]
        header = view.split('<header class="mobile-head">')[1].split("</header>")[0]
        for name, section in (("侧栏", nav), ("页头", header)):
            links = re.findall(r"<a\b[^>]*>", section)
            qq_links = [link for link in links if re.search(rf"""href=['"]/qq\?{re.escape(token)}['"]""", link)]
            check(f"{path} {name}直接进入鉴权 QQ 页", status == 200 and len(qq_links) == 1
                  and ("aria-current='page'" in qq_links[0]) == (path == "/qq"))
    check("浏览页面没有触发 QQ 操作", not fake.quick_calls and fake.refresh_calls == 0
          and getattr(fake, "restarts", 0) == 0)
    status, _, settings = request("/settings?" + token)
    check("设置中心具有 QQ 入口", status == 200 and "/qq?" in settings and "扫码登录" in settings)

    offline = Config()
    offline.db_path = cfg.db_path
    offline.napcat_managed = True
    offline.napcat_webui_token = ""
    admin.qq_channel = QQChannel(offline)
    status, _, raw = request("/qq/status?" + token)
    check("未配置时可查看 QQ 状态", status == 200 and json.loads(raw)["phase"] == "not_configured")
    admin.qq_channel = channel

    status, headers, raw = request("/qq/status?" + token)
    payload = json.loads(raw)
    check("登录状态返回当前二维码", status == 200 and payload["qrcode"] == QR
          and payload["phase"] == "waiting_qrcode")
    check("二维码响应禁止缓存与引用泄漏", headers.get("Cache-Control") == "no-store"
          and headers.get("Pragma") == "no-cache" and headers.get("Referrer-Policy") == "no-referrer")
    check("状态接口无 NapCat token 和完整账号", NAPCAT_TOKEN not in raw and "12345678" not in raw)

    status, _, raw = request("/qq/diagnostics?" + token)
    check("诊断彻底移除二维码和密钥", status == 200 and QR not in raw and NAPCAT_TOKEN not in raw
          and "qrcode" not in json.loads(raw))

    status, _, raw = request("/qq/action?" + token, {"action": "refresh"})
    check("刷新二维码操作", status == 200 and fake.refresh_calls == 1 and json.loads(raw)["qrcode"] == QR)
    account_id = json.loads(raw)["quick_accounts"][0]["id"]
    status, _, raw = request("/qq/action?" + token, {"action": "quick", "account": account_id, "remember": "1"})
    check("快速登录使用服务端账号映射", status == 200 and fake.quick_calls == ["12345678"])
    status, _, raw = request("/qq/action?" + token, {"action": "cancel"})
    check("取消后不再返回二维码", status == 200 and "qrcode" not in json.loads(raw))

    fake.status["loginPhase"] = "reconnecting"
    fake.status["qrcodeurl"] = ""
    request("/qq/status?" + token)
    status, _, raw = request("/qq/action?" + token, {"action": "refresh"})
    check("重连刷新返回 409", status == 409 and json.loads(raw)["code"] == "reconnecting")
    check("冲突错误无敏感响应", QR not in raw and NAPCAT_TOKEN not in raw)
    status, _, raw = request("/qq/action?" + token, {"action": "unknown"})
    check("非法操作返回 400", status == 400 and json.loads(raw)["code"] == "invalid_action")

    ok_all = True
    for name, ok, note in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {note}")
        ok_all = ok_all and ok
    print(f"\n{len(CHECKS)} 项检查｜SMOKE: {'PASS' if ok_all else 'FAIL'}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
