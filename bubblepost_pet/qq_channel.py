"""QQ 通道状态聚合、登录操作与限频自动恢复。

NapCat WebUI 与既有 OneBot 消息链路保持分离。本模块只编排登录状态，不改动消息
投递状态机，也不会把二维码、WebUI token 或签名凭据写入数据库和日志。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import threading
import time
import urllib.request
from concurrent.futures import Future
from functools import wraps
from typing import Any, Callable

from .config import Config
from .napcat_client import MANUAL_LOGIN_HINTS, NapCatAPIError, NapCatClient, NapCatError, login_intervention, safe_napcat_message


_PHASE_LABELS = {
    "disabled": "未启用 NapCat 托管",
    "not_configured": "通道未配置",
    "starting": "正在连接 NapCat",
    "generating_qrcode": "正在生成二维码",
    "waiting_qrcode": "等待扫描登录二维码",
    "awaiting_login": "未登录",
    "qrcode_scanned": "已扫码，等待手机 QQ 确认",
    "initializing": "登录确认成功，正在初始化",
    "ready": "QQ 已登录，等待上线",
    "online": "已上线",
    "offline": "QQ 已掉线",
    "reconnecting": "正在重连",
    "quick_login": "正在快速登录",
    "restarting": "正在重启 NapCat",
    "cancelled": "已取消本次登录",
    "error": "通道异常",
    "qrcode_expired": "登录二维码已过期",
    "verification_required": "等待本人完成安全验证",
    "login_limited": "QQ 登录受限",
    "quick_uncertain": "正在核对快速登录结果",
}


def mask_uin(value: Any) -> str:
    uin = str(value or "").strip()
    if not uin:
        return ""
    if len(uin) <= 4:
        return "*" * len(uin)
    if len(uin) <= 7:
        return uin[:1] + "*" * (len(uin) - 2) + uin[-1:]
    return uin[:2] + "*" * (len(uin) - 4) + uin[-2:]


def _account_id(uin: str) -> str:
    return "account-" + hashlib.sha256(uin.encode("ascii", "ignore")).hexdigest()[:16]


def _login_operation(method):
    """旧扫码/快速登录与 NI-7 使用同一操作互斥边界。"""
    @wraps(method)
    def run(self, *args, **kwargs):
        owner = threading.get_ident()
        with self._lock:
            if kwargs.get("automatic"):
                expected = kwargs.setdefault("expected_generation", self._generation)
                if self._manual_step or expected != self._generation:
                    return self.status()
            if self.password.busy() or self._legacy_busy not in (None, owner):
                if kwargs.get("automatic"):
                    return self.status()
                raise QQOperationError("已有登录操作，请等待或取消后再试", status=409, code="login_busy")
            previous = self._legacy_busy
            self._legacy_busy = owner
        try:
            return method(self, *args, **kwargs)
        except QQOperationError as exc:
            if kwargs.get("automatic") and exc.code == "stale_recovery":
                return self.status()
            raise
        finally:
            with self._lock:
                self._legacy_busy = previous
    return run


class QQOperationError(RuntimeError):
    """可返回面板的操作错误，不携带上游敏感响应。"""

    def __init__(self, message: str, *, status: int = 502, code: str = "napcat_error") -> None:
        super().__init__(safe_napcat_message(message))
        self.status = status
        self.code = code


class QQChannel:
    def __init__(
        self,
        cfg: Config,
        *,
        store=None,
        client: Any | None = None,
        onebot_probe: Callable[[], Any] | None = None,
        process_probe: Callable[[], bool] | None = None,
        process_starter: Callable[[], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.managed = bool(cfg.napcat_managed or client is not None)
        self.configured = self.managed and bool(cfg.napcat_webui_token or client is not None)
        self.client = client
        if self.client is None and self.configured:
            self.client = NapCatClient(
                cfg.napcat_webui_url,
                cfg.napcat_webui_token,
                timeout=cfg.napcat_request_timeout,
            )
        self.onebot_probe = onebot_probe or self._probe_onebot
        self.process_probe = process_probe or (self._detect_windows_process if os.name == "nt" and cfg.napcat_start_command else None)
        self.process_starter = process_starter
        self._clock = clock
        self._lock = threading.RLock()
        self._recovery_lock = threading.Lock()
        self._generation = 0
        self._phase = "starting" if self.configured else ("not_configured" if self.managed else "disabled")
        self._process = "unknown" if self.configured else "stopped"
        self._is_login = False
        self._is_offline = False
        self._core_ready = False
        self._qr_accepted = False
        self._napcat_phase = ""
        self._qrcode = ""
        self._suppress_qrcode = False
        self._last_error = ""
        self._last_action = ""
        self._action_started_at = 0.0
        self._manual_step = ""
        self._updated_at = 0.0
        self._last_poll_at = float("-inf")
        self._last_accounts_at = float("-inf")
        self._last_info_at = float("-inf")
        self._quick_accounts: list[dict[str, str]] = []
        self._auto_uin = cfg.napcat_auto_login_uin.strip()
        self._account: dict[str, str] = {}
        self._onebot: dict[str, Any] = {"state": "not_checked", "ok": False}
        self._offline_since: float | None = None
        self._restarts: list[float] = []
        self._process_starts: list[float] = []
        self._pending_quick_uin = ""
        self._quick_login_not_before = 0.0
        self._last_auto_qrcode_at = float("-inf")
        # close() 可先于 run() 调用，也可来自其他线程。
        self._closed: Future[None] = Future()
        self._legacy_busy = None
        from .qq_password import QQPasswordLogin
        self.password = QQPasswordLogin(self)

    def _probe_onebot(self) -> dict[str, Any]:
        body = json.dumps({}).encode("utf-8")
        request = urllib.request.Request(
            self.cfg.onebot_api.rstrip("/") + "/get_status",
            data=body,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        if self.cfg.onebot_token:
            request.add_header("Authorization", f"Bearer {self.cfg.onebot_token}")
        with urllib.request.urlopen(request, timeout=min(5.0, self.cfg.napcat_request_timeout)) as response:
            payload = json.loads(response.read(65536).decode("utf-8"))
        data = payload.get("data") if isinstance(payload, dict) else {}
        if not isinstance(data, dict):
            return {"state": "unreachable", "ok": False}
        online = data.get("online") is True
        good = data.get("good") is not False
        return {"state": "online" if online and good else "offline", "ok": online and good}

    def _napcat_executable_name(self) -> str:
        command = self.cfg.napcat_start_command.strip()
        if command.startswith('"'):
            executable = command[1:].split('"', 1)[0]
        else:
            executable = command.split(" ", 1)[0]
        return os.path.basename(executable)

    def _detect_windows_process(self) -> bool:
        """只读检查进程，API 启动期间不据此判定死亡，也不输出命令行。"""
        executable = self._napcat_executable_name()
        if not executable:
            return False
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {executable}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return True  # 无法核实进程时宁可不拉起，避免重复实例。
        return result.returncode == 0 and executable.lower() in (result.stdout or "").lower()

    def _next_generation(self, action: str, phase: str, *, expected: int | None = None) -> int:
        with self._lock:
            if expected is not None and (self._generation != expected or self._manual_step):
                raise QQOperationError("登录状态已更新", status=409, code="stale_recovery")
            self._generation += 1
            self._phase = phase
            self._last_action = action
            self._action_started_at = self._clock()
            self._pending_quick_uin = ""
            self._manual_step = "manual" if action in ("start_qrcode", "refresh_qrcode", "auto_qrcode", "quick_login",
                                                       "password_login", "saved_login", "cancel") else ""
            self._last_error = ""
            self._qrcode = ""
            self._suppress_qrcode = False
            self._updated_at = time.time()
            return self._generation

    def _hold_for_verification(self, reason: str) -> None:
        with self._lock:
            self._manual_step = self._phase = reason
            self._last_error = MANUAL_LOGIN_HINTS[reason]
            self._qrcode = ""
            self._pending_quick_uin = ""

    def _is_current(self, generation: int) -> bool:
        with self._lock:
            return generation == self._generation

    def _require_client(self) -> Any:
        if not self.managed:
            raise QQOperationError("未启用 NapCat 托管", status=409, code="not_managed")
        if not self.configured or self.client is None:
            raise QQOperationError(
                "请配置 NAPCAT_WEBUI_TOKEN 或 NAPCAT_WEBUI_TOKEN_FILE",
                status=409, code="not_configured",
            )
        return self.client

    def _apply_unreachable(self, generation: int, message: str = "") -> None:
        with self._lock:
            if generation != self._generation:
                return
            self._process = "unreachable"
            self._onebot = {"state": "unreachable", "ok": False}
            self._is_login = False
            self._core_ready = False
            if self._phase not in ("restarting", "quick_login"):
                self._phase = "reconnecting" if self._pending_quick_uin else "error"
            self._last_error = safe_napcat_message(message, "NapCat 服务不可达")
            self._updated_at = time.time()

    def _apply_status(
        self,
        generation: int,
        status: dict[str, Any],
        *,
        info: dict[str, Any] | None = None,
        accounts: list[dict[str, Any]] | None = None,
        auto_uin: str | None = None,
        onebot: dict[str, Any] | None = None,
    ) -> bool:
        with self._lock:
            if generation != self._generation:
                return False
            self._process = "running"
            self._napcat_phase = str(status.get("loginPhase") or "")
            self._is_login = status.get("isLogin") is True
            self._is_offline = status.get("isOffline") is True
            self._core_ready = status.get("coreReady") is True
            self._qr_accepted = status.get("qrLoginAccepted") is True
            issue = login_intervention(status.get("loginError"))
            login_error = safe_napcat_message(status.get("loginError"), "") if status.get("loginError") else ""
            if self.cfg.qq_password_enabled and login_error:
                login_error = "NapCat 报告登录异常，请查看本次登录进度或使用扫码入口"
            self._last_error = login_error
            qrcode = str(status.get("qrcodeurl") or "").strip()
            if self._is_login:
                self._phase = "online"
                self._qrcode = ""
                self._suppress_qrcode = False
                self._offline_since = None
                self._pending_quick_uin = ""
                self._manual_step = ""
            elif self._phase == "cancelled" and self._suppress_qrcode:
                self._qrcode = ""
            elif self._napcat_phase in ("qrcode_scanned", "initializing", "ready") and not self._is_offline:
                self._phase = self._napcat_phase
                self._qrcode = ""
                self._offline_since = None
                self._pending_quick_uin = ""
                self._manual_step = "manual" if self._phase == "qrcode_scanned" else ""
            elif issue or self._manual_step in MANUAL_LOGIN_HINTS:
                self._hold_for_verification(issue or self._manual_step)
            elif self._napcat_phase == "reconnecting":
                self._phase = "reconnecting"
                self._qrcode = ""
                if self._offline_since is None:
                    self._offline_since = self._clock()
            elif self._is_offline or self._napcat_phase == "offline":
                self._phase = "offline"
                self._qrcode = ""
                if self._offline_since is None:
                    self._offline_since = self._clock()
            elif self._napcat_phase == "generating_qrcode":
                self._phase = "generating_qrcode"
                self._qrcode = ""
            elif (self._phase == "quick_login" and not login_error and
                  self._clock() - self._action_started_at < self.cfg.napcat_reconnect_grace_seconds):
                self._qrcode = ""
            elif self._phase != "restarting" or self._napcat_phase == "waiting_qrcode":
                self._phase = "waiting_qrcode"
                self._qrcode = "" if self._suppress_qrcode else qrcode
            if onebot is not None:
                self._onebot = onebot
            elif not self._is_login:
                self._onebot = {"state": "offline", "ok": False}
            if info:
                uin = str(info.get("uin") or info.get("user_id") or "").strip()
                nickname = str(info.get("nick") or info.get("nickname") or "").strip()
                self._account = {
                    "uin": uin,
                    "nickname": nickname[:80],
                    "avatar_url": str(info.get("avatarUrl") or "")[:1000],
                }
            if accounts is not None:
                clean = []
                for item in accounts[:30]:
                    uin = str(item.get("uin") or "").strip()
                    if not uin.isdigit():
                        continue
                    clean.append({
                        "uin": uin,
                        "id": _account_id(uin),
                        "nickname": str(item.get("nickName") or item.get("nickname") or "")[:80],
                        "quick": item.get("isQuickLogin") is not False,
                    })
                self._quick_accounts = clean
            if auto_uin is not None:
                self._auto_uin = auto_uin.strip()
            self._updated_at = time.time()
            return True

    def poll(self, *, allow_recovery: bool = True, force_accounts: bool = False) -> dict[str, Any]:
        """拉取一次状态；若期间发生新操作，本次结果会被丢弃。"""
        client = self._require_client()
        with self._lock:
            generation = self._generation
        if self.process_probe is not None:
            try:
                alive = bool(self.process_probe())
            except Exception:
                alive = False
            if not alive:
                self._apply_unreachable(generation, "NapCat 进程未运行")
                if allow_recovery:
                    self._try_start_process()
                return self.status()
        try:
            napcat_status = client.check_login_status()
        except NapCatError as exc:
            self._apply_unreachable(generation, str(exc))
            if allow_recovery:
                self._try_start_process()
            return self.status()
        except Exception:
            self._apply_unreachable(generation, "NapCat 状态读取失败")
            return self.status()

        online = napcat_status.get("isLogin") is True
        now = self._clock()
        info = None
        accounts = None
        auto_uin = None
        onebot = None
        if online and (self.password.busy() or force_accounts or now - self._last_info_at >= 60):
            try:
                info = client.login_info()
                self._last_info_at = now
            except NapCatError:
                info = None
        if force_accounts or now - self._last_accounts_at >= 60:
            try:
                accounts = client.quick_login_list()
                auto_uin = client.auto_login_account()
                self._last_accounts_at = now
            except NapCatError:
                accounts = None
        if online:
            try:
                result = self.onebot_probe()
                if isinstance(result, dict):
                    onebot = {"state": str(result.get("state") or "offline"), "ok": result.get("ok") is True}
                else:
                    onebot = {"state": "online" if result else "offline", "ok": bool(result)}
            except Exception:
                onebot = {"state": "unreachable", "ok": False}
        applied = self._apply_status(
            generation, napcat_status, info=info, accounts=accounts,
            auto_uin=(auto_uin or None), onebot=onebot,
        )
        with self._lock:
            if generation == self._generation:
                self._last_poll_at = self._clock()
        if applied and allow_recovery:
            self._maybe_recover(generation, napcat_status)
        if applied:
            self.password.observe(napcat_status, info)
        return self.status()

    def status(self, *, include_qrcode: bool = True) -> dict[str, Any]:
        with self._lock:
            phase = self._phase
            password = self.password.status()
            task = password["task"]
            if phase == "waiting_qrcode" and not self._qrcode:
                phase = "awaiting_login"
            label = _PHASE_LABELS.get(phase, "状态未知")
            if (task and task["generation"] == self._generation and task["stage"] not in ("complete", "cancelled")
                    and (phase in ("starting", "generating_qrcode", "awaiting_login", "offline")
                         or (phase == "verification_required" and task.get("challenge_id")))):
                phase = {"failed": "password_failed", "expired": "password_expired"}.get(task["stage"], "password_login")
                label = task["label"]
            account = {
                "uin": mask_uin(self._account.get("uin")),
                "nickname": self._account.get("nickname", ""),
                "avatar_url": self._account.get("avatar_url", ""),
            }
            result = {
                "ok": True,
                "managed": self.managed,
                "configured": self.configured,
                "process": self._process,
                "phase": phase,
                "status_label": label,
                "login_phase": self._napcat_phase,
                "is_login": self._is_login,
                "is_offline": self._is_offline,
                "core_ready": self._core_ready,
                "qr_login_accepted": self._qr_accepted,
                "onebot": dict(self._onebot),
                "account": account,
                "quick_accounts": [
                    {"id": item["id"], "uin": mask_uin(item["uin"]),
                     "nickname": item["nickname"], "quick": item["quick"]}
                    for item in self._quick_accounts if item["quick"]
                ],
                "auto_login": {"configured": bool(self._auto_uin), "uin": mask_uin(self._auto_uin)},
                "request_generation": self._generation,
                "can_refresh": not password["busy"] and phase not in ("reconnecting", "restarting", "online", "qrcode_scanned", "initializing", "ready"),
                "can_cancel": bool(self._qrcode) and not self._suppress_qrcode,
                "message": self._last_error,
                "last_action": self._last_action,
                "recovery": {
                    "restarts_last_hour": len(self._recent(self._restarts, 3600)),
                    "pending_quick_login": bool(self._pending_quick_uin),
                },
                "updated_at": self._updated_at,
                "password_login": password,
            }
            if include_qrcode and self._qrcode and not self._suppress_qrcode and phase == "waiting_qrcode":
                result["qrcode"] = self._qrcode
            return result

    def diagnostics(self) -> dict[str, Any]:
        """诊断明确不包含二维码内容与第三方签名头像 URL。"""
        payload = self.status(include_qrcode=False)
        payload["account"].pop("avatar_url", None)
        return payload

    def _recent(self, values: list[float], window: float) -> list[float]:
        cutoff = self._clock() - window
        values[:] = [value for value in values if value >= cutoff]
        return values

    def _resolve_uin(self, account: str) -> str:
        value = (account or "").strip()
        if value.isdigit() and 5 <= len(value) <= 12:
            return value
        with self._lock:
            for item in self._quick_accounts:
                if item["id"] == value and item["quick"]:
                    return item["uin"]
        raise QQOperationError("请选择有效的历史账号，或输入 5–12 位 QQ 号", status=400, code="invalid_uin")

    @_login_operation
    def start_qrcode(self, *, refresh: bool = False, automatic: bool = False, expected_generation: int | None = None) -> dict[str, Any]:
        client = self._require_client()
        with self._lock:
            if self._napcat_phase == "reconnecting" or self._phase in ("reconnecting", "restarting"):
                raise QQOperationError("NapCat 正在重连，请勿重复刷新二维码", status=409, code="reconnecting")
            if self._phase in ("qrcode_scanned", "initializing", "ready", "online"):
                raise QQOperationError("QQ 已收到登录请求，请在手机 QQ 确认并等待状态更新", status=409, code="login_in_progress")
            generation = self._next_generation("auto_qrcode" if automatic else ("refresh_qrcode" if refresh else "start_qrcode"),
                                               "generating_qrcode", expected=expected_generation)
        try:
            if refresh:
                result = client.refresh_qrcode()
                if result.get("restarting"):
                    with self._lock:
                        if generation == self._generation:
                            self._phase = "reconnecting"
                            self._napcat_phase = "reconnecting"
                    return self.status()
                qrcode = str(result.get("qrcode") or "")
                if not qrcode:
                    qrcode = client.get_qrcode()
            else:
                try:
                    qrcode = client.get_qrcode()
                except NapCatAPIError:
                    # 二维码尚未生成时明确做一次重建；网络/鉴权失败不重复请求。
                    result = client.refresh_qrcode()
                    if result.get("restarting"):
                        with self._lock:
                            if generation == self._generation:
                                self._phase = "reconnecting"
                                self._napcat_phase = "reconnecting"
                        return self.status()
                    qrcode = str(result.get("qrcode") or "")
                    if not qrcode:
                        raise
            if not qrcode:
                raise QQOperationError("二维码尚未生成，请稍后重试", status=202, code="qrcode_pending")
        except (NapCatError, QQOperationError) as exc:
            with self._lock:
                if generation == self._generation:
                    self._phase = "error"
                    self._last_error = safe_napcat_message(exc)
            if isinstance(exc, QQOperationError):
                raise
            raise QQOperationError(str(exc)) from None
        with self._lock:
            if generation != self._generation:
                return self.status()
            self._phase = "waiting_qrcode"
            self._qrcode = qrcode
            self._updated_at = time.time()
        return self.status()

    def cancel(self) -> dict[str, Any]:
        self._require_client()
        with self._lock:
            self.password.cancel()
            self._next_generation("cancel", "cancelled")
            self._suppress_qrcode = True
            self._pending_quick_uin = ""
            self._updated_at = time.time()
        return self.status()

    @_login_operation
    def quick_login(self, account: str, *, remember: bool = True, automatic: bool = False, expected_generation: int | None = None) -> dict[str, Any]:
        client = self._require_client()
        uin = self._resolve_uin(account)
        with self._lock:
            if self._phase in ("reconnecting", "restarting", "qrcode_scanned", "initializing", "ready", "online"):
                raise QQOperationError("QQ 正在恢复或已接受登录，请等待状态更新", status=409, code="login_in_progress")
            generation = self._next_generation("auto_quick_login" if automatic else "quick_login", "quick_login", expected=expected_generation)
        try:
            if remember:
                client.set_auto_login_account(uin)
            client.quick_login(uin)
        except NapCatError as exc:
            with self._lock:
                if generation != self._generation:
                    return self.status()
                issue = login_intervention(exc)
                if not issue and not isinstance(exc, NapCatAPIError):
                    issue = "quick_uncertain"
                if issue:
                    self._hold_for_verification(issue)
                    return self.status()
                self._last_error = safe_napcat_message(exc)
                self._phase = "error"
            if automatic:
                return self.start_qrcode(refresh=True, automatic=True, expected_generation=generation)
            raise QQOperationError(str(exc)) from None
        with self._lock:
            if generation == self._generation:
                self._pending_quick_uin = ""
                if remember:
                    self._auto_uin = uin
                self._manual_step = "manual"
                self._updated_at = time.time()
        return self.status()

    def set_auto_login(self, account: str) -> dict[str, Any]:
        client = self._require_client()
        uin = self._resolve_uin(account) if account.strip() else ""
        try:
            client.set_auto_login_account(uin)
        except NapCatError as exc:
            raise QQOperationError(str(exc)) from None
        with self._lock:
            self._auto_uin = uin
            self._last_action = "set_auto_login"
            self._updated_at = time.time()
        return self.status()

    @_login_operation
    def restart(self, *, automatic: bool = False, expected_generation: int | None = None) -> dict[str, Any]:
        client = self._require_client()
        if not self._recovery_lock.acquire(blocking=False):
            if automatic:
                return self.status()
            raise QQOperationError("已有一次恢复操作在执行", status=409, code="recovery_busy")
        try:
            with self._lock:
                recent = self._recent(self._restarts, 3600)
                if len(recent) >= max(0, self.cfg.napcat_max_restarts_per_hour):
                    if automatic:
                        self._last_error = "自动重启次数已达每小时上限，请人工扫码或检查 NapCat"
                        return self.status()
                    raise QQOperationError("重启次数已达每小时上限", status=429, code="restart_limited")
                cooldown = self.cfg.napcat_restart_cooldown_seconds
                if recent and self._clock() - recent[-1] < cooldown:
                    if automatic:
                        return self.status()
                    raise QQOperationError("距离上次重启过近，请稍后再试", status=429, code="restart_cooldown")
                # 先记录尝试，防止上游重启导致连接中断时被其他线程立即重复触发。
                generation = self._next_generation("auto_restart" if automatic else "restart", "restarting", expected=expected_generation)
                recent.append(self._clock())
            try:
                client.restart()
            except NapCatError as exc:
                with self._lock:
                    if generation == self._generation:
                        self._last_error = safe_napcat_message(exc)
                if not automatic:
                    raise QQOperationError(str(exc)) from None
                return self.status()
            with self._lock:
                if generation == self._generation:
                    self._pending_quick_uin = self._auto_uin
                    self._quick_login_not_before = self._clock() + 20
                    self._qrcode = ""
                    self._updated_at = time.time()
            return self.status()
        finally:
            self._recovery_lock.release()

    def _maybe_recover(self, generation: int, napcat_status: dict[str, Any]) -> None:
        if self.password.busy():
            return
        if not self._is_current(generation) or napcat_status.get("isLogin") is True:
            return
        with self._lock:
            if self._manual_step:
                return
            pending = self._pending_quick_uin
            due = self._clock() >= self._quick_login_not_before
            offline_since = self._offline_since
            phase = self._phase
        if pending:
            if due and phase in ("waiting_qrcode", "offline"):
                self.quick_login(pending, remember=False, automatic=True, expected_generation=generation)
            return
        if phase not in ("offline", "reconnecting") or offline_since is None:
            return
        if self._clock() - offline_since < self.cfg.napcat_reconnect_grace_seconds:
            return
        if not self._auto_uin and phase == "offline":
            # 没有可快速登录的会话时，五分钟内最多明确创建一次二维码。
            if self._clock() - self._last_auto_qrcode_at < 300:
                return
            self._last_auto_qrcode_at = self._clock()
            self.start_qrcode(refresh=True, automatic=True, expected_generation=generation)
            return
        self.restart(automatic=True, expected_generation=generation)

    def _try_start_process(self) -> None:
        starter = self.process_starter
        command = self.cfg.napcat_start_command
        if starter is None and not command:
            return
        if self.process_probe is not None:
            try:
                if self.process_probe():
                    return  # 进程存活但 API 尚未就绪，不重复拉起。
            except Exception:
                return  # 无法核实进程状态时不盲目创建新实例。
        if not self._recovery_lock.acquire(blocking=False):
            return
        try:
            recent = self._recent(self._process_starts, 3600)
            if len(recent) >= 3 or (recent and self._clock() - recent[-1] < 60):
                return
            recent.append(self._clock())
            if starter is not None:
                starter()
            else:
                kwargs: dict[str, Any] = {
                    "cwd": self.cfg.napcat_working_dir or None,
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                }
                if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
                    kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
                subprocess.Popen(command, shell=True, **kwargs)
        except Exception:
            with self._lock:
                self._last_error = "NapCat 自动拉起失败，请检查启动命令和安装路径"
        finally:
            self._recovery_lock.release()

    async def run(self) -> None:
        """后台看门狗；单次失败不会终止 BubblePost 主进程。"""
        closed = asyncio.wrap_future(self._closed)
        while not self._closed.done():
            try:
                await asyncio.to_thread(self.poll)
            except (NapCatError, QQOperationError):
                pass
            except Exception:
                # 看门狗不能因未预期异常退出；详细响应不记录，避免泄露票据。
                pass
            # 超时后继续轮询，保留同一个关闭信号供下一轮异步等待。
            await asyncio.wait((closed,), timeout=self.cfg.napcat_watchdog_seconds)

    def close(self) -> None:
        with self._lock:
            self.password.cancel()
            if not self._closed.done():
                self._closed.set_result(None)
