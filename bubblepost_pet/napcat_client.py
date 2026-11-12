"""NapCat WebUI HTTP 客户端。

只依赖标准库。原始 WebUI token 仅用于在服务端生成登录哈希；签名凭据只保存在
内存中。异常文案经过脱敏，调用方可以安全地记录或返回管理面板。
"""
from __future__ import annotations

import hashlib
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable


_URL_RE = re.compile(r"https?://[^\s,;，；]+", re.I)
_SECRET_RE = re.compile(r"(?i)(bearer\s+|token[\"'\s:=]+)[A-Za-z0-9+/_.=-]+")
_LONG_SECRET_RE = re.compile(r"\b[A-Za-z0-9+/_-]{48,}={0,2}\b")


def safe_napcat_message(value: Any, fallback: str = "NapCat 操作失败") -> str:
    """将上游错误转换为不含 URL、凭据和长票据的短文案。"""
    text = str(value or "").strip()
    known = {
        "QQ Is Logined": "QQ 已登录",
        "QRCode Get Error": "二维码尚未生成，请稍后重试或手动刷新",
        "uin is empty": "QQ 账号为空",
        "Unauthorized": "NapCat 管理凭据已失效",
        "Authorization Failed": "NapCat 管理凭据已失效",
        "login rate limit": "NapCat 登录请求过于频繁，请稍后重试",
    }
    text = known.get(text, text)
    text = _URL_RE.sub("<已隐藏链接>", text)
    text = _SECRET_RE.sub(r"\1<已隐藏>", text)
    text = _LONG_SECRET_RE.sub("<已隐藏票据>", text)
    text = text.replace("\x00", "").replace("\r", " ").replace("\n", " ").strip()
    return (text or fallback)[:240]


class NapCatError(RuntimeError):
    """可安全展示与记录的 NapCat 客户端错误。"""

    def __init__(self, message: str, *, operation: str = "") -> None:
        super().__init__(safe_napcat_message(message))
        self.operation = operation


class NapCatUnavailable(NapCatError):
    """进程未启动、网络不可达或请求超时。"""


class NapCatAuthenticationError(NapCatError):
    """WebUI token 错误或签名凭据失效。"""


class NapCatProtocolError(NapCatError):
    """上游返回了不符合契约的响应。"""


class NapCatAPIError(NapCatError):
    """NapCat 已响应，但业务操作失败。"""


