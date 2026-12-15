"""Stable business conversation identifiers, independent of adapter instances."""
from __future__ import annotations

import re

_ROUTE = re.compile(r"(onebot|telegram):[0-9]+")
_CHAT = re.compile(r"(private|group):((?:onebot|telegram):[0-9]+):(-?[0-9]+)")


def account_route(route: str) -> bool:
    return bool(_ROUTE.fullmatch(route))


def chat_key(route: str, scene: str, peer: str | int) -> str:
    key = f"{scene}:{route}:{peer}"
    if not _CHAT.fullmatch(key):
        raise ValueError("会话缺少可核实的通道、机器人账号或对方编号")
    return key


def chat_route(conv: str) -> str:
    match = _CHAT.fullmatch(conv)
    if match:
        return match[2]
    scope, _, route = conv.partition(":")
    return route if scope in ("self", "journal") and _ROUTE.fullmatch(route) else ""


def target_peer(conv: str, route: str) -> tuple[str, str] | None:
    match = _CHAT.fullmatch(conv)
    return (match[1], match[3]) if match and match[2] == route else None


def qualify_legacy(conv: str, route: str) -> str | None:
    """Map an older destination only after its bot account has been established."""
    if not _ROUTE.fullmatch(route):
        return None
    if chat_route(conv):
        return conv if chat_route(conv) == route else None
    scene, _, peer = conv.partition(":")
    if route.startswith("telegram:"):
        if not peer.startswith("tg"):
            return None
        peer = peer[2:]
    if scene in ("private", "group") and re.fullmatch(r"-?[0-9]+", peer):
        return chat_key(route, scene, peer)
    return None


def shared_scope(route: str) -> str:
    if route.startswith(("onebot:", "telegram:")):
        return "self:" + route
    return "self"


def onebot_key(conv: str, route: str) -> str:
    """仅补全旧 QQ 会话，保留其他账号、Telegram、CLI 和未知来源。"""
    if not route.startswith("onebot:") or not account_route(route):
        return conv
    if conv in ("self", "journal"):
        return f"{conv}:{route}"
    if re.fullmatch(r"(private|group):[1-9][0-9]{0,19}", conv):
        return qualify_legacy(conv, route) or conv
    return conv


def short_key(conv: str, route: str) -> str:
    peer = target_peer(conv, route)
    return ":".join(peer) if peer else conv
