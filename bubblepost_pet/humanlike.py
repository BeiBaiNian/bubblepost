"""拟人化的纯逻辑部分：会话活动流水（决定何时挂引用卡片）、自适应「等后文」时长。

这里不碰网络、不碰数据库，方便单独做离线测试。
"""
from __future__ import annotations

import math
import re
import threading
import time
from collections import defaultdict, deque
from collections.abc import Iterable
from typing import Any

from .brain import is_direct_question

QUOTE_WINDOW = 150.0      # 秒：多人活跃 / 延迟回信的判定窗口
MAX_DEBOUNCE_TOTAL = 12.0  # 秒：连发合并最多等多久，防止被一直拖延
_TRAILING_OPEN = re.compile(r"[,，、…~～]+$|\.{2,}$")
_LEAD_IN = re.compile(r"(跟你说|告诉你|你猜|听我说|有件事|有个事|有个事儿|说个事|问你个事|你知道吗|那个|就是)[\s,，。!！~～]*$")
_PUNCT = re.compile(r"[\s,，。.!！?？~～、…]+")


def message_time(event: dict, fallback: float | None = None) -> float:
    """OneBot 原消息时间可用秒或毫秒表示，缺失时按实际接收时间计算。"""
    try:
        ts = float(event.get("time") or 0)
        if ts > 10_000_000_000:
            ts /= 1000
        if math.isfinite(ts) and ts > 0:
            return ts
    except (ValueError, TypeError, OverflowError):
        pass
    return time.time() if fallback is None else fallback


def role_pattern(roles: Iterable[str]) -> str:
    """称呼允许前缀重叠，如「哥」和「哥哥」，优先匹配完整长称呼。"""
    return "|".join(map(re.escape, sorted(roles, key=len, reverse=True)))


def group_call(text: str, mention: str, family: dict[str, str]) -> tuple[str, set[str]]:
    """只补明确的点名或句首呼唤，正文叙述「妈妈今天…」不触发提醒。"""
    names = {role: qq for qq, role in family.items()}
    if not names:
        return text, set()
    pattern = role_pattern(names)
    role = mention.strip().lstrip("@")
    start = re.match(rf"^({pattern})(?=[\s,，:：！!？?~～、]|$)", text)
    if role not in names:
        role = start[1] if start else ""
    called = set(re.findall(rf"@({pattern})", text))
    if role and role not in called:
        leading = re.match(rf"^({pattern})", text)
        text = "@" + text if leading and leading[1] == role else f"@{role} {text}"
        called.add(role)
    return text, {names[name] for name in called}


def debounce_delay(text: str, has_media: bool, short: float, long: float) -> float:
    """按文本特征决定还要等多久后文：完整句 / 明确问句 → short；明显没说完 → long。"""
    if short <= 0 and long <= 0:
        return 0.0
    t = (text or "").strip()
    if t.startswith("/"):
        return 0.0                       # 斜杠指令不等
    if not t:
        return long if has_media else 0.0  # 纯图片：多半还有配文
    if is_direct_question(t):
        return short
    if _TRAILING_OPEN.search(t) or _LEAD_IN.search(t):
        return max(short, long)
    if len(_PUNCT.sub("", t)) <= 3:      # 「小鱼」「爸爸」之类的呼唤
        return max(short, long)
    return short


class ActivityLog:
    """每个会话最近的收/发流水，用来判断「这条回复要不要挂引用卡片」。"""

    def __init__(self, maxlen: int = 80) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._items: dict[str, deque[dict[str, Any]]] = defaultdict(lambda: deque(maxlen=maxlen))

    def record(self, conv: str, kind: str, user: str = "", mid: str = "", ts: float | None = None) -> None:
        with self._lock:
            self._seq += 1
            self._items[conv].append({"seq": self._seq, "kind": kind, "user": str(user or ""),
                                      "mid": str(mid or ""), "ts": time.time() if ts is None else ts})

    def should_quote(self, conv: str, mid: str, *, quoted: bool = False, now: float | None = None,
                     original_ts: float | None = None,
                     window: float = QUOTE_WINDOW) -> bool:
        """
        不引用：对方刚发、且到回复之间没有任何别的消息插队、单人顺畅一问一答。
        引用：① 目标消息之后又出现了别的消息（他人、同人连发、小鱼自己刚发）；
              ② 近期有 ≥2 位不同的人在发言；③ 距离原消息已经很久；④ 对方本身就是用引用来提问的。
        重启后没有流水时，可通过持久回执的时间戳或引用标记判断。
        """
        mid = str(mid or "")
        if not mid.isascii() or not mid.isdigit():
            return False
        now = time.time() if now is None else now
        with self._lock:
            items = list(self._items.get(conv, ()))
        index = next((i for i in range(len(items) - 1, -1, -1)
                      if items[i]["kind"] == "in" and items[i]["mid"] == mid), -1)
        if quoted or (original_ts is not None and now - original_ts > window):
            return True
        if index < 0:
            return False
        target = items[index]
        if index < len(items) - 1:
            return True
        if now - target["ts"] > window:
            return True
        senders = {e["user"] for e in items if e["kind"] == "in" and now - e["ts"] <= window}
        return len(senders) >= 2
