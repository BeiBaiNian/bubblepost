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
from .conversation import chat_key, chat_route, target_peer
from .content import ContentError, canonicalize_url, extract_urls
from .delivery import DeliveryUnknown
from .humanlike import ActivityLog, MAX_DEBOUNCE_TOTAL, debounce_delay
from .inbox import InboxBusy
from .life import Pet, ReplySuperseded
from .social import SocialConfig

FACE_RE = re.compile(r"\[face:(\d+)\]")


def strip_faces(text: str) -> str:
    return FACE_RE.sub("", text).strip()


def _onebot_send_ok(result: Any) -> bool:
    if not isinstance(result, dict):
        raise DeliveryUnknown("缺少 OneBot 发送回执")
    status = str(result.get("status") or "").lower()
    code = result.get("retcode")
    if status in ("failed", "failure", "error"):
        return False
    if status in ("ok", ""):
        if type(code) is int or (isinstance(code, str) and re.fullmatch(r"-?[0-9]+", code)):
            return int(code) == 0
        if code is None and status == "ok":
            return True
    raise DeliveryUnknown("OneBot 未返回最终发送结果")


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

    def delivery_route(self) -> str:
        return "console"

    def peek_target_conv(self) -> str:
        return CONSOLE_CONV

    async def send_to_conv(self, text: str, conv: str, **_: Any) -> bool:
        if conv != CONSOLE_CONV:
            return False
        await self.send(text)
        return True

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

                print(memory_text(pet.store, conv=CONSOLE_CONV), flush=True)
                continue
            if cmd == "/play":
                print(await pet.play(announce=False, conv=CONSOLE_CONV), flush=True)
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
            await pet.send_reply_sticker(CONSOLE_CONV)


