"""站点授权状态机、加密凭据与授权会话管理。

核心模块不直接导入 Playwright 或 cryptography；只有真正开始浏览器授权、
读写凭据时才加载可选依赖。二维码、登录截图和键盘输入均不写入数据库或日志。
"""
from __future__ import annotations

import importlib.util
import ipaddress
import json
import os
import re
import secrets
import stat
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable

from .content import ContentError, _resolve_public_url
from .store import Store


ACTIVE_SESSION_STATUSES = ("pending", "waiting_for_scan", "waiting_for_user", "manual_verification_required")
BLOCKED_CONTENT_STATUSES = ("auth_required", "manual_verification_required")
TERMINAL_SESSION_STATUSES = ("authorized", "expired", "cancelled", "failed")


class AuthError(RuntimeError):
    """可安全展示给授权用户的错误，不包含凭据或页面正文。"""


@dataclass(frozen=True)
class AuthProvider:
    provider_id: str
    label: str
    platform: str
    domains: tuple[str, ...]
    cookie_domains: tuple[str, ...]
    login_url: str
    document_domains: tuple[str, ...]
    resource_domains: tuple[str, ...]
    success_cookies: tuple[str, ...]

    def matches_url(self, url: str) -> bool:
        host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
        return any(host == d or host.endswith("." + d) for d in self.domains)

    def allows_browser_url(self, url: str, is_document: bool) -> bool:
        try:
            parsed = urllib.parse.urlsplit(url)
            host = (parsed.hostname or "").lower().rstrip(".")
            if parsed.scheme != "https" or not host or parsed.username or parsed.password:
                return False
            if parsed.port not in (None, 443):
                return False
            try:
                if not ipaddress.ip_address(host).is_global:
                    return False
            except ValueError:
                pass
            domains = self.document_domains if is_document else self.resource_domains
            if not any(host == d or host.endswith("." + d) for d in domains):
                return False
            # 除域名白名单外，解析后的所有地址也必须为公网，阻断私网重定向和 DNS 指向内网。
            _resolve_public_url(url)
            return True
        except (ValueError, UnicodeError, ContentError):
            return False


BILIBILI_PROVIDER = AuthProvider(
    provider_id="bilibili",
    label="哔哩哔哩",
    platform="bilibili",
    domains=("bilibili.com", "b23.tv"),
    cookie_domains=("bilibili.com",),
    login_url="https://passport.bilibili.com/login",
    document_domains=("passport.bilibili.com", "www.bilibili.com"),
    resource_domains=(
        "bilibili.com", "hdslb.com", "bilivideo.com", "biliapi.net",
        "geetest.com", "geevisit.com",
    ),
    success_cookies=("SESSDATA",),
)


