"""接入层：把宠物接到聊天软件上。

三个适配器：
- console  ：本机命令行，零配置，用来调教人设
- telegram ：Bot API 长轮询，最省事，跨平台
- onebot   ：QQ（NapCat / LLOneBot / Lagrange 的 OneBot v11 HTTP 接口）
每个适配器只需要实现 send(text) 和处理收到的消息，宠物本体完全不用改。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import math
import os
import random
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from contextvars import ContextVar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import uuid4

from .config import Config
from .delivery import DeliveryUnknown
from .life import Pet

FACE_RE = re.compile(r"\[face:(\d+)\]")


def strip_faces(text: str) -> str:
    return FACE_RE.sub("", text).strip()


def _onebot_send_ok(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    try:
        if int(result.get("retcode") or 0) != 0:
            return False
    except (TypeError, ValueError):
        return False
    return str(result.get("status") or "ok").lower() not in ("failed", "failure", "error")


def _http_json(url: str, payload: dict[str, Any] | None = None,
               token: str = "", timeout: int = 60) -> dict[str, Any]:
    body = None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers,
                                 method="POST" if body else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else {}


def _onebot_auth_method(token: str, authorization: str, signature: str, body: bytes) -> str:
    """验证 OneBot HTTP 客户端 Bearer 或 NapCat 的 HMAC-SHA1 签名。"""
    if not token:
        return "disabled"

    auth_header = authorization.strip()
    if auth_header[:7].lower() == "bearer ":
        bearer = auth_header[7:].strip()
        if bearer and hmac.compare_digest(bearer.encode("utf-8"), token.encode("utf-8")):
            return "bearer"

    signature_header = signature.strip()
    scheme, separator, digest = signature_header.partition("=")
    if separator and scheme.lower() == "sha1":
        expected = hmac.new(token.encode("utf-8"), body, hashlib.sha1).hexdigest()
        try:
            provided = digest.strip().lower().encode("ascii")
        except UnicodeEncodeError:
            provided = b""
        if hmac.compare_digest(provided, expected.encode("ascii")):
            return "signature"

    if not auth_header and not signature_header:
        return "missing"
    return "mismatch"


# --------------------------------------------------------------------------
CONSOLE_CONV = "private:console"


def _command(text: str) -> str:
    """'/stats@bot 参数' -> '/stats'"""
    head = (text or "").strip().split(" ", 1)[0]
    return head.split("@", 1)[0].lower()


class ConsoleAdapter:
    name = "console"

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.pet: Pet | None = None

    async def send(self, text: str) -> None:
        print(f"\n🐟 {strip_faces(text)}\n", flush=True)

    async def send_image(self, data: bytes, caption: str = "") -> None:
        out = os.path.join("data", "outbox")
        os.makedirs(out, exist_ok=True)
        path = os.path.join(out, f"sticker_{int(time.time())}.bin")
        with open(path, "wb") as f:
            f.write(data)
        print(f"\n🖼 {caption}（图片存到 {path}，{len(data)} 字节）\n", flush=True)

    async def run(self, pet: Pet) -> None:
        self.pet = pet
        pet.conv_provider = lambda: CONSOLE_CONV
        print("=" * 60)
        print(f" {self.cfg.pet_name} 已上线（console 模式）")
        print(" 直接打字聊天｜/state /stats /quota /memory /play /diary /collect /quit")
        print(" 中文指令：加餐加餐 / 吃大白饭 / 显示数值系统 / 显示饥饿度…")
        print("=" * 60, flush=True)
        while True:
            try:
                line = await asyncio.to_thread(input, "你 > ")
            except (EOFError, KeyboardInterrupt):
                return
            line = (line or "").strip()
            if not line:
                continue
            if line in ("/quit", "/exit", "exit", "退出"):
                return
            cmd = _command(line)
            if cmd == "/state":
                print(pet.describe(), flush=True)
                continue
            if cmd == "/stats":
                print(await asyncio.to_thread(pet.stats_text), flush=True)
                continue
            if cmd == "/quota":
                print(await asyncio.to_thread(pet.quota_text, True), flush=True)
                continue
            if cmd == "/memory":
                from .report import memory_text

                print(memory_text(pet.store), flush=True)
                continue
            if cmd == "/play":
                await pet.play(announce=False, conv=CONSOLE_CONV)
                print(pet.describe(), flush=True)
                continue
            if cmd == "/diary":
                text = await pet.write_diary(conv=CONSOLE_CONV)
                print(f"📔 {text}", flush=True)
                continue
            if cmd == "/collect":
                items = pet.store.collect_list(50)
                print("收藏品：" + ("、".join(items) if items else "还没有"), flush=True)
                continue
            quick = pet.try_quick_command(line, conv=CONSOLE_CONV)
            if quick is not None:
                await self.send(quick)
                continue
            reply = await pet.reply(line, scene="private", conv=CONSOLE_CONV)
            await self.send(reply)
            await pet.maybe_sticker(conv=CONSOLE_CONV)


# --------------------------------------------------------------------------
class TelegramAdapter:
    name = "telegram"

    def __init__(self, cfg: Config) -> None:
        if not cfg.telegram_token:
            raise SystemExit("缺 TELEGRAM_BOT_TOKEN")
        self.cfg = cfg
        self.base = f"https://api.telegram.org/bot{cfg.telegram_token}"
        self.chat_id = cfg.telegram_chat_id
        self.pet: Pet | None = None

    def _send_sync(self, text: str) -> None:
        _http_json(
            f"{self.base}/sendMessage",
            {"chat_id": self.chat_id, "text": text,
             "disable_web_page_preview": True},
            timeout=30,
        )

    async def send(self, text: str) -> None:
        try:
            await asyncio.to_thread(self._send_sync, text)
        except Exception as e:
            print(f"[telegram send error] {e}", flush=True)

    async def run(self, pet: Pet) -> None:
        self.pet = pet
        pet.owner_provider = lambda: (
            f"private:tg{self.chat_id}" if self.chat_id and not str(self.chat_id).startswith("-") else ""
        )
        offset = 0
        print(f"[telegram] 上线，chat_id={self.chat_id or '未设置（首次对话自动记住）'}", flush=True)
        while True:
            try:
                data = await asyncio.to_thread(
                    _http_json,
                    f"{self.base}/getUpdates?timeout=50&offset={offset}",
                    None, "", 70,
                )
            except Exception as e:
                print(f"[telegram poll error] {e}", flush=True)
                await asyncio.sleep(5)
                continue
            for upd in data.get("result", []) or []:
                offset = max(offset, int(upd.get("update_id", 0)) + 1)
                msg = upd.get("message") or upd.get("edited_message") or {}
                text = (msg.get("text") or "").strip()
                chat_id = str((msg.get("chat") or {}).get("id", ""))
                if not text or not chat_id:
                    continue
                if not self.chat_id:
                    self.chat_id = chat_id
                    print(f"[telegram] 自动绑定 chat_id={chat_id}", flush=True)
                if str(self.chat_id) != chat_id:
                    continue
                scene = "group" if chat_id.startswith("-") else "private"
                conv = f"{scene}:tg{chat_id}"
                pet.conv_provider = lambda c=conv: c
                cmd = _command(text)
                if cmd == "/state":
                    await self.send(pet.describe())
                    continue
                if cmd == "/stats":
                    await self.send(await asyncio.to_thread(pet.stats_text))
                    continue
                if cmd == "/quota":
                    await self.send(await asyncio.to_thread(pet.quota_text, True))
                    continue
                if cmd == "/play":
                    await pet.play(announce=False, conv=conv)
                    await self.send(pet.describe())
                    continue
                quick = pet.try_quick_command(text, conv=conv)
                if quick is not None:
                    await self.send(quick)
                    continue
                reply = await pet.reply(
                    text, scene=scene, conv=conv, message_ts=msg.get("date")
                )
                await self.send(reply)
                await pet.maybe_sticker(conv=conv)


# --------------------------------------------------------------------------
_onebot_trace = ContextVar("onebot_trace", default="-")
_onebot_log_lock = threading.Lock()


def _onebot_log(stage: str, trace: str | None = None, **fields: str | int) -> None:
    """只传固定标签、计数和异常类名。回调线程与消费协程共用一行式日志。"""
    line = f"[onebot] trace={trace or _onebot_trace.get()} stage={stage}"
    for key, value in fields.items():
        line += f" {key}={value}"
    with _onebot_log_lock:
        print(line, flush=True)


def _onebot_api_error(exc: Exception) -> dict[str, str | int]:
    fields: dict[str, str | int] = {"error": type(exc).__name__}
    if isinstance(exc, urllib.error.HTTPError):
        fields["http_status"] = exc.code
    elif isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, Exception):
        fields["cause"] = type(exc.reason).__name__
    return fields


class OneBotAdapter:
    """OneBot v11：事件用 HTTP POST 推给我们，回复用 HTTP API 调回去。"""

    name = "onebot"

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.pet: Pet | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.queue: asyncio.Queue[tuple[str, str, float, dict[str, Any]]] = asyncio.Queue()
        self.self_id = ""
        self.nickname = ""
        self.private_target: dict[str, Any] = {}
        self.group_targets: dict[str, Any] = {}
        self.reply_ctx: dict[str, Any] | None = None
        self.reply_ctx_at = 0.0
        self._cached_target: dict[str, Any] | None = None
        self._cached_at = 0.0
        self._targets_loaded = False
        self._seen: dict[str, float] = {}
        self._last_group_reply: dict[str, float] = {}

    # ---- 目标持久化：重启后还能主动说话 ----
    def _target_path(self) -> str:
        base = os.path.dirname(os.path.abspath(self.cfg.db_path)) or "."
        return os.path.join(base, "onebot_target.json")

    def _load_target(self) -> None:
        self._targets_loaded = True
        try:
            with open(self._target_path(), "r", encoding="utf-8") as f:
                t = json.load(f)
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(t, dict):
            return
        if "private" in t or "groups" in t:
            self.private_target = t.get("private") or {}
            self.group_targets = t.get("groups") or {}
        elif t.get("user_id"):  # 兼容老格式
            self.private_target = {"user_id": t["user_id"]}
        if self.private_target or self.group_targets:
            _onebot_log("targets_loaded", private=int(bool(self.private_target)), groups=len(self.group_targets))

    def _save_target(self) -> None:
        """保存前先合并磁盘上的旧值，避免把私聊目标写成空。"""
        path = self._target_path()
        old: dict[str, Any] = {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                old = json.load(f) or {}
        except (OSError, json.JSONDecodeError):
            old = {}
        if not self.private_target:
            self.private_target = old.get("private") or (
                {"user_id": old["user_id"]} if old.get("user_id") else {}
            )
        groups = dict(old.get("groups") or {})
        groups.update(self.group_targets)
        self.group_targets = groups
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {"private": self.private_target, "groups": self.group_targets},
                    f, ensure_ascii=False,
                )
        except OSError:
            pass

    # ---- 目标选择：回复走上下文，主动说话随机挑 ----
    def _pick_target(self) -> dict[str, Any] | None:
        groups = self.group_targets if self.cfg.group_enabled else {}
        if groups and random.random() < self.cfg.group_proactive_chance:
            gid = random.choice(list(groups))
            return {"type": "group", "group_id": groups[gid].get("group_id", gid)}
        if self.private_target:
            return {"type": "private", **self.private_target}
        if groups:
            gid = random.choice(list(groups))
            return {"type": "group", "group_id": groups[gid].get("group_id", gid)}
        return None

    def _active_target(self) -> dict[str, Any] | None:
        """同一次回复 + 表情包 + 记忆记账必须打到同一个目标，所以缓存 20 秒。"""
        now = time.time()
        if not self._targets_loaded:
            self._load_target()
        if self.reply_ctx and now - self.reply_ctx_at < 30:
            return self.reply_ctx
        if self._cached_target and now - self._cached_at < 20:
            return self._cached_target
        target = self._pick_target()
        self._cached_target, self._cached_at = target, now
        return target

    def _resolve_target(self) -> dict[str, Any] | None:
        return self._active_target()

    def peek_target_conv(self) -> str:
        """下一句会发到哪个会话；主动消息据此记账，避免串到别的会话。"""
        target = self._active_target()
        if not target:
            return ""
        if target.get("type") == "group":
            return f"group:{target.get('group_id')}"
        if target.get("user_id"):
            return f"private:{target['user_id']}"
        return ""

    async def _post(self, target: dict[str, Any], message: Any) -> bool:
        if target.get("type") == "group":
            if not self.cfg.onebot_group_reply:
                _onebot_log("skipped", reason="group_reply_disabled")
                return False
            action, dest = "send_group_msg", "group_id"
        elif target.get("type") == "private" and target.get("user_id"):
            action, dest = "send_private_msg", "user_id"
        else:
            _onebot_log("skipped", reason="invalid_target")
            return False
        _onebot_log("send_start", action=action)
        try:
            result = await asyncio.to_thread(self._api, action, {dest: target[dest], "message": message})
            ok = _onebot_send_ok(result)
        except Exception as e:
            _onebot_log("send_result", action=action, outcome="unknown", **_onebot_api_error(e))
            raise DeliveryUnknown(f"OneBot投递结果未知：{type(e).__name__}") from e
        code = result.get("retcode") if isinstance(result, dict) else None
        _onebot_log("send_result", action=action, outcome="ok" if ok else "failed",
                    retcode=code if type(code) is int else "-")
        return ok

    @staticmethod
    def _target_from_conv(conv: str) -> dict[str, Any] | None:
        kind, sep, ident = (conv or "").partition(":")
        if not sep or not ident or not ident.isdigit():
            return None
        value: Any = int(ident)
        if kind == "private":
            return {"type": "private", "user_id": value}
        if kind == "group":
            return {"type": "group", "group_id": value}
        return None

    async def send_to_conv(self, text: str, conv: str) -> bool:
        """后台任务专用显式路由；无效目标宁可失败，也不回退到最近群聊。"""
        target = self._target_from_conv(conv)
        if target is None:
            _onebot_log("skipped", reason="invalid_conversation")
            return False
        return await self._post(target, self._msg(text))

    async def send(self, text: str) -> None:
        if not self.private_target and not self.group_targets:
            self._load_target()
        target = self._resolve_target()
        if not target:
            print("[onebot] 还没有对话目标，先私聊它一句", flush=True)
            return
        await self._post(target, self._msg(text))

    async def send_image(self, data: bytes, caption: str = "") -> None:
        if not self.private_target and not self.group_targets:
            self._load_target()
        target = self._resolve_target()
        if not target:
            return
        b64 = "base64://" + base64.b64encode(data).decode()
        msg: list[dict[str, Any]] = []
        if caption:
            msg.append({"type": "text", "data": {"text": caption}})
        msg.append({"type": "image", "data": {"file": b64}})
        await self._post(target, msg)

    async def send_image_to_conv(self, data: bytes, caption: str = "", conv: str = "") -> bool:
        target = self._target_from_conv(conv)
        if target is None:
            return False
        b64 = "base64://" + base64.b64encode(data).decode()
        msg: list[dict[str, Any]] = []
        if caption:
            msg.append({"type": "text", "data": {"text": caption}})
        msg.append({"type": "image", "data": {"file": b64}})
        return await self._post(target, msg)

    def _msg(self, text: str) -> Any:
        """把 [face:14] 和 @爸爸/@妈妈 转成 QQ 原生段。"""
        names = {v: k for k, v in (self.cfg.family or {}).items()}
        alts = ["\\[face:\\d+\\]"]
        if names:
            alts.append("@" + "|@".join(re.escape(n) for n in sorted(names, key=len, reverse=True)))
        parts = re.split("(" + "|".join(alts) + ")", text)
        if len(parts) == 1:
            return text
        segs: list[dict[str, Any]] = []
        for part in parts:
            if not part:
                continue
            if part.startswith("[face:"):
                segs.append({"type": "face", "data": {"id": FACE_RE.match(part).group(1)}})
            elif part.startswith("@"):
                qq = names.get(part[1:])
                if qq:
                    segs.append({"type": "at", "data": {"qq": qq}})
                else:
                    segs.append({"type": "text", "data": {"text": part}})
            else:
                segs.append({"type": "text", "data": {"text": part}})
        return segs or text

    def _api(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.cfg.onebot_api}/{action}"
        return _http_json(url, payload, self.cfg.onebot_token, 30)

    def _serve(self) -> ThreadingHTTPServer:
        outer = self
        loop = self.loop
        assert loop is not None

        def enqueue(trace: str, kind: str, event: dict[str, Any], accepted_at: float) -> None:
            # 在 asyncio 线程实际放入队列后记录 queued。
            now = time.monotonic()
            try:
                outer.queue.put_nowait((trace, kind, now, event))
            except Exception as exc:
                _onebot_log("enqueue_error", trace, error=type(exc).__name__)
                return
            if kind != "heartbeat":
                _onebot_log("queued", trace, depth=outer.queue.qsize(),
                            handoff_ms=int((now - accepted_at) * 1000))

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):  # 静音
                pass

            def _read_body(self) -> bytes:
                """NapCat 用 chunked 发请求体，必须完整读走，否则关连接时 RST 会丢掉响应。"""
                te = (self.headers.get("Transfer-Encoding") or "").lower()
                if "chunked" in te:
                    buf = bytearray()
                    while True:
                        size_line = self.rfile.readline(65536).strip()
                        size = int(size_line.split(b";")[0], 16)
                        if size < 0:
                            raise ValueError("negative chunk size")
                        if size == 0:
                            while self.rfile.readline(65536) not in (b"\r\n", b"\n", b""):
                                pass  # 跳过可选的 trailer
                            return bytes(buf)
                        chunk = self.rfile.read(size)
                        if len(chunk) != size or self.rfile.read(2) != b"\r\n":
                            raise ValueError("incomplete chunk")
                        buf.extend(chunk)
                length = int(self.headers.get("Content-Length", 0) or 0)
                if length < 0:
                    raise ValueError("negative content length")
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ValueError("incomplete body")
                return body

            def _receive(self, trace: str) -> None:
                token = outer.cfg.onebot_token
                authorization = self.headers.get("Authorization", "")
                signature = self.headers.get("X-Signature", "")
                auth_headers_present = bool(authorization.strip() or signature.strip())
                auth = "disabled" if not token else "provided" if auth_headers_present else "missing"
                framing = "length" if "Content-Length" in self.headers else "none"
                if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                    framing = "chunked"
                _onebot_log("http_received", trace, auth=auth, framing=framing,
                            signature_present=int(bool(signature.strip())))
                try:
                    raw = self._read_body()
                except (ValueError, OverflowError, OSError) as exc:
                    _onebot_log("rejected", trace, reason="body_read_error", error=type(exc).__name__)
                    return
                auth_method = _onebot_auth_method(token, authorization, signature, raw)
                if auth_method in ("missing", "mismatch"):
                    _onebot_log("rejected", trace, reason="auth_" + auth_method)
                    return
                if auth_method != "disabled":
                    _onebot_log("auth_valid", trace, method=auth_method)
                if not raw:
                    _onebot_log("rejected", trace, reason="empty_body")
                    return
                try:
                    event = json.loads(raw.decode("utf-8"))
                except (ValueError, RecursionError):
                    _onebot_log("rejected", trace, reason="invalid_json", size=len(raw))
                    return
                if not isinstance(event, dict):
                    _onebot_log("rejected", trace, reason="not_object")
                    return
                kind = event.get("post_type")
                if not kind:
                    _onebot_log("rejected", trace, reason="missing_post_type")
                    return
                if kind == "meta_event" and event.get("meta_event_type") == "heartbeat":
                    kind = "heartbeat"
                else:
                    if kind not in ("message", "message_sent", "notice", "request", "meta_event"):
                        kind = "other"
                    message_type = event.get("message_type")
                    _onebot_log("accepted", trace, post_type=kind, size=len(raw),
                                message_type=message_type if message_type in ("group", "private") else "-")
                try:
                    loop.call_soon_threadsafe(enqueue, trace, kind, event, time.monotonic())
                except RuntimeError as exc:
                    _onebot_log("schedule_error", trace, error=type(exc).__name__)

            def do_POST(self):  # noqa: N802
                trace = uuid4().hex[:16]
                self._receive(trace)
                body = b'{"status":"ok"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.send_header("X-BubblePost-Trace", trace)
                self.close_connection = True
                try:
                    self.end_headers()
                    self.wfile.write(body)
                except OSError as exc:
                    _onebot_log("ack_error", trace, error=type(exc).__name__)

        srv = ThreadingHTTPServer(
            (self.cfg.onebot_listen_host, self.cfg.onebot_listen_port), Handler
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv

    def _fetch_self(self) -> None:
        """拿自己的 QQ 号和昵称，用来识别文本形式的 @。"""
        try:
            data = self._api("get_login_info", {})
            info = (data or {}).get("data") or {}
            if info.get("user_id"):
                self.self_id = str(info["user_id"])
            if info.get("nickname"):
                self.nickname = str(info["nickname"])
        except Exception as exc:
            _onebot_log("identity_result", outcome="error", **_onebot_api_error(exc))
            return
        _onebot_log("identity_result", outcome="ok" if self.self_id else "missing_id")

    def _parse(self, message: Any) -> tuple[str, bool, list[str], list[str], str]:
        """返回 (纯文本, 是否@我, 图片URL列表, 视频URL列表, 引用消息ID)。兼容 string / array。"""
        me = str(self.self_id or "")
        nick = self.nickname or ""
        at_me = False
        images: list[str] = []
        videos: list[str] = []
        reply_id = ""
        if isinstance(message, str):
            if me and re.search(rf"\[CQ:at,qq={re.escape(me)}\]", message):
                at_me = True
            for m in re.finditer(r"\[CQ:image,[^\]]*?url=([^,\]]+)", message):
                images.append(m.group(1))
            videos = re.findall(r"\[CQ:video,[^\]]*?url=([^,\]]+)", message)
            m = re.search(r"\[CQ:reply,[^\]]*?id=([^,\]]+)", message)
            if m:
                reply_id = m.group(1)
            text = re.sub(r"\[CQ:(?:at|image|video|reply),[^\]]*\]", "", message)
        elif isinstance(message, list):
            parts: list[str] = []
            for seg in message:
                if not isinstance(seg, dict):
                    continue
                typ = seg.get("type")
                data = seg.get("data") or {}
                if typ == "text":
                    parts.append(str(data.get("text", "")))
                elif typ == "at":
                    qq = str(data.get("qq", ""))
                    if me and qq == me:
                        at_me = True
                elif typ == "image":
                    url = str(data.get("url") or "")
                    if url.startswith("http"):
                        images.append(url)
                elif typ == "video":
                    url = str(data.get("url") or data.get("file") or "")
                    if url.startswith("http"):
                        videos.append(url)
                elif typ == "reply":
                    reply_id = str(data.get("id") or "")
            text = "".join(parts)
        else:
            return "", False, [], [], ""

        # NapCat 有时把 @ 直接塞进文本：@昵称 / @QQ号
        for token in (f"@{nick}" if nick else "", f"@{me}" if me else ""):
            if token and token in text:
                at_me = True
                text = text.replace(token, " ")
        return text.strip(), at_me, images, videos, reply_id

    def _quoted_content(self, message_id: str) -> tuple[str, list[str], list[str]]:
        """按引用消息 ID 取回被引用消息，返回 (引用文本, 图URL列表, 视频URL列表)。

        「回复消息」里的图片/视频在引用段内，不在顶层，必须调 get_msg 才能拿到。
        """
        try:
            data = self._api("get_msg", {"message_id": message_id})
        except Exception as e:
            _onebot_log("quote_error", **_onebot_api_error(e))
            return "", [], []
        quoted = ((data or {}).get("data") or {}).get("message")
        if not quoted:
            return "", [], []
        qtext, _, qimgs, qvids, _ = self._parse(quoted)
        return qtext, qimgs, qvids

    async def run(self, pet: Pet) -> None:
        self.pet = pet
        self.loop = asyncio.get_running_loop()
        pet.conv_provider = self.peek_target_conv
        pet.conv_sender = self.send_to_conv
        pet.image_conv_sender = self.send_image_to_conv
        pet.owner_provider = lambda: (
            f"private:{self.private_target['user_id']}" if self.private_target.get("user_id") else ""
        )
        self._load_target()
        _onebot_log("identity_lookup")
        await asyncio.to_thread(self._fetch_self)
        try:
            srv = self._serve()
        except OSError as exc:
            _onebot_log("listen_error", port=self.cfg.onebot_listen_port, error=type(exc).__name__)
            raise
        _onebot_log("consumer_ready", port=srv.server_port, auth="required" if self.cfg.onebot_token else "disabled")
        try:
            while True:
                trace, kind, queued_at, event = await self.queue.get()
                started = time.monotonic()
                token = _onebot_trace.set(trace)
                try:
                    wait_ms = int((started - queued_at) * 1000)
                    if kind == "heartbeat":
                        _onebot_log("heartbeat", depth=self.queue.qsize(), wait_ms=wait_ms)
                        continue
                    _onebot_log("dequeued", post_type=kind, depth=self.queue.qsize(), wait_ms=wait_ms)
                    if kind != "message":
                        _onebot_log("skipped", reason="non_message")
                        continue
                    reason = await self._handle_message(pet, event)
                    if reason:
                        _onebot_log("skipped", reason=reason)
                    else:
                        _onebot_log("handled", elapsed_ms=int((time.monotonic() - started) * 1000))
                except Exception as exc:
                    frame = traceback.extract_tb(exc.__traceback__, limit=-1)[0]
                    _onebot_log("handler_error", error=type(exc).__name__,
                                at=f"{os.path.basename(frame.filename)}:{frame.lineno}")
                finally:
                    _onebot_trace.reset(token)
                    self.queue.task_done()
        finally:
            _onebot_log("consumer_stopped", depth=self.queue.qsize())

            def stop_listener() -> None:
                srv.shutdown()
                srv.server_close()

            await asyncio.shield(self.loop.run_in_executor(None, stop_listener))

    async def _handle_message(self, pet: Pet, event: dict[str, Any]) -> str | None:
        """处理一条消息。被策略过滤时返回可记录的固定原因。"""
        sid = str(event.get("self_id") or "")
        if sid:
            self.self_id = sid

        mid = event.get("message_id")
        if mid is not None:
            key = str(mid)
            now = time.time()
            if key in self._seen and now - self._seen[key] < 60:
                return "duplicate"
            self._seen[key] = now
            if len(self._seen) > 200:
                self._seen = {k: v for k, v in self._seen.items() if now - v < 60}
        message_ts = time.time()
        try:
            event_ts = float(event.get("time") or 0)
            if event_ts > 10_000_000_000:  # 容忍毫秒时间戳
                event_ts /= 1000
            if math.isfinite(event_ts) and event_ts > 0:
                message_ts = event_ts
        except (TypeError, ValueError, OverflowError):
            pass
        sender = event.get("sender") or {}
        user_id = event.get("user_id") or sender.get("user_id")
        group_id = event.get("group_id")
        scene = "group" if group_id else "private"
        text, at_me, images, videos, reply_id = self._parse(event.get("message"))
        _onebot_log("parsed", scene=scene, at=int(at_me), images=len(images), videos=len(videos))
        if reply_id:
            _onebot_log("quote_lookup")
            qtext, qimgs, qvids = await asyncio.to_thread(self._quoted_content, reply_id)
            if qimgs and not images:
                images = qimgs
            if qvids and not videos:
                videos = qvids
            if qtext:
                text = f"（回复的消息：{qtext[:80]}）{text}" if text else qtext

        if group_id:
            if not self.cfg.group_enabled:
                return "group_disabled"
            if self.cfg.group_allow_ids and str(group_id) not in self.cfg.group_allow_ids:
                return "group_not_allowed"
            if self.self_id and str(user_id) == self.self_id:
                return "self_message"
            gid = str(group_id)
            self.group_targets[gid] = {"group_id": group_id, "user_id": user_id}
            self._save_target()

            if gid in self.cfg.group_reply_all_ids:
                if not at_me:
                    if random.random() > self.cfg.group_reply_chance:
                        return "group_chance"
                    if time.time() - self._last_group_reply.get(gid, 0) < self.cfg.group_cooldown:
                        return "group_cooldown"
            elif self.cfg.group_require_at and not at_me:
                return "require_at"
            self.reply_ctx = {"type": "group", "group_id": group_id}
            self._last_group_reply[gid] = time.time()
        else:
            if self.cfg.owner_ids and str(user_id) not in self.cfg.owner_ids:
                return "owner_not_allowed"
            if not text and not images and not videos:
                return "empty_message"
            self.private_target = {"user_id": user_id}
            self._save_target()
            self.reply_ctx = {"type": "private", "user_id": user_id}

        if not text:
            if images:
                text = "（发来一张图片）"
            elif videos:
                text = "（发来一个视频；视频内容我看不了，只能聊这件事本身）"
            else:
                text = "（@了你一下，没说话）"
        self.reply_ctx_at = time.time()
        conv = f"group:{group_id}" if group_id else f"private:{user_id}"

        cmd = _command(text)
        if cmd in ("/quota", "/memory") and scene == "group" and str(user_id) not in self.cfg.owner_ids:
            return "owner_command"
        _onebot_log("reply_start", scene=scene)
        with_sticker = False
        if cmd == "/state":
            reply = pet.describe()
        elif cmd == "/stats":
            reply = await asyncio.to_thread(pet.stats_text)
        elif cmd == "/quota":
            reply = await asyncio.to_thread(pet.quota_text, True)
        elif cmd == "/memory":
            from .report import memory_text

            reply = memory_text(pet.store, limit=6)
        else:
            speaker = self.cfg.family.get(str(user_id), "")
            reply = pet.try_quick_command(text, conv=conv, who=speaker)
            if reply is None:
                reply = await pet.reply(text, scene=scene, conv=conv, speaker=speaker,
                                        image_urls=images, message_ts=message_ts)
                with_sticker = True
        await self.send_to_conv(reply, conv)
        if with_sticker:
            await pet.maybe_sticker(conv=conv)
        return None


def build_adapter(cfg: Config):
    name = (cfg.adapter or "console").lower()
    if name == "console":
        return ConsoleAdapter(cfg)
    if name == "telegram":
        return TelegramAdapter(cfg)
    if name in ("onebot", "qq"):
        return OneBotAdapter(cfg)
    raise SystemExit(f"未知 ADAPTER: {name}（可选 console / telegram / onebot）")