class NapCatClient:
    """NapCat `/api` 的同步客户端； async 调用方应使用 `asyncio.to_thread`。"""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 8.0,
        credential_ttl: float = 3300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        parsed = urllib.parse.urlparse((base_url or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("NAPCAT_WEBUI_URL 必须是有效的 HTTP/HTTPS 地址")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("NAPCAT_WEBUI_URL 不得包含用户信息、查询参数或片段")
        if not token:
            raise ValueError("未配置 NapCat WebUI token")
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout = max(1.0, float(timeout))
        self.credential_ttl = min(3300.0, max(60.0, float(credential_ttl)))
        self._clock = clock
        self._credential = ""
        self._credential_at = 0.0
        self._auth_lock = threading.Lock()

    @staticmethod
    def password_hash(token: str) -> str:
        """与 NapCat `AuthHelper.generatePasswordHash` 完全一致。"""
        return hashlib.sha256((token + ".napcat").encode("utf-8")).hexdigest()

    def invalidate_credential(self) -> None:
        with self._auth_lock:
            self._credential = ""
            self._credential_at = 0.0

    def _authenticate(self, *, force: bool = False) -> str:
        with self._auth_lock:
            now = self._clock()
            if not force and self._credential and now - self._credential_at < self.credential_ttl:
                return self._credential
            result = self._raw_request("/auth/login", {"hash": self.password_hash(self._token)})
            if result.get("code") not in (0, "0"):
                raise NapCatAuthenticationError(
                    safe_napcat_message(result.get("message"), "NapCat WebUI token 无效")
                )
            data = result.get("data")
            credential = data.get("Credential") if isinstance(data, dict) else None
            if not isinstance(credential, str) or not credential:
                if isinstance(data, dict) and data.get("require2FA"):
                    raise NapCatAuthenticationError("NapCat 已启用 2FA，托管客户端无法自动登录")
                raise NapCatProtocolError("NapCat 登录响应缺少签名凭据")
            self._credential = credential
            self._credential_at = now
            return credential

    def _raw_request(
        self,
        path: str,
        payload: dict[str, Any] | None,
        *,
        credential: str = "",
    ) -> dict[str, Any]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if credential:
            headers["Authorization"] = f"Bearer {credential}"
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + "/api" + path,
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read(1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise NapCatAuthenticationError("NapCat 管理鉴权被拒绝") from None
            raise NapCatUnavailable(f"NapCat HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError) as exc:
            reason = getattr(exc, "reason", None)
            detail = "连接超时" if isinstance(reason, (TimeoutError, socket.timeout)) else "服务不可达"
            raise NapCatUnavailable(f"NapCat {detail}") from None
        if len(raw) > 1024 * 1024:
            raise NapCatProtocolError("NapCat 响应超过 1 MiB 限制")
        try:
            result = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise NapCatProtocolError("NapCat 返回了无效 JSON") from None
        if not isinstance(result, dict) or "code" not in result:
            raise NapCatProtocolError("NapCat 响应缺少 code 字段")
        return result

    def _request(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        operation = path.rsplit("/", 1)[-1]
        self._authenticate()
        for retried in (False, True):
            # 在锁外执行网络请求，避免慢响应阻塞其他线程的凭据刷新。
            try:
                result = self._call_authenticated(path, payload)
            except NapCatAuthenticationError:
                if retried:
                    raise
                self.invalidate_credential()
                self._authenticate(force=True)
                continue
            code = result.get("code")
            if code in (0, "0"):
                return result.get("data")
            message = safe_napcat_message(result.get("message"), "NapCat 业务操作失败")
            if message in ("NapCat 管理凭据已失效", "Unauthorized") and not retried:
                self.invalidate_credential()
                self._authenticate(force=True)
                continue
            raise NapCatAPIError(message, operation=operation)
        raise NapCatAuthenticationError("NapCat 管理鉴权刷新失败", operation=operation)

    def _call_authenticated(self, path: str, payload: dict[str, Any] | None) -> dict[str, Any]:
        with self._auth_lock:
            credential = self._credential
        return self._raw_request(path, payload, credential=credential)

    def _data_dict(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = self._request(path, payload)
        if not isinstance(data, dict):
            raise NapCatProtocolError(f"{path.rsplit('/', 1)[-1]} 返回数据不是对象")
        return data

    def check_login_status(self) -> dict[str, Any]:
        return self._data_dict("/QQLogin/CheckLoginStatus")

    def get_qrcode(self) -> str:
        data = self._data_dict("/QQLogin/GetQQLoginQrcode")
        value = data.get("qrcode")
        if not isinstance(value, str) or not value.strip():
            raise NapCatProtocolError("二维码响应缺少 qrcode")
        return value.strip()

    def refresh_qrcode(self) -> dict[str, Any]:
        data = self._data_dict("/QQLogin/RefreshQRcode")
        return {
            "qrcode": str(data.get("qrcodeurl") or "").strip(),
            "restarting": bool(data.get("restarting")),
        }

    def quick_login(self, uin: str) -> None:
        self._request("/QQLogin/SetQuickLogin", {"uin": str(uin)})

    def quick_login_list(self) -> list[dict[str, Any]]:
        data = self._request("/QQLogin/GetQuickLoginListNew")
        if data is None:
            return []
        if not isinstance(data, list):
            raise NapCatProtocolError("快速登录列表不是数组")
        return [item for item in data if isinstance(item, dict)]

    def login_info(self) -> dict[str, Any]:
        return self._data_dict("/QQLogin/GetQQLoginInfo")

    def auto_login_account(self) -> str:
        data = self._request("/QQLogin/GetQuickLoginQQ")
        return str(data or "").strip()

    def set_auto_login_account(self, uin: str) -> None:
        self._request("/QQLogin/SetQuickLoginQQ", {"uin": str(uin)})

    def restart(self) -> None:
        self._request("/QQLogin/RestartNapCat")

    def new_device_qrcode(self, uin: str, jump_url: str) -> dict[str, Any]:
        """服务端转发官方验证参数；返回值仍须由调用方按字段白名单处理。"""
        return self._data_dict(
            "/QQLogin/GetNewDeviceQRCode", {"uin": str(uin), "jumpUrl": jump_url}
        )

    def poll_new_device_qrcode(self, uin: str, bytes_token: str) -> dict[str, Any]:
        return self._data_dict(
            "/QQLogin/PollNewDeviceQR", {"uin": str(uin), "bytesToken": bytes_token}
        )
