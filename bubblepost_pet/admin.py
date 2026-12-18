"""管理面板：内置零依赖 HTTP 服务。

功能：
- GET  /         概览：当前状态 + 数值系统 + 记忆分布
- GET  /memory   记忆浏览（筛选/搜索/分页）+ 添加/编辑
- GET  /commands 指令列表
- GET/POST /persona  查看/保存人格
- GET/POST /tuning  数值调节 + 自定义指令管理
- POST /restart  重启进程

安全：所有请求必须带 ?token=ADMIN_TOKEN；未配置 token 时面板不启动。
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

from . import PROJECT_NAME, PROJECT_NAME_EN
from .config import Config
from .content import chunk_text
from .content_admin import ContentFilters, selected_versions
from .content_store import CONTENT_PAGE_SIZE, item_version
from .content_auth import ACTIVE_SESSION_STATUSES, TERMINAL_SESSION_STATUSES, AuthError
from .content_service import normalize_source
from .conversation import chat_route, onebot_key, short_key
from .memory_compression import MAX_SOURCES, CompressionError, MemoryCompression
from .memory_compression_panel import CompressionPanel
from .life import CUSTOM_COMMAND_FIELDS, STICKER_EXT, parse_custom_commands
from .llm import ModelError, list_models
from .llm_panel import balance_view, channels, deepseek_page, model_card
from .memory_filter import (KIND_NAMES, PAGE_SIZE, PAGE_SIZES, memory_kind_label, memory_list_params,
                            memory_page_size, memory_where, read_memory_filters)
from .social import SocialConfig, SocialError
from .social_panel import parse_social_form, render_social_page
from .store import Store, scope_of
from .session_governance import organize
from .qq_security import origin as qq_origin, request_origin, secure_request, password_request_allowed

BUILTIN_COMMANDS = [
    ("加餐加餐", "喂食", "饥饿 +10（可调）"),
    ("吃饭吃饭", "喂食", "饥饿 +10（可调）"),
    ("吃大白饭", "喂食", "饥饿 +50（可调）"),
    ("充充电", "休息", "精力 +10（可调）"),
    ("睡一大觉", "休息", "精力 +50（可调）"),
    ("显示数值系统", "查询", "显示全部数值"),
    ("显示饥饿度", "查询", "显示当前饥饿"),
    ("显示亲密度", "查询", "显示当前亲密度"),
    ("显示心情", "查询", "显示当前心情"),
    ("显示经验", "查询", "显示当前经验"),
    ("显示精力", "查询", "显示当前精力"),
]

TUNABLES = [
    ("feed_normal", "加餐加餐 / 吃饭吃饭（饥饿 +）", 0, 100, 1),
    ("feed_big", "吃大白饭（饥饿 +）", 0, 200, 1),
    ("rest_normal", "充充电（精力 +）", 0, 100, 1),
    ("rest_big", "睡一大觉（精力 +）", 0, 200, 1),
    ("hunger_drain_per_min", "饥饿消耗 / 每分钟", 0, 0.5, 0.005),
    ("energy_drain_per_min", "精力消耗 / 每分钟（醒着）", 0, 0.5, 0.005),
    ("energy_recover_per_min", "精力恢复 / 每分钟（睡觉）", 0, 1.0, 0.01),
]

WEB_DIR = Path(__file__).with_name("web")
_PAGE = (WEB_DIR / "layout.html").read_text(encoding="utf-8")
_STICKERS = (WEB_DIR / "stickers.html").read_text(encoding="utf-8")
_QQ = (WEB_DIR / "qq.html").read_text(encoding="utf-8")
_ASSETS = {
    "/assets/admin.css": ("text/css", (WEB_DIR / "admin.css").read_bytes()),
    "/assets/admin.js": ("text/javascript", (WEB_DIR / "admin.js").read_bytes()),
    "/assets/qq.js": ("text/javascript", (WEB_DIR / "qq.js").read_bytes()),
    "/assets/qq_qr.js": ("text/javascript", (WEB_DIR / "qq_qr.js").read_bytes()),
}
_ASSET_VERSIONS = {url: hashlib.sha256(data).hexdigest()[:12] for url, (_, data) in _ASSETS.items()}


def _esc(s: Any) -> str:
    return html.escape(str(s), quote=True)


def _process_memory() -> dict[str, float]:
    """读取当前 bubblepost-pet 进程内存与物理内存总量，保持零第三方依赖。"""
    rss = 0.0
    total = 0.0
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", wintypes.DWORD),
                    ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            class ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            kernel32 = ctypes.WinDLL("kernel32")
            psapi = ctypes.WinDLL("psapi")
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MemoryStatusEx)]
            kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters), wintypes.DWORD
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            status = MemoryStatusEx()
            status.dwLength = ctypes.sizeof(status)
            if kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                total = float(status.ullTotalPhys)
            counters = ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            process = kernel32.GetCurrentProcess()
            if psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb):
                rss = float(counters.WorkingSetSize)
        except (ImportError, AttributeError, OSError, ValueError):
            pass
    else:
        try:
            with open("/proc/self/status", "r", encoding="ascii") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        rss = float(line.split()[1]) * 1024
                        break
            with open("/proc/meminfo", "r", encoding="ascii") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        total = float(line.split()[1]) * 1024
                        break
        except (OSError, IndexError, ValueError):
            pass
    return {
        "rss_bytes": rss,
        "total_bytes": total,
        "percent": (rss / total * 100) if rss > 0 and total > 0 else 0.0,
    }


def _parse_status(desc: str) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    parts = desc.split("｜")
    if parts:
        items.append(("名称", parts[0].strip()))
    for p in parts[1:]:
        p = p.strip()
        if not p:
            continue
        if "阶段" in p:
            items.append(("阶段", p.replace("阶段", "").strip()))
        elif "今日主动" in p:
            items.append(("今日主动", p.replace("今日主动", "").strip()))
        elif "收" in p and "发" in p:
            items.append(("消息", p))
        elif "tokens" in p.lower():
            continue  # 概览不再展示 Tokens 小格
        elif "额度" in p or p.startswith("$"):
            continue  # 额度已有独立卡片，不再重复展示
        else:
            for seg in p.split():
                seg = seg.strip()
                if not seg:
                    continue
                for key in ("饥饿", "精力", "心情", "亲密", "经验", "记忆", "收藏"):
                    if seg.startswith(key):
                        val = seg[len(key):].strip().rstrip("条个")
                        items.append((key, val))
                        break
                else:
                    if items:
                        lk, lv = items[-1]
                        items[-1] = (lk, lv + " " + seg)
    return items


def _conv_label(conv: str, family: dict[str, str], social: SocialConfig | None = None) -> str:
    if social is not None:
        label = social.conv_label(conv)
        if label is not None:
            return label
    if conv.startswith("private:"):
        qq = conv.rsplit(":", 1)[-1]
        return f"私聊·{family.get(qq, qq)}"
    if conv.startswith("group:"):
        return f"群 {conv.rsplit(':', 1)[-1]}"
    return {"self": "自己的生活", "journal": "日记", "legacy": "老数据"}.get(conv.partition(":")[0], conv)


def _memory_page(params: dict[str, list[str]]) -> int:
    try:
        return max(1, int(params.get("page", ["1"])[0]))
    except ValueError:
        return 1


def _kind_datalist(kinds: list[str]) -> str:
    options = "".join(
        f"<option value='{_esc(kind)}'>{_esc(memory_kind_label(kind))}</option>"
        for kind in sorted(set(kinds) | KIND_NAMES.keys())
    )
    return f"<datalist id='memory-kinds'>{options}</datalist>"


def _build_pager(page: int, total_pages: int, filters: dict[str, str], token: str) -> str:
    if total_pages <= 1:
        return ""
    parts: list[str] = []
    def _url(p: int) -> str:
        return "/memory?" + _esc(urllib.parse.urlencode(dict(filters, page=p, token=token)))
    if page > 1:
        parts.append(f"<a href='{_url(page - 1)}'>上一页</a>")
    start = max(1, page - 3)
    end = min(total_pages, page + 3)
    if start > 1:
        parts.append(f"<a href='{_url(1)}'>1</a>")
        if start > 2:
            parts.append("<span>…</span>")
    for p in range(start, end + 1):
        if p == page:
            parts.append(f"<span class='cur'>{p}</span>")
        else:
            parts.append(f"<a href='{_url(p)}'>{p}</a>")
    if end < total_pages:
        if end < total_pages - 1:
            parts.append("<span>…</span>")
        parts.append(f"<a href='{_url(total_pages)}'>{total_pages}</a>")
    if page < total_pages:
        parts.append(f"<a href='{_url(page + 1)}'>下一页</a>")
    return "<div class='pager'>" + "".join(parts) + "</div>"


class AdminServer:
    def __init__(self, cfg: Config, store: Store, pet: Any, qq_channel: Any | None = None) -> None:
        self.cfg = cfg
        self.store = store
        self.pet = pet
        if qq_channel is None:
            from .qq_channel import QQChannel
            qq_channel = QQChannel(cfg, store=store)
        self.qq_channel = qq_channel
        self.qq_csrf = secrets.token_urlsafe(32)
        self.panel_csrf = secrets.token_urlsafe(32)
        self.social: SocialConfig = getattr(pet, "social", None) or SocialConfig(cfg, store)
        self.compression_panel = None
        if store is not None:
            self.compression = MemoryCompression(store, getattr(pet, "brain", None),
                                                 getattr(pet, "quota_guard_tripped", None))
            self.compression_panel = CompressionPanel(
                self.compression, store, cfg.admin_token, self.panel_csrf,
                self.conv_label,
            )

    def conv_label(self, conv: str) -> str:
        return _conv_label(conv, getattr(self.cfg, "family", {}) or {}, self.social)

    def start(self) -> ThreadingHTTPServer | None:
        if not self.cfg.admin_enabled:
            return
        if not self.cfg.admin_token:
            print("[admin] ADMIN_ENABLED=true 但没配 ADMIN_TOKEN，面板不启动", flush=True)
            return
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send_bytes(self, data: bytes, status: int = 200,
                            ctype: str = "application/octet-stream") -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Pragma", "no-cache")
                # 原生表单在 no-referrer 下发送 Origin: null。记忆页仅传 origin，
                # 保留同源 POST 的校验能力，同时避免将查询串中的管理 token 用作 Referer。
                path = urllib.parse.urlsplit(self.path).path
                native_forms = path in ("/", "/quota", "/content", "/memory") or path.startswith("/memory/")
                self.send_header("Referrer-Policy", "strict-origin" if native_forms else "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                if urllib.parse.urlsplit(self.path).path.startswith("/qq/verify"):
                    self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self' https://captcha.gtimg.com https://ssl.captcha.qq.com https://t.captcha.qq.com https://turing.captcha.qcloud.com; frame-src https://t.captcha.qq.com https://ssl.captcha.qq.com https://turing.captcha.qcloud.com; connect-src 'self' https://t.captcha.qq.com https://ssl.captcha.qq.com https://turing.captcha.qcloud.com; img-src 'self' data: https://captcha.gtimg.com https://t.captcha.qq.com https://ssl.captcha.qq.com; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
                self.send_header("Content-Length", str(len(data)))
                try:
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    self.close_connection = True  # 浏览器切换验证页时可能已取消状态查询。

            def _send(self, body: str, status: int = 200, ctype: str = "text/html; charset=utf-8") -> None:
                self._send_bytes(body.encode("utf-8"), status, ctype)

            def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
                self._send(json.dumps(payload, ensure_ascii=False), status,
                           "application/json; charset=utf-8")

            def _reject_unread_post(self, body: str | dict[str, Any]) -> None:
                if isinstance(body, dict):
                    self._send_json(body, 403)
                else:
                    self._send(body, 403)
                # Windows 关闭带有未读表单的套接字可能丢掉已经发出的 403。
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_WR)
                    remaining = min(int(self.headers.get("Content-Length", "0")), 16384)
                    deadline = time.monotonic() + 0.25
                    while remaining > 0:
                        timeout = deadline - time.monotonic()
                        if timeout <= 0:
                            break
                        self.connection.settimeout(timeout)
                        received = len(self.rfile.read1(remaining))
                        if not received:
                            break
                        remaining -= received
                except (OSError, ValueError):
                    pass

            def _auth(self, params: dict[str, list[str]]) -> bool:
                token = (params.get("token") or [""])[0]
                return bool(token) and secrets.compare_digest(token.encode("utf-8"), outer.cfg.admin_token.encode("utf-8"))

            def _qq_secure(self):
                return secure_request(outer.cfg, self.headers, self.client_address[0], self.connection)

            def _qq_allowed(self):
                return password_request_allowed(outer.cfg, self.headers, self.client_address[0], self.connection)

            def _same_origin(self):
                supplied = qq_origin(self.headers.get("Origin", ""))
                actual = request_origin(outer.cfg, self.headers, self.client_address[0], self.connection)
                return bool(self._qq_allowed() and supplied and supplied == actual and self.headers.get("Sec-Fetch-Site") != "cross-site")

            def _qq_payload(self, payload):
                login = payload.get("password_login")
                if login is not None:
                    login["secure_transport"] = self._qq_secure()
                    login["connection_allowed"] = self._qq_allowed()
                    if not login["connection_allowed"]:
                        login.update(available=False, reason="当前访问地址与配置的面板公开来源不一致")
                return payload

            def _page(self, title: str, body: str) -> str:
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                active = {
                    "编辑记忆": "记忆", "记忆详情": "记忆", "站点授权": "内容",
                    "内容详情": "内容", "编辑内容": "内容", "汇报详情": "内容", "编辑汇报": "内容",
                    "压缩记忆": "记忆", "核对记忆": "记忆", "重启": "",
                }.get(title, title)
                icons = {
                    "概览": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round'><rect x='3' y='3' width='7' height='7' rx='2'/><rect x='14' y='3' width='7' height='7' rx='2'/><rect x='3' y='14' width='7' height='7' rx='2'/><rect x='14' y='14' width='7' height='7' rx='2'/></svg>",
                    "记忆": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round'><ellipse cx='12' cy='5' rx='8' ry='3'/><path d='M4 5v6c0 1.7 3.6 3 8 3s8-1.3 8-3V5'/><path d='M4 11v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6'/></svg>",
                    "指令": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'><rect x='3' y='4' width='18' height='16' rx='3'/><path d='m7 9 3 3-3 3M12.5 15H17'/></svg>",
                    "人格": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round'><circle cx='12' cy='12' r='9'/><path d='M8.6 9.6h.01M15.4 9.6h.01M8 14.2c1 1.3 2.4 2 4 2s3-.7 4-2'/></svg>",
                    "调参": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round'><path d='M4 7h9M19 7h1M4 17h3M13 17h7'/><circle cx='16' cy='7' r='2.4'/><circle cx='10' cy='17' r='2.4'/></svg>",
                    "额度": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round'><rect x='2' y='9' width='20' height='6' rx='1.5'/><rect x='3.5' y='10.5' width='6.5' height='3' rx='1' fill='currentColor' stroke='none'/><path d='M22 11v2'/></svg>",
                    "表情包": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'><rect x='3' y='3' width='18' height='18' rx='3'/><circle cx='8.5' cy='8.5' r='1.5'/><path d='m21 15-4.5-4.5L6 21'/></svg>",
                    "设置": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'><circle cx='12' cy='12' r='3'/><path d='M19.4 15a1.7 1.7 0 0 0 .34 1.88l.06.06-2.83 2.83-.06-.06a1.7 1.7 0 0 0-1.88-.34 1.7 1.7 0 0 0-1.03 1.56V21h-4v-.08A1.7 1.7 0 0 0 8.96 19.4a1.7 1.7 0 0 0-1.88.34l-.06.06-2.83-2.83.06-.06A1.7 1.7 0 0 0 4.6 15 1.7 1.7 0 0 0 3.08 14H3v-4h.08A1.7 1.7 0 0 0 4.6 8.96a1.7 1.7 0 0 0-.34-1.88l-.06-.06 2.83-2.83.06.06A1.7 1.7 0 0 0 9 4.6 1.7 1.7 0 0 0 10 3.08V3h4v.08A1.7 1.7 0 0 0 15.04 4.6a1.7 1.7 0 0 0 1.88-.34l.06-.06 2.83 2.83-.06.06A1.7 1.7 0 0 0 19.4 9c.15.6.66 1 1.28 1H21v4h-.08A1.7 1.7 0 0 0 19.4 15z'/></svg>",
                }
                icons["内容"] = "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'><path d='M4 19.5A2.5 2.5 0 0 1 6.5 17H20'/><path d='M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z'/></svg>"
                icons["家庭与社交"] = "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'><path d='M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2'/><circle cx='9' cy='7' r='4'/><path d='M22 21v-2a4 4 0 0 0-3-3.87'/><path d='M16 3.13a4 4 0 0 1 0 7.75'/></svg>"
                icons["QQ 通道"] = "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linejoin='round'><path d='M20 12a8 8 0 0 1-8 8H4l1.5-4A8 8 0 1 1 20 12z'/><path d='M8 10h8M8 14h5'/></svg>"
                items = [
                    ("概览", "/", ""), ("额度", "/quota", "nav-secondary"),
                    ("记忆", "/memory", ""), ("家庭与社交", "/social", "nav-secondary"),
                    ("指令", "/commands", "nav-secondary"), ("表情包", "/stickers", ""),
                    ("人格", "/persona", "nav-secondary"), ("调参", "/tuning", "nav-secondary"),
                    ("内容", "/content", "nav-secondary"), ("QQ 通道", "/qq", "nav-secondary"),
                    ("设置", "/settings", "nav-settings"),
                ]

                def nav_class(label, extra):
                    classes = [extra] if extra else []
                    if label == active or (label == "设置" and active in {"额度", "家庭与社交", "指令", "人格", "调参", "内容"}):
                        classes.append("active")
                    attrs = f" class='{' '.join(classes)}'" if classes else ""
                    if label == active:
                        attrs += " aria-current='page'"
                    return attrs

                nav = "".join(
                    f"<a href='{path}?{q}'{nav_class(label, extra)}>{icons[label]}<span>{label}</span></a>"
                    for label, path, extra in items
                )
                return _PAGE.format(
                    title=_esc(title), q=q, nav=nav, body=body,
                    qq_current=" aria-current='page'" if active == "QQ 通道" else "",
                    project_name=_esc(PROJECT_NAME), project_name_en=_esc(PROJECT_NAME_EN),
                    css_version=_ASSET_VERSIONS["/assets/admin.css"],
                    js_version=_ASSET_VERSIONS["/assets/admin.js"],
                )

            def do_GET(self):
                u = urllib.parse.urlparse(self.path)
                params = urllib.parse.parse_qs(u.query)
                if u.path in ("/qq/verify", "/qq/verify/state", "/qq/verify/client.js", "/qq/verify/qr.js"):
                    self._qq_verify_get(u.path, params)
                    return
                if not self._auth(params):
                    self._send("403：链接里要带 ?token=", status=403)
                    return
                if u.path in _ASSETS:
                    ctype, data = _ASSETS[u.path]
                    self.send_response(200)
                    self.send_header("Content-Type", ctype + "; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "private, max-age=31536000, immutable")
                    self.end_headers()
                    self.wfile.write(data)
                elif u.path == "/quota/summary":
                    target = outer.cfg.model_target()
                    if "revision" in params and params["revision"][0] != (target.revision or "initial"):
                        self._send("渠道已变化，请刷新页面", 409)
                        return
                    self._send(self._quota_summary(outer.pet.quota.report(target=target)))
                elif u.path == "/llm/models":
                    target = outer.cfg.model_target()
                    try:
                        if "revision" in params and params["revision"][0] != (target.revision or "initial"):
                            raise ModelError("当前渠道已变化，请刷新页面")
                        models = list_models(outer.cfg, target)
                        if target != outer.cfg.model_target():
                            raise ModelError("当前渠道已变化，请刷新页面")
                        self._send_json({"models": models, "provider": target.provider})
                    except ModelError as exc:
                        self._send_json({"error": str(exc)}, 400)
                elif u.path == "/":
                    self._home()
                elif u.path == "/quota":
                    self._quota(params)
                elif u.path == "/memory":
                    with outer.store.admin_memories():
                        self._memory(params)
                elif u.path == "/memory/detail":
                    self._memory_detail(params)
                elif u.path == "/memory/records":
                    self._memory_records(params)
                elif u.path == "/memory/edit":
                    with outer.store.admin_memories():
                        self._memory_edit_form(params)
                elif u.path == "/memory/compress":
                    self._compression("view", params, {})
                elif u.path == "/settings":
                    self._settings()
                elif u.path == "/social":
                    self._social_get(params)
                elif u.path == "/qq":
                    self._qq()
                elif u.path == "/qq/status":
                    self._qq_status()
                elif u.path == "/qq/diagnostics":
                    self._qq_diagnostics()
                elif u.path == "/content":
                    self._content_get((params.get("flash") or [""])[0], params)
                elif u.path == "/content/item/view":
                    self._content_item_view(params)
                elif u.path == "/content/item/edit":
                    self._content_item_edit(params, (params.get("flash") or [""])[0])
                elif u.path == "/content/report/view":
                    self._content_report_view(params)
                elif u.path == "/content/report/edit":
                    self._content_report_edit(params, (params.get("flash") or [""])[0])
                elif u.path == "/content/auth":
                    self._content_auth_get(params)
                elif u.path == "/content/auth/status":
                    self._content_auth_status(params)
                elif u.path == "/content/auth/screen":
                    self._content_auth_screen(params)
                elif u.path == "/commands":
                    self._commands()
                elif u.path == "/persona":
                    self._persona_get()
                elif u.path == "/tuning":
                    self._tuning_get()
                elif u.path == "/stickers":
                    self._stickers(params)
                elif u.path == "/sticker/img":
                    self._sticker_img(params)
                else:
                    self._send("404", status=404)

            def do_POST(self):
                u = urllib.parse.urlparse(self.path)
                params = urllib.parse.parse_qs(u.query)
                if u.path == "/qq/verify/submit":
                    self._qq_verify_post()
                    return
                if not self._auth(params):
                    self._reject_unread_post("403")
                    return
                if u.path.startswith("/memory/compress/") or u.path in (
                        "/content/preview", "/content/semantic-sessions", "/memory/review", "/memory/organize",
                        "/llm/model", "/llm/provider", "/llm/prices"):
                    if not self._same_origin():
                        self._reject_unread_post("请求来源校验失败")
                        return
                    try:
                        size = int(self.headers.get("Content-Length", "0"))
                        if not 0 < size <= 128 * 1024:
                            raise ValueError
                        form = urllib.parse.parse_qs(self.rfile.read(size).decode("utf-8"), keep_blank_values=True)
                    except ValueError:
                        self._send("表单无效", 400)
                        return
                    csrf = form.get("csrf", [""])[0].encode("utf-8")
                    if not secrets.compare_digest(csrf, outer.panel_csrf.encode("ascii")):
                        self._send("表单校验失败，请刷新页面。", 403)
                        return
                    if u.path.startswith("/llm/"):
                        if form.get("confirmed") != ["yes"] or any(len(v) != 1 for v in form.values()):
                            self._send_json({"error": "请先确认本次变更"}, 400)
                            return
                        try:
                            target = outer.pet.models.change(u.path.split("/")[-1], {k: v[0] for k, v in form.items()})
                        except ModelError as exc:
                            self._send_json({"error": str(exc)}, 400)
                        except Exception:
                            self._send_json({"error": "设置未能保存，请检查存储状态后重试"}, 500)
                        else:
                            self._send_json({"ok": True, "provider": target.provider, "model": target.model})
                    elif u.path == "/content/preview":
                        self._content_preview(form)
                    elif u.path == "/content/semantic-sessions":
                        if "sessions" not in form:
                            self._send("缺少会话列表", 400)
                            return
                        try:
                            outer.pet.content.set_semantic_sessions(form["sessions"][0])
                        except ValueError as exc:
                            self._send(str(exc), 400)
                            return
                        self._content_get("语义检索会话已保存。")
                    elif u.path == "/memory/review":
                        self._review_context(form)
                    elif u.path == "/memory/organize":
                        self._organize_memory(form, params)
                    else:
                        self._compression(u.path.removeprefix("/memory/compress/"), params, form)
                    return
                if u.path == "/qq/action":
                    if not self._same_origin() or not secrets.compare_digest(self.headers.get("X-QQ-CSRF", "").encode("utf-8"), outer.qq_csrf.encode("ascii")):
                        self._reject_unread_post({"ok": False, "error": "请求来源或 CSRF 校验失败", "code": "csrf"})
                        return
                    try:
                        if not 0 < int(self.headers.get("Content-Length", "0")) <= 16384:
                            raise ValueError()
                    except ValueError:
                        self._send_json({"ok": False, "error": "请求大小无效", "code": "invalid_body"}, 400)
                        return
                try:
                    length = int(self.headers.get("Content-Length", 0) or 0)
                    if (length < 0
                            or (u.path in ("/content/item/delete-preview", "/content/item/delete") and length > 16384)
                            or (u.path in ("/social", "/social/reset") and length > 128 * 1024)):
                        raise ValueError
                except ValueError:
                    self._send("提交的表单大小无效", 400)
                    return
                keep_blank = u.path in ("/social", "/social/reset")
                form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"),
                                             keep_blank_values=keep_blank)
                if u.path == "/persona":
                    self._persona_post(form)
                elif u.path == "/social":
                    self._social_post(form)
                elif u.path == "/social/reset":
                    self._social_reset(form)
                elif u.path == "/tuning":
                    self._tuning_post(form, params)
                elif u.path == "/restart":
                    self._restart()
                elif u.path == "/qq/action":
                    self._qq_action(form)
                elif u.path == "/memory/batch-delete":
                    self._memory_batch_delete(form, params)
                elif u.path == "/memory/add":
                    self._memory_add(form, params)
                elif u.path == "/memory/update":
                    self._memory_update(form, params)
                elif u.path == "/command/add":
                    self._command_add(form, params)
                elif u.path == "/command/delete":
                    self._command_delete(form, params)
                elif u.path == "/command/restore":
                    self._command_restore(form, params)
                elif u.path == "/sticker/add":
                    self._sticker_add(form, params)
                elif u.path == "/sticker/save":
                    self._sticker_save(form, params)
                elif u.path == "/sticker/delete":
                    self._sticker_delete(form, params)
                elif u.path == "/content/source/add":
                    self._content_source_add(form)
                elif u.path == "/content/source/toggle":
                    self._content_source_toggle(form)
                elif u.path == "/content/source/delete":
                    self._content_source_delete(form)
                elif u.path == "/content/item/retry":
                    self._content_item_retry(form, params)
                elif u.path in ("/content/item/delete-preview", "/content/item/delete"):
                    self._content_item_delete(form, params, preview=u.path.endswith("-preview"))
                elif u.path == "/content/item/save":
                    self._content_item_save(form, params)
                elif u.path == "/content/report/retry":
                    self._content_report_retry(form)
                elif u.path == "/content/report/save":
                    self._content_report_save(form)
                elif u.path == "/content/report/delete":
                    self._content_report_delete(form)
                elif u.path == "/content/runtime":
                    self._content_runtime_save(form)
                elif u.path == "/content/auth/start":
                    self._content_auth_start(form)
                elif u.path == "/content/auth/cancel":
                    self._content_auth_cancel(form)
                elif u.path == "/content/auth/revoke":
                    self._content_auth_revoke(form)
                elif u.path == "/content/auth/action":
                    self._content_auth_action(form)
                else:
                    self._send("404", status=404)

            def _compression(self, action, params, form):
                panel = outer.compression_panel
                if panel is None:
                    self._send("记忆库未连接", 503)
                    return
                service = panel.service
                location = "/memory?" + self._memory_qs(params)
                try:
                    if action == "prepare":
                        draft_id = panel.prepare(params, form)
                        location = panel.url("/memory/compress", draft=draft_id)
                    else:
                        draft_id = (form if self.command == "POST" else params).get("draft", [""])[0]
                        draft = service.get(draft_id)
                        location = panel.url("/memory/compress", draft=draft_id)
                        if action == "view" and self.command == "GET":
                            self._send(self._page("压缩记忆", panel.show(draft)))
                            return
                        if action == "generate":
                            panel.generate(draft_id, form)
                        elif action == "review":
                            self._send(self._page("压缩记忆", panel.review(draft, form.get("text", [""])[0])))
                            return
                        elif action == "confirm":
                            location = panel.confirm(draft, form.get("text", [""])[0])
                        elif action == "cancel":
                            service.cancel(draft_id)
                            location = panel.list_url(draft, flash="已取消本次压缩。")
                        else:
                            self._send("404", 404)
                            return
                except CompressionError as exc:
                    body = (f'<div class="card"><h2 class="card-title">压缩记忆</h2><p>{_esc(exc)}</p>'
                            f'<a class="btn btn-outline" href="{_esc(location)}">返回</a></div>')
                    self._send(self._page("压缩记忆", body), 409)
                    return
                self.send_response(303)
                self.send_header("Location", location)
                self.end_headers()

            def _home(self):
                rows = []
                fam = getattr(outer.cfg, "family", {}) or {}
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                total_mem = 0
                with outer.store.admin_memories():
                    scopes = outer.store.memory_scopes()
                for r in scopes:
                    total_mem += r["n"]
                    label = outer.conv_label(r["conv"])
                    link = f"/memory?conv={urllib.parse.quote(r['conv'])}&{q}"
                    rows.append(
                        f"<tr><td><a href='{link}'>{_esc(label)}</a></td>"
                        f"<td><span class='chip chip-cyan'>{_esc(r['scope'])}</span></td><td><b>{r['n']}</b></td>"
                        f"<td class='muted'>{time.strftime('%m-%d %H:%M', time.localtime(r['last']))}</td></tr>"
                    )
                memory = _process_memory()
                rss_mib = memory["rss_bytes"] / 1024 / 1024
                total_gib = memory["total_bytes"] / 1024 / 1024 / 1024
                if memory["rss_bytes"] > 0:
                    memory_pct = f"{memory['percent']:.2f}%"
                    memory_label = f"{PROJECT_NAME}进程 · {rss_mib:.1f} MiB"
                    memory_detail = (
                        f"当前主进程占用 {rss_mib:.1f} MiB，物理内存共 {total_gib:.2f} GiB，"
                        f"占比 {memory_pct}。每次打开本页实时读取。"
                    )
                else:
                    memory_pct = "--"
                    memory_label = f"{PROJECT_NAME}进程内存"
                    memory_detail = "当前系统无法读取进程内存。"
                desc = outer.pet.describe()
                status_items = _parse_status(desc)
                status_html = "".join(
                    f"<div class='status-item'><div class='s-label'>{_esc(k)}</div><div class='s-val'>{_esc(v)}</div></div>"
                    for k, v in status_items
                )
                quota = outer.pet.quota
                target = outer.cfg.model_target()
                quota_url = (f" data-quota-url='/quota/summary?{q}&revision={target.revision or 'initial'}'"
                             if quota.remote_enabled(target) else "")
                quota_summary = self._quota_summary(quota.report(allow_remote=False, target=target))
                if target.api_key:
                    model_status = outer.store.state_value("model_reply_status") or "已配置，等待首次聊天调用"
                else:
                    model_status = "尚未配置。请设置 OPENCODE_API_KEY 或 DEEPSEEK_API_KEY 后重启。"
                body = f"""
