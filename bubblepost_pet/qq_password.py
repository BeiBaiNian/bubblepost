"""NI-7 单实例人工登录任务。登录秘密只出现在内存任务及数据库密文中。"""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
import threading
import time
import urllib.parse
from pathlib import Path

from .napcat_client import MANUAL_LOGIN_HINTS, NapCatAPIError, PasswordLoginResult, login_intervention
from .qq_credentials import CredentialError, QQCredentials


LABELS = {
    "checking": "正在核对当前账号", "quick": "正在尝试历史会话",
    "password": "正在提交密码登录", "waiting": "请求已接受，等待目标账号上线",
    "uncertain": "请求结果不确定，正在查询状态；不会重发密码",
    "captcha": "请完成滑块验证", "device": "请扫描新设备验证二维码并确认",
    "complete": "QQ 已登录", "failed": "密码登录未完成", "cancelled": "已取消登录任务",
    "expired": "登录任务已过期，请重新发起登录", "idle": "尚未发起密码登录",
}
ACTIVE = {"checking", "quick", "password", "waiting", "uncertain", "captcha", "device"}
VERIFICATION_ISSUES = {
    "captcha": "滑块验证暂不可用", "device": "新设备验证暂不可用",
    "verification_required": "请在手机 QQ 完成安全验证", "login_limited": "QQ 登录受限",
}
CAPTCHA_HOSTS = {"ssl.captcha.qq.com", "captcha.qq.com", "t.captcha.qq.com", "turing.captcha.qcloud.com"}


def _official_url(value, hosts):
    if not isinstance(value, str) or "\\" in value or re.search(r"[\x00-\x20\x7f]", value):
        return None
    try:
        url = urllib.parse.urlsplit(value)
        if (url.scheme == "https" and url.hostname in hosts and url.username is None
                and url.password is None and url.port in (None, 443)):
            return url
    except ValueError:
        pass
    return None


