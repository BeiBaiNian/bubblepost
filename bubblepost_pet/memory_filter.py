"""Shared list and compression filters for the panel's memory rows."""
from __future__ import annotations

from datetime import datetime, timedelta


KIND_NAMES = {
    "summary": "浓缩记忆", "chat": "聊天", "sticker": "表情包", "feed": "喂食", "rest": "休息",
    "study": "学习", "play": "玩耍", "diary": "日记", "say": "主动发言",
    "custom": "自定义指令", "content": "阅读笔记", "content_result": "阅读回复",
    "content_report": "内容汇报", "episodic": "情景记忆", "semantic": "语义记忆",
}


def memory_kind_label(kind: str) -> str:
    return f"{KIND_NAMES[kind]}（{kind}）" if kind in KIND_NAMES else kind


def read_memory_filters(params: dict[str, list[str]]) -> dict[str, str]:
    keys = ("conv", "scope", "type", "kind", "q", "from", "to")
    return {key: params[key][0] for key in keys if params.get(key) and params[key][0]}


def memory_where(filters: dict[str, str]) -> tuple[str, list]:
    conditions = []
    args = []
    for key in ("conv", "scope", "kind"):
        if key in filters:
            conditions.append(f"{key}=?")
            args.append(filters[key])
    if "type" in filters:
        scope_conditions = {
            "commands": "kind IN ('feed','rest','custom')",
            "private": "conv LIKE 'private:%'", "group": "conv LIKE 'group:%'",
            "self": "(conv='self' OR conv LIKE 'self:%')", "journal": "(conv='journal' OR conv LIKE 'journal:%')",
        }
        conditions.append(scope_conditions.get(filters["type"], "0"))
    if "q" in filters:
        conditions.append("text LIKE ?")
        args.append(f"%{filters['q']}%")
    for key, condition in (("from", "ts >= ?"), ("to", "ts < ?")):
        if key not in filters:
            continue
        try:
            day = datetime.strptime(filters[key], "%Y-%m-%d")
            if key == "to":
                day += timedelta(days=1)
            timestamp = day.timestamp()
        except (ValueError, OverflowError, OSError):
            return " WHERE 0", []
        conditions.append(condition)
        args.append(timestamp)
    return (" WHERE " + " AND ".join(conditions) if conditions else ""), args