<div class="grid">
<div class="stat"><div class="stat-val">{total_mem}</div><div class="stat-lbl">记忆总数</div></div>
<div class="stat"><div class="stat-val">{len(rows)}</div><div class="stat-lbl">会话数</div></div>
<div class="stat" title="{_esc(memory_detail)}"><div class="stat-val">{memory_pct}</div><div class="stat-lbl">{_esc(memory_label)}</div></div>
<div class="stat"><div class="stat-val"><span class="dot"></span></div><div class="stat-lbl">运行中</div></div>
</div>
<p class="muted" style="margin:-8px 2px 20px">内存占比 = {_esc(PROJECT_NAME)}主进程工作集 ÷ 服务器物理内存，不含 NapCat / QQ 等其他进程。{_esc(memory_detail)}</p>
<div class="card"><div class="card-title">数值系统</div>
<div class="status-grid">{status_html}</div></div>
{model_card(target, model_status, q, outer.panel_csrf)}
<div class="card llm-card"><div class="card-title">{target.label} 额度<a href='/quota?{q}' class='muted'>详情 / 刷新官方 →</a></div>
<div{quota_url}>{quota_summary}</div></div>
<div class="card"><div class="card-title">记忆分布</div>
<p class="muted">存储位置：{_esc(outer.store.storage_label)}</p>
<p class="muted" style="margin-bottom:10px">点击会话名称查看明细</p>
<table><tr><th>会话</th><th>域</th><th>条数</th><th>最近更新</th></tr>{''.join(rows) or '<tr><td colspan=4 class=muted>暂无数据</td></tr>'}</table></div>
<div class="card"><div class="card-title">系统操作</div>
<form method="post" action="/restart?{q}" onsubmit="return confirm('确认重启？进程会断几秒')">
<button class="btn-danger" type="submit">重启{_esc(PROJECT_NAME)}</button>
<span class="muted" style="margin-left:12px">修改 .env 或代码后使用；人格修改无需重启</span></form></div>"""
                self._send(self._page("概览", body))

            def _quota_summary(self, report):
                if report.get("provider") == "deepseek":
                    return balance_view(report, compact=True)
                label = {"remote": "官方接口", "local": "本地累计", "mixed": "官方+本地"}[report["source"]]
                checked = time.strftime("%m-%d %H:%M:%S", time.localtime(report["checked_at"]))
                return (f"<p class='muted quota-source'>数据源 {label} · 更新于 {checked}</p>"
                        + self._quota_rows(report))

            @staticmethod
            def _quota_rows(rep):
                """渲染 5小时/本周/本月 三行额度条（概览与额度页共用；30天滚动不再展示）。"""
                rows = []
                for key in ("5h", "week", "month"):
                    w = rep["windows"][key]
                    pct = min(100.0, max(0.0, float(w["pct"]) * 100.0))
                    badge = (
                        "<span class='chip chip-green'>官方</span>"
                        if w["source"] == "remote"
                        else "<span class='chip chip-violet'>本地</span>"
                    )
                    limited = "<span class='chip chip-red'>已限流</span>" if w.get("limited") else ""
                    color = (
                        "var(--danger)"
                        if pct >= 95
                        else "#F5A623" if pct >= 80 else "var(--accent)"
                    )
                    rows.append(
                        f"<div class='quota-row'><div class='q-head'><span class='q-label'>{_esc(w['label'])}</span>"
                        f"{badge}{limited}<span class='q-reset muted'>{_esc(w['reset_text'])}</span></div>"
                        f"<div class='q-bar'><i style='width:{pct:.1f}%;background:{color}'></i></div>"
                        f"<div class='q-nums'><span>剩 <b class='q-remaining'>${float(w['remaining']):.2f}</b></span>"
                        f"<span class='muted'>已用 ${float(w['used']):.2f} / 上限 ${float(w['limit']):.2f}（{pct:.1f}%）</span></div></div>"
                    )
                return "".join(rows)

            def _quota(self, params):
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                refresh = (params.get("refresh") or [""])[0] == "1"
                target = outer.cfg.model_target()
                rep = outer.pet.quota.report(refresh_remote=refresh, target=target)
                switch = channels(outer.cfg, target, q, outer.panel_csrf)
                if target.provider == "deepseek":
                    body = deepseek_page(outer.store, target, rep, params, outer.cfg.admin_token, outer.panel_csrf)
                    self._send(self._page("额度", switch + body))
                    return
                source_cn = {"remote": "官方接口", "local": "本地累计", "mixed": "官方+本地"}
                rows_html = self._quota_rows(rep)
                checked = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(rep["checked_at"]))
                # 面板已不展示 30 天窗口，说明文案同步剔除该尾注（数据层 quota.py 不动）
                notes = "".join(
                    f"<li>{_esc(n.replace('；30天按本地累计', ''))}</li>"
                    for n in rep.get("notes", [])
                )
                cache_hint = ""
                cached = outer.store.get_cache(outer.pet.quota.cache_key(target))
                if cached:
                    payload, ts = cached
                    try:
                        obj = json.loads(payload)
                    except (json.JSONDecodeError, TypeError):
                        obj = {}
                    when = time.strftime("%m-%d %H:%M:%S", time.localtime(ts))
                    cache_hint = f"<span class='muted'>上次拉取 {when}"
                    if obj.get("error") and not obj.get("ok"):
                        cache_hint += f" · 失败：{_esc(str(obj.get('error'))[:120])}"
                    cache_hint += "</span>"
                body = f"""