class EncryptedCredentialStore:
    """AES-GCM 加密 Cookie；主密钥和密文使用不同文件，均不进入业务数据库。"""

    def __init__(self, root: str, key_file: str) -> None:
        self.root = root
        self.key_file = key_file
        self._lock = threading.RLock()
        self._key: bytes | None = None

    @staticmethod
    def _aesgcm(key: bytes) -> Any:
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except ImportError as exc:
            raise AuthError("缺少 cryptography，不能安全保存站点凭据") from exc
        return AESGCM(key)

    @staticmethod
    def _chmod(path: str, mode: int) -> None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass

    def _has_credentials(self) -> bool:
        try:
            return any(name.endswith(".bin") for name in os.listdir(self.root))
        except FileNotFoundError:
            return False

    def _load_key(self) -> bytes:
        with self._lock:
            if self._key is not None:
                return self._key
            parent = os.path.dirname(os.path.abspath(self.key_file))
            # 主密钥丢失而凭据仍在时拒绝另起新密钥；否则旧 Cookie 会被静默判为无法解密。
            if not os.path.exists(self.key_file) and self._has_credentials():
                raise AuthError("站点授权主密钥缺失但已有加密凭据，未生成替代密钥，原密文已保留")
            os.makedirs(parent, mode=0o700, exist_ok=True)
            try:
                fd = os.open(self.key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                with open(self.key_file, "rb") as f:
                    key = f.read()
            else:
                key = secrets.token_bytes(32)
                with os.fdopen(fd, "wb") as f:
                    f.write(key)
                self._chmod(self.key_file, 0o600)
            self._chmod(self.key_file, 0o600)
            if os.name == "posix" and stat.S_IMODE(os.stat(self.key_file).st_mode) & 0o077:
                raise AuthError("站点授权主密钥权限必须为 0600")
            if len(key) != 32:
                raise AuthError("站点授权主密钥格式无效")
            self._key = key
            return key

    @staticmethod
    def _validate_id(credential_id: str) -> str:
        if not re.fullmatch(r"[a-f0-9]{48}", credential_id or ""):
            raise AuthError("站点凭据引用无效")
        return credential_id

    def save(self, payload: dict[str, Any]) -> str:
        key = self._load_key()
        credential_id = secrets.token_hex(24)
        nonce = secrets.token_bytes(12)
        plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        encrypted = nonce + self._aesgcm(key).encrypt(nonce, plaintext, b"bubblepost-content-auth-v1")
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        self._chmod(self.root, 0o700)
        path = os.path.join(self.root, credential_id + ".bin")
        tmp_path = ""
        try:
            with tempfile.NamedTemporaryFile(prefix=".credential-", dir=self.root, delete=False) as tmp:
                tmp_path = tmp.name
                tmp.write(encrypted)
                tmp.flush()
                os.fsync(tmp.fileno())
            self._chmod(tmp_path, 0o600)
            os.replace(tmp_path, path)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)
        return credential_id

    def load(self, credential_id: str) -> dict[str, Any]:
        path = os.path.join(self.root, self._validate_id(credential_id) + ".bin")
        try:
            with open(path, "rb") as f:
                encrypted = f.read()
            if len(encrypted) <= 12:
                raise AuthError("站点凭据内容无效")
            plaintext = self._aesgcm(self._load_key()).decrypt(
                encrypted[:12], encrypted[12:], b"bubblepost-content-auth-v1"
            )
            payload = json.loads(plaintext.decode("utf-8"))
        except AuthError:
            raise
        except Exception as exc:
            raise AuthError("站点凭据无法解密或已损坏") from exc
        if not isinstance(payload, dict):
            raise AuthError("站点凭据格式无效")
        return payload

    def delete(self, credential_id: str) -> None:
        if not credential_id:
            return
        path = os.path.join(self.root, self._validate_id(credential_id) + ".bin")
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