# --------------------------------------------------------------------------
class TelegramAdapter:
    name = "telegram"

    def delivery_route(self) -> str:
        bot_id, separator, _ = self.cfg.telegram_token.partition(":")
        return "telegram:" + bot_id if separator and bot_id.isascii() and bot_id.isdigit() else "telegram:unavailable"

    def peek_target_conv(self) -> str:
        if not self.chat_id or self.delivery_route() == "telegram:unavailable":
            return ""
        scene = "group" if str(self.chat_id).startswith("-") else "private"
        return chat_key(self.delivery_route(), scene, self.chat_id)

    async def send_to_conv(self, text: str, conv: str, **_: Any) -> bool:
        scene = "group" if str(self.chat_id).startswith("-") else "private"
        if not self.chat_id or target_peer(conv, self.delivery_route()) != (scene, str(self.chat_id)):
            return False
        try:
            result = await asyncio.to_thread(self._send_sync, text)
        except Exception as exc:
            raise DeliveryUnknown("Telegram 投递结果未知") from exc
        if not isinstance(result, dict) or type(result.get("ok")) is not bool:
            raise DeliveryUnknown("Telegram 未返回最终发送结果")
        return result["ok"]

    def __init__(self, cfg: Config) -> None:
        if not cfg.telegram_token:
            raise SystemExit("缺 TELEGRAM_BOT_TOKEN")
        self.cfg = cfg
        self.base = f"https://api.telegram.org/bot{cfg.telegram_token}"
        self.chat_id = cfg.telegram_chat_id
        self.pet: Pet | None = None

    def _send_sync(self, text: str) -> dict:
        return _http_json(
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
            chat_key(self.delivery_route(), "private", self.chat_id)
            if self.chat_id and not str(self.chat_id).startswith("-") else ""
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
                conv = chat_key(self.delivery_route(), scene, chat_id)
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
                    line = await pet.play(announce=False, conv=conv)
                    await self.send(f"{line}\n{pet.describe()}")
                    continue
                quick = pet.try_quick_command(text, conv=conv)
                if quick is not None:
                    await self.send(quick)
                    continue
                reply = await pet.reply(
                    text, scene=scene, conv=conv, message_ts=msg.get("date")
                )
                await self.send(reply)
                await pet.send_reply_sticker(conv)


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

    def delivery_route(self) -> str:
        return "onebot:" + self.self_id if self.self_id else "onebot:unavailable"

    def _soc(self) -> SocialConfig:
        return self.pet.social if self.pet is not None else self._seed_social

    def owner_conv(self) -> str:
        user = self._soc().primary_owner() or self.private_target.get("user_id")
        return chat_key(self.delivery_route(), "private", user) if self.self_id and user else ""

    async def verify_route(self, route: str) -> bool:
        if not self.self_id or route != self.delivery_route():
            return False
        try:
            info = await asyncio.to_thread(self._api, "get_login_info", {})
            live = str((info.get("data") or {}).get("user_id") or "")
            return bool(live) and route == "onebot:" + live
        except Exception:
            return False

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
        self._accept_lock = threading.RLock()
        self._recovered: set[str] = set()
        self._last_group_reply: dict[str, float] = {}
        self._seed_social = SocialConfig(cfg, None)
        # 拟人化：会话活动流水（引用判定）、回执的引用目标、链接原消息
        self.activity = ActivityLog()
        self._reply_meta: dict[int, tuple[str, bool]] = {}
        self._link_origin: dict[str, tuple[str, float]] = {}

    # ---- 目标持久化：重启后还能主动说话 ----
    def _target_path(self) -> str:
        base = os.path.dirname(os.path.abspath(self.cfg.db_path)) or "."
        return os.path.join(base, "onebot_targets", self.self_id + ".json")

    def _load_target(self) -> None:
        self._targets_loaded = True
        if not self.self_id.isascii() or not self.self_id.isdigit():
            return
        if self.cfg.storage_backend != "sqlite":
            saved = self.pet.store.get_cache("onebot_target:" + self.self_id) if self.pet else None
            t = json.loads(saved[0]) if saved else {}
        else:
            path = self._target_path()
            if not os.path.isfile(path):
                path = os.path.join(os.path.dirname(os.path.abspath(self.cfg.db_path)), "onebot_target.json")
            try:
                with open(path, "r", encoding="utf-8") as f:
                    t = json.load(f)
            except (OSError, json.JSONDecodeError):
                return
        if not isinstance(t, dict):
            return
        if t.get("account") != self.self_id:
            return
        if "private" in t or "groups" in t:
            self.private_target = t.get("private") or {}
            self.group_targets = t.get("groups") or {}
        elif t.get("user_id"):  # 兼容老格式
            self.private_target = {"user_id": t["user_id"]}
        if self.private_target or self.group_targets:
            _onebot_log("targets_loaded", private=int(bool(self.private_target)), groups=len(self.group_targets))
        if self.group_targets and self.pet is not None:
            self.pet.social.import_learned_groups(list(self.group_targets))

    def _save_target(self) -> None:
        """保存前先合并磁盘上的旧值，避免把私聊目标写成空。"""
        if not self.self_id.isascii() or not self.self_id.isdigit():
            return
        if self.cfg.storage_backend != "sqlite":
            if self.pet is None:
                return
            with self.pet.store.atomic():
                key = "onebot_target:" + self.self_id
                saved = self.pet.store.get_cache(key)
                old = json.loads(saved[0]) if saved else {}
                self.private_target = self.private_target or old.get("private", {})
                self.group_targets = dict(old.get("groups", {}), **self.group_targets)
                self.pet.store.set_cache(key, json.dumps({"account": self.self_id, "private": self.private_target,
                                                          "groups": self.group_targets}, ensure_ascii=False))
            return
        path = self._target_path()
        old: dict[str, Any] = {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                old = json.load(f) or {}
        except (OSError, json.JSONDecodeError):
            old = {}
        if old.get("account") and old["account"] != self.self_id:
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
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(
                    {"account": self.self_id, "private": self.private_target, "groups": self.group_targets},
                    f, ensure_ascii=False,
                )
            os.replace(path + ".tmp", path)
        except OSError:
            pass

    # ---- 目标选择：回复走上下文，主动说话随机挑 ----
    def _pick_target(self) -> dict[str, Any] | None:
        # 面板「家庭与社交」里勾选了主动搜话的家人私聊 / 群：按权重抽一个
        if self.self_id:
            picked = self._soc().pick_target(self.delivery_route())
            if picked is not None:
                if picked.scene == "group":
                    return {"type": "group", "group_id": int(picked.peer)}
                return {"type": "private", "user_id": int(picked.peer)}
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

    def peek_target_conv(self) -> str:
        """下一句会发到哪个会话；主动消息据此记账，避免串到别的会话。"""
        with self._accept_lock:
            target = self._active_target()
            if target and self.self_id:
                if target.get("type") == "group":
                    return chat_key(self.delivery_route(), "group", target["group_id"])
                if target.get("user_id"):
                    return chat_key(self.delivery_route(), "private", target["user_id"])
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
    def _target_from_conv(conv: str, route: str = "") -> dict[str, Any] | None:
        target = target_peer(conv, route)
        if not target or not target[1].isdigit():
            return None
        kind, ident = target
        value: Any = int(ident)
        if kind == "private":
            return {"type": "private", "user_id": value}
        if kind == "group":
            return {"type": "group", "group_id": value}
        return None

    async def send_to_conv(self, text: str, conv: str, *, allow_at: bool = True,
                           reply_to: str = "", speaker_qq: str = "") -> bool:
        """后台任务专用显式路由；无效目标宁可失败，也不回退到最近群聊。

        allow_at：群里是否把 @称呼 转成真 @（自言自语不转）；speaker_qq：正在接话的那个人，不对他 @；
        reply_to：要引用的原消息 ID（发送被明确拒绝时去掉引用段重发一次）。
        """
        route = chat_route(conv)
        target = self._target_from_conv(conv, route)
        if target is None or not await self.verify_route(route):
            _onebot_log("skipped", reason="invalid_conversation")
            return False
        scene = str(target["type"])
        reply_to = reply_to if str(reply_to).isdigit() else ""
        message = self._msg(text, scene=scene, speaker_qq=speaker_qq, allow_at=allow_at, reply_to=reply_to)
        ok = await self._post(target, message)
        if not ok and reply_to:
            _onebot_log("quote_fallback")
            ok = await self._post(target, self._msg(text, scene=scene, speaker_qq=speaker_qq, allow_at=allow_at))
        if ok:
            self.activity.record(conv, "out")
        return ok

    async def send(self, text: str) -> None:
        conv = self.peek_target_conv()
        if not conv:
            print("[onebot] 还没有对话目标，先私聊它一句", flush=True)
            return
        await self.send_to_conv(text, conv)

    async def send_image(self, data: bytes, caption: str = "") -> None:
        await self.send_image_to_conv(data, caption, self.peek_target_conv())

    async def send_image_to_conv(self, data: bytes, caption: str = "", conv: str = "") -> bool:
        route = chat_route(conv)
        target = self._target_from_conv(conv, route)
        if target is None or not await self.verify_route(route):
            return False
        b64 = "base64://" + base64.b64encode(data).decode()
        msg: list[dict[str, Any]] = []
        if caption:
            msg.append({"type": "text", "data": {"text": caption}})
        msg.append({"type": "image", "data": {"file": b64}})
        ok = await self._post(target, msg)
        if ok:
            self.activity.record(conv, "out")
        return ok

    def _msg(self, text: str, *, scene: str = "group", speaker_qq: str = "",
             allow_at: bool = True, reply_to: str = "") -> Any:
        """把 [face:14] 和 @称呼 转成 QQ 原生段，并按拟人规则处理 @ 与引用。

        - 私聊永不 @：模型写的 @爸爸 一律清成自然的「爸爸」；
        - 群里 allow_at=False（自言自语）同样不 @；
        - 群里接话：对正在说话的人（speaker_qq）不 @（句首的直接剥掉），只对被带到的第三人生成真 @。
        """
        family = self._soc().family_map()
        names = {role: qq for qq, role in family.items()}
        at_enabled = scene == "group" and allow_at
        if names:
            if at_enabled:
                spk = family.get(str(speaker_qq or ""))
                if spk:
                    stripped = re.sub(rf"^\s*@{re.escape(spk)}[\s,，、:：~～]*", "", text)
                    text = (stripped if stripped.strip() else spk).replace("@" + spk, spk)
            else:
                for role in sorted(names, key=len, reverse=True):
                    text = text.replace("@" + role, role)
        alts = ["\\[face:\\d+\\]"]
        if names and at_enabled:
            alts.append("@" + "|@".join(re.escape(n) for n in sorted(names, key=len, reverse=True)))
        parts = re.split("(" + "|".join(alts) + ")", text)
        segs: list[dict[str, Any]] = []
        for part in parts:
            if not part:
                continue
            if part.startswith("[face:"):
                segs.append({"type": "face", "data": {"id": FACE_RE.match(part).group(1)}})
            elif part.startswith("@") and names.get(part[1:]):
                segs.append({"type": "at", "data": {"qq": names[part[1:]]}})
            elif segs and segs[-1]["type"] == "text":
                segs[-1]["data"]["text"] += part
            else:
                segs.append({"type": "text", "data": {"text": part}})
        if reply_to and str(reply_to).isdigit():
            segs.insert(0, {"type": "reply", "data": {"id": str(reply_to)}})
        if not segs:
            return text
        if all(seg["type"] == "text" for seg in segs):
            return "".join(seg["data"]["text"] for seg in segs)
        return segs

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

            def _receive(self, trace: str) -> int | None:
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
                with outer._accept_lock:
                    if kind == "message":
                        try:
                            event, reason = outer._accept_message(event)
                        except InboxBusy as exc:
                            _onebot_log("busy", trace, reason=str(exc))
                            return 503
                        except Exception as exc:
                            _onebot_log("storage_error", trace, error=type(exc).__name__)
                            return 503
                        if reason:
                            _onebot_log("skipped", trace, reason=reason)
                            return 400 if reason == "missing_identity" else 200
                    try:
                        loop.call_soon_threadsafe(enqueue, trace, kind, event, time.monotonic())
                    except RuntimeError:
                        _onebot_log("schedule_error", trace)
                        return 503
                return 200

            def do_POST(self):  # noqa: N802
                trace = uuid4().hex[:16]
                status = self._receive(trace) or 200
                body = b'{"status":"ok"}' if status == 200 else b'{"status":"not_accepted"}'
                self.send_response(status)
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

    def _accept_message(self, event: dict) -> tuple[dict, str]:
        """Called under the acceptance lock, before the HTTP acknowledgement."""
        account = str(event.get("self_id") or self.self_id or "")
        group = event.get("group_id")
        user = str(event.get("user_id") or (event.get("sender") or {}).get("user_id") or "")
        upstream = event.get("message_id")
        if not account or not user or upstream is None or not str(upstream).strip():
            return event, "missing_identity"
        if (not account.isascii() or not account.isdigit() or not user.isascii() or not user.isdigit()
                or (group and not re.fullmatch(r"[0-9]+", str(group)))):
            return event, "missing_identity"
        if account != self.self_id and (not self._fetch_self() or account != self.self_id):
            raise InboxBusy("account_changed")
        soc = self._soc()
        if user != account and soc.is_blocked(user):
            return event, "blocked"  # 屏蔽名单：不记录、不回执、不调模型
        if not group and not soc.dm_allowed(user):
            return event, "owner_not_allowed"
        text, at_me, _, _, _ = self._parse(event.get("message"))
        if group:
            if not self.cfg.group_enabled:
                return event, "group_disabled"
            policy = soc.group_policy(group)
            if not policy["allowed"]:
                return event, "group_not_allowed"
            if user == account:
                return event, "self_message"
            gid = str(group)
            group_conv = chat_key("onebot:" + account, "group", gid)
            skipped = None
            if policy["mode"] == "silent":
                skipped = "group_silent"
            elif not at_me:
                if policy["mode"] != "free":
                    skipped = "require_at"
                elif random.random() > policy["chance"]:
                    skipped = "group_chance"
                elif time.time() - self._last_group_reply.get(gid, 0) < policy["cooldown"]:
                    skipped = "group_cooldown"
            if skipped:
                # 不回的群消息也要计入活动流水：之后回复时才知道「中间有人插话」
                self.activity.record(group_conv, "in", user, str(upstream))
                return event, skipped
        assert self.pet is not None
        if account not in self._recovered:
            self.pet.inbox.recover(account)
            self._recovered.add(account)
        conv = chat_key("onebot:" + account, "group" if group else "private", group or user)
        urls = []
        for url in extract_urls(text):
            try:
                urls.append(canonicalize_url(url))
            except ContentError:
                continue
        receipt, new = self.pet.inbox.accept(account, conv, str(upstream), event, reading_urls=urls)
        if new:
            self.activity.record(conv, "in", user, str(upstream))
        if group and new:
            self._last_group_reply[str(group)] = time.time()
        return dict(event, _receipt=receipt, self_id=account), "" if new else "duplicate"

    def _fetch_self(self) -> bool:
        """拿自己的 QQ 号和昵称，用来识别文本形式的 @。"""
        try:
            data = self._api("get_login_info", {})
            info = (data or {}).get("data") or {}
            account = str(info.get("user_id") or "")
            if not re.fullmatch(r"[0-9]+", account):
                return False
            with self._accept_lock:
                if account != self.self_id:
                    self.private_target, self.group_targets = {}, {}
                    self.reply_ctx = self._cached_target = None
                    self._last_group_reply.clear()
                    self.self_id, self.nickname = account, ""
                    self._load_target()
                self.nickname = str(info.get("nickname") or self.nickname)
        except Exception as exc:
            _onebot_log("identity_result", outcome="error", **_onebot_api_error(exc))
            return False
        _onebot_log("identity_result", outcome="ok" if self.self_id else "missing_id")
        return True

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

    def _quoted_content(self, message_id: str, conv: str) -> tuple[str, list[str], list[str]]:
        """按引用消息 ID 取回被引用消息，返回 (引用文本, 图URL列表, 视频URL列表)。

        「回复消息」里的图片/视频在引用段内，不在顶层，必须调 get_msg 才能拿到。
        """
        try:
            data = self._api("get_msg", {"message_id": message_id})
        except Exception as e:
            _onebot_log("quote_error", **_onebot_api_error(e))
            return "", [], []
        message = (data or {}).get("data") or {}
        target = target_peer(conv, self.delivery_route())
        sender = str((message.get("sender") or {}).get("user_id") or "")
        if not target or not sender or not message.get("message"):
            return "", [], []
        scene, peer = target
        if scene == "group":
            if str(message.get("group_id") or "") != peer:
                return "", [], []
        elif message.get("message_type") != "private" or (sender != peer and not (
                sender == self.self_id and str(message.get("target_id") or "") == peer)):
            return "", [], []
        qtext, _, qimgs, qvids, _ = self._parse(message["message"])
        if sender == self.self_id:
            # An upstream copy can outlive an article deletion or a private-site grant.
            history = self.pet.store.history(self.cfg.history_turns, conv, for_model=True) if self.pet else ()
            if not any(row["role"] == "assistant" and row["content"] == qtext for row in history):
                qtext = ""
        elif self.pet and qtext:
            for url in extract_urls(qtext):
                try:
                    if self.pet.content.db.was_erased(canonicalize_url(url)):
                        qtext = ""
                        break
                except ContentError:
                    continue
        return qtext, qimgs, qvids

    async def run(self, pet: Pet) -> None:
        self.pet = pet
        self.loop = asyncio.get_running_loop()
        pet.content.delivery_route = self.delivery_route
        pet.route_verifier = self.verify_route
        pet.conv_provider = self.peek_target_conv
        pet.conv_sender = self.send_to_conv
        pet.image_conv_sender = self.send_image_to_conv
        pet.owner_provider = self.owner_conv
        pet.origin_provider = self.origin_for
        pet.social.discovered = lambda: sorted(self.group_targets.keys())
        _onebot_log("identity_lookup")
        await asyncio.to_thread(self._fetch_self)
        self._load_target()
        if self.self_id:
            for event in pet.inbox.recover(self.self_id):
                self.queue.put_nowait((uuid4().hex[:16], "message", time.monotonic(), event))
            self._recovered.add(self.self_id)
        srv = self._serve()
        _onebot_log("consumer_ready", port=srv.server_port, auth="required" if self.cfg.onebot_token else "disabled")
        lanes: dict[tuple, asyncio.Task] = {}
        active: set[asyncio.Task] = set()
        scheduled: set[int] = set()
        slots = asyncio.Semaphore(4)

        async def process(trace, kind, queued_at, event, lane, previous):
            token = _onebot_trace.set(trace)
            try:
                if previous is not None:
                    await previous
                async with slots:
                    wait_ms = int((time.monotonic() - queued_at) * 1000)
                    if kind == "heartbeat":
                        _onebot_log("heartbeat", depth=self.queue.qsize(), wait_ms=wait_ms)
                        return
                    _onebot_log("dequeued", post_type=kind, depth=self.queue.qsize(), wait_ms=wait_ms)
                    if kind != "message":
                        _onebot_log("skipped", reason="non_message")
                        return
                    reason = await self._handle_message(pet, event)
                    if reason:
                        pet.inbox.ignore(event["_receipt"])
                        _onebot_log("skipped", reason=reason)
                    else:
                        _onebot_log("handled")
            except Exception as exc:
                if kind == "message":
                    pet.inbox.processing_error(event["_receipt"])
                frame = traceback.extract_tb(exc.__traceback__, limit=-1)[0]
                _onebot_log("handler_error", error=type(exc).__name__, at=f"{os.path.basename(frame.filename)}:{frame.lineno}")
            finally:
                if lanes.get(lane) is asyncio.current_task():
                    del lanes[lane]
                _onebot_trace.reset(token)
                scheduled.discard(event.get("_receipt"))
                self.queue.task_done()

        next_scan = time.monotonic() + 5
        try:
            while True:
                if time.monotonic() >= next_scan:
                    for pending in pet.inbox.pending(self.self_id):
                        if pending["_receipt"] not in scheduled:
                            self.queue.put_nowait((uuid4().hex[:16], "message", time.monotonic(), pending))
                    next_scan = time.monotonic() + 5
                try:
                    trace, kind, queued_at, event = await asyncio.wait_for(
                        self.queue.get(), timeout=max(0.01, next_scan - time.monotonic()))
                except asyncio.TimeoutError:
                    continue
                if kind == "message":
                    if event["_receipt"] in scheduled:
                        self.queue.task_done()
                        continue
                    scheduled.add(event["_receipt"])
                lane = (event.get("self_id"), "group", event["group_id"]) if event.get("group_id") else (
                    event.get("self_id"), "private", event.get("user_id"))
                lanes[lane] = asyncio.create_task(process(trace, kind, queued_at, event, lane, lanes.get(lane)))
                active.add(lanes[lane])
                lanes[lane].add_done_callback(active.discard)
        finally:
            _onebot_log("consumer_stopped", depth=self.queue.qsize())
            for task in active:
                task.cancel()
            if active:
                await asyncio.gather(*list(active), return_exceptions=True)

            def stop_listener() -> None:
                srv.shutdown()
                srv.server_close()

            await asyncio.shield(self.loop.run_in_executor(None, stop_listener))

    # ---- 单条消息的解析 / 策略 ----
    def _policy_reason(self, event: dict[str, Any], account: str) -> str:
        """处理时再核一遍屏蔽 / 私聊白名单 / 群策略（面板可能在排队期间改过配置）。"""
        soc = self._soc()
        user_id = str(event.get("user_id") or (event.get("sender") or {}).get("user_id") or "")
        group_id = event.get("group_id")
        if user_id and user_id != account and soc.is_blocked(user_id):
            return "blocked"
        if group_id:
            if not self.cfg.group_enabled:
                return "group_disabled"
            policy = soc.group_policy(group_id)
            if not policy["allowed"]:
                return "group_not_allowed"
            if self.self_id and user_id == self.self_id:
                return "self_message"
            if policy["mode"] == "silent":
                return "group_silent"
        elif not soc.dm_allowed(user_id):
            return "owner_not_allowed"
        return ""

    async def _digest(self, event: dict[str, Any], conv: str) -> dict[str, Any]:
        """解析一条消息：文本（含引用内容）、图片、视频、是否 @ 我、时间戳。"""
        message_ts = time.time()
        try:
            event_ts = float(event.get("time") or 0)
            if event_ts > 10_000_000_000:  # 容忍毫秒时间戳
                event_ts /= 1000
            if math.isfinite(event_ts) and event_ts > 0:
                message_ts = event_ts
        except (TypeError, ValueError, OverflowError):
            pass
        text, at_me, images, videos, reply_id = self._parse(event.get("message"))
        _onebot_log("parsed", scene="group" if event.get("group_id") else "private",
                    at=int(at_me), images=len(images), videos=len(videos))
        if reply_id:
            _onebot_log("quote_lookup")
            qtext, qimgs, qvids = await asyncio.to_thread(self._quoted_content, reply_id, conv)
            if qimgs and not images:
                images = qimgs
            if qvids and not videos:
                videos = qvids
            if qtext:
                text = f"（回复的消息：{qtext[:80]}）{text}" if text else qtext
        return {"event": event, "receipt": event.get("_receipt"), "upstream": str(event.get("message_id") or ""),
                "text": text, "at_me": at_me, "images": images, "videos": videos,
                "quoted": bool(reply_id), "ts": message_ts}

    # ---- 连发合并：等后文 / 思考中插队 ----
    def _debounce_on(self) -> bool:
        return self.cfg.reply_debounce_short > 0 or self.cfg.reply_debounce_long > 0

    async def _collect_more(self, pet: Pet, account: str, conv: str, user_id: str,
                            batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """取出同一会话里、同一个人紧接着发来的排队消息；遇到别人的消息就停（顺序不能乱）。"""
        added: list[dict[str, Any]] = []
        for item in await asyncio.to_thread(pet.inbox.queued_after, account, conv, batch[-1]["receipt"]):
            event = item["event"]
            sender = str(event.get("user_id") or (event.get("sender") or {}).get("user_id") or "")
            if sender != user_id:
                break
            if self._policy_reason(event, account):
                # 排队期间被屏蔽/策略拦下的后续消息：直接并入结案，不参与回复
                added.append({"event": event, "receipt": item["id"], "upstream": item["upstream"],
                              "text": "", "at_me": False, "images": [], "videos": [],
                              "quoted": False, "ts": time.time(), "dropped": True})
                continue
            added.append(await self._digest(event, conv))
        return added

    async def _coalesce(self, pet: Pet, account: str, conv: str, user_id: str,
                        batch: list[dict[str, Any]]) -> None:
        """零 Token 的自适应缓冲：按文本特征决定等多久，期间同一人继续发的消息并入同一批。"""
        started = time.monotonic()

        def delay_for(item: dict[str, Any]) -> float:
            return debounce_delay(item["text"], bool(item["images"] or item["videos"]),
                                  self.cfg.reply_debounce_short, self.cfg.reply_debounce_long)

        deadline = time.monotonic() + delay_for(batch[-1])
        while time.monotonic() < min(deadline, started + MAX_DEBOUNCE_TOTAL):
            await asyncio.sleep(0.2)
            more = await self._collect_more(pet, account, conv, user_id, batch)
            if more:
                batch.extend(more)
                live = [m for m in more if not m.get("dropped")]
                if live:
                    deadline = time.monotonic() + delay_for(live[-1])
            elif not await asyncio.to_thread(pet.inbox.queued_after, account, conv, batch[-1]["receipt"]):
                continue
            else:
                break  # 后面排着别人的消息：不再为这个人等下去

    @staticmethod
    def _merge(batch: list[dict[str, Any]]) -> dict[str, Any]:
        live = [m for m in batch if not m.get("dropped")] or batch[:1]
        texts = [m["text"] for m in live if m["text"]]
        images = [u for m in live for u in m["images"]]
        videos = [u for m in live for u in m["videos"]]
        text = "\n".join(texts)
        if not text:
            if images:
                text = "（发来一张图片）" if len(images) == 1 else f"（发来{len(images)}张图片）"
            elif videos:
                text = "（发来一个视频；视频内容我看不了，只能聊这件事本身）"
            else:
                text = "（@了你一下，没说话）"
        last = live[-1]
        return {"text": text, "images": images, "videos": videos, "at_me": any(m["at_me"] for m in live),
                "quoted": any(m["quoted"] for m in live), "ts": last["ts"], "upstream": last["upstream"],
                "has_content": bool(texts or images or videos)}

    async def _hold_for_more(self, pet: Pet, account: str, conv: str, user_id: str,
                             batch: list[dict[str, Any]], seconds: float) -> bool:
        """模型判断对方还没说完（[WAIT]）：再挂起一段时间等后文。等到返回 True。"""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            await asyncio.sleep(0.5)
            more = await self._collect_more(pet, account, conv, user_id, batch)
            if more:
                batch.extend(more)
                return True
            if await asyncio.to_thread(pet.inbox.queued_after, account, conv, batch[-1]["receipt"]):
                return False  # 别人插话了，别再等
        return False

    async def _handle_message(self, pet: Pet, event: dict[str, Any]) -> str | None:
        """处理一条消息。被策略过滤时返回可记录的固定原因。"""
        receipt = event.get("_receipt")
        if not receipt:
            self.pet = pet
            event, reason = self._accept_message(event)
            if reason:
                return reason
            receipt = event["_receipt"]
        account = str(event.get("self_id") or self.self_id)
        if account != self.self_id:
            return "account_changed"
        if not pet.inbox.start(receipt):
            await self._send_prepared(pet, receipt, account)
            return None
        reason = self._policy_reason(event, account)
        if reason:
            return reason
        sender = event.get("sender") or {}
        user_id = event.get("user_id") or sender.get("user_id")
        group_id = event.get("group_id")
        scene = "group" if group_id else "private"
        conv = chat_key("onebot:" + account, scene, group_id or user_id)
        first = await self._digest(event, conv)
        if not group_id and not first["text"] and not first["images"] and not first["videos"]:
            return "empty_message"
        with self._accept_lock:
            if account != self.self_id:
                pet.inbox.processing_error(receipt)
                return None
            if group_id:
                self.group_targets[str(group_id)] = {"group_id": group_id, "user_id": user_id}
                self.reply_ctx = {"type": "group", "group_id": group_id}
            else:
                self.private_target = {"user_id": user_id}
                self.reply_ctx = {"type": "private", "user_id": user_id}
            self._save_target()
            self.reply_ctx_at = time.time()

        batch = [first]
        if self._debounce_on() and not _command(first["text"]).startswith("/"):
            await self._coalesce(pet, account, conv, str(user_id), batch)
        merged = self._merge(batch)
        text = merged["text"]
        soc = self._soc()
        speaker = soc.role_of(user_id)

        cmd = _command(text) if len(batch) == 1 else ""
        if cmd in ("/quota", "/memory") and scene == "group" and not soc.is_admin(user_id):
            return "owner_command"
        _onebot_log("reply_start", scene=scene, merged=len(batch))
        reply = None
        if cmd == "/state":
            reply = pet.describe()
        elif cmd == "/stats":
            reply = await asyncio.to_thread(pet.stats_text)
        elif cmd == "/quota":
            reply = await asyncio.to_thread(pet.quota_text, True)
        elif cmd == "/memory":
            from .report import memory_text
            reply = memory_text(pet.store, limit=6, conv=conv)
        if reply is not None:
            pet.inbox.prepare(receipt, reply)
            await self._send_prepared(pet, receipt, account)
            return None

        if len(batch) == 1:
            with pet.store.atomic():
                quick = pet.try_quick_command(text, conv=conv, who=speaker, receipt=receipt)
                if quick is not None:
                    pet.inbox.prepare(receipt, quick)
            if quick is not None:
                await self._send_prepared(pet, receipt, account)
                return None

        await self._generate(pet, account, conv, str(user_id), scene, batch, speaker)
        await self._send_prepared(pet, receipt, account)
        return None

    async def _generate(self, pet: Pet, account: str, conv: str, user_id: str, scene: str,
                        batch: list[dict[str, Any]], speaker: str) -> None:
        """生成并提交回复：合并连发、思考中插队重算、[SILENT] / [WAIT] 自主停顿。"""
        receipt = batch[0]["receipt"]
        control_on = bool(self.cfg.reply_control)
        waited = False
        nudge = ""
        supersedes = 0
        while True:
            merged = self._merge(batch)
            absorbed = tuple(m["receipt"] for m in batch[1:])
            self._reply_meta[receipt] = (merged["upstream"], merged["quoted"])
            last_id = batch[-1]["receipt"]
            check_newer = self._debounce_on() and supersedes < 2

            def newer() -> bool:
                return any(str((m["event"].get("user_id")
                                or (m["event"].get("sender") or {}).get("user_id") or "")) == user_id
                           for m in pet.inbox.queued_after(account, conv, last_id))

            outcome: dict[str, Any] = {}
            try:
                await pet.reply(
                    merged["text"], scene=scene, conv=conv, speaker=speaker,
                    image_urls=merged["images"], message_ts=merged["ts"],
                    request_id=f"onebot:{receipt}", receipt=receipt, absorbed=absorbed,
                    recheck=newer if check_newer else None, outcome=outcome,
                    allow_silent=control_on and merged["has_content"],
                    allow_wait=control_on and not waited and self.cfg.reply_wait_seconds > 0,
                    nudge=nudge, at_me=merged["at_me"], speaker_qq=user_id,
                )
            except ReplySuperseded:
                supersedes += 1
                more = await self._collect_more(pet, account, conv, user_id, batch)
                batch.extend(more)
                _onebot_log("superseded", merged=len(batch))
                continue
            if outcome.get("control") == "wait":
                waited = True
                got = await self._hold_for_more(pet, account, conv, user_id, batch, self.cfg.reply_wait_seconds)
                nudge = "" if got else "对方刚才话说到一半就停住了，一直没有下文；自然地追问一句或轻轻提醒，别提系统或等待。"
                continue
            break
        # 链接消息：阅读完成后回来汇报时引用它
        if any(m["text"] and extract_urls(m["text"]) for m in batch):
            link = next(m for m in reversed(batch) if m["text"] and extract_urls(m["text"]))
            self._remember_link_origin(conv, link["upstream"])

    def _remember_link_origin(self, conv: str, upstream: str) -> None:
        if not upstream or not upstream.isdigit():
            return
        self._link_origin[conv] = (upstream, time.time())
        for old in sorted(self._link_origin, key=lambda c: self._link_origin[c][1])[:-200]:
            del self._link_origin[old]

    def origin_for(self, conv: str) -> str:
        """阅读任务做完回来汇报时，要引用的那条带链接的原消息（一次性，24 小时内有效）。"""
        if not self.cfg.reply_quote:
            return ""
        found = self._link_origin.pop(conv, None)
        return found[0] if found and time.time() - found[1] < 86400 else ""

    async def _send_prepared(self, pet: Pet, receipt: int, account: str) -> None:
        if self.self_id != account or not await self.verify_route("onebot:" + account):
            return
        meta = pet.inbox.delivery_meta(receipt)
        output = pet.inbox.claim_send(receipt, account)
        if output is None:
            self._reply_meta.pop(receipt, None)
            return
        upstream, quoted = self._reply_meta.pop(receipt, (str(meta.get("upstream") or ""), False))
        event = meta.get("event") or {}
        speaker_qq = str(event.get("user_id") or (event.get("sender") or {}).get("user_id") or "")
        options: dict[str, Any] = {}
        if output["conv"].startswith("group:") and speaker_qq:
            options["speaker_qq"] = speaker_qq
        if self.cfg.reply_quote and self.activity.should_quote(output["conv"], upstream, quoted=quoted):
            options["reply_to"] = upstream
        try:
            sent = await self.send_to_conv(output["reply"], output["conv"], **options)
        except (Exception, asyncio.CancelledError):
            pet.inbox.finish(receipt, "unknown")
            raise
        pet.inbox.finish(receipt, "sent" if sent else "failed")
        if sent and output["sticker"]:
            await pet.maybe_sticker(conv=output["conv"], path=output["sticker"])



def build_adapter(cfg: Config):
    name = (cfg.adapter or "console").lower()
    if name == "console":
        return ConsoleAdapter(cfg)
    if name == "telegram":
        return TelegramAdapter(cfg)
    if name in ("onebot", "qq"):
        return OneBotAdapter(cfg)
    raise SystemExit(f"未知 ADAPTER: {name}（可选 console / telegram / onebot）")