<div class="card"><div class="card-title">OpenCode Go 额度</div>
<p class="muted">套餐 {_esc(rep['plan'])} · 模型 {_esc(rep['model'])} · 月额度 ${float(rep['monthly_limit']):.2f}
{"（估算）" if rep.get("limit_estimated") else ""} · 数据源 <b>{source_cn.get(rep['source'], rep['source'])}</b> · 更新于 {checked}</p>
{rows_html}
<div style="margin-top:16px;display:flex;align-items:center;gap:14px;flex-wrap:wrap">
<a class="btn" href="/quota?refresh=1&{q}">强制刷新官方数据</a>
{cache_hint}
</div>
<ul class="muted" style="margin-top:12px;font-size:12.5px;padding-left:18px">{notes}</ul>
</div>
<div class="card"><div class="card-title">说明</div>
<p class="muted" style="font-size:12.5px;line-height:1.9">
官方接口 <code>GET opencode.ai/zen/go/v1/usage</code> 直接返回 5小时 / 每周 / 每月三个窗口的已用百分比与重置时间（rolling / weekly / monthly）。
「强制刷新」会绕过 300 秒缓存实时拉取；接口不可达时自动退回本地 allowance 累计。面板只展示官方提供的这三个窗口。</p></div>"""
                self._send(self._page("额度", switch + body))

            def _settings(self):
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                items = [
                    ("家庭与社交", "/social", "管理家庭成员角色、群聊回复策略、主动搭话比例与屏蔽名单"),
                    ("QQ 通道", "/qq", "扫码登录、快速登录、查看在线状态与掉线恢复"),
                    ("额度", "/quota", "切换模型渠道，查看 Go 额度或 DeepSeek 余额与花费"),
                    ("指令", "/commands", "管理自定义指令，隐藏或恢复内置指令"),
                    ("人格", "/persona", "编辑自定义人格，或恢复内置人格"),
                    ("调参", "/tuning", "调整喂食、休息和数值消耗参数"),
                    ("内容", "/content", "管理允许来源、自主阅读、内容记录和汇报"),
                    ("站点授权", "/content/auth", "本人扫码或人工验证，管理授权状态与过期会话"),
                ]
                cards = "".join(
                    f"<a class='settings-item' href='{path}?{q}'>"
                    f"<span class='settings-item-copy'><b>{title}</b>"
                    f"<span class='settings-item-desc muted'>{desc}</span></span>"
                    f"<span class='settings-arrow' aria-hidden='true'>›</span></a>"
                    for title, path, desc in items
                )
                body = f"""
<div class="card android-connection" id="android-connection-card" hidden>
  <div class="card-title">当前连接</div>
  <p class="muted" id="android-connection-summary"></p>
  <p class="settings-connection-action"><a class="btn btn-outline" href="/settings?connection=1&amp;{q}">管理连接</a></p>
</div>
<div class="card">
  <div class="card-title">管理功能</div>
  <div class="settings-grid">{cards}</div>
</div>
<div class="card">
  <div class="card-title">界面偏好</div>
  <p class="muted settings-theme-desc">主题只保存在当前实例的浏览器或 App 中。</p>
  <button type="button" class="btn-outline" onclick="toggleTheme()">切换浅色 / 深色</button>
