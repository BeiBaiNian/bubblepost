"""拟人化的纯逻辑部分：会话活动流水（决定何时挂引用卡片）、自适应「等后文」时长。

这里不碰网络、不碰数据库，方便单独做离线测试。
"""
from __future__ import annotations

import re
import threading
import time
from collections import defaultdict, deque
from typing import Any

from .brain import is_direct_question

QUOTE_WINDOW = 150.0      # 秒：多人活跃 / 延迟回信的判定窗口
MAX_DEBOUNCE_TOTAL = 12.0  # 秒：连发合并最多等多久，防止被一直拖延
_TRAILING_OPEN = re.compile(r"[,，、…~～]+$|\.{2,}$")
_LEAD_IN = re.compile(r"(跟你说|告诉你|你猜|听我说|有件事|有个事|有个事儿|说个事|问你个事|你知道吗|那个|就是)[\s,，。!！~～]*$")
_PUNCT = re.compile(r"[\s,，。.!！?？~～、…]+")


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
                     window: float = QUOTE_WINDOW) -> bool:
        """
        不引用：对方刚发、且到回复之间没有任何别的消息插队、单人顺畅一问一答。
        引用：① 目标消息之后又出现了别的消息（他人、同人连发、小鱼自己刚发）；
              ② 近期有 ≥2 位不同的人在发言；③ 距离原消息已经很久；④ 对方本身就是用引用来提问的。
        找不到目标消息（重启后丢失流水等）一律不引用，平滑降级。
        """
        mid = str(mid or "")
        if not mid.isdigit():
            return False
        now = time.time() if now is None else now
        with self._lock:
            items = list(self._items.get(conv, ()))
        index = next((i for i in range(len(items) - 1, -1, -1)
                      if items[i]["kind"] == "in" and items[i]["mid"] == mid), -1)
        if index < 0:
            return False
        target = items[index]
        if index < len(items) - 1:
            return True
        if now - target["ts"] > window:
            return True
        senders = {e["user"] for e in items if e["kind"] == "in" and now - e["ts"] <= window}
        if len(senders) >= 2:
            return True
        return bool(quoted)
