"""NapCat WebUI 客户端离线契约测试。"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bubblepost_pet.napcat_client import (  # noqa: E402
    NapCatAPIError,
    NapCatAuthenticationError,
    NapCatClient,
    NapCatProtocolError,
    NapCatUnavailable,
)

CHECKS: list[tuple[str, bool, str]] = []
TOKEN = "server-only-token-7391"
QR = "https://qrcode.example.invalid/login?ticket=very-secret"


def check(name: str, ok: bool, note: str = "") -> None:
    CHECKS.append((name, bool(ok), note))


class MockNapCat:
    def __init__(self) -> None:
        self.logins = 0
        self.unauthorized_once = True
        self.requests: list[tuple[str, dict, str]] = []
        self.quick_uin = ""
        self.auto_uin = "12345678"
        self.restarts = 0

    def response(self, path: str, body: dict, authorization: str) -> dict:
        if path == "/api/auth/login":
            self.logins += 1
            expected = hashlib.sha256((TOKEN + ".napcat").encode()).hexdigest()
            if body.get("hash") != expected:
                return {"code": 1, "message": "token is invalid"}
            return {"code": 0, "message": "success", "data": {"Credential": f"credential-{self.logins}"}}
        self.requests.append((path, body, authorization))
        if path == "/api/QQLogin/CheckLoginStatus" and self.unauthorized_once:
            self.unauthorized_once = False
            return {"code": 1, "message": "Unauthorized"}
        if not authorization.startswith("Bearer credential-"):
            return {"code": 1, "message": "Unauthorized"}
        routes = {
            "/api/QQLogin/CheckLoginStatus": {
                "isLogin": False, "isOffline": False, "loginPhase": "waiting_qrcode",
                "qrLoginAccepted": False, "coreReady": False, "qrcodeurl": QR, "loginError": "",
            },
            "/api/QQLogin/GetQQLoginQrcode": {"qrcode": QR},
            "/api/QQLogin/RefreshQRcode": {"qrcodeurl": QR},
            "/api/QQLogin/GetQuickLoginListNew": [
                {"uin": "12345678", "nickName": "测试鱼", "isQuickLogin": True}
            ],
            "/api/QQLogin/GetQuickLoginQQ": self.auto_uin,
            "/api/QQLogin/GetQQLoginInfo": {"uin": "12345678", "nick": "测试鱼", "online": True},
            "/api/QQLogin/GetNewDeviceQRCode": {"str_url": "https://accounts.qq.com/verify", "bytes_token": "token"},
            "/api/QQLogin/PollNewDeviceQR": {"uint32_guarantee_status": 3},
        }
        if path == "/api/QQLogin/SetQuickLogin":
            self.quick_uin = str(body.get("uin") or "")
            return {"code": 0, "data": None}
        if path == "/api/QQLogin/SetQuickLoginQQ":
            self.auto_uin = str(body.get("uin") or "")
            return {"code": 0, "data": None}
        if path == "/api/QQLogin/RestartNapCat":
            self.restarts += 1
            return {"code": 0, "data": {"message": "Restart initiated"}}
        if path == "/api/QQLogin/RefreshQRcode" and body.get("invalid"):
            return {"code": 1, "message": "bad"}
        data = routes.get(path)
        if data is None:
            return {"code": 1, "message": "unknown route"}
        return {"code": 0, "message": "success", "data": data}


def main() -> int:
    mock = MockNapCat()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except json.JSONDecodeError:
                body = {}
            result = mock.response(self.path, body, self.headers.get("Authorization", ""))
            raw = json.dumps(result).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    now = [100.0]
    client = NapCatClient(
        f"http://127.0.0.1:{server.server_port}", TOKEN,
        timeout=2, clock=lambda: now[0],
    )
    try:
        status = client.check_login_status()
        check("凭据失效后自动重新登录", mock.logins == 2 and status["loginPhase"] == "waiting_qrcode")
        check("鉴权头使用签名凭据", all(auth.startswith("Bearer credential-") for _, _, auth in mock.requests))
        check("请求不发送原始 token", all(TOKEN not in json.dumps(body) for _, body, _ in mock.requests))
        check("二维码契约", client.get_qrcode() == QR)
        check("刷新二维码契约", client.refresh_qrcode()["qrcode"] == QR)
        client.quick_login("12345678")
        client.set_auto_login_account("12345678")
        check("快速与自动登录参数", mock.quick_uin == "12345678" and client.auto_login_account() == "12345678")
        check("历史账号与当前账号", client.quick_login_list()[0]["uin"] == "12345678"
              and client.login_info()["nick"] == "测试鱼")
        client.restart()
        check("重启接口", mock.restarts == 1)
        check("新设备验证接口", client.new_device_qrcode("12345678", "https://accounts.qq.com/safe/verify?sig=x&uin-token=y")["str_url"] == "https://accounts.qq.com/verify")
        check("新设备轮询接口", client.poll_new_device_qrcode("12345678", "token")["uint32_guarantee_status"] == 3)
        before = mock.logins
        now[0] += 3301
        client.check_login_status()
        check("凭据到期主动刷新", mock.logins == before + 1)

        class ErrorClient(NapCatClient):
            def _call_authenticated(self, path, payload):
                return {"code": 1, "message": "failed https://example.invalid/?token=secret " + "A" * 60}

        error_client = ErrorClient(f"http://127.0.0.1:{server.server_port}", TOKEN)
        try:
            error_client.check_login_status()
            sanitized = False
            message = ""
        except NapCatAPIError as exc:
            message = str(exc)
            sanitized = "example.invalid" not in message and "A" * 60 not in message and TOKEN not in message
        check("业务错误分类与脱敏", sanitized, message)
        try:
            NapCatClient(f"http://127.0.0.1:{server.server_port}", "wrong-token").check_login_status()
            check("非法 WebUI token 错误分类", False)
        except NapCatAuthenticationError as exc:
            check("非法 WebUI token 错误分类", "wrong-token" not in str(exc))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    sock = socket.socket(); sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]; sock.close()
    unavailable = NapCatClient(f"http://127.0.0.1:{port}", TOKEN, timeout=0.2)
    try:
        unavailable.check_login_status()
        check("不可达错误分类", False)
    except NapCatUnavailable:
        check("不可达错误分类", True)

    class BadProtocolServer(ThreadingHTTPServer):
        pass

    def bad_handler() -> None:
        class BadHandler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass
            def do_POST(self) -> None:
                # 先读完请求，避免 Windows 在响应送达前因未读的请求体重置连接。
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                raw = b"not-json"
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        bad_server = BadProtocolServer(("127.0.0.1", 0), BadHandler)
        threading.Thread(target=bad_server.serve_forever, daemon=True).start()
        time.sleep(0.05)
        try:
            NapCatClient(f"http://127.0.0.1:{bad_server.server_port}", TOKEN).check_login_status()
            check("协议错误分类", False)
        except NapCatProtocolError:
            check("协议错误分类", True)
        finally:
            bad_server.shutdown(); bad_server.server_close()

    bad_handler()
    ok_all = True
    for name, ok, note in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {note}")
        ok_all = ok_all and ok
    print(f"\n{len(CHECKS)} 项检查｜SMOKE: {'PASS' if ok_all else 'FAIL'}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