</div>"""
                self._send(self._page("设置", body))

            def _qq(self):
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                body = _QQ.format(
                    q=q,
                    csrf=_esc(outer.qq_csrf),
                    password_disabled="disabled",  # 浏览器与状态接口均确认可用后才允许输入
                    qr_version=_ASSET_VERSIONS["/assets/qq_qr.js"],
                    qq_version=_ASSET_VERSIONS["/assets/qq.js"],
                )
                self._send(self._page("QQ 通道", body))

            def _qq_status(self):
                try:
                    if outer.qq_channel.configured:
                        payload = outer.qq_channel.poll(allow_recovery=False)
                    else:
                        payload = outer.qq_channel.status()
                    self._send_json(self._qq_payload(payload))
                except Exception as exc:
                    from .qq_channel import QQOperationError
                    if isinstance(exc, QQOperationError):
                        self._send_json({"ok": False, "error": str(exc), "code": exc.code}, exc.status)
                    else:
                        self._send_json({"ok": False, "error": "QQ 状态读取失败", "code": "status_failed"}, 502)

            def _qq_diagnostics(self):
                try:
                    if outer.qq_channel.configured:
                        outer.qq_channel.poll(allow_recovery=False)
                    self._send_json(outer.qq_channel.diagnostics())
                except Exception:
                    # 即使状态不可达，也只返回本地脱敏诊断，不回显上游响应。
                    self._send_json(outer.qq_channel.diagnostics())

            def _qq_action(self, form):
                from .qq_channel import QQOperationError
                action = (form.get("action") or [""])[0].strip()
                account = (form.get("account") or [""])[0].strip()
                remember = (form.get("remember") or ["1"])[0] == "1"
                try:
                    if action in ("password_login", "saved_login", "verification_link") and not self._qq_allowed():
                        raise QQOperationError("当前访问地址与配置的面板公开来源不一致", status=403, code="origin_mismatch")
                    if action == "password_login":
                        password = (form.pop("password", None) or [""])[0]
                        try:
                            payload = outer.qq_channel.password.start(uin=account, password=password,
                                      save=(form.get("save") or ["1"])[0] == "1",
                                      confirm_replace=(form.get("confirm_replace") or [""])[0] == "1")
                        finally:
                            password = ""
                    elif action == "saved_login":
                        payload = outer.qq_channel.password.start(saved=True)
                    elif action == "forget_password":
                        if (form.get("confirm") or [""])[0] != "1":
                            raise QQOperationError("请确认清除保存的登录凭据", status=400, code="confirmation_required")
                        payload = outer.qq_channel.password.forget()
                    elif action == "verification_link":
                        challenge_id = (form.get("challenge_id") or [None])[0]
                        payload = {"ok": True, "url": outer.qq_channel.password.verification_link(challenge_id)}
                    elif action == "start":
                        payload = outer.qq_channel.start_qrcode()
                    elif action == "refresh":
                        payload = outer.qq_channel.start_qrcode(refresh=True)
                    elif action == "cancel":
                        payload = outer.qq_channel.cancel()
                    elif action == "quick":
                        payload = outer.qq_channel.quick_login(account, remember=remember)
                    elif action == "auto":
                        payload = outer.qq_channel.set_auto_login(account)
                    elif action == "restart":
                        payload = outer.qq_channel.restart()
                    else:
                        self._send_json({"ok": False, "error": "不支持的 QQ 操作", "code": "invalid_action"}, 400)
                        return
                    self._send_json(self._qq_payload(payload))
                except QQOperationError as exc:
                    self._send_json({"ok": False, "error": str(exc), "code": exc.code}, exc.status)
                except Exception:
                    self._send_json({"ok": False, "error": "QQ 操作失败，请重新读取状态", "code": "operation_failed"}, 502)

            def _qq_verify_cookie(self):
                try:
                    cookie = SimpleCookie(self.headers.get("Cookie", ""))
                    name = "__Secure-bp_qq_verify" if self._qq_secure() else "bp_qq_verify"
                    return cookie[name].value if name in cookie else ""
                except Exception:
                    return ""

            def _qq_verify_get(self, path, params):
                from .qq_channel import QQOperationError
                try:
                    if not self._qq_allowed() or "token" in params:
                        raise QQOperationError("验证入口需要匹配面板来源和专用验证会话", status=403)
                    if path == "/qq/verify" and "entry" in params:
                        session = outer.qq_channel.password.redeem(params["entry"][0])
                        self.send_response(303)
                        self.send_header("Location", "/qq/verify")
                        secure = self._qq_secure()
                        name = "__Secure-bp_qq_verify" if secure else "bp_qq_verify"
                        self.send_header("Set-Cookie", name + "=" + session + "; Path=/qq/verify; Max-Age=300; HttpOnly; SameSite=Strict" + ("; Secure" if secure else ""))
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Referrer-Policy", "no-referrer")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    state = outer.qq_channel.password.verification_state(self._qq_verify_cookie())
                    if path == "/qq/verify/state":
                        self._send_json(state)
                    elif path == "/qq/verify/client.js":
                        self._send_bytes((WEB_DIR / "qq_verify.js").read_bytes(), ctype="text/javascript; charset=utf-8")
                    elif path == "/qq/verify/qr.js":
                        self._send_bytes(_ASSETS["/assets/qq_qr.js"][1], ctype="text/javascript; charset=utf-8")
                    else:
                        self._send((WEB_DIR / "qq_verify.html").read_text(encoding="utf-8"))
                except QQOperationError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, exc.status)
                except Exception:
                    self._send_json({"ok": False, "error": "验证入口不可用，请返回 QQ 页重新获取"}, 403)

            def _qq_verify_post(self):
                from .qq_channel import QQOperationError
                try:
                    if not self._same_origin():
                        self._reject_unread_post({"ok": False, "error": "验证请求来源不可信"})
                        return
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 16384:
                        raise QQOperationError("验证请求大小无效", status=400)
                    form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
                    self._send_json(outer.qq_channel.password.verify(self._qq_verify_cookie(),
                                    self.headers.get("X-QQ-Nonce", ""), form))
                except QQOperationError as exc:
                    self._send_json({"ok": False, "error": str(exc), "code": exc.code}, exc.status)
                except Exception:
                    self._send_json({"ok": False, "error": "验证处理失败，请返回 QQ 页查询状态"}, 400)

            def _memory_qs(self, params, page=None):
                filters = memory_list_params(params)
                return urllib.parse.urlencode(dict(filters, page=page or _memory_page(params),
                                                   token=outer.cfg.admin_token))

            def _memory_kinds(self):
                with outer.store._lock:
                    return [r["kind"] for r in outer.store.db.execute(
                        "SELECT DISTINCT kind FROM memory ORDER BY kind")]

            def _record_links(self, size):
                q = _esc(urllib.parse.urlencode({"token": outer.cfg.admin_token, "page_size": size}))
                return (f"<p><a href='/memory?{q}'>长期记忆</a> · "
                        f"<a href='/memory/records?source=history&amp;{q}'>对话历史</a> · "
                        f"<a href='/memory/records?source=diary&amp;{q}'>日记</a></p>")

            def _memory_size_control(self, path, filters, size):
                hidden = "".join(f'<input type="hidden" name="{key}" value="{_esc(value)}">'
                                 for key, value in dict(filters, token=outer.cfg.admin_token).items())
                options = "".join(f'<option value="{n}"{" selected" if n == size else ""}>{n} 条</option>'
                                  for n in PAGE_SIZES)
                return (f'<form method="get" action="{path}" class="memory-size">{hidden}'
                        f'<label for="memory-page-size">每页</label>'
                        f'<select name="page_size" id="memory-page-size" data-default="{PAGE_SIZE}">{options}</select>'
                        '<noscript><button class="btn-sm">应用</button></noscript></form>')

            def _review_form(self, table, record):
                if not record.get("pg_reviewable"):
                    return ""
                pending = record["pg_visibility"] == "review"
                action = "release" if pending else "revoke"
                label = "确认归属并放行" if pending else "撤销放行"
                q = _esc(urllib.parse.urlencode({"token": outer.cfg.admin_token}))
                target = ""
                if pending:
                    scope = record.get("scope") or str(record.get("conv") or "").partition(":")[0]
                    if table == "diary" or scope == "journal" or record.get("kind") == "diary":
                        example = "journal:onebot:机器人QQ"
                    else:
                        example = {"private": "private:onebot:机器人QQ:对方QQ", "self": "self:onebot:机器人QQ"}.get(
                            scope, "group:onebot:机器人QQ:群号")
                    target = (f'<label>已核实的目标范围 <input name="destination" required maxlength="64" '
                              f'placeholder="{example}"></label>')
                return (f'<form method="post" action="/memory/review?{q}">'
                        f'<p>原会话　{_esc(outer.conv_label(record.get("conv") or "归属未记录"))}</p>'
                        f'<input type="hidden" name="csrf" value="{_esc(outer.panel_csrf)}">'
                        f'<input type="hidden" name="source" value="{table}">'
                        f'<input type="hidden" name="id" value="{record["id"]}">'
                        f'<input type="hidden" name="version" value="{record["pg_version"]}">'
                        f'<input type="hidden" name="action" value="{action}">'
                        f'{target} <button type="submit">{label}</button></form>')

            def _review_context(self, form):
                review = getattr(outer.store, "review_context", None)
                if review is None:
                    self._send("当前存储没有 PG 旧记录", 404)
                    return
                try:
                    table = form.get("source", [""])[0]
                    mid = int(form.get("id", ["0"])[0])
                    version = int(form.get("version", ["0"])[0])
                    if not (0 < mid < 2**63 and 0 < version < 2**63):
                        raise ValueError("记录编号或版本无效")
                    destination = onebot_key(form.get("destination", [""])[0].strip(), outer.store.onebot_route)
                    review(table, mid, version, form.get("action", [""])[0], destination)
                except ValueError as error:
                    self._send(self._page("归属复核", f"<p>{_esc(str(error))}</p>"), 409)
                    return
                path = "/memory/detail" if table == "memory" else "/memory/records"
                q = urllib.parse.urlencode(dict(token=outer.cfg.admin_token, source=table, id=mid))
                self.send_response(303)
                self.send_header("Location", f"{path}?{q}")
                self.end_headers()

            def _organize_memory(self, form, params):
                filters = read_memory_filters(params)
                cleanup = filters.get("type") == "commands"
                proof = form.get("confirm", [""])[0]
                try:
                    dest = "" if cleanup else onebot_key(form.get("destination", [""])[0].strip(), outer.store.onebot_route)
                    ids = [] if cleanup else [int(v) for v in form.get("ids", [])]
                    if any(not 0 < i < 2**63 for i in ids):
                        raise ValueError("记忆编号无效")
                    rows, signature = organize(outer.store, filters, ids, dest, proof)
                except ValueError as exc:
                    self._send(self._page("核对记忆", f"<p>{_esc(str(exc))}</p>"), 409)
                    return
                if proof:
                    self._memory_redirect(params)
                    return
                title = (f"删除全部筛选结果中的 {len(rows)} 条旧指令记忆" if cleanup else
                         f"将 {len(rows)} 条老数据指派到 {_esc(outer.conv_label(dest))}（{_esc(dest.split(':')[-1])}）")
                samples = "".join(f'<p>#{r["id"]} · {_esc(outer.conv_label(r["conv"]))} · {_esc(r["text"][:120])}</p>'
                                  for r in rows[:100])
                hidden = "".join(f'<input type="hidden" name="ids" value="{i}">' for i in ids)
                body = f"""<section class="card"><h2>{title}</h2><p>请核对下方记录，最多展示前 100 条。此操作将修改数据库。</p>
{samples}<form method="post" action="/memory/organize?{_esc(self._memory_qs(params))}">
<input type="hidden" name="csrf" value="{_esc(outer.panel_csrf)}">
<input type="hidden" name="destination" value="{_esc(dest)}">{hidden}
<input type="hidden" name="confirm" value="{signature}">
<button class="btn-danger">确认{'删除' if cleanup else '指派'}</button>
<a class="btn btn-outline" href="/memory?{_esc(self._memory_qs(params))}">取消</a></form></section>"""
                self._send(self._page("核对记忆", body))

            def _memory_records(self, params):
                table = params.get("source", [""])[0]
                titles = {"history": "对话历史", "diary": "日记"}
                if table not in titles:
                    self._send("404", 404)
                    return
                size = memory_page_size(params)
                total, page, rows = outer.store.admin_record_page(table, _memory_page(params), size)
                pages = max(1, (total + size - 1) // size)
                body = [f"<div class='card'><div class='card-title'>{titles[table]}</div>",
                        f"<p class='muted'>存储位置：{_esc(outer.store.storage_label)}</p>", self._record_links(size),
                        f"<div class='toolbar'><span>共 {total} 条 · 第 {page}/{pages} 页</span>",
                        self._memory_size_control("/memory/records", {"source": table}, size), "</div>"]
                for row in rows:
                    record = dict(row)
                    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record["ts"]))
                    role = _esc(record.get("role", ""))
                    default_conv = "journal" if table == "diary" else "legacy"
                    conv = _esc(outer.conv_label(record.get("conv", default_conv)))
                    review = " · 待核对归属" if record.get("pg_visibility") == "review" else ""
                    body.append(f"<details><summary>#{record['id']} · {when} · {conv} {role}{review}</summary>"
                                f"<pre class='memory-detail-text'>{_esc(record['text'])}</pre>"
                                f"{self._review_form(table, record)}</details>")
                for label, target in (("上一页", page-1), ("下一页", page+1)):
                    if 1 <= target <= pages:
                        q = urllib.parse.urlencode(dict(source=table, page=target, page_size=size, token=outer.cfg.admin_token))
                        body.append(f" <a class='btn btn-outline' href='/memory/records?{_esc(q)}'>{label}</a>")
                self._send(self._page(titles[table], "".join(body) + "</div>"))

            def _memory(self, params):
                size = memory_page_size(params)
                filters = read_memory_filters(params)
                conv = filters.get("conv", "")
                kind = filters.get("kind", "")
                where, args = memory_where(filters)
                with outer.store._lock:
                    if not filters:
                        total, page, rows = outer.store.admin_record_page("memory", _memory_page(params), size)
                    else:
                        total = outer.store.db.execute("SELECT count(*) FROM memory" + where, args).fetchone()[0]
                        page = min(_memory_page(params), max(1, (total + size - 1) // size))
                        rows = outer.store.db.execute(
                            "SELECT * FROM memory" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
                            [*args, size, (page - 1) * size],
                        ).fetchall()
                    total_pages = max(1, (total + size - 1) // size)
                    scopes = outer.store.memory_scopes()
                    kinds = self._memory_kinds()
                q = _esc(self._memory_qs(params, page))
                trs = []
                for r in rows:
                    detail_link = f"/memory/detail?id={r['id']}&amp;{q}"
                    preview = _esc(r["text"][:100])
                    if len(r["text"]) > 100:
                        preview += f'… <small class="muted">（全文 {len(r["text"])} 字）</small>'
                    # 浏览器仅需判断会话是否相同，无需将会话号写入跨页勾选缓存。
                    session = "" if r["scope"] == "legacy" else hashlib.sha256(
                        json.dumps([outer.panel_csrf, r["scope"], r["conv"]]).encode()).hexdigest()[:16]
                    trs.append(
                        f"<tr>"
                        f"<td class='mem-select'><input type='checkbox' class='mem-cb' name='ids' value='{r['id']}' "
                        f"data-session='{session}' aria-label='选择记忆 {r['id']}'></td>"
                        f"<td class='mem-time muted'>{time.strftime('%m-%d %H:%M', time.localtime(r['ts']))}</td>"
                        f"<td class='mem-conv'>{_esc(outer.conv_label(r['conv']))}</td>"
                        f"<td class='mem-kind'><span class='chip chip-cyan'>{_esc(memory_kind_label(r['kind']))}</span></td>"
                        f"<td class='mem-text'>{preview}</td>"
                        f"<td class='col-action'><a href='{detail_link}' class='btn btn-outline btn-sm memory-detail-link'>查看详情</a></td></tr>"
                    )
                pager_html = _build_pager(page, total_pages, memory_list_params(params), outer.cfg.admin_token)
                conversations = list(dict.fromkeys(r["conv"] for r in scopes))
                if conv and conv not in conversations:
                    conversations.append(conv)
                conv_options = [("", "全部会话")] + [(c, outer.conv_label(c)) for c in conversations]
                conv_opts = "".join(f"<option value='{_esc(v)}' {'selected' if v==conv else ''}>{_esc(l)}</option>" for v, l in conv_options)
                type_options = [("", "全部范围"), ("self", "自己"), ("private", "私聊"), ("group", "群聊"), ("journal", "日记")]
                type_options.append(("commands", "旧指令记忆"))
                maintenance = ""
                if filters.get("type") == "commands" and total:
                    maintenance = f'<button class="btn-outline btn-sm" formaction="/memory/organize?{q}">核对并清理全部筛选结果</button>'
                elif conv == "legacy" and outer.store.onebot_route:
                    destinations = "".join(f'<option value="{_esc(c)}">{_esc(outer.conv_label(c))}</option>'
                                           for c in conversations if c.startswith(("private:", "group:"))
                                           and chat_route(c) == outer.store.onebot_route)
                    maintenance = f"""<label>老数据归属<select name="destination"><option value="">选择会话</option>
{destinations}</select></label><button class="btn-outline btn-sm" formaction="/memory/organize?{q}">指派本页勾选项</button>"""
                type_opts = "".join(f"<option value='{v}' {'selected' if v==filters.get('type', '') else ''}>{l}</option>" for v, l in type_options)
                if kind and kind not in kinds:
                    kinds.append(kind)  # 删除最后一条后仍能看到当前筛选条件
                kind_opts = "<option value=''>全部记忆类型</option>" + "".join(
                    f"<option value='{_esc(k)}' {'selected' if k==kind else ''}>{_esc(memory_kind_label(k))}</option>"
                    for k in kinds
                )
                flash = (params.get("flash") or [""])[0]
                flash_html = f"<div class='flash' role='status'>{_esc(flash)}</div>" if flash else ""

                body = f"""
{flash_html}<div class="card"><div class="memory-heading"><div class="card-title">记忆管理</div>
<button class="btn btn-sm" onclick="openModal('addModal')">添加记忆</button></div>
<p class="muted">存储位置：{_esc(outer.store.storage_label)}</p>
<div class="memory-navigation">{self._record_links(size)}
<button type="button" class="btn-outline filter-toggle" aria-expanded="false" aria-controls="memory-filters" onclick="const f=document.getElementById('memory-filters');f.classList.toggle('show');this.setAttribute('aria-expanded',f.classList.contains('show'))">筛选与搜索</button>
</div>
<form method="get" action="/memory" class="filter-bar" id="memory-filters">
<input type="hidden" name="token" value="{_esc(outer.cfg.admin_token)}">
<input type="hidden" name="page_size" value="{size}">
<input type="hidden" name="scope" value="{_esc(filters.get('scope', ''))}">
<div class="field"><label for="conv-type">会话范围</label><select id="conv-type" name="type">{type_opts}</select></div>
<div class="field"><label for="filter-conv">会话</label><select id="filter-conv" name="conv">{conv_opts}</select></div>
<div class="field"><label for="filter-kind">记忆类型</label><select id="filter-kind" name="kind">{kind_opts}</select></div>
<div class="field"><label for="mem-from">开始日期</label><input id="mem-from" type="date" name="from" value="{_esc(filters.get('from', ''))}"></div>
<div class="field"><label for="mem-to">结束日期</label><input id="mem-to" type="date" name="to" value="{_esc(filters.get('to', ''))}"></div>
<div class="field"><label for="mem-search">搜索内容</label><input id="mem-search" type="text" name="q" value="{_esc(filters.get('q', ''))}" placeholder="关键词..."></div>
<div class="field"><label>&nbsp;</label><button type="submit" class="filter-btn">搜索</button></div>
</form>
<div class="toolbar memory-pages">
<span class="chip chip-violet">共 {total} 条</span>
<span class="muted">第 {page}/{total_pages} 页</span>
{self._memory_size_control("/memory", filters, size)}
</div>
<p class="muted">可跨页勾选同一会话的 2 至 {MAX_SOURCES} 条记忆。筛选单个会话后，也可浓缩全部筛选结果。</p>
<form method="post" action="/memory/batch-delete?{q}" id="batchForm"
 data-max="{MAX_SOURCES}" data-filtered="{total if conv and conv != 'legacy' else 0}"
 data-selection="{hashlib.sha256((outer.panel_csrf + json.dumps(filters, sort_keys=True)).encode()).hexdigest()}">
<div class="toolbar" id="memory-selection">
<label><input type="checkbox" id="memory-select-all">全选本页</label>
<span class="muted" id="memory-count" role="status"></span>
<button class="btn-outline btn-sm" id="memory-clear" type="button">清空勾选</button>
<button class="btn btn-sm" id="memory-compress" type="submit" aria-describedby="memory-count memory-selection-hint"
 formaction="/memory/compress/prepare?{q}">浓缩为一条</button>
<span id="memory-selection-hint" role="status"></span>
</div>
<input type="hidden" name="csrf" value="{_esc(outer.panel_csrf)}">
<table class="memory-table"><thead><tr><th class="mem-select">选择</th><th>时间</th><th>会话</th><th>记忆类型</th><th>内容</th><th>操作</th></tr></thead><tbody>{''.join(trs) or '<tr class="memory-empty"><td colspan=6 class=muted>暂无记录</td></tr>'}</tbody></table>
<div class="toolbar" style="margin-top:14px;margin-bottom:0">
{maintenance}
<button class="btn-danger btn-sm" id="memory-delete" type="submit" onclick="return confirm('确认删除本页选中的记忆？')">删除本页选中</button>
<span class="spacer"></span>
{pager_html}
</div>
</form></div>

<div class="modal" id="addModal" onclick="if(event.target===this)closeModal('addModal')">
<div class="modal-box">
<h3>添加记忆</h3>
<form method="post" action="/memory/add?{q}">
<div class="field"><label>会话</label><select name="conv">{conv_opts}</select></div>
<div class="field"><label for="add-kind">记忆类型（可自定义）</label><input id="add-kind" type="text" list="memory-kinds" name="kind" value="{_esc(kind or 'episodic')}">{_kind_datalist(kinds)}</div>
<div class="field"><label>权重</label><input type="number" name="weight" value="1.0" step="0.1" min="0" max="10"></div>
<div class="field"><label>内容</label><textarea name="text" rows="4" placeholder="记忆内容..." required></textarea></div>
<div class="actions"><button type="button" class="btn-outline" onclick="closeModal('addModal')">取消</button><button type="submit">添加</button></div>
</form></div></div>"""
                self._send(self._page("记忆", body))

            def _memory_detail(self, params):
                mid = int((params.get("id") or ["0"])[0] or 0)
                q = _esc(self._memory_qs(params))
                row = outer.store.admin_memory(mid)
                if not row:
                    body = f"<div class='card'><div class='card-title'>记忆详情</div><p class='muted'>记忆不存在或已删除。</p><p><a href='/memory?{q}' class='btn btn-outline'>返回记忆列表</a></p></div>"
                    self._send(self._page("记忆详情", body))
                    return
                fam = getattr(outer.cfg, "family", {}) or {}
                when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["ts"]))
                edit_link = f"/memory/edit?id={mid}&amp;{q}"
                review = ("<div><span class='memory-meta-label muted'>聊天召回</span><b>待核对归属</b></div>"
                          if "pg_visibility" in row.keys() and row["pg_visibility"] == "review" else "")
                body = f"""
<div class="card">
  <div class="card-title">记忆详情 #{mid}</div>
  <div class="memory-meta">
    <div><span class="memory-meta-label muted">日期</span><b>{when}</b></div>
    <div><span class="memory-meta-label muted">会话</span><b>{_esc(outer.conv_label(row['conv']))}</b></div>
    <div><span class="memory-meta-label muted">记忆类型</span><b>{_esc(memory_kind_label(row['kind']))}</b></div>
    <div><span class="memory-meta-label muted">权重</span><b>{float(row['weight']):g}</b></div>
    {review}
  </div>
  <pre class="memory-detail-text">{_esc(row['text'])}</pre>
  {self._review_form("memory", dict(row))}
  <div class="memory-detail-actions">
    <a href="{edit_link}" class="btn">编辑记忆</a>
    <a href="/memory?{q}" class="btn btn-outline">返回列表</a>
  </div>
</div>"""
                self._send(self._page("记忆详情", body))

            def _memory_edit_form(self, params):
                mid = int((params.get("id") or ["0"])[0] or 0)
                q = _esc(self._memory_qs(params))
                row = outer.store.admin_memory(mid)
                if not row:
                    self._send(self._page("编辑", f"<div class='card'><p class='muted'>记忆不存在</p><p><a href='/memory?{q}' class='btn btn-outline'>返回</a></p></div>"))
                    return
                fam = getattr(outer.cfg, "family", {}) or {}
                scopes = outer.store.memory_scopes()
                conv_options = [("", "其他"), (row["conv"], outer.conv_label(row["conv"]))] + [(r["conv"], outer.conv_label(r["conv"])) for r in scopes if r["conv"] != row["conv"]]
                conv_opts = "".join(f"<option value='{_esc(v)}' {'selected' if v==row['conv'] else ''}>{_esc(l)}</option>" for v, l in conv_options)
                if "pg_reviewable" in row.keys() and row["pg_reviewable"]:
                    conv_opts = f"<option selected value='{_esc(row['conv'])}'>{_esc(outer.conv_label(row['conv']))}（在详情页复核）</option>"
                body = f"""