class AuthStore:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.db = store.db
        self._lock = store._lock

    @staticmethod
    def _row(row: Any) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def recover(self) -> None:
        """进程退出后浏览器已不存在，未完成会话不能伪装成仍可操作。"""
        with self._lock, self.db:
            now = time.time()
            self.db.execute(
                "UPDATE content_auth_session SET status='failed',updated_at=?,"
                "last_error='程序重启，授权浏览器已关闭，请重新发起授权' "
                "WHERE status IN ('pending','waiting_for_scan','waiting_for_user','manual_verification_required')",
                (now,),
            )
            self.db.execute(
                "UPDATE content_auth_account SET status='unauthorized',updated_at=?,"
                "last_error='程序重启，请重新发起授权' "
                "WHERE status IN ('pending','manual_verification_required') AND credential_id=''",
                (now,),
            )

    def ensure_account(self, provider: AuthProvider) -> dict[str, Any]:
        now = time.time()
        with self._lock, self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO content_auth_account(provider,platform,domain_scope,created_at,updated_at) "
                "VALUES(?,?,?,?,?)",
                (provider.provider_id, provider.platform, ",".join(provider.domains), now, now),
            )
            self.db.execute(
                "UPDATE content_auth_account SET platform=?,domain_scope=? WHERE provider=?",
                (provider.platform, ",".join(provider.domains), provider.provider_id),
            )
            row = self.db.execute(
                "SELECT * FROM content_auth_account WHERE provider=?", (provider.provider_id,)
            ).fetchone()
        return dict(row)

    def expire_accounts(self) -> None:
        now = time.time()
        with self._lock, self.db:
            self.db.execute(
                "UPDATE content_auth_account SET status='expired',updated_at=?,"
                "last_error='站点会话已过期，请重新授权' "
                "WHERE status='authorized' AND expires_at>0 AND expires_at<=?",
                (now, now),
            )

    def account(self, provider_id: str) -> dict[str, Any] | None:
        self.expire_accounts()
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM content_auth_account WHERE provider=?", (provider_id,)
            ).fetchone()
        return self._row(row)

    def accounts(self) -> list[dict[str, Any]]:
        self.expire_accounts()
        with self._lock:
            rows = self.db.execute("SELECT * FROM content_auth_account ORDER BY provider").fetchall()
        return [dict(r) for r in rows]

    def latest_session(self, account_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM content_auth_session WHERE account_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
                (account_id,),
            ).fetchone()
        return self._row(row)

    def session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM content_auth_session WHERE id=?", (session_id,)
            ).fetchone()
        return self._row(row)

    def active_for_account(self, account_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM content_auth_session WHERE account_id=? AND status IN "
                "('pending','waiting_for_scan','waiting_for_user','manual_verification_required') "
                "ORDER BY created_at DESC,rowid DESC LIMIT 1",
                (account_id,),
            ).fetchone()
        return self._row(row)

    def create_session(self, account_id: int, provider: AuthProvider, ttl: int) -> dict[str, Any]:
        now = time.time()
        session_id = secrets.token_urlsafe(24)
        with self._lock, self.db:
            if self.active_for_account(account_id) is not None:
                raise AuthError("这个站点已有进行中的授权流程")
            self.db.execute(
                "INSERT INTO content_auth_session(id,account_id,provider,status,auth_url,created_at,updated_at,expires_at) "
                "VALUES(?,?,?,'pending',?,?,?,?)",
                (session_id, account_id, provider.provider_id, provider.login_url, now, now, now + max(60, ttl)),
            )
            row = self.db.execute(
                "SELECT * FROM content_auth_session WHERE id=?", (session_id,)
            ).fetchone()
        return dict(row)

    def update_session(self, session_id: str, status: str, error: str = "") -> bool:
        with self._lock, self.db:
            cur = self.db.execute(
                "UPDATE content_auth_session SET status=?,updated_at=?,last_error=? WHERE id=? "
                "AND status NOT IN ('authorized','expired','cancelled','failed')",
                (status, time.time(), error[:240], session_id),
            )
            return cur.rowcount == 1

    def update_account(self, account_id: int, status: str, *, credential_id: str | None = None,
                       expires_at: float | None = None, error: str = "") -> None:
        assignments = ["status=?", "updated_at=?", "last_error=?"]
        params: list[Any] = [status, time.time(), error[:240]]
        if credential_id is not None:
            assignments.append("credential_id=?")
            params.append(credential_id)
        if expires_at is not None:
            assignments.append("expires_at=?")
            params.append(expires_at)
        params.append(account_id)
        with self._lock, self.db:
            self.db.execute(
                f"UPDATE content_auth_account SET {','.join(assignments)} WHERE id=?", params
            )

    def expire_credential(self, account_id: int, expected_credential_id: str, error: str) -> bool:
        """只有当前仍是读取时的那一代凭据，才允许旧请求把它标记为过期。"""
        with self._lock, self.db:
            cur = self.db.execute(
                "UPDATE content_auth_account SET status='expired',updated_at=?,last_error=? "
                "WHERE id=? AND credential_id=? AND status='authorized'",
                (time.time(), error[:240], account_id, expected_credential_id),
            )
            return cur.rowcount == 1

    def note_access_error(self, account_id: int, code: str, error: str,
                          expected_credential_id: str) -> bool:
        status = code if code == "manual_verification_required" else (
            "expired" if expected_credential_id else "unauthorized"
        )
        with self._lock, self.db:
            cur = self.db.execute(
                "UPDATE content_auth_account SET status=?,updated_at=?,last_error=? "
                "WHERE id=? AND credential_id=? AND status<>'revoked'",
                (status, time.time(), error[:240], account_id, expected_credential_id),
            )
            return cur.rowcount == 1

    def set_session_status(self, session_id: str, status: str, error: str = "") -> bool:
        """会话和账户在同一个临界区更新，终态不能被 Worker 的旧回调覆盖。"""
        with self._lock, self.db:
            session = self.db.execute(
                "SELECT * FROM content_auth_session WHERE id=?", (session_id,)
            ).fetchone()
            if session is None or session["status"] in TERMINAL_SESSION_STATUSES:
                return False
            now = time.time()
            self.db.execute(
                "UPDATE content_auth_session SET status=?,updated_at=?,last_error=? WHERE id=?",
                (status, now, error[:240], session_id),
            )
            account = self.db.execute(
                "SELECT * FROM content_auth_account WHERE id=?", (session["account_id"],)
            ).fetchone()
            if account is not None:
                new_status = ""
                if status == "manual_verification_required":
                    new_status = status
                elif status in ("expired", "failed") and not account["credential_id"]:
                    new_status = "failed" if status == "failed" else "unauthorized"
                if new_status:
                    self.db.execute(
                        "UPDATE content_auth_account SET status=?,updated_at=?,last_error=? WHERE id=?",
                        (new_status, now, error[:240], account["id"]),
                    )
            return True

    def cancel_session(self, session_id: str, expired: bool = False) -> bool:
        with self._lock, self.db:
            session = self.db.execute(
                "SELECT * FROM content_auth_session WHERE id=?", (session_id,)
            ).fetchone()
            if session is None or session["status"] not in ACTIVE_SESSION_STATUSES:
                return False
            now = time.time()
            status = "expired" if expired else "cancelled"
            error = "授权已超时" if expired else "用户取消授权"
            self.db.execute(
                "UPDATE content_auth_session SET status=?,updated_at=?,last_error=? WHERE id=? "
                "AND status IN ('pending','waiting_for_scan','waiting_for_user','manual_verification_required')",
                (status, now, error, session_id),
            )
            self.db.execute(
                "UPDATE content_auth_account SET status='unauthorized',updated_at=?,last_error=? "
                "WHERE id=? AND credential_id=''",
                (now, error, session["account_id"]),
            )
            return True

    def revoke_account(self, provider_id: str) -> str:
        with self._lock, self.db:
            account = self.db.execute(
                "SELECT * FROM content_auth_account WHERE provider=?", (provider_id,)
            ).fetchone()
            if account is None:
                return ""
            self.db.execute(
                "UPDATE content_auth_account SET status='revoked',credential_id='',expires_at=0,"
                "updated_at=?,last_error='授权已撤销' WHERE id=?",
                (time.time(), account["id"]),
            )
            return str(account["credential_id"] or "")

    def complete_session(self, session_id: str, credential_id: str, expires_at: float,
                         content_db: Any) -> dict[str, Any] | None:
        """授权成功、凭据引用与原任务恢复原子生效；取消/撤销先发生则拒绝旧成功回调。"""
        with self._lock, self.db:
            session = self.db.execute(
                "SELECT * FROM content_auth_session WHERE id=?", (session_id,)
            ).fetchone()
            if session is None or session["status"] not in ACTIVE_SESSION_STATUSES:
                return None
            if float(session["expires_at"]) <= time.time():
                now = time.time()
                self.db.execute(
                    "UPDATE content_auth_session SET status='expired',updated_at=?,last_error='授权已超时' WHERE id=?",
                    (now, session_id),
                )
                self.db.execute(
                    "UPDATE content_auth_account SET status='unauthorized',updated_at=?,last_error='授权已超时' "
                    "WHERE id=? AND credential_id=''",
                    (now, session["account_id"]),
                )
                return None
            account = self.db.execute(
                "SELECT * FROM content_auth_account WHERE id=? AND provider=?",
                (session["account_id"], session["provider"]),
            ).fetchone()
            if account is None:
                return None
            now = time.time()
            self.db.execute(
                "UPDATE content_auth_account SET status='authorized',credential_id=?,expires_at=?,"
                "last_authorized_at=?,last_verified_at=?,updated_at=?,last_error='' WHERE id=?",
                (credential_id, expires_at, now, now, now, account["id"]),
            )
            self.db.execute(
                "UPDATE content_auth_session SET status='authorized',updated_at=?,last_error='' WHERE id=? "
                "AND status IN ('pending','waiting_for_scan','waiting_for_user','manual_verification_required')",
                (now, session_id),
            )
            provider = self.db.execute(
                "SELECT platform FROM content_auth_account WHERE id=?", (account["id"],)
            ).fetchone()
            content_db.resume_auth_blocked(str(provider["platform"] or "web"))
            return {"old_credential": str(account["credential_id"] or "")}