class QQPasswordLogin:
    def __init__(self, channel, *, credentials=None, clock=time.time):
        self.channel = channel
        self.cfg = channel.cfg
        self.lock = channel._lock
        use_pg = getattr(self.cfg, "storage_backend", "sqlite") != "sqlite"
        store = getattr(channel, "store", None) if use_pg else None
        if use_pg and store is None and credentials is None:
            raise ValueError("PG 模式需要已连接的业务存储才能访问 QQ 凭据")
        self.credentials = credentials or QQCredentials(
            Path(self.cfg.db_path), key_file=self.cfg.qq_login_key_file, clock=clock, store=store,
        )
        self.clock = clock
        self.task = None
        self.inflight = False

    def error(self, message, code="password_unavailable", status=409):
        from .qq_channel import QQOperationError
        return QQOperationError(message, status=status, code=code)

    def _expire(self):
        if self.task and self.task["stage"] in ACTIVE and self.clock() >= self.task["expires_at"]:
            self._finish("expired")

    def busy(self):
        with self.lock:
            self._expire()
            return self.inflight or bool(self.task and self.task["stage"] in ACTIVE)

    def _current(self, task):
        self._expire()
        return self.task is task and task["generation"] == self.channel._generation and task["stage"] in ACTIVE

    def _finish(self, stage, message="", *, verification_issue=""):
        if self.task:
            self.task.update(stage=stage, message=message, verification_issue=verification_issue)
            if self.task.get("save_result") == "pending":
                self.task["save_result"] = "not_saved"
            for field in ("md5", "challenge", "entry_hash", "session_hash", "nonce"):
                self.task.pop(field, None)

    def cancel(self):
        with self.lock:
            self._finish("cancelled", "上游可能已接受请求；取消后不会保存凭据")

    def availability(self):
        if not self.cfg.qq_password_enabled:
            return "密码登录功能尚未启用"
        if self.cfg.qq_password_contract and self.cfg.qq_password_contract != "napcat-ni7-v1":
            return "配置的 NapCat 密码登录接口版本不受支持"
        return ""

    def status(self):
        from .qq_channel import mask_uin
        with self.lock:
            self._expire()
            unavailable = self.availability()
            stored = self.credentials.status()
            stored["uin"] = mask_uin(stored.get("uin"))
            stored.pop("revision", None)
            result = {"enabled": self.cfg.qq_password_enabled,
                      "available": not unavailable and stored.get("available", False),
                      "reason": unavailable or stored.get("error", ""), "credentials": stored,
                      "busy": self.busy(), "task": None}
            if self.task:
                t = self.task
                issue = t.get("verification_issue", "")
                result["task"] = {"id": t["id"], "generation": t["generation"], "stage": t["stage"],
                                  "label": VERIFICATION_ISSUES.get(issue, LABELS[t["stage"]]),
                                  "using_saved": t["saved"],
                                  "uin": mask_uin(t["uin"]), "expires_at": t["expires_at"],
                                  "message": t.get("message", ""), "save_result": t.get("save_result", "pending")}
                if issue in VERIFICATION_ISSUES:
                    result["task"]["verification_issue"] = issue
                if t["stage"] in ("captcha", "device"):
                    result["task"]["challenge_id"] = t["challenge"]["id"]
            return result

    def start(self, *, uin="", password="", save=True, saved=False, confirm_replace=False):
        client = self.channel._require_client()
        with self.lock:
            if self.busy() or self.channel._legacy_busy is not None or self.channel._phase in ("quick_login", "restarting"):
                raise self.error("已有登录任务，请查询进度或取消后再试", "login_busy")
            reason = self.availability()
            if reason:
                raise self.error(reason)
            stored = self.credentials.status(initialize=True)
            if not stored.get("available"):
                raise self.error(stored.get("error", "凭据目录不可用"))
            if saved:
                if not stored.get("saved"):
                    raise self.error("尚未保存登录凭据")
                uin = stored["uin"]
                digest = ""
            else:
                if not re.fullmatch(r"[1-9][0-9]{4,11}", uin) or not 1 <= len(password) <= 256:
                    raise self.error("请输入 5–12 位 QQ 号及密码", "invalid_input", 400)
                if stored.get("saved") and stored.get("uin") != uin and not confirm_replace:
                    raise self.error("本次将登录另一个 QQ 账号，消息通道会使用新账号；勾选保存时，验证成功后还会替换已保存凭据。确认继续？",
                                     "account_change_confirmation")
                digest = hashlib.md5(password.encode("utf-8"), usedforsecurity=False).hexdigest()
            password = ""
            generation = self.channel._next_generation("saved_login" if saved else "password_login", "starting")
            self.channel._suppress_qrcode = True
            self.channel._pending_quick_uin = ""
            task = {"id": secrets.token_urlsafe(24), "generation": generation, "uin": uin,
                    "md5": digest, "save": bool(save and not saved), "saved": saved,
                    "revision": stored["revision"], "stage": "checking", "expires_at": self.clock() + 600,
                    "accepted": False, "attempted": False, "save_result": "pending" if save and not saved else "not_requested"}
            self.task = task
            self.inflight = True
            threading.Thread(target=self._run, args=(task, client), daemon=True, name="qq-login").start()
        return self.channel.status()

    def _run(self, task, client):
        try:
            status = client.check_login_status()
            info = client.login_info() if status.get("isLogin") is True else None
            with self.lock:
                if not self._current(task):
                    return
                if status.get("isLogin") is True:
                    actual = str((info or {}).get("uin") or (info or {}).get("user_id") or "")
                    if task["saved"] and actual == task["uin"]:
                        self._finish("complete", "目标账号已经在线，未提交密码")
                    else:
                        self._finish("failed", "已有账号在线。请本人在 NapCat/QQ 官方入口退出后重试；在线会话不能验证新密码")
                    return
                if status.get("loginPhase") in ("reconnecting", "initializing", "ready", "qrcode_scanned"):
                    self._finish("failed", "QQ 状态正在变化，请等待稳定后重试")
                    return
            if task["saved"]:
                accounts = client.quick_login_list()
                if any(str(a.get("uin")) == task["uin"] and a.get("isQuickLogin") is not False for a in accounts):
                    with self.lock:
                        if not self._current(task):
                            return
                        task["stage"] = "quick"
                    try:
                        client.quick_login(task["uin"])
                    except NapCatAPIError as exc:
                        # 只有明确业务失败才能回退；再次核对，防止迟到的在线状态。
                        status = client.check_login_status()
                        issue = login_intervention(status.get("loginError")) or login_intervention(exc)
                        if issue:
                            with self.lock:
                                if self._current(task):
                                    self.channel._hold_for_verification(issue)
                                    self._finish("failed", MANUAL_LOGIN_HINTS[issue], verification_issue=issue)
                            return
                        if status.get("isLogin") or status.get("loginPhase") in ("reconnecting", "initializing", "ready", "qrcode_scanned"):
                            with self.lock:
                                if self._current(task):
                                    task["stage"] = "uncertain"
                            return
                    else:
                        with self.lock:
                            if self._current(task):
                                task["stage"] = "waiting"
                        return
            with self.lock:
                if not self._current(task):
                    return
                if task["saved"]:
                    stored = self.credentials.status()
                    if stored.get("revision") != task["revision"]:
                        raise CredentialError("凭据已改变，请重新发起登录")
                    task["md5"] = self.credentials.read()["password_md5"]
                self.credentials.reserve_attempt()
                task.update(stage="password", attempted=True)
                digest = task["md5"]
            result = client.password_login(task["uin"], digest)
            digest = ""
            with self.lock:
                if self._current(task):
                    self._result(task, result)
        except CredentialError as exc:
            with self.lock:
                if self._current(task):
                    self._finish("failed", str(exc))
        except Exception:
            with self.lock:
                if self._current(task):
                    task.update(stage="uncertain", message="无法确定上游结果，先查询状态；本次操作不会重发密码")
        finally:
            with self.lock:
                self.inflight = False
            # 查询状态与消息通道，不把 HTTP 接受当作上线。
            try:
                self.channel.poll(allow_recovery=False, force_accounts=True)
            except Exception:
                pass

    def _result(self, task, result):
        if not isinstance(result, PasswordLoginResult):
            self._finish("failed", "NapCat 响应版本不兼容")
        elif result.state == "accepted":
            task.update(stage="waiting", accepted=True, challenge={})
        elif result.state in ("captcha", "device"):
            url = result.challenge.get("url")
            parsed = _official_url(url, CAPTCHA_HOSTS if result.state == "captcha" else {"accounts.qq.com"})
            if parsed is None:
                reason = "NapCat 返回的验证地址未通过安全校验。" if url else "NapCat 未提供验证地址。"
                self._finish("failed", reason, verification_issue=result.state)
                return
            challenge = {"id": secrets.token_urlsafe(12)}
            if result.state == "captcha":
                params = urllib.parse.parse_qs(parsed.query)
                aid = (params.get("aid") or [""])[0]
                sid = (params.get("sid") or [""])[0]
                if not re.fullmatch(r"[0-9]{5,20}", aid) or not sid or len(sid) > 2048:
                    self._finish("failed", "NapCat 返回的滑块参数不完整或格式不受支持。", verification_issue="captcha")
                    return
                challenge.update(aid=aid, sid=sid, login_appid=(params.get("login_appid") or [""])[0])
            else:
                challenge["url"] = url
            self._revoke_verification(task)
            task.update(stage=result.state, challenge=challenge)
        elif result.state == "rejected":
            try:
                self.credentials.record_result(task["uin"], rejected=True)
            finally:
                self._finish("failed", "密码被拒绝，请重新输入；已有凭据未被替换")
        elif result.state == "unsupported":
            self._finish("failed", "当前 NapCat 版本不支持密码登录，请使用扫码入口")
        elif result.state in MANUAL_LOGIN_HINTS:
            self.channel._hold_for_verification(result.state)
            self._finish("failed", MANUAL_LOGIN_HINTS[result.state], verification_issue=result.state)
        else:
            self._finish("failed", "NapCat 未接受本次登录，请检查账号或使用扫码入口；已有凭据未被替换")

    def observe(self, status, info):
        with self.lock:
            task = self.task
            if not task or not self._current(task) or self.inflight or status.get("isLogin") is not True or not info:
                return
            actual = str(info.get("uin") or info.get("user_id") or "")
            if actual != task["uin"]:
                self._finish("failed", "实际登录账号与本次目标不一致，未保存凭据")
                return
            message = "QQ 已登录；消息通道状态单独显示"
            if task["accepted"]:
                try:
                    self.credentials.record_result(task["uin"], rejected=False)
                    if task["save"]:
                        self.credentials.save(task["uin"], task["md5"], expected_revision=task["revision"])
                        task["save_result"] = "saved"
                except CredentialError as exc:
                    task["save_result"] = "failed"
                    message = "已登录，凭据未保存：" + str(exc)
            elif task["save"]:
                task["save_result"] = "not_verified"
                message = "QQ 已在线，但本次密码结果未获确认，凭据未保存"
            self._finish("complete", message)

    def forget(self):
        with self.lock:
            self.cancel()
            self.channel._generation += 1
            try:
                self.credentials.forget()
            except CredentialError as exc:
                raise self.error(str(exc), "forget_failed") from None
        return self.channel.status()

    @staticmethod
    def _hash(value):
        return hashlib.sha256(value.encode()).hexdigest()

    def _revoke_verification(self, task):
        for field in ("entry_hash", "session_hash", "verification_expires", "nonce"):
            task.pop(field, None)

    def _issue_verification_entry(self, task):
        self._revoke_verification(task)
        entry = secrets.token_urlsafe(32)
        task.update(entry_hash=self._hash(entry), nonce=secrets.token_urlsafe(32),
                    verification_expires=min(task["expires_at"], self.clock() + 300))
        return "/qq/verify?entry=" + entry

    def verification_link(self, challenge_id=None):
        with self.lock:
            self._expire()
            task = self.task
            if not task or task["stage"] not in ("captcha", "device") or self.inflight:
                raise self.error("当前没有等待人工验证的任务", "no_challenge")
            if challenge_id is not None and challenge_id != task["challenge"]["id"]:
                raise self.error("登录验证已更新，请打开当前验证", "no_challenge")
            return self._issue_verification_entry(task)

    def redeem(self, entry):
        with self.lock:
            self._expire()
            t = self.task
            if not t or t["stage"] not in ("captcha", "device") or not entry or not secrets.compare_digest(t.get("entry_hash", ""), self._hash(entry)) or self.clock() >= t.get("verification_expires", 0):
                raise self.error("验证入口已失效，请返回 QQ 页重新获取", "invalid_verification", 403)
            t.pop("entry_hash", None)
            session = secrets.token_urlsafe(32)
            t["session_hash"] = self._hash(session)
            return session

    def _session(self, session, nonce=None):
        self._expire()
        t = self.task
        if not t or t["stage"] not in ("captcha", "device") or not session or not secrets.compare_digest(t.get("session_hash", ""), self._hash(session)) or self.clock() >= t.get("verification_expires", 0):
            raise self.error("验证会话已失效，请返回 QQ 页查询进度", "invalid_verification", 403)
        if nonce is not None and not secrets.compare_digest(t.get("nonce", ""), nonce):
            raise self.error("验证请求无效", "invalid_verification", 403)
        return t

    def verification_state(self, session):
        with self.lock:
            t = self._session(session)
            c = t["challenge"]
            result = {"ok": True, "stage": t["stage"], "nonce": t["nonce"], "expires_at": t["verification_expires"]}
            if t["stage"] == "captcha":
                result.update(aid=c["aid"], sid=c["sid"], login_appid=c["login_appid"], uin=t["uin"])
            else:
                result["qrcode"] = c.get("qrcode", "")
            return result

    @staticmethod
    def _device_qr(data):
        url = data.get("str_url", "")
        parsed = _official_url(url, {"accounts.qq.com", "ssl.ptlogin2.qq.com"})
        if parsed is None:
            raise ValueError("unsupported device QR URL")
        token = data.get("bytes_token")
        if not token:
            # 与 NapCat WebUI 一致，只编码已校验二维码里的 str_url 参数用于轮询。
            value = urllib.parse.parse_qs(parsed.query).get("str_url", [""])[0]
            token = base64.b64encode(value.encode("latin-1")).decode("ascii")
        if not isinstance(token, str) or not token:
            raise ValueError("missing device QR polling token")
        return {"qrcode": url, "bytes_token": token}

    def verify(self, session, nonce, form):
        with self.lock:
            t = self._session(session, nonce)
            if self.inflight:
                raise self.error("验证正在处理，请查询状态", "login_busy")
            stage = t["stage"]
            if stage == "device":
                previous = t["challenge"].get("polled_at")
                now = self.clock()
                if previous is not None and now - previous < 2:
                    return {"ok": True, "pending": True}
                t["challenge"]["polled_at"] = now
            ticket = (form.get("ticket") or [""])[0]
            randstr = (form.get("randstr") or [""])[0]
            if stage == "captcha":
                if not ticket or not randstr or len(ticket) > 8192 or len(randstr) > 1024 or ticket.startswith(("terror_", "trerror_")):
                    raise self.error("验证码未成功完成，请重新验证", "invalid_captcha", 400)
                # 回调只消费一次，网络错误不能复用 ticket 重放。
                self._revoke_verification(t)
                t["stage"] = "password"
            self.inflight = True
            digest = t["md5"]
            c = dict(t["challenge"])
        try:
            client = self.channel.client
            if stage == "captcha":
                result = client.captcha_login(t["uin"], digest, ticket, randstr, c["sid"])
            else:
                if not c.get("bytes_token"):
                    data = client.new_device_qrcode(t["uin"], c["url"])
                    qr = self._device_qr(data)
                    with self.lock:
                        if self._current(t):
                            t["challenge"].update(qr)
                    return {"ok": True, "pending": True}
                data = client.poll_new_device_qrcode(t["uin"], c["bytes_token"])
                if data.get("uint32_guarantee_status") != 1:
                    return {"ok": True, "pending": True, "scanned": data.get("uint32_guarantee_status") == 3}
                token = data.get("str_nt_succ_token")
                if not isinstance(token, str) or not token or len(token) > 8192:
                    raise ValueError("missing confirmed device token")
                with self.lock:
                    if not self._current(t):
                        return {"ok": True}
                    self._revoke_verification(t)
                    t["stage"] = "password"
                result = client.new_device_login(t["uin"], digest, token)
            with self.lock:
                if self._current(t):
                    self._result(t, result)
                    if t["stage"] in ("captcha", "device"):
                        return {"ok": True, "submitted": True, "next_url": self._issue_verification_entry(t)}
                    if t["stage"] == "failed":
                        return {"ok": True, "verification_error": t["message"]}
            return {"ok": True, "submitted": True}
        except Exception as exc:
            with self.lock:
                if self._current(t):
                    if stage == "device" and t["stage"] == "device":
                        message = ("NapCat 返回的设备验证数据未通过校验。" if isinstance(exc, ValueError)
                                   else "暂时无法读取新设备二维码或手机确认状态。")
                        raise self.error(message, "device_qr_unavailable", 502) from None
                    self._revoke_verification(t)
                    t.update(stage="uncertain", message="验证响应未确认，请返回 QQ 页查询；不会自动重发")
            return {"ok": True, "submitted": True}
        finally:
            digest = ""
            with self.lock:
                self.inflight = False