<div class="card"><div class="card-title">编辑记忆 #{mid}</div>
<form method="post" action="/memory/update?{q}">
<input type="hidden" name="id" value="{mid}">
<div class="field" style="margin-bottom:14px"><label style="display:block;font-size:13px;color:var(--muted);margin-bottom:4px">会话</label><select name="conv" style="width:100%;height:40px">{conv_opts}</select></div>
<div class="field" style="margin-bottom:14px"><label for="edit-kind">记忆类型 · {_esc(memory_kind_label(row['kind']))}</label><input id="edit-kind" type="text" name="kind" list="memory-kinds" value="{_esc(row['kind'])}" style="width:100%;height:40px">{_kind_datalist(self._memory_kinds())}</div>
<div class="field" style="margin-bottom:14px"><label style="display:block;font-size:13px;color:var(--muted);margin-bottom:4px">权重</label><input type="number" name="weight" value="{row['weight']}" step="0.1" min="0" max="10" style="width:100%;height:40px"></div>
<div class="field" style="margin-bottom:14px"><label style="display:block;font-size:13px;color:var(--muted);margin-bottom:4px">内容</label><textarea name="text" rows="6" style="width:100%">{_esc(row['text'])}</textarea></div>
<div style="display:flex;gap:10px"><button type="submit">保存</button><a href="/memory?{q}" class="btn btn-outline">取消</a></div>
</form></div>"""
                self._send(self._page("编辑记忆", body))

            def _memory_add(self, form, params):
                conv = onebot_key((form.get("conv") or ["self"])[0] or "self", outer.store.onebot_route)
                kind = (form.get("kind") or ["episodic"])[0] or "episodic"
                weight = float((form.get("weight") or ["1.0"])[0] or 1.0)
                text = (form.get("text") or [""])[0].strip()
                if text:
                    outer.store.add_memory(kind, text, weight, conv)
                self._memory_redirect(params)

            def _memory_update(self, form, params):
                mid = int((form.get("id") or ["0"])[0] or 0)
                conv = (form.get("conv") or ["self"])[0] or "self"
                if conv in ("self", "journal"):
                    conv = onebot_key(conv, outer.store.onebot_route)
                kind = (form.get("kind") or ["episodic"])[0] or "episodic"
                weight = float((form.get("weight") or ["1.0"])[0] or 1.0)
                text = (form.get("text") or [""])[0].strip()
                if mid > 0 and text:
                    scope = scope_of(conv)
                    try:
                        outer.store.admin_update_memory(mid, conv, scope, kind, weight, text)
                    except ValueError as error:
                        self._send(self._page("编辑记忆", f"<p>{_esc(str(error))}</p>"), 409)
                        return
                self._memory_redirect(params)

            def _memory_batch_delete(self, form, params):
                ids = []
                for raw_id in form.get("ids") or []:
                    try:
                        mid = int(raw_id)
                        if mid > 0:
                            ids.append(mid)
                    except (TypeError, ValueError):
                        continue
                outer.store.admin_delete_memories(ids)
                self._memory_redirect(params)

            def _memory_redirect(self, params):
                self.send_response(303)
                self.send_header("Location", "/memory?" + self._memory_qs(params))
                self.end_headers()

            def _commands(self):
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                custom_cmds = outer._get_custom_commands()
                hidden = outer._get_hidden_builtins()
                visible_builtins = [c for c in BUILTIN_COMMANDS if c[0] not in hidden]
                cards = []

                def card(name, cat, desc, is_custom):
                    if is_custom:
                        badge = "<span class='chip chip-violet'>自定义</span>"
                        tip = "确认删除该自定义指令？"
                    else:
                        badge = "<span class='chip chip-cyan'>内置</span>"
                        tip = "内置指令仅从列表隐藏，不影响聊天中的实际功能。确认隐藏？"
                    del_form = (
                        f"<form class='cmd-del' method='post' action='/command/delete?{q}'>"
                        f"<input type='hidden' name='name' value='{_esc(name)}'>"
                        f"<button type='submit' class='btn-danger btn-sm' onclick='return confirm(\"{tip}\")'>删除</button></form>"
                    )
                    cards.append(
                        f"<div class='cmd-card'><div class='cmd-head'>"
                        f"<span class='cmd-name'>{_esc(name)}</span>{badge}{del_form}</div>"
                        f"<div class='cmd-desc'>{_esc(cat)} · {_esc(desc)}</div></div>"
                    )

                for name, cat, desc in visible_builtins:
                    card(name, cat, desc, False)
                for c in custom_cmds:
                    field = c.get("field") or ""
                    if field in CUSTOM_COMMAND_FIELDS and c.get("value") is not None:
                        desc = f"{CUSTOM_COMMAND_FIELDS[field]} {float(c['value']):+g}"
                    elif c.get("desc"):
                        desc = c["desc"]  # 旧格式自定义指令保留原描述
                    else:
                        desc = f"纯动作（由{outer.cfg.pet_name}自由回应）"
                    card(c["name"], c["cat"], desc, True)
                restore_html = ""
                if hidden:
                    restore_html = (
                        f"<form method='post' action='/command/restore?{q}' style='margin-top:18px'>"
                        f"<button class='btn btn-outline btn-sm' type='submit'>恢复已隐藏的内置指令（{len(hidden)}）</button></form>"
                    )
                cat_options = "".join(
                    f"<option value='{c}'{' selected' if c == '互动' else ''}>{c}</option>"
                    for c in ("互动", "喂食", "休息", "查询", "其他")
                )
                field_options = "<option value=''>无（纯动作）</option>" + "".join(
                    f"<option value='{k}'{' selected' if k == 'hunger' else ''}>{v}</option>"
                    for k, v in CUSTOM_COMMAND_FIELDS.items()
                )
                body = f"""
<div class="card"><div class="card-title">指令列表</div>
<p class="muted" style="margin-bottom:18px">在聊天中发送以下指令即可触发对应操作；删除内置指令只会将其从本列表隐藏</p>
<div class="cmd-grid">{''.join(cards) or '<p class="muted">暂无指令，点下方"恢复已隐藏的内置指令"找回</p>'}</div>
{restore_html}
</div>
<div class="card"><div class="card-title">添加自定义指令</div>
<form method="post" action="/command/add?{q}">
<div class="form-grid">
<div class="field"><label>指令名称</label><input type="text" name="name" required placeholder="如：吃麻辣香锅"></div>
<div class="field"><label>分类</label><select name="cat">{cat_options}</select></div>
<div class="field"><label>数值字段</label><select name="field" id="cmd-field">{field_options}</select></div>
<div class="field"><label>数值（可正可负）</label><input type="number" name="value" id="cmd-value" step="any" placeholder="如 20 或 -10"></div>
</div>
<p style="margin-top:16px"><button type="submit">添加指令</button></p>
<p class="muted" style="margin-top:12px">数值指令：聊天中发送指令名称立即生效（如「吃麻辣香锅」→ 饥饿 +20）；
选「无（纯动作）」则不改数值，发送后由{_esc(outer.cfg.pet_name)}自由回应。同名指令会被新配置覆盖。</p>
</form></div>
<script>
(function(){{
  var f=document.getElementById('cmd-field'),v=document.getElementById('cmd-value');
  function sync(){{v.required=!!f.value;v.disabled=!f.value;}}
  f.addEventListener('change',sync);sync();
}})();
</script>"""
                self._send(self._page("指令", body))

            def _command_add(self, form, params):
                name = (form.get("name") or [""])[0].strip()
                cat = (form.get("cat") or ["其他"])[0].strip() or "其他"
                field = (form.get("field") or [""])[0].strip()
                if field not in CUSTOM_COMMAND_FIELDS:
                    field = ""
                value = None
                if field:
                    try:
                        value = float((form.get("value") or [""])[0].strip())
                    except ValueError:
                        value = None
                # 选了数值字段但数值缺失/非法时不添加，避免落一条无效配置
                if name and (not field or value is not None):
                    outer._add_custom_command(name, cat, field, value)
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                self.send_response(303)
                self.send_header("Location", f"/commands?{q}")
                self.end_headers()

            def _command_delete(self, form, params):
                name = (form.get("name") or [""])[0].strip()
                if name:
                    if any(n == name for n, _c, _d in BUILTIN_COMMANDS):
                        # 内置指令不删代码，只从面板列表隐藏，可随时恢复
                        hidden = outer._get_hidden_builtins()
                        if name not in hidden:
                            hidden.append(name)
                        outer.store.set_state({"hidden_builtin_commands": json.dumps(hidden, ensure_ascii=False)})
                    else:
                        outer._delete_custom_command(name)
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                self.send_response(303)
                self.send_header("Location", f"/commands?{q}")
                self.end_headers()

            def _command_restore(self, form, params):
                outer.store.set_state({"hidden_builtin_commands": "[]"})
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                self.send_response(303)
                self.send_header("Location", f"/commands?{q}")
                self.end_headers()

            # ---------- 表情包管理 ----------
            def _stickers_redirect(self, **flash):
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token, **flash})
                self.send_response(303)
                self.send_header("Location", f"/stickers?{q}")
                self.end_headers()

            def _stickers(self, params):
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                flash = ""
                if (params.get("ok") or [""])[0]:
                    flash = f"<div class='flash'>{_esc(params['ok'][0])}</div>"
                if (params.get("err") or [""])[0]:
                    flash = f"<div class='flash'>{_esc(params['err'][0])}</div>"
                cards = []
                for name, desc in outer.pet.sticker_catalog():
                    img = f"/sticker/img?{urllib.parse.urlencode({'name': name, 'token': outer.cfg.admin_token})}"
                    base = os.path.splitext(name)[0]
                    cards.append(f"""
<article class="stk-card">
  <img src="{_esc(img)}" loading="lazy" decoding="async" alt="{_esc(name)}">
  <h3 class="stk-name">{_esc(name)}</h3>
  <p class="stk-desc muted">{_esc(desc)}</p>
  <div class="stk-ops">
    <button type="button" class="btn btn-outline btn-sm" data-edit data-file="{_esc(name)}"
            data-name="{_esc(base)}" data-desc="{_esc(desc)}">编辑</button>
    <form method="post" action="/sticker/delete?{q}" onsubmit="return confirm('确认删除该表情包？文件会被移除')">
      <input type="hidden" name="name" value="{_esc(name)}">
      <button type="submit" class="btn-danger btn-sm">删除</button>
    </form>
  </div>
</article>""")
                body = _STICKERS.format(
                    q=q, flash=flash, count=len(cards),
                    cards="".join(cards) or '<p class="muted">暂无表情包，先上传一张吧</p>',
                )
                self._send(self._page("表情包", body))

            def _sticker_img(self, params):
                name = os.path.basename((params.get("name") or [""])[0])
                if not name.lower().endswith(STICKER_EXT):
                    self._send("404", status=404)
                    return
                path = os.path.join(outer.cfg.sticker_dir, name)
                if not os.path.isfile(path):
                    self._send("404", status=404)
                    return
                ext = os.path.splitext(name)[1].lower()
                ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                         ".gif": "image/gif", ".webp": "image/webp"}[ext]
                try:
                    image_file = open(path, "rb")
                except FileNotFoundError:
                    self._send("404", status=404)
                    return
                with image_file:
                    stat = os.fstat(image_file.fileno())
                    etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
                    cached = self.headers.get("If-None-Match") == etag
                    self.send_response(304 if cached else 200)
                    self.send_header("Cache-Control", "private, no-cache")
                    self.send_header("ETag", etag)
                    if not cached:
                        self.send_header("Content-Type", ctype)
                        self.send_header("Content-Length", str(stat.st_size))
                    self.end_headers()
                    if not cached:
                        shutil.copyfileobj(image_file, self.wfile)

            def _sticker_add(self, form, params):
                base = _safe_sticker_name((form.get("name") or [""])[0])
                desc = (form.get("desc") or [""])[0].strip()[:60]
                data_url = (form.get("image_data") or [""])[0].strip()
                m = re.match(r"^data:image/(png|jpeg|gif|webp);base64,(.+)$", data_url, re.S)
                if not base or not m:
                    self._stickers_redirect(err="需要名称和图片（png/jpg/gif/webp）")
                    return
                try:
                    blob = base64.b64decode(m.group(2))
                except (ValueError, TypeError):
                    blob = b""
                if not blob or len(blob) > 5 * 1024 * 1024:
                    self._stickers_redirect(err="图片为空或超过 5MB")
                    return
                ext = {"png": ".png", "jpeg": ".jpg", "gif": ".gif", "webp": ".webp"}[m.group(1)]
                filename = base + ext
                os.makedirs(outer.cfg.sticker_dir, exist_ok=True)
                with open(os.path.join(outer.cfg.sticker_dir, filename), "wb") as f:
                    f.write(blob)
                meta = outer._sticker_meta()
                meta[filename] = {"desc": desc}
                outer._save_sticker_meta(meta)
                self._stickers_redirect(ok=f"已添加 {filename}")

            def _sticker_save(self, form, params):
                old = os.path.basename((form.get("old") or [""])[0])
                desc = (form.get("desc") or [""])[0].strip()[:60]
                base = _safe_sticker_name((form.get("name") or [""])[0])
                old_path = os.path.join(outer.cfg.sticker_dir, old)
                if not base or not old.lower().endswith(STICKER_EXT) or not os.path.isfile(old_path):
                    self._stickers_redirect(err="原文件不存在或名称为空")
                    return
                old_stem, extension = os.path.splitext(old)
                entered = (form.get("name") or [""])[0]
                new = old if entered == old_stem else base + extension
                new_path = os.path.join(outer.cfg.sticker_dir, new)
                if new != old and os.path.exists(new_path):
                    n = 2
                    while os.path.exists(os.path.join(
                            outer.cfg.sticker_dir, f"{base}-{n}{os.path.splitext(old)[1].lower()}")):
                        n += 1
                    new = f"{base}-{n}{os.path.splitext(old)[1].lower()}"
                    new_path = os.path.join(outer.cfg.sticker_dir, new)
                if new != old:
                    os.rename(old_path, new_path)
                meta = outer._sticker_meta()
                item = meta.pop(old, {})
                item["desc"] = desc
                meta[new] = item
                outer._save_sticker_meta(meta)
                self._stickers_redirect(ok=f"已保存 {new}")

            def _sticker_delete(self, form, params):
                name = os.path.basename((form.get("name") or [""])[0])
                path = os.path.join(outer.cfg.sticker_dir, name)
                if name.lower().endswith(STICKER_EXT) and os.path.isfile(path):
                    os.remove(path)
                meta = outer._sticker_meta()
                if name in meta:
                    del meta[name]
                    outer._save_sticker_meta(meta)
                self._stickers_redirect(ok=f"已删除 {name}")

            def _persona_get(self):
                path = getattr(outer.cfg, "persona_file", "") or "data/persona.md"
                current = ""
                if os.path.isfile(path):
                    with open(path, "r", encoding="utf-8-sig") as f:
                        current = f.read()
                from .brain import PERSONA
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                badge = "<span class='chip chip-violet'>自定义人格</span>" if current.strip() else "<span class='chip chip-cyan'>内置人格</span>"
                body = f"""
<div class="card"><div class="card-title">人格编辑</div>
<p>{badge}</p>
<p class="muted" style="margin:8px 0 14px">保存后下一条消息立即生效，无需重启。清空并保存 = 回退到内置人格。</p>
<form method="post" action="/persona?{q}">
<textarea name="content" placeholder="留空 = 使用内置人格">{_esc(current)}</textarea>
<p style="margin-top:14px"><button type="submit">保存人格</button></p></form></div>
<div class="card"><details class="ref-box"><summary>内置人格（参考，只读，点击展开）</summary><pre>{_esc(PERSONA)}</pre></details></div>"""
                self._send(self._page("人格", body))

            def _persona_post(self, form):
                content = (form.get("content") or [""])[0]
                path = getattr(outer.cfg, "persona_file", "") or "data/persona.md"
                if content.strip():
                    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(content.strip() + "\n")
                    msg = f"已保存到 {path}，下一条消息生效"
                else:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                    msg = "已清空自定义人格，回退到内置人格"
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                self._send(self._page("人格", f"<div class='card'><div class='card-title'>操作成功</div><p>{_esc(msg)}</p><p style='margin-top:14px'><a href='/persona?{q}' class='btn btn-outline'>返回继续编辑</a></p></div>"))

            def _content_item_view(self, params):
                q = _esc(ContentFilters.read(params).query(outer.cfg.admin_token))
                try:
                    item_id = int((params.get("id") or ["0"])[0])
                except ValueError:
                    item_id = 0
                item = outer.pet.content.db.get(item_id) if item_id > 0 else None
                if item is None:
                    self._send(self._page("内容详情", f"<div class='card'><p>内容不存在或已删除。</p><a class='btn btn-outline' href='/content?{q}'>返回内容管理</a></div>"), status=404)
                    return
                status_names = {
                    "ready": "已读完", "failed": "失败", "queued": "等待处理", "fetching": "读取中",
                    "fetched": "等待总结", "summarizing": "总结中", "auth_required": "等待本人授权",
                    "manual_verification_required": "等待人工验证", "rate_limited": "访问限流退避",
                    "browser_required": "需要动态浏览器",
                }
                kind_names = {"webpage": "网页正文", "subtitle": "平台字幕", "transcript": "音频转写", "metadata": "标题与简介"}
                try:
                    topics = json.loads(item.get("topics_json") or "[]")
                except (TypeError, json.JSONDecodeError):
                    topics = []
                topic_html = "".join(f"<span class='chip chip-cyan'>{_esc(str(topic))}</span>" for topic in topics)
                text = str(item.get("text") or "")
                summary = str(item.get("summary") or "")
                reflection = str(item.get("reflection") or "")
                status = str(item.get("status") or "")
                chunks = outer.pet.content.db.chunks(item_id)
                index = getattr(outer.pet.content, "article_index", None)
                index_line = (f"<div><span>文章语义索引</span><b>{_esc(index.status(item_id))}</b></div>"
                              if index else "")

                def media_time(ms: int) -> str:
                    seconds = max(0, int(ms)) // 1000
                    return f"{seconds // 60}:{seconds % 60:02d}"

                chunk_rows = []
                for chunk in chunks:
                    timing = ""
                    if int(chunk.get("start_ms") or 0) or int(chunk.get("end_ms") or 0):
                        timing = f" · {media_time(int(chunk['start_ms']))}–{media_time(int(chunk['end_ms']))}"
                    chunk_rows.append(
                        f"<details class='content-chunk'><summary>分块 {int(chunk['seq']) + 1}{timing} · {len(str(chunk['text'] or ''))} 字</summary>"
                        f"<pre class='content-fulltext'>{_esc(str(chunk['text'] or ''))}</pre></details>"
                    )
                edit_link = f"<a class='btn btn-sm' href='/content/item/edit?id={item_id}&{q}'>编辑内容</a>" if status == "ready" else ""
                auth_provider = outer.pet.content.auth.provider_for_url(str(item.get("canonical_url") or "")) if status in ("auth_required", "manual_verification_required") else None
                auth_link = f"<a class='btn btn-sm' href='/content/auth?{q}'>去授权</a>" if auth_provider else ""
                flash = (params.get("flash") or [""])[0]
                flash_html = f"<div class='flash'>{_esc(flash)}</div>" if flash else ""
                error_html = f"<p class='chip chip-red'>{_esc(str(item['last_error']))}</p>" if item.get("last_error") else ""
                body = f"""{flash_html}