class ContentAuthService:
    def __init__(self, cfg: Any, store: Store, content_db: Any) -> None:
        self.cfg = cfg
        self.store = store
        self.content_db = content_db
        self.db = AuthStore(store)
        self.db.recover()
        base = os.path.dirname(os.path.abspath(cfg.db_path)) or "."
        key_file = (getattr(cfg, "content_auth_key_file", "") or os.path.join(base, "content-auth-master.key"))
        self.secrets = EncryptedCredentialStore(os.path.join(base, "content-auth"), key_file)
        self.providers = {BILIBILI_PROVIDER.provider_id: BILIBILI_PROVIDER}
        self.worker_factory: Callable[..., Any] | None = None
        self._workers: dict[str, Any] = {}
        self._screens: dict[str, bytes] = {}
        self._lock = threading.RLock()
        self._request_state = threading.local()

    def begin_request(self) -> None:
        self._request_state.active = True
        self._request_state.credentials = {}

    def _remember_request_credential(self, provider_id: str, credential_id: str) -> None:
        credentials = getattr(self._request_state, "credentials", None)
        if credentials is None:
            credentials = {}
            self._request_state.credentials = credentials
        credentials[provider_id] = credential_id

    def provider_for_url(self, url: str) -> AuthProvider | None:
        for provider in self.providers.values():
            if provider.matches_url(url):
                return provider
        return None

    def availability(self) -> tuple[bool, str]:
        if not getattr(self.cfg, "content_auth_enabled", False):
            return False, "站点授权未启用：请设置 CONTENT_AUTH_ENABLED=true 后重启"
        missing = [name for name in ("playwright", "cryptography") if importlib.util.find_spec(name) is None]
        if missing:
            return False, "缺少可选依赖：" + "、".join(missing)
        return True, ""

    def accounts(self) -> list[dict[str, Any]]:
        saved = {row["provider"]: row for row in self.db.accounts()}
        result = []
        for provider_id, provider in self.providers.items():
            row = saved.get(provider_id) or {
                "id": 0, "provider": provider_id, "platform": provider.platform,
                "domain_scope": ",".join(provider.domains), "status": "unauthorized",
                "credential_id": "", "expires_at": 0, "last_authorized_at": 0,
                "last_verified_at": 0, "last_error": "",
            }
            row = dict(row)
            row["label"] = provider.label
            row["latest_session"] = self.db.latest_session(int(row["id"])) if row["id"] else None
            result.append(row)
        return result

    def start(self, provider_id: str) -> dict[str, Any]:
        ok, reason = self.availability()
        if not ok:
            raise AuthError(reason)
        provider = self.providers.get(provider_id)
        if provider is None:
            raise AuthError("暂不支持这个站点的授权")
        account = self.db.ensure_account(provider)
        session = self.db.create_session(
            int(account["id"]), provider, int(getattr(self.cfg, "content_auth_session_seconds", 600))
        )
        if not account.get("credential_id"):
            self.db.update_account(int(account["id"]), "unauthorized", error="等待本人完成授权")
        try:
            if self.worker_factory is None:
                from .content_auth_browser import BrowserAuthWorker
                factory = BrowserAuthWorker
            else:
                factory = self.worker_factory
            worker = factory(self, session, provider)
            with self._lock:
                self._workers[session["id"]] = worker
            worker.start()
        except Exception as exc:
            with self._lock:
                self._workers.pop(session["id"], None)
            self.db.set_session_status(session["id"], "failed", "授权浏览器启动失败")
            if isinstance(exc, AuthError):
                raise
            raise AuthError(f"授权浏览器启动失败：{type(exc).__name__}") from exc
        return session

    def session(self, session_id: str) -> dict[str, Any] | None:
        session = self.db.session(session_id)
        if session and session["status"] in ACTIVE_SESSION_STATUSES and float(session["expires_at"]) <= time.time():
            self.cancel(session_id, expired=True)
            session = self.db.session(session_id)
        return session

    def screenshot(self, session_id: str) -> bytes:
        session = self.session(session_id)
        if session is None or session["status"] not in ACTIVE_SESSION_STATUSES:
            return b""
        with self._lock:
            current = self.db.session(session_id)
            if current is None or current["status"] not in ACTIVE_SESSION_STATUSES:
                return b""
            return self._screens.get(session_id, b"")

    def action(self, session_id: str, action: str, values: dict[str, Any]) -> None:
        session = self.session(session_id)
        if session is None or session["status"] not in ACTIVE_SESSION_STATUSES:
            raise AuthError("授权会话已结束，请重新发起")
        with self._lock:
            worker = self._workers.get(session_id)
        if worker is None:
            raise AuthError("授权浏览器已关闭，请重新发起")
        worker.action(action, values)

    def cancel(self, session_id: str, expired: bool = False) -> None:
        session = self.db.session(session_id)
        if session is None:
            return
        with self._lock:
            worker = self._workers.pop(session_id, None)
            if worker is not None:
                worker.cancel()
            self._screens.pop(session_id, None)
            self.db.cancel_session(session_id, expired=expired)

    def revoke(self, provider_id: str) -> None:
        account = self.db.account(provider_id)
        if account is None:
            return
        active = self.db.active_for_account(int(account["id"]))
        if active:
            self.cancel(active["id"])
        credential_id = self.db.revoke_account(provider_id)
        if credential_id:
            self.secrets.delete(credential_id)

    def note_access_error(self, url: str, code: str, message: str) -> None:
        provider = self.provider_for_url(url)
        if provider is None or code not in BLOCKED_CONTENT_STATUSES:
            return
        account = self.db.ensure_account(provider)
        if getattr(self._request_state, "active", False):
            expected_credential = str(
                getattr(self._request_state, "credentials", {}).get(provider.provider_id, "") or ""
            )
        else:
            expected_credential = str(account.get("credential_id") or "")
        self.db.note_access_error(
            int(account["id"]), code, message, expected_credential,
        )

    def session_status(self, session_id: str, status: str, error: str = "") -> None:
        changed = self.db.set_session_status(session_id, status, error)
        if changed and status in TERMINAL_SESSION_STATUSES:
            with self._lock:
                self._workers.pop(session_id, None)
                self._screens.pop(session_id, None)

    def session_screenshot(self, session_id: str, data: bytes) -> None:
        with self._lock:
            session = self.db.session(session_id)
            if session is None or session["status"] not in ACTIVE_SESSION_STATUSES:
                return
            self._screens[session_id] = bytes(data)

    def session_succeeded(self, session_id: str, cookies: list[dict[str, Any]]) -> None:
        session = self.db.session(session_id)
        if session is None or session["status"] not in ACTIVE_SESSION_STATUSES:
            return
        provider = self.providers[session["provider"]]
        self.db.ensure_account(provider)
        expires = [
            float(c.get("expires") or 0) for c in cookies
            if str(c.get("name") or "") in provider.success_cookies and float(c.get("expires") or 0) > 0
        ]
        payload = {"version": 1, "provider": provider.provider_id, "saved_at": time.time(), "cookies": cookies}
        credential_id = self.secrets.save(payload)
        try:
            completed = self.db.complete_session(
                session_id, credential_id, max(expires) if expires else 0, self.content_db,
            )
        except Exception:
            self.secrets.delete(credential_id)
            raise
        if completed is None:
            self.secrets.delete(credential_id)
            with self._lock:
                self._workers.pop(session_id, None)
                self._screens.pop(session_id, None)
            return
        old_credential = str(completed.get("old_credential") or "")
        if old_credential and old_credential != credential_id:
            self.secrets.delete(old_credential)
        with self._lock:
            self._workers.pop(session_id, None)
            self._screens.pop(session_id, None)

    @staticmethod
    def _cookie_matches(cookie: dict[str, Any], url: str) -> bool:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        raw_domain = str(cookie.get("domain") or "").lower().rstrip(".")
        domain = raw_domain.lstrip(".")
        if not domain or not (host == domain or (raw_domain.startswith(".") and host.endswith("." + domain))):
            return False
        if cookie.get("secure") and parsed.scheme != "https":
            return False
        path = str(cookie.get("path") or "/")
        request_path = parsed.path or "/"
        if not request_path.startswith(path if path.endswith("/") else path + "/") and request_path != path:
            return False
        expires = float(cookie.get("expires") or 0)
        return expires <= 0 or expires > time.time()

    def headers_for(self, url: str, expected_credential: str = "") -> dict[str, str]:
        provider = self.provider_for_url(url)
        if provider is None:
            return {}
        if not getattr(self.cfg, "content_auth_enabled", False):
            self._remember_request_credential(provider.provider_id, "")
            return {}
        account = self.db.account(provider.provider_id)
        if account is None:
            self._remember_request_credential(provider.provider_id, "")
            return {}
        credential_id = str(account.get("credential_id") or "")
        if expected_credential and credential_id != expected_credential:
            raise ContentError("本次阅读所用的站点授权已经变更", "auth_required")
        self._remember_request_credential(
            provider.provider_id, credential_id if account.get("status") == "authorized" else "",
        )
        if account.get("status") != "authorized" or not credential_id:
            return {}
        expires_at = float(account.get("expires_at") or 0)
        if 0 < expires_at <= time.time():
            self.db.expire_credential(
                int(account["id"]), credential_id, "站点会话已过期，请重新授权",
            )
            return {}
        try:
            payload = self.secrets.load(credential_id)
        except AuthError:
            # 旧凭据消失不能让重新授权的新凭据或撤销状态被覆盖。
            self.db.expire_credential(
                int(account["id"]), credential_id, "凭据无法读取，请重新授权",
            )
            return {}
        pairs = []
        for cookie in payload.get("cookies") or []:
            if not isinstance(cookie, dict) or not self._cookie_matches(cookie, url):
                continue
            name, value = str(cookie.get("name") or ""), str(cookie.get("value") or "")
            if name and "\r" not in name + value and "\n" not in name + value and ";" not in name:
                pairs.append(f"{name}={value}")
        return {"Cookie": "; ".join(pairs)} if pairs else {}