<div class="card"><div class="card-title">{_esc(str(item.get('title') or '（尚未取得标题）'))}</div>
<p class="muted">任务 #{item_id} · {_esc(item.get('platform') or 'web')} · {_esc(kind_names.get(item.get('content_kind'), item.get('content_kind') or '尚未读取'))} · {_esc(status_names.get(status, status))}</p>
<p class="content-break"><a href="{_esc(item.get('canonical_url'))}" target="_blank" rel="noreferrer">{_esc(item.get('canonical_url'))}</a></p>
<div class="content-detail-toolbar"><div class="content-toolbar-group"><a class="btn btn-outline btn-sm" href="/content?{q}#content-records">← 返回内容管理</a></div>
<div class="content-toolbar-group content-toolbar-main">{edit_link}{auth_link}
<form method="post" action="/content/item/delete-preview?{q}"><input type="hidden" name="selected" value="{item_id}:{item_version(item)}"><button class="btn btn-danger-ghost btn-sm">删除内容</button></form></div></div></div>
<div class="card"><div class="card-title">内容信息</div><div class="content-kv">
<div><span>作者</span><b>{_esc(str(item.get('author') or '未知'))}</b></div>
{index_line}
<div><span>保存文本</span><b>{len(text)} 字 / {len(chunks)} 个分块</b></div>
<div><span>创建时间</span><b>{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(float(item.get('created_at') or 0)))}</b></div>
<div><span>最近更新</span><b>{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(float(item.get('updated_at') or 0)))}</b></div></div>
{f'<div class="content-topics">{topic_html}</div>' if topic_html else ''}{error_html}</div>
<div class="card"><div class="card-title">摘要</div><p class="content-pre">{_esc(summary or '暂无摘要')}</p></div>
<div class="card"><div class="card-title">感想</div><p class="content-pre">{_esc(reflection or '暂无感想')}</p></div>
<div class="card"><div class="card-title">完整保存原文</div><p class="muted">这是后续按会话权限追问时使用的阅读资料，不包含汇报投递文案。</p>
{f'<pre class="content-fulltext content-original">{_esc(text)}</pre>' if text else '<p class="muted">尚未保存正文。</p>'}</div>
<div class="card"><div class="card-title">原文分块（{len(chunks)}）</div>
<p class="muted">字幕和转写分块保留原时间范围；如果人工修改正文，新分块会按字符重新生成。</p>
{''.join(chunk_rows) if chunk_rows else '<p class="muted">暂无分块。</p>'}</div>"""
                self._send(self._page("内容详情", body))

            def _content_item_edit(self, params, flash: str = ""):
                q = _esc(ContentFilters.read(params).query(outer.cfg.admin_token))
                try:
                    item_id = int((params.get("id") or ["0"])[0])
                except ValueError:
                    item_id = 0
                item = outer.pet.content.db.get(item_id) if item_id > 0 else None
                if item is None:
                    self._send(self._page("编辑内容", "<div class='card'><p>内容不存在或已删除。</p></div>"), status=404)
                    return
                if item.get("status") != "ready":
                    body = f"<div class='card'><div class='card-title'>当前不能编辑</div><p>只有已读完的内容可以编辑，避免被后台抓取或总结覆盖。</p><p><a class='btn btn-outline' href='/content/item/view?id={item_id}&{q}'>返回内容详情</a></p></div>"
                    self._send(self._page("编辑内容", body))
                    return
                try:
                    topics = json.loads(item.get("topics_json") or "[]")
                except (TypeError, json.JSONDecodeError):
                    topics = []
                flash_html = f"<div class='flash'>{_esc(flash)}</div>" if flash else ""
                body = f"""{flash_html}
<div class="card"><div class="card-title">编辑内容 #{item_id}</div>
<p class="muted">标题、摘要、感想和主题可独立修改。正文变化后会重新计算指纹并重新分块，后续追问使用修正后的正文；原字幕/转写时间戳会归零。已发送消息、已生成的记忆和日记不会自动修改。</p>
<form method="post" action="/content/item/save?{q}" class="content-form">
<input type="hidden" name="id" value="{item_id}">
<div class="content-form-grid"><label>标题<input type="text" name="title" required maxlength="300" value="{_esc(str(item.get('title') or ''))}"></label>
<label>作者<input type="text" name="author" maxlength="200" value="{_esc(str(item.get('author') or ''))}"></label></div>
<label>主题标签（用逗号分隔，最多 6 个）<input type="text" name="topics" maxlength="240" value="{_esc(', '.join(str(x) for x in topics))}"></label>
<label>摘要<textarea name="summary" class="content-summary-edit" maxlength="20000">{_esc(str(item.get('summary') or ''))}</textarea></label>
<label>感想<textarea name="reflection" class="content-reflection-edit" maxlength="5000">{_esc(str(item.get('reflection') or ''))}</textarea></label>
<label>完整正文<textarea name="text" class="content-original-edit" required maxlength="{int(outer.cfg.content_max_text_chars)}">{_esc(str(item.get('text') or ''))}</textarea></label>
<div class="content-form-actions"><button type="submit">保存内容</button><a class="btn btn-outline" href="/content/item/view?id={item_id}&{q}">取消</a></div></form></div>"""
                self._send(self._page("编辑内容", body))

            def _content_report_view(self, params):
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                try:
                    report_id = int((params.get("id") or ["0"])[0])
                except ValueError:
                    report_id = 0
                report = outer.pet.content.db.get_report(report_id) if report_id > 0 else None
                if report is None:
                    self._send(self._page("汇报详情", f"<div class='card'><p>汇报不存在或已删除。</p><a class='btn btn-outline' href='/content?{q}'>返回内容管理</a></div>"), status=404)
                    return
                try:
                    item_ids = json.loads(report.get("item_ids_json") or "[]")
                except (TypeError, json.JSONDecodeError):
                    item_ids = []
                related = []
                for raw_id in item_ids:
                    try:
                        item_id = int(raw_id)
                    except (TypeError, ValueError):
                        continue
                    item = outer.pet.content.db.get(item_id)
                    if item:
                        related.append(f"<li><a href='/content/item/view?id={item_id}&{q}'>#{item_id} {_esc(str(item.get('title') or '未命名内容'))}</a></li>")
                    else:
                        related.append(f"<li>#{item_id}（内容已删除）</li>")
                status = str(report.get("status") or "")
                status_names = {"pending": "等待投递", "sending": "投递中", "sent": "已发送", "failed": "明确失败", "unknown": "结果未知"}
                actions = [f"<a class='btn btn-outline btn-sm' href='/content?{q}'>← 返回内容管理</a>"]
                if status != "sending":
                    actions.append(f"<a class='btn btn-sm' href='/content/report/edit?id={report_id}&{q}'>编辑文案</a>")
                    actions.append(f"<form method='post' action='/content/report/delete?{q}' onsubmit=\"return confirm('只删除这条投递记录，不删除原内容，也不会撤回已经发送的消息。是否继续？')\"><input type='hidden' name='id' value='{report_id}'><button class='btn btn-danger-ghost btn-sm'>删除记录</button></form>")
                if status in ("failed", "unknown"):
                    actions.append(f"<form method='post' action='/content/report/retry?{q}' onsubmit=\"return confirm('仅在确认对方未收到时重试，是否继续？')\"><input type='hidden' name='id' value='{report_id}'><button class='btn btn-outline btn-sm'>人工确认后重试</button></form>")
                flash = (params.get("flash") or [""])[0]
                flash_html = f"<div class='flash'>{_esc(flash)}</div>" if flash else ""
                body = f"""{flash_html}
<div class="card"><div class="card-title">{_esc(report.get('kind'))} · {_esc(report.get('period'))}</div>
<p><span class="chip {'chip-green' if status == 'sent' else ('chip-red' if status in ('failed','unknown') else 'chip-violet')}">{_esc(status_names.get(status, status))}</span></p>
<p class="muted">这是投递副本，不是 Agent 的阅读资料。编辑文案不会修改原内容，也不会让汇报进入后续追问。</p>
<div class="content-detail-toolbar"><div class="content-toolbar-group">{actions[0]}</div><div class="content-toolbar-group content-toolbar-main">{''.join(actions[1:])}</div></div></div>
<div class="card"><div class="card-title">投递信息</div><div class="content-kv">
<div><span>记录 ID</span><b>#{report_id}</b></div><div><span>目标会话</span><b>{_esc(outer.conv_label(report.get('target_conv') or '尚未核实'))}</b></div>
<div><span>尝试次数</span><b>{int(report.get('attempts') or 0)}</b></div><div><span>创建时间</span><b>{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(float(report.get('created_at') or 0)))}</b></div>
<div><span>发送时间</span><b>{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(float(report['sent_at']))) if float(report.get('sent_at') or 0) else '尚未确认发送'}</b></div>
<div><span>下次重试</span><b>{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(float(report['next_retry_at']))) if status == 'pending' and float(report.get('next_retry_at') or 0) else '无计划'}</b></div></div>
{f'<p class="chip chip-red">{_esc(str(report["last_error"]))}</p>' if report.get('last_error') else ''}</div>
<div class="card"><div class="card-title">关联内容</div><ul>{''.join(related) if related else '<li>没有关联内容</li>'}</ul></div>
<div class="card"><div class="card-title">完整汇报文案</div><pre class="content-fulltext content-original">{_esc(str(report.get('text') or ''))}</pre></div>"""
                self._send(self._page("汇报详情", body))

            def _content_report_edit(self, params, flash: str = ""):
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                try:
                    report_id = int((params.get("id") or ["0"])[0])
                except ValueError:
                    report_id = 0
                report = outer.pet.content.db.get_report(report_id) if report_id > 0 else None
                if report is None:
                    self._send(self._page("编辑汇报", "<div class='card'><p>汇报不存在或已删除。</p></div>"), status=404)
                    return
                if report.get("status") == "sending":
                    self._send(self._page("编辑汇报", f"<div class='card'><p>汇报正在投递，不能同时编辑。</p><a class='btn btn-outline' href='/content/report/view?id={report_id}&{q}'>返回汇报详情</a></div>"))
                    return
                status = str(report.get("status") or "")
                hints = {
                    "pending": "这条记录仍在等待投递，后台将发送修改后的文案。",
                    "failed": "保存不会自动重试；确认对方未收到后，仍需手动点击重试。",
                    "unknown": "保存不会自动重发；先确认对方是否收到，再决定是否人工重试。",
                    "sent": "这条记录已发送，编辑只修正历史展示，不会再次发送或撤回消息。",
                }
                flash_html = f"<div class='flash'>{_esc(flash)}</div>" if flash else ""
                body = f"""{flash_html}
<div class="card"><div class="card-title">编辑汇报文案 #{report_id}</div>
<p class="muted">{_esc(hints.get(status, '保存只修改投递副本，不改变投递状态。'))}</p>
<p class="muted">汇报不会成为 Agent 的阅读材料，原内容也不会同步变化。</p>
<form method="post" action="/content/report/save?{q}" class="content-form">
<input type="hidden" name="id" value="{report_id}"><label>汇报文案<textarea name="text" required maxlength="60000" class="content-original-edit">{_esc(str(report.get('text') or ''))}</textarea></label>
<div class="content-form-actions"><button type="submit">保存文案</button><a class="btn btn-outline" href="/content/report/view?id={report_id}&{q}">取消</a></div></form></div>"""
                self._send(self._page("编辑汇报", body))

            def _content_preview(self, form):
                conv = onebot_key((form.get("conv") or [""])[0].strip(), outer.store.onebot_route)
                question = (form.get("question") or [""])[0].strip()
                if not (chat_route(conv) or re.fullmatch(r"(?:private|group):[^\s:]{1,128}", conv)) or not 0 < len(question) <= 2000:
                    self._send("请输入完整会话标识和 1 至 2000 字的问题。", 400)
                    return
                service = outer.pet.content
                result = service.select_evidence(question, conv, touch=False)
                evidence = result.direct or result.context or "本轮没有选取文章资料。"
                if not service.still_visible(result, conv):
                    evidence, result.citation = "资料已更新，请重新预览。", ""
                body = (f"<div class='card'><h2>检索预览</h2><p>{_esc(outer.conv_label(conv))}</p>"
                        f"<pre class='content-fulltext'>{_esc(evidence)}</pre><p>{_esc(result.citation)}</p></div>")
                self._send(self._page("检索预览", body))

            def _content_get(self, flash: str = "", params=None):
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                service = outer.pet.content
                runtime = service.runtime()
                counts = service.db.counts()
                filters = ContentFilters.read(params or {})
                error = ""
                rows, total = [], 0
                try:
                    start, end = filters.bounds()
                    rows, total, filters.page = service.db.items_page(start, end, filters.status, filters.page)
                except ValueError as exc:
                    error = str(exc)
                record_q = _esc(filters.query(outer.cfg.admin_token))
                source_rows = []
                kind_names = {"url": "精确链接", "prefix": "链接前缀", "domain": "网站域名"}
                for source in service.sources():
                    kind = str(source.get("kind") or "")
                    value = str(source.get("value") or "")
                    enabled = bool(source.get("enabled", True))
                    fields = f"<input type='hidden' name='kind' value='{_esc(kind)}'><input type='hidden' name='value' value='{_esc(value)}'>"
                    source_rows.append(f"""<div class="content-source-row">
<div><b>{_esc(kind_names.get(kind, kind))}</b><p class="muted content-break">{_esc(value)}</p></div>
<div class="content-actions"><span class="chip {'chip-green' if enabled else 'chip-red'}">{'允许' if enabled else '停用'}</span>
<form method="post" action="/content/source/toggle?{q}">{fields}<input type="hidden" name="enabled" value="{0 if enabled else 1}"><button class="btn btn-outline btn-sm">{'停用' if enabled else '启用'}</button></form>
<form method="post" action="/content/source/delete?{q}" onsubmit="return confirm('删除这个允许来源？')">{fields}<button class="btn btn-danger-ghost btn-sm">删除</button></form></div></div>""")
                items = []
                status_names = {
                    "ready": "已读完", "failed": "失败", "queued": "等待处理",
                    "fetching": "读取中", "fetched": "等待总结", "summarizing": "总结中",
                    "auth_required": "等待本人授权", "manual_verification_required": "等待人工验证",
                    "rate_limited": "访问限流退避", "browser_required": "需要动态浏览器",
                }
                kind_names = {"webpage": "网页正文", "subtitle": "平台字幕", "transcript": "音频转写", "metadata": "标题与简介"}
                for item in rows:
                    title = str(item.get("title") or "（尚未取得标题）")
                    status = str(item.get("status") or "")
                    status_label = status_names.get(status, status)
                    kind_label = kind_names.get(item.get("content_kind"), str(item.get("content_kind") or "尚未读取"))
                    summary = str(item.get("summary") or item.get("last_error") or "等待处理")
                    item_id = int(item["id"])
                    selection = f"{item_id}:{item_version(item)}"
                    edit_link = f"<a class='btn btn-outline btn-sm' href='/content/item/edit?id={item_id}&amp;{record_q}'>编辑</a>" if status == "ready" else ""
                    auth_provider = service.auth.provider_for_url(str(item.get("canonical_url") or "")) if status in ("auth_required", "manual_verification_required") else None
                    auth_link = f"<a class='btn btn-sm' href='/content/auth?{q}'>去授权</a>" if auth_provider else ""
                    status_class = "chip-green" if status == "ready" else ("chip-red" if status == "failed" else ("chip-cyan" if status == "browser_required" else "chip-violet"))
                    items.append(f"""<div class="content-item">
<div class="content-item-head"><div><label class="content-check"><input type="checkbox" form="content-selection" name="selected" value="{selection}"><b>{_esc(title)}</b></label>
<p class="muted">{_esc(item.get('platform') or 'web')} · {_esc(kind_label)} · 收录 {time.strftime('%Y-%m-%d %H:%M', time.localtime(item['created_at']))} · 更新 {time.strftime('%Y-%m-%d %H:%M', time.localtime(item['updated_at']))}</p></div>
<span class="chip {status_class}">{_esc(status_label)}</span></div>
<p class="muted content-break"><a href="{_esc(item.get('canonical_url'))}" target="_blank" rel="noreferrer">{_esc(item.get('canonical_url'))}</a></p>
<details class="content-detail"><summary>摘要 / 错误预览</summary><p>{_esc(summary)}</p></details>
<div class="content-actions content-item-actions"><a class="btn btn-sm" href="/content/item/view?id={item_id}&amp;{record_q}">查看</a>{edit_link}{auth_link}
<form method="post" action="/content/item/retry?{record_q}"><input type="hidden" name="id" value="{item_id}"><button class="btn btn-outline btn-sm">重新处理</button></form>
<form method="post" action="/content/item/delete-preview?{record_q}"><input type="hidden" name="selected" value="{selection}"><button class="btn btn-danger-ghost btn-sm">删除</button></form></div></div>""")
                if error:
                    record_summary = f"<p role='alert'>{_esc(error)}</p>"
                elif total:
                    pages = (total + CONTENT_PAGE_SIZE - 1) // CONTENT_PAGE_SIZE
                    record_summary = f"<p class='muted'>共 {total} 条 · 第 {filters.page} / {pages} 页</p>"
                elif counts.get("total"):
                    record_summary = "<p class='muted'>当前日期和状态下没有匹配记录。</p>"
                else:
                    record_summary = "<p class='muted'>还没有内容任务。可以在 QQ 里给它发一个公开链接。</p>"
                pager = []
                for target, label in ((filters.page - 1, "上一页"), (filters.page + 1, "下一页")):
                    if 1 <= target <= (total + CONTENT_PAGE_SIZE - 1) // CONTENT_PAGE_SIZE:
                        url = _esc(filters.query(outer.cfg.admin_token, page=target))
                        pager.append(f"<a href='/content?{url}#content-records'>{label}</a>")
                report_rows = []
                report_status_names = {"pending": "等待投递", "sending": "投递中", "sent": "已发送", "failed": "明确失败", "unknown": "结果未知"}
                report_kind_names = {"share": "单项分享", "daily": "每日汇报"}
                for report in service.db.list_reports(12):
                    status = str(report.get("status") or "")
                    report_id = int(report["id"])
                    actions = [f"<a class='btn btn-sm' href='/content/report/view?id={report_id}&{q}'>查看</a>"]
                    if status != "sending":
                        actions.append(f"<a class='btn btn-outline btn-sm' href='/content/report/edit?id={report_id}&{q}'>编辑</a>")
                        actions.append(f"<form method='post' action='/content/report/delete?{q}' onsubmit=\"return confirm('只删除这条投递记录，不删除原内容，也不会撤回已经发送的消息。是否继续？')\"><input type='hidden' name='id' value='{report_id}'><button class='btn btn-danger-ghost btn-sm'>删除</button></form>")
                    if status in ("failed", "unknown"):
                        actions.append(f"<form method='post' action='/content/report/retry?{q}' onsubmit=\"return confirm('仅在确认对方未收到时重试，是否继续？')\"><input type='hidden' name='id' value='{report_id}'><button class='btn btn-outline btn-sm'>人工确认后重试</button></form>")
                    status_label = report_status_names.get(status, status)
                    kind_label = report_kind_names.get(str(report.get("kind")), str(report.get("kind") or "汇报"))
                    report_rows.append(f"""<div class="content-item"><div class="content-item-head"><div><b>{_esc(kind_label)} · {_esc(report.get('period'))}</b><p class="muted">{_esc(report.get('last_error') or '已记录投递状态')}</p></div><span class="chip {'chip-green' if status == 'sent' else ('chip-red' if status in ('failed','unknown') else 'chip-violet')}">{_esc(status_label)}</span></div><div class="content-actions content-item-actions">{''.join(actions)}</div></div>""")
                flash_html = f"<div class='flash'>{_esc(flash)}</div>" if flash else ""
                owner_warning = "" if outer.pet.owner_conv() else "<p class='chip chip-red'>暂时没有可用的管理员私聊，当前仅保存笔记。请在「家庭与社交」中设置管理员，并确认 QQ 通道已登录。</p>"
                receipt = flash_html if params else ""
                body = f"""{'' if receipt else flash_html}
<div class="card"><div class="card-title">自主阅读设置</div>
{owner_warning}
<p class="muted">手动发链接不要求白名单；自主发现只访问这里允许的公网链接。域名前加英文句点（如 .example.com）才包含子域名。</p>
<form method="post" action="/content/runtime?{q}" class="content-runtime">
<label class="content-check"><input type="checkbox" name="auto_enabled" value="1" {'checked' if runtime['auto_enabled'] else ''}> 允许自主访问与汇报</label>
<label>发现间隔（分钟）<input type="number" name="interval" min="1" max="1440" value="{int(runtime['interval'])}"></label>
<label>每日内容上限<input type="number" name="auto_cap" min="0" max="100" value="{int(runtime['auto_cap'])}"></label>
<label>每日主动分享上限<input type="number" name="share_cap" min="0" max="20" value="{int(runtime['share_cap'])}"></label>
<label>日报时间（留空关闭）<input type="text" name="report_time" placeholder="21:30" value="{_esc(runtime['report_time'])}"></label>
<p><button type="submit">保存设置</button></p></form>
<p class="muted">当前共 {counts.get('total', 0)} 条，读完 {counts.get('ready', 0)} 条，失败 {counts.get('failed', 0)} 条，限流退避 {counts.get('rate_limited', 0)} 条，动态页面 {counts.get('browser_required', 0)} 条。用户请求的完成通知不受自主开关影响。</p></div>
<div class="card"><div class="card-title">站点授权</div>
<p class="muted">需要登录或人工验证时，任务会暂停并提示。由本人在官方登录页完成操作，凭据加密保存，不会进入聊天或模型。</p>
<p><a class="btn btn-outline" href="/content/auth?{q}">管理站点授权 →</a></p></div>
<div class="card"><div class="card-title">会话检索预览</div>
<form method="post" action="/content/semantic-sessions?{q}" class="content-form">
<input type="hidden" name="csrf" value="{_esc(outer.panel_csrf)}">
<label>启用语义检索的会话<textarea name="sessions" rows="3" placeholder="private:对方QQ 或 group:群号">{_esc(chr(10).join(short_key(c, outer.store.onebot_route) for c in service.semantic_sessions()))}</textarea></label>
<p class="muted">每行一个完整会话。留空关闭语义检索，单独填写 * 开放给全部会话。文章仍按各会话的绑定范围查找。</p>
<button>保存检索范围</button></form>
<form method="post" action="/content/preview?{q}" class="content-form">
<input type="hidden" name="csrf" value="{_esc(outer.panel_csrf)}">
<label>会话<input name="conv" placeholder="private:对方QQ 或 group:群号" required></label>
<label>问题<input name="question" maxlength="2000" required></label><button>预览原文与出处</button></form></div>
<div class="card"><div class="card-title">允许来源</div>
<form method="post" action="/content/source/add?{q}" class="content-add">
<select name="kind"><option value="url">精确链接</option><option value="prefix">链接前缀</option><option value="domain">网站域名</option></select>
<input type="text" name="value" required placeholder="https://example.com/article 或 example.com"><button type="submit">添加来源</button></form>
{''.join(source_rows) if source_rows else '<p class="muted">还没有允许来源，自主访问不会抓取任何网站。</p>'}</div>
<div class="card" id="content-records"><div class="card-title">内容记录</div>{receipt}
<form method="get" id="content-filters" action="/content#content-records" class="filter-bar show">
<input type="hidden" name="token" value="{_esc(outer.cfg.admin_token)}">
<div class="field"><label for="content-from">收录开始日期</label><input type="date" id="content-from" name="from" value="{_esc(filters.start)}"></div>
<div class="field"><label for="content-to">收录结束日期</label><input type="date" id="content-to" name="to" value="{_esc(filters.end)}"></div>
<div class="field"><label for="content-status">处理状态</label><select id="content-status" name="status"><option value="">全部状态</option>
<option value="ready" {'selected' if filters.status == 'ready' else ''}>宠物已读完</option></select></div>
<button type="submit">筛选</button><a class="btn btn-outline" href="/content?{q}#content-records">重置</a></form>
{record_summary}
<form id="content-selection" method="post" action="/content/item/delete-preview?{record_q}" class="content-actions">
<label class="content-check"><input id="content-select-all" type="checkbox" {'disabled' if not rows else ''}> 全选本页</label>
<button type="submit" class="btn btn-danger-ghost btn-sm" {'disabled' if not rows else ''}>删除勾选内容</button></form>
{''.join(items)}<div class="pager">{''.join(pager)}</div></div>
<div class="card"><div class="card-title">汇报记录</div>
<p class="muted">这里是投递副本，不是 Agent 的阅读资料。unknown 表示结果无法确认，系统不会自动重发；请先确认对方是否收到，再决定是否人工重试。</p>
{''.join(report_rows) if report_rows else '<p class="muted">还没有自主分享或日报记录。</p>'}</div>"""
                self._send(self._page("内容", body))

            def _content_auth_get(self, params):
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                flash = (params.get("flash") or [""])[0]
                auth = outer.pet.content.auth
                available, reason = auth.availability()
                account_status = {
                    "unauthorized": "未授权", "pending": "等待授权", "authorized": "已授权",
                    "expired": "已过期", "auth_required": "需要授权",
                    "manual_verification_required": "需要人工验证", "revoked": "已撤销", "failed": "授权失败",
                }
                session_status = {
                    "pending": "正在启动官方登录页", "waiting_for_scan": "请扫码或按页面提示登录",
                    "waiting_for_user": "等待本人操作", "manual_verification_required": "请本人完成安全验证",
                    "authorized": "授权成功", "expired": "授权已超时", "cancelled": "已取消", "failed": "授权失败",
                }
                rows = []
                for account in auth.accounts():
                    latest = account.get("latest_session") or {}
                    active = latest.get("status") in ACTIVE_SESSION_STATUSES
                    status = str(account.get("status") or "unauthorized")
                    expires = float(account.get("expires_at") or 0)
                    expiry_text = time.strftime("%Y-%m-%d %H:%M", time.localtime(expires)) if expires else "由网站会话决定"
                    actions = []
                    if active:
                        actions.append(
                            f"<a class='btn btn-sm' href='/content/auth?session={urllib.parse.quote(str(latest['id']))}&{q}'>继续授权</a>"
                        )
                    else:
                        disabled = "" if available else " disabled title='站点授权不可用'"
                        start_label = "开始授权" if status in ("unauthorized", "pending", "revoked") else "重新授权"
                        actions.append(f"""<form method="post" action="/content/auth/start?{q}">
<input type="hidden" name="provider" value="{_esc(account['provider'])}"><button class="btn-sm"{disabled}>{start_label}</button></form>""")
                    if account.get("credential_id"):
                        actions.append(f"""<form method="post" action="/content/auth/revoke?{q}" onsubmit="return confirm('撤销此站点授权并删除加密凭据？等待授权的内容不会自动恢复公开抓取。')">
<input type="hidden" name="provider" value="{_esc(account['provider'])}"><button class="btn btn-outline btn-sm">撤销授权</button></form>""")
                    error = str(account.get("last_error") or "")
                    domain_scope = str(account.get("domain_scope") or "尚未保存")
                    rows.append(f"""<div class="auth-account">
<div><b>{_esc(account['label'])}</b><p class="muted">范围：{_esc(domain_scope)} · 凭据有效期：{_esc(expiry_text)}</p>
{f'<p class="muted auth-error">{_esc(error)}</p>' if error else ''}</div>
<div class="auth-account-actions"><span class="chip {'chip-green' if status == 'authorized' else ('chip-red' if status in ('failed','expired') else 'chip-violet')}">{_esc(account_status.get(status, status))}</span>{''.join(actions)}</div></div>""")

                session_html = ""
                session_id = (params.get("session") or [""])[0]
                if session_id:
                    session = auth.session(session_id)
                    if session is None:
                        flash = "授权会话不存在或已被清理。"
                    else:
                        status = str(session["status"])
                        sq = urllib.parse.urlencode({"token": outer.cfg.admin_token, "id": session_id})
                        error = str(session.get("last_error") or "")
                        if status in ACTIVE_SESSION_STATUSES:
                            session_expires_at = float(session.get("expires_at") or 0)
                            session_expiry_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(session_expires_at)) if session_expires_at else "未记录"
                            session_remaining = max(0, int(session_expires_at - time.time()))
                            session_remaining_text = f"{session_remaining // 60:02d}:{session_remaining % 60:02d}"
                            session_html = f"""<div class="card auth-session" data-auth-view
 data-status-url="/content/auth/status?{sq}" data-action-url="/content/auth/action?{q}"
 data-screen-url="/content/auth/screen?{sq}" data-complete-url="/content/auth?{q}">
<div class="card-title">本人授权</div>
<p class="muted">这是平台官方登录页的实时画面。可扫码、点击或输入；验证码和设备验证只能由本人完成。不要在不信任的设备上操作。</p>
<p class="muted">本次授权有效期：<span data-auth-expires>{_esc(session_expiry_text)}</span> · 剩余时间：<span data-auth-remaining>{session_remaining_text}</span></p>
<p><span class="chip chip-violet" data-auth-status>{_esc(session_status.get(status, status))}</span>
<span class="muted" data-auth-error>{_esc(error)}</span></p>
<div class="auth-screen-wrap"><img id="auth-screen" class="auth-screen" src="/content/auth/screen?{sq}" alt="平台官方登录页实时画面" draggable="false"></div>
<div class="auth-controls">
<button type="button" class="btn btn-outline btn-sm" data-auth-key="Enter">回车</button>
<button type="button" class="btn btn-outline btn-sm" data-auth-key="Backspace">退格</button>
<button type="button" class="btn btn-outline btn-sm" data-auth-key="Tab">切换输入框</button>
<button type="button" class="btn btn-outline btn-sm" data-auth-scroll="up">向上滚动</button>
<button type="button" class="btn btn-outline btn-sm" data-auth-scroll="down">向下滚动</button></div>
<form class="auth-text-form" data-auth-text><input type="password" name="text" maxlength="500" autocomplete="off" placeholder="输入到官方登录页；内容不会保存或记录"><button class="btn-sm" type="submit">发送键盘输入</button></form>
<div class="content-actions"><form method="post" action="/content/auth/cancel?{q}"><input type="hidden" name="session" value="{_esc(session_id)}"><button class="btn btn-outline btn-sm">取消并关闭授权浏览器</button></form>
<a class="btn btn-outline btn-sm" href="/content/auth?session={_esc(session_id)}&{q}">刷新状态</a></div>
<noscript><p class="muted">实时点击和状态更新需要 JavaScript；也可每 3 秒手动刷新本页。</p></noscript></div>"""
                        else:
                            session_html = f"""<div class="card"><div class="card-title">授权结果</div>
<p><span class="chip {'chip-green' if status == 'authorized' else 'chip-red'}">{_esc(session_status.get(status, status))}</span></p>
{f'<p class="muted">{_esc(error)}</p>' if error else ''}</div>"""
                flash_html = f"<div class='flash'>{_esc(flash)}</div>" if flash else ""
                unavailable = "" if available else f"<p class='chip chip-red'>{_esc(reason)}</p>"
                body = f"""{flash_html}
<div class="card"><div class="card-title">站点授权</div>
<p class="muted">只支持列表中的平台。授权浏览器使用全新隐身上下文，成功后将站点 Cookie 用 AES-GCM 加密保存；主密钥与密文分离，均不会进入模型、日志或 QQ 消息。</p>
<p class="muted">授权仅用于本人账号和平台允许的访问范围，不绕过验证码、付费或平台风控。关闭本页不会立即取消授权浏览器，请使用“取消”按钮。</p>{unavailable}
<p><a class="btn btn-outline btn-sm" href="/content?{q}">← 返回内容管理</a></p></div>
{session_html}
<div class="card"><div class="card-title">授权账户</div>{''.join(rows) if rows else '<p class="muted">暂无可用授权平台。</p>'}</div>"""
                self._send(self._page("站点授权", body))

            def _content_auth_status(self, params):
                session_id = (params.get("id") or [""])[0]
                session = outer.pet.content.auth.session(session_id)
                if session is None:
                    self._send(json.dumps({"ok": False, "error": "授权会话不存在"}), status=404,
                               ctype="application/json; charset=utf-8")
                    return
                expires_at = float(session.get("expires_at") or 0)
                payload = {
                    "ok": True, "status": session["status"], "error": session.get("last_error") or "",
                    "active": session["status"] in ACTIVE_SESSION_STATUSES,
                    "terminal": session["status"] in TERMINAL_SESSION_STATUSES,
                    "expires_at": expires_at, "remaining_seconds": max(0, int(expires_at - time.time())),
                }
                self._send(json.dumps(payload, ensure_ascii=False), ctype="application/json; charset=utf-8")

            def _content_auth_screen(self, params):
                data = outer.pet.content.auth.screenshot((params.get("id") or [""])[0])
                if not data:
                    self._send("授权画面尚未就绪", status=404, ctype="text/plain; charset=utf-8")
                    return
                self._send_bytes(data, ctype="image/jpeg")

            def _content_auth_start(self, form):
                provider = (form.get("provider") or [""])[0]
                try:
                    session = outer.pet.content.auth.start(provider)
                except AuthError as exc:
                    self._content_auth_get({"flash": [str(exc)]})
                    return
                self._content_auth_get({"session": [session["id"]]})

            def _content_auth_cancel(self, form):
                session_id = (form.get("session") or [""])[0]
                outer.pet.content.auth.cancel(session_id)
                self._content_auth_get({"flash": ["授权浏览器已关闭，本次授权已取消。"]})

            def _content_auth_revoke(self, form):
                provider = (form.get("provider") or [""])[0]
                try:
                    outer.pet.content.auth.revoke(provider)
                except AuthError as exc:
                    self._content_auth_get({"flash": [str(exc)]})
                    return
                self._content_auth_get({"flash": ["站点授权已撤销，加密凭据已删除。"]})

            def _content_auth_action(self, form):
                session_id = (form.get("session") or [""])[0]
                action = (form.get("action") or [""])[0]
                values = {key: (form.get(key) or [""])[0] for key in ("x", "y", "dx", "dy", "key", "text")}
                try:
                    outer.pet.content.auth.action(session_id, action, values)
                except AuthError as exc:
                    self._send(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
                               status=409, ctype="application/json; charset=utf-8")
                    return
                self._send('{"ok":true}', ctype="application/json; charset=utf-8")

            def _content_source_add(self, form):
                kind = (form.get("kind") or [""])[0]
                value = (form.get("value") or [""])[0]
                try:
                    source = normalize_source(kind, value)
                except Exception as exc:
                    self._content_get(f"添加失败：{exc}")
                    return
                sources = outer.pet.content.sources()
                if any(s.get("kind") == source["kind"] and s.get("value") == source["value"] for s in sources):
                    self._content_get("这个来源已经存在。")
                    return
                sources.append(source)
                outer.pet.content.save_sources(sources)
                outer.pet.content._next_auto_at = 0
                self._content_get("已添加允许来源。")

            def _content_source_toggle(self, form):
                kind = (form.get("kind") or [""])[0]
                value = (form.get("value") or [""])[0]
                enabled = (form.get("enabled") or ["0"])[0] == "1"
                sources = outer.pet.content.sources()
                for source in sources:
                    if source.get("kind") == kind and source.get("value") == value:
                        source["enabled"] = enabled
                outer.pet.content.save_sources(sources)
                outer.pet.content._next_auto_at = 0
                self._content_get("来源状态已更新。")

            def _content_source_delete(self, form):
                kind = (form.get("kind") or [""])[0]
                value = (form.get("value") or [""])[0]
                sources = [s for s in outer.pet.content.sources() if not (s.get("kind") == kind and s.get("value") == value)]
                outer.pet.content.save_sources(sources)
                self._content_get("已删除来源；已有内容笔记保留。")

            def _content_item_retry(self, form, params):
                try:
                    item_id = int((form.get("id") or ["0"])[0])
                except ValueError:
                    item_id = 0
                ok = outer.pet.content.db.retry(item_id) if item_id > 0 else False
                self._content_get("已重新加入处理队列。" if ok else "内容不存在。", params)

            def _content_item_delete(self, form, params, *, preview: bool):
                filters = ContentFilters.read(params)
                db = outer.pet.content.db
                try:
                    start, end = filters.bounds()
                    selected = selected_versions(form)
                except ValueError as exc:
                    self._content_get(str(exc), params)
                    return
                if preview:
                    q = _esc(filters.query(outer.cfg.admin_token))
                    entries, hidden = [], []
                    for item_id, version in selected.items():
                        row = db.get(item_id)
                        title = (row["title"] or row["canonical_url"]) if row else "内容已删除"
                        entries.append(f"<li>#{item_id} {_esc(title)}</li>")
                        hidden.append(f"<input type='hidden' name='selected' value='{item_id}:{version}'>")
                    body = f"""<div class="card"><div class="card-title">确认删除 {len(selected)} 条内容</div>
<ul>{''.join(entries)}</ul><p>将删除所选版本的原文、分块、所有会话绑定及关联的问答、记忆、日记、压缩草稿和汇报。含有该文的混合摘要会整条删除，待发回复会取消。已送达的 QQ 消息由客户端保存。</p>
<form method="post" action="/content/item/delete?{q}" class="content-actions">{''.join(hidden)}
<a class="btn btn-outline" href="/content?{q}#content-records">取消</a><button class="btn btn-danger-ghost">确认删除</button></form></div>"""
                    self._send(self._page("内容", body))
                    return
                deleted, skipped = db.delete_selected(selected)
                message = f"已删除 {deleted} 条，跳过 {len(skipped)} 条。"
                if skipped:
                    message += "、".join(f"#{key} {reason}" for key, reason in skipped.items())
                _, _, page = db.items_page(start, end, filters.status, filters.page)
                self.send_response(303)
                self.send_header("Location", "/content?" + filters.query(outer.cfg.admin_token, page=page, flash=message) + "#content-records")
                self.end_headers()

            def _content_item_save(self, form, params):
                try:
                    item_id = int((form.get("id") or ["0"])[0])
                except ValueError:
                    item_id = 0
                db = outer.pet.content.db
                old = db.get(item_id) if item_id > 0 else None
                if old is None:
                    self._content_get("内容不存在或已删除，未保存修改。", params)
                    return
                try:
                    values = {}
                    limits = {"title": 300, "author": 200, "summary": 20000, "reflection": 5000}
                    for name, limit in limits.items():
                        value = (form.get(name) or [""])[0].strip()
                        if len(value) > limit:
                            raise ValueError(f"{name} 超过 {limit} 字限制")
                        values[name] = value
                    if not values["title"]:
                        raise ValueError("标题不能为空")
                    text = (form.get("text") or [""])[0].strip()
                    if not text:
                        raise ValueError("正文不能为空")
                    if len(text) > int(outer.cfg.content_max_text_chars):
                        raise ValueError(f"正文不能超过 {int(outer.cfg.content_max_text_chars)} 字")
                    raw_topics = (form.get("topics") or [""])[0]
                    topics = [x.strip()[:30] for x in re.split(r"[,，、\n]+", raw_topics) if x.strip()][:6]
                    chunks = chunk_text(text) if text != str(old.get("text") or "") else None
                    db.update_item(
                        item_id, title=values["title"], author=values["author"],
                        summary=values["summary"], reflection=values["reflection"],
                        topics=topics, text=text, chunks=chunks,
                    )
                except ValueError as exc:
                    self._content_item_edit({**params, "id": [str(item_id)]}, f"保存失败：{exc}")
                    return
                self._content_item_view({**params, "id": [str(item_id)], "flash": ["内容已保存，后续追问将使用修正后的正文。"]})

            def _content_report_save(self, form):
                try:
                    report_id = int((form.get("id") or ["0"])[0])
                except ValueError:
                    report_id = 0
                text = (form.get("text") or [""])[0].strip()
                try:
                    if len(text) > 60000:
                        raise ValueError("汇报文案不能超过 60000 字")
                    ok = outer.pet.content.db.update_report(report_id, text) if report_id > 0 else False
                    if not ok:
                        raise ValueError("汇报不存在或已删除")
                except ValueError as exc:
                    self._content_report_edit({"id": [str(report_id)]}, f"保存失败：{exc}")
                    return
                self._content_report_view({"id": [str(report_id)], "flash": ["汇报文案已保存，投递状态未改变。"]})

            def _content_report_delete(self, form):
                try:
                    report_id = int((form.get("id") or ["0"])[0])
                except ValueError:
                    report_id = 0
                try:
                    ok = outer.pet.content.db.delete_report(report_id) if report_id > 0 else False
                    message = "投递记录已删除，原内容未改变。" if ok else "汇报不存在或已删除。"
                except ValueError as exc:
                    message = str(exc)
                self._content_get(message)

            def _content_report_retry(self, form):
                try:
                    report_id = int((form.get("id") or ["0"])[0])
                except ValueError:
                    report_id = 0
                ok = outer.pet.content.db.retry_report(report_id) if report_id > 0 else False
                self._content_get("已重新加入汇报队列。" if ok else "只有失败或结果未知的汇报可以重试。")

            def _content_runtime_save(self, form):
                def number(name: str, default: int, lo: int, hi: int) -> int:
                    try:
                        return max(lo, min(hi, int((form.get(name) or [default])[0])))
                    except (TypeError, ValueError):
                        return default
                current = outer.pet.content.runtime()
                report_time = (form.get("report_time") or [""])[0].strip()
                if report_time and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", report_time):
                    self._content_get("日报时间必须是 HH:MM，例如 21:30。")
                    return
                outer.pet.content.save_runtime({
                    "auto_enabled": bool(form.get("auto_enabled")),
                    "interval": number("interval", current["interval"], 1, 1440),
                    "auto_cap": number("auto_cap", current["auto_cap"], 0, 100),
                    "share_cap": number("share_cap", current["share_cap"], 0, 20),
                    "report_time": report_time,
                })
                outer.pet.content._next_auto_at = 0
                self._content_get("自主阅读设置已保存，后台会使用新值。")

            def _social_get(self, params, *, flash: str = "", error: str = "", draft: dict[str, Any] | None = None):
                msg = flash or (params.get("flash") or [""])[0]
                body = render_social_page(outer.social, outer.cfg.admin_token, outer.panel_csrf,
                                          data=draft, flash=msg, error=error)
                self._send(self._page("家庭与社交", body))

            def _social_post(self, form):
                csrf = (form.get("csrf") or [""])[0].encode("utf-8")
                if not secrets.compare_digest(csrf, outer.panel_csrf.encode("ascii")):
                    self._send("表单校验失败，请刷新页面后重试。", 403)
                    return
                raw = parse_social_form(form)
                try:
                    saved = outer.social.save(raw)
                except SocialError as exc:
                    self._social_get({}, error=str(exc), draft=raw)
                    return
                summary = (f"已保存：{len(saved['members'])} 位家庭成员、"
                           f"{len(saved['groups'])} 个群聊、{len(saved['blocked'])} 个屏蔽账号，立即生效。")
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token, "flash": summary})
                self.send_response(303)
                self.send_header("Location", f"/social?{q}")
                self.end_headers()

            def _social_reset(self, form):
                csrf = (form.get("csrf") or [""])[0].encode("utf-8")
                if not secrets.compare_digest(csrf, outer.panel_csrf.encode("ascii")):
                    self._send("表单校验失败，请刷新页面后重试。", 403)
                    return
                outer.social.reset()
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token, "flash": "已恢复为 .env 初始值。"})
                self.send_response(303)
                self.send_header("Location", f"/social?{q}")
                self.end_headers()

            def _tuning_get(self, flash: str = ""):
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                blocks = []
                for name, label, lo, hi, step in TUNABLES:
                    cur = outer.pet._tunable(name, getattr(outer.cfg, name, 0.0))
                    blocks.append(f"""
<div class="slider-group">
<label><span>{_esc(label)}</span><b id="o_{name}">{cur:g}</b></label>
<input type="range" name="{name}" min="{lo}" max="{hi}" step="{step}" value="{cur:g}"
 oninput="document.getElementById('o_{name}').textContent=this.value">
</div>""")
                flash_html = f"<div class='flash'>{_esc(flash)}</div>" if flash else ""
                body = f"""
{flash_html}
<div class="card"><div class="card-title">数值调节台</div>
<p class="muted" style="margin-bottom:18px">拖动滑块调整参数，保存后立即生效，重启不丢失（存储在数据库中，优先级高于 .env）</p>
<form method="post" action="/tuning?{q}">
<div class="tuning-grid">{''.join(blocks)}</div>
<p style="margin-top:20px"><button type="submit">保存全部</button></p></form>
<hr class="divider">
<form method="post" action="/tuning?{q}" onsubmit="return confirm('恢复全部默认值？')">
<input type="hidden" name="__reset" value="1">
<button class="btn-outline" type="submit">恢复默认</button></form></div>"""
                self._send(self._page("调参", body))

            def _tuning_post(self, form, params):
                if (form.get("__reset") or [""])[0]:
                    with outer.store._lock, outer.store.db:
                        outer.store.db.execute("DELETE FROM state WHERE key LIKE 'tune_%'")
                    self._tuning_get("已恢复默认值。")
                    return
                updates: dict[str, str] = {}
                for name, _label, lo, hi, _step in TUNABLES:
                    raw = (form.get(name) or [""])[0]
                    try:
                        v = float(raw)
                    except (TypeError, ValueError):
                        continue
                    updates[f"tune_{name}"] = str(max(lo, min(hi, v)))
                if updates:
                    outer.store.set_state(updates)
                self._tuning_get(f"已保存 {len(updates)} 项。")

            def _restart(self):
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                if not shutil_which("systemctl"):
                    self._send(self._page("重启", "<div class='card'><div class='card-title'>无法重启</div><p class='muted'>当前环境没有 systemctl，请到终端手动重启</p></div>"))
                    return

                def _do():
                    time.sleep(1.0)
                    subprocess.Popen(["systemctl", "restart", "bubblepost-pet"])

                threading.Thread(target=_do, daemon=True).start()
                self._send(self._page("重启", f"""<div class='card'><div class='card-title'>已触发重启</div>
<p class="muted">进程会中断几秒，systemd 会自动拉起。</p>
<p style="margin-top:14px"><a href="/?{q}" class="btn btn-outline">约 10 秒后返回概览</a></p></div>"""))

        try:
            srv = ThreadingHTTPServer((self.cfg.admin_host, self.cfg.admin_port), Handler)
        except OSError as e:
            print(f"[admin] 面板端口 {self.cfg.admin_port} 绑定失败，面板未启动：{e}", flush=True)
            return
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        print(f"[admin] 管理面板 http://{self.cfg.admin_host}:{self.cfg.admin_port}/?token=***", flush=True)
        return srv

    def _get_custom_commands(self) -> list[dict[str, Any]]:
        row = self.store.db.execute("SELECT value FROM state WHERE key='custom_commands'").fetchone()
        return parse_custom_commands(row["value"] if row else "")

    def _get_hidden_builtins(self) -> list[str]:
        row = self.store.db.execute("SELECT value FROM state WHERE key='hidden_builtin_commands'").fetchone()
        if row:
            try:
                v = json.loads(row["value"])
                return [str(x) for x in v] if isinstance(v, list) else []
            except (json.JSONDecodeError, TypeError):
                pass
        return []

    def _add_custom_command(self, name: str, cat: str, field: str, value: float | None) -> None:
        cmds = [c for c in self._get_custom_commands() if c["name"] != name]
        cmds.append({"name": name, "cat": cat, "field": field, "value": value, "desc": ""})
        self.store.set_state({"custom_commands": json.dumps(cmds, ensure_ascii=False)})

    def _delete_custom_command(self, name: str) -> None:
        cmds = [c for c in self._get_custom_commands() if c["name"] != name]
        self.store.set_state({"custom_commands": json.dumps(cmds, ensure_ascii=False)})

    # ---------- 表情包库（sticker_dir 图片 + stickers.json 描述） ----------
    def _sticker_meta(self) -> dict[str, dict]:
        path = os.path.join(self.cfg.sticker_dir, "stickers.json")
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data.get("items") or {}
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def _save_sticker_meta(self, meta: dict[str, dict]) -> None:
        os.makedirs(self.cfg.sticker_dir, exist_ok=True)
        path = os.path.join(self.cfg.sticker_dir, "stickers.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"items": meta}, f, ensure_ascii=False, indent=1)


def _safe_sticker_name(name: str) -> str:
    """清洗用户输入的表情包名称：去路径与非法字符，限长。"""
    name = os.path.basename((name or "").strip())
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", name).strip().strip(".")
    stem, ext = os.path.splitext(name)
    return (stem if ext.lower() in STICKER_EXT else name)[:40]


def shutil_which(cmd: str) -> str | None:
    for d in os.environ.get("PATH", "").split(os.pathsep):
        p = os.path.join(d, cmd)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None
