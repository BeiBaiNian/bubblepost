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
import shutil
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import PROJECT_NAME, PROJECT_NAME_EN
from .config import Config
from .life import CUSTOM_COMMAND_FIELDS, STICKER_EXT, parse_custom_commands
from .store import Store

PAGE_SIZE = 30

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
_ASSETS = {
    "/assets/admin.css": ("text/css", (WEB_DIR / "admin.css").read_bytes()),
    "/assets/admin.js": ("text/javascript", (WEB_DIR / "admin.js").read_bytes()),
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


def _conv_label(conv: str, family: dict[str, str]) -> str:
    if conv.startswith("private:"):
        qq = conv.split(":", 1)[1]
        return f"私聊·{family.get(qq, qq)}"
    if conv.startswith("group:"):
        return f"群 {conv.split(':', 1)[1]}"
    return {"self": "自己的生活", "journal": "日记", "legacy": "老数据"}.get(conv, conv)


def _conv_type(conv: str) -> str:
    if conv.startswith("private:"):
        return "private"
    if conv.startswith("group:"):
        return "group"
    if conv == "self":
        return "self"
    if conv == "journal":
        return "journal"
    return "other"


def _build_pager(page: int, total_pages: int, base_qs: str, token_qs: str) -> str:
    if total_pages <= 1:
        return ""
    parts: list[str] = []
    def _url(p: int) -> str:
        return f"/memory?{base_qs}&page={p}&{token_qs}"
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
    def __init__(self, cfg: Config, store: Store, pet: Any) -> None:
        self.cfg = cfg
        self.store = store
        self.pet = pet

    def start(self) -> None:
        if not self.cfg.admin_enabled:
            return
        if not self.cfg.admin_token:
            print("[admin] ADMIN_ENABLED=true 但没配 ADMIN_TOKEN，面板不启动", flush=True)
            return
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, body: str, status: int = 200, ctype: str = "text/html; charset=utf-8") -> None:
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _auth(self, params: dict[str, list[str]]) -> bool:
                token = (params.get("token") or [""])[0]
                return bool(token) and token == outer.cfg.admin_token

            def _page(self, title: str, body: str) -> str:
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                active = {"编辑记忆": "记忆", "重启": ""}.get(title, title)
                icons = {
                    "概览": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round'><rect x='3' y='3' width='7' height='7' rx='2'/><rect x='14' y='3' width='7' height='7' rx='2'/><rect x='3' y='14' width='7' height='7' rx='2'/><rect x='14' y='14' width='7' height='7' rx='2'/></svg>",
                    "记忆": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round'><ellipse cx='12' cy='5' rx='8' ry='3'/><path d='M4 5v6c0 1.7 3.6 3 8 3s8-1.3 8-3V5'/><path d='M4 11v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6'/></svg>",
                    "指令": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'><rect x='3' y='4' width='18' height='16' rx='3'/><path d='m7 9 3 3-3 3M12.5 15H17'/></svg>",
                    "人格": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round'><circle cx='12' cy='12' r='9'/><path d='M8.6 9.6h.01M15.4 9.6h.01M8 14.2c1 1.3 2.4 2 4 2s3-.7 4-2'/></svg>",
                    "调参": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round'><path d='M4 7h9M19 7h1M4 17h3M13 17h7'/><circle cx='16' cy='7' r='2.4'/><circle cx='10' cy='17' r='2.4'/></svg>",
                    "额度": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round'><rect x='2' y='9' width='20' height='6' rx='1.5'/><rect x='3.5' y='10.5' width='6.5' height='3' rx='1' fill='currentColor' stroke='none'/><path d='M22 11v2'/></svg>",
                    "表情包": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'><rect x='3' y='3' width='18' height='18' rx='3'/><circle cx='8.5' cy='8.5' r='1.5'/><path d='m21 15-4.5-4.5L6 21'/></svg>",
                }
                items = [("概览", "/"), ("额度", "/quota"), ("记忆", "/memory"), ("指令", "/commands"), ("表情包", "/stickers"), ("人格", "/persona"), ("调参", "/tuning")]
                nav = "".join(
                    f"<a href='{path}?{q}'{' class=active' if label == active else ''}>{icons[label]}<span>{label}</span></a>"
                    for label, path in items
                )
                return _PAGE.format(
                    title=_esc(title), q=q, nav=nav, body=body,
                    project_name=_esc(PROJECT_NAME), project_name_en=_esc(PROJECT_NAME_EN),
                    css_version=_ASSET_VERSIONS["/assets/admin.css"],
                    js_version=_ASSET_VERSIONS["/assets/admin.js"],
                )

            def do_GET(self):
                u = urllib.parse.urlparse(self.path)
                params = urllib.parse.parse_qs(u.query)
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
                    self._send(self._quota_summary(outer.pet.quota.report()))
                elif u.path == "/":
                    self._home()
                elif u.path == "/quota":
                    self._quota(params)
                elif u.path == "/memory":
                    self._memory(params)
                elif u.path == "/memory/edit":
                    self._memory_edit_form(params)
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
                if not self._auth(params):
                    self._send("403", status=403)
                    return
                length = int(self.headers.get("Content-Length", 0) or 0)
                form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
                if u.path == "/persona":
                    self._persona_post(form)
                elif u.path == "/tuning":
                    self._tuning_post(form, params)
                elif u.path == "/restart":
                    self._restart()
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
                else:
                    self._send("404", status=404)

            def _home(self):
                rows = []
                fam = getattr(outer.cfg, "family", {}) or {}
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                total_mem = 0
                for r in outer.store.memory_scopes():
                    total_mem += r["n"]
                    label = _conv_label(r["conv"], fam)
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
                quota_url = f" data-quota-url='/quota/summary?{q}'" if quota.remote_enabled() else ""
                quota_summary = self._quota_summary(quota.report(allow_remote=False))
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
<div class="card"><div class="card-title">OpenCode Go 额度<a href='/quota?{q}' class='muted'>详情 / 刷新官方 →</a></div>
<div{quota_url}>{quota_summary}</div></div>
<div class="card"><div class="card-title">记忆分布</div>
<p class="muted" style="margin-bottom:10px">点击会话名称查看明细</p>
<table><tr><th>会话</th><th>域</th><th>条数</th><th>最近更新</th></tr>{''.join(rows) or '<tr><td colspan=4 class=muted>暂无数据</td></tr>'}</table></div>
<div class="card"><div class="card-title">系统操作</div>
<form method="post" action="/restart?{q}" onsubmit="return confirm('确认重启？进程会断几秒')">
<button class="btn-danger" type="submit">重启{_esc(PROJECT_NAME)}</button>
<span class="muted" style="margin-left:12px">修改 .env 或代码后使用；人格修改无需重启</span></form></div>"""
                self._send(self._page("概览", body))

            def _quota_summary(self, report):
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
                rep = outer.pet.quota.report(refresh_remote=refresh)
                source_cn = {"remote": "官方接口", "local": "本地累计", "mixed": "官方+本地"}
                rows_html = self._quota_rows(rep)
                checked = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(rep["checked_at"]))
                # 面板已不展示 30 天窗口，说明文案同步剔除该尾注（数据层 quota.py 不动）
                notes = "".join(
                    f"<li>{_esc(n.replace('；30天按本地累计', ''))}</li>"
                    for n in rep.get("notes", [])
                )
                cache_hint = ""
                cached = outer.store.get_cache("go_usage")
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
                self._send(self._page("额度", body))

            def _memory(self, params):
                fam = getattr(outer.cfg, "family", {}) or {}
                conv = (params.get("conv") or [""])[0]
                scope = (params.get("scope") or [""])[0]
                conv_type = (params.get("type") or [""])[0]
                search = (params.get("q") or [""])[0]
                date_from = (params.get("from") or [""])[0]
                date_to = (params.get("to") or [""])[0]
                page = max(1, int((params.get("page") or ["1"])[0] or 1))

                sql_count = "SELECT COUNT(*) c FROM memory"
                sql = "SELECT id, ts, scope, conv, kind, weight, text FROM memory"
                conds, args = [], []

                if conv:
                    conds.append("conv=?"); args.append(conv)
                if scope:
                    conds.append("scope=?"); args.append(scope)
                if conv_type:
                    if conv_type == "private":
                        conds.append("conv LIKE 'private:%'")
                    elif conv_type == "group":
                        conds.append("conv LIKE 'group:%'")
                    elif conv_type == "self":
                        conds.append("conv='self'")
                    elif conv_type == "journal":
                        conds.append("conv='journal'")
                if search:
                    conds.append("text LIKE ?"); args.append(f"%{search}%")
                if date_from:
                    try:
                        ts_from = time.mktime(time.strptime(date_from, "%Y-%m-%d"))
                        conds.append("ts>=?"); args.append(ts_from)
                    except ValueError:
                        pass
                if date_to:
                    try:
                        ts_to = time.mktime(time.strptime(date_to + " 23:59:59", "%Y-%m-%d %H:%M:%S"))
                        conds.append("ts<=?"); args.append(ts_to)
                    except ValueError:
                        pass

                if conds:
                    where = " WHERE " + " AND ".join(conds)
                    sql_count += where
                    sql += where
                total = outer.store.db.execute(sql_count, args).fetchone()["c"]
                total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
                page = min(page, total_pages)
                sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
                args += [PAGE_SIZE, (page - 1) * PAGE_SIZE]
                rows = outer.store.db.execute(sql, args).fetchall()
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                trs = []
                for r in rows:
                    edit_link = f"/memory/edit?id={r['id']}&{q}"
                    trs.append(
                        f"<tr>"
                        f"<td style='width:36px;text-align:center'><input type='checkbox' class='mem-cb' name='ids' value='{r['id']}'></td>"
                        f"<td class='muted'>{time.strftime('%m-%d %H:%M', time.localtime(r['ts']))}</td>"
                        f"<td>{_esc(_conv_label(r['conv'], fam))}</td>"
                        f"<td><span class='chip chip-cyan'>{_esc(r['kind'])}</span></td>"
                        f"<td>{_esc(r['text'][:100])}{'...' if len(r['text']) > 100 else ''}</td>"
                        f"<td class='col-action' style='width:76px'><a href='{edit_link}' class='btn btn-outline btn-sm'>编辑</a></td></tr>"
                    )
                title = _conv_label(conv, fam) if conv else ("域 " + scope if scope else "全部记忆")
                filter_qs = urllib.parse.urlencode({k: v for k, v in [("conv", conv), ("scope", scope), ("type", conv_type), ("q", search), ("from", date_from), ("to", date_to)] if v})
                base_qs = filter_qs
                pager_html = _build_pager(page, total_pages, base_qs, q)

                scopes = outer.store.memory_scopes()
                conv_options = [("", "全部会话")] + [(r["conv"], _conv_label(r["conv"], fam)) for r in scopes]
                conv_opts = "".join(f"<option value='{_esc(v)}' {'selected' if v==conv else ''}>{_esc(l)}</option>" for v, l in conv_options)
                type_options = [("", "全部类型"), ("self", "自己"), ("private", "私聊"), ("group", "群聊"), ("journal", "日记")]
                type_opts = "".join(f"<option value='{v}' {'selected' if v==conv_type else ''}>{l}</option>" for v, l in type_options)

                body = f"""
<div class="card"><div class="card-title">记忆管理</div>
<form method="get" action="/memory" class="filter-bar">
<input type="hidden" name="token" value="{_esc(outer.cfg.admin_token)}">
<div class="field"><label>会话</label><select name="conv">{conv_opts}</select></div>
<div class="field"><label>类型</label><select name="type">{type_opts}</select></div>
<div class="field"><label>开始日期</label><input type="date" name="from" value="{_esc(date_from)}"></div>
<div class="field"><label>结束日期</label><input type="date" name="to" value="{_esc(date_to)}"></div>
<div class="field"><label>搜索内容</label><input type="text" name="q" value="{_esc(search)}" placeholder="关键词..."></div>
<div class="field"><label>&nbsp;</label><button type="submit" class="filter-btn">搜索</button></div>
</form>
<div class="toolbar">
<span class="chip chip-violet">共 {total} 条</span>
<span class="muted">第 {page}/{total_pages} 页</span>
<span class="spacer"></span>
<button class="btn btn-sm" onclick="openModal('addModal')">添加记忆</button>
</div>
<form method="post" action="/memory/batch-delete?{q}" id="batchForm" onsubmit="return confirm('确认删除选中的记忆？')">
<input type="hidden" name="conv" value="{urllib.parse.quote(conv)}">
<input type="hidden" name="scope" value="{urllib.parse.quote(scope)}">
<input type="hidden" name="page" value="{page}">
<input type="hidden" name="type" value="{urllib.parse.quote(conv_type)}">
<input type="hidden" name="q" value="{urllib.parse.quote(search)}">
<input type="hidden" name="from" value="{_esc(date_from)}">
<input type="hidden" name="to" value="{_esc(date_to)}">
<table><tr><th style="width:36px;text-align:center"><input type="checkbox" onclick="toggleAll(this)" title="全选"></th><th>时间</th><th>会话</th><th>类型</th><th>内容</th><th style="width:76px;text-align:center">操作</th></tr>{''.join(trs) or '<tr><td colspan=6 class=muted>暂无记录</td></tr>'}</table>
<div class="toolbar" style="margin-top:14px;margin-bottom:0">
<button class="btn-danger btn-sm" type="submit">删除选中</button>
<span class="spacer"></span>
{pager_html}
</div>
</form></div>

<div class="modal" id="addModal" onclick="if(event.target===this)closeModal('addModal')">
<div class="modal-box">
<h3>添加记忆</h3>
<form method="post" action="/memory/add?{q}">
<div class="field"><label>会话</label><select name="conv">{conv_opts}</select></div>
<div class="field"><label>类型 (kind)</label><input type="text" name="kind" value="episodic" placeholder="episodic/semantic/feed/rest..."></div>
<div class="field"><label>权重</label><input type="number" name="weight" value="1.0" step="0.1" min="0" max="10"></div>
<div class="field"><label>内容</label><textarea name="text" rows="4" placeholder="记忆内容..." required></textarea></div>
<div class="actions"><button type="button" class="btn-outline" onclick="closeModal('addModal')">取消</button><button type="submit">添加</button></div>
</form></div></div>"""
                self._send(self._page("记忆", body))

            def _memory_edit_form(self, params):
                mid = int((params.get("id") or ["0"])[0] or 0)
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                row = outer.store.db.execute("SELECT * FROM memory WHERE id=?", (mid,)).fetchone()
                if not row:
                    self._send(self._page("编辑", f"<div class='card'><p class='muted'>记忆不存在</p><p><a href='/memory?{q}' class='btn btn-outline'>返回</a></p></div>"))
                    return
                fam = getattr(outer.cfg, "family", {}) or {}
                scopes = outer.store.memory_scopes()
                conv_options = [("", "其他"), (row["conv"], _conv_label(row["conv"], fam))] + [(r["conv"], _conv_label(r["conv"], fam)) for r in scopes if r["conv"] != row["conv"]]
                conv_opts = "".join(f"<option value='{_esc(v)}' {'selected' if v==row['conv'] else ''}>{_esc(l)}</option>" for v, l in conv_options)
                body = f"""
<div class="card"><div class="card-title">编辑记忆 #{mid}</div>
<form method="post" action="/memory/update?{q}">
<input type="hidden" name="id" value="{mid}">
<div class="field" style="margin-bottom:14px"><label style="display:block;font-size:13px;color:var(--muted);margin-bottom:4px">会话</label><select name="conv" style="width:100%;height:40px">{conv_opts}</select></div>
<div class="field" style="margin-bottom:14px"><label style="display:block;font-size:13px;color:var(--muted);margin-bottom:4px">类型 (kind)</label><input type="text" name="kind" value="{_esc(row['kind'])}" style="width:100%;height:40px"></div>
<div class="field" style="margin-bottom:14px"><label style="display:block;font-size:13px;color:var(--muted);margin-bottom:4px">权重</label><input type="number" name="weight" value="{row['weight']}" step="0.1" min="0" max="10" style="width:100%;height:40px"></div>
<div class="field" style="margin-bottom:14px"><label style="display:block;font-size:13px;color:var(--muted);margin-bottom:4px">内容</label><textarea name="text" rows="6" style="width:100%">{_esc(row['text'])}</textarea></div>
<div style="display:flex;gap:10px"><button type="submit">保存</button><a href="/memory?{q}" class="btn btn-outline">取消</a></div>
</form></div>"""
                self._send(self._page("编辑记忆", body))

            def _memory_add(self, form, params):
                conv = (form.get("conv") or ["self"])[0] or "self"
                kind = (form.get("kind") or ["episodic"])[0] or "episodic"
                weight = float((form.get("weight") or ["1.0"])[0] or 1.0)
                text = (form.get("text") or [""])[0].strip()
                if text:
                    outer.store.add_memory(kind, text, weight, conv)
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                self.send_response(303)
                self.send_header("Location", f"/memory?{q}")
                self.end_headers()

            def _memory_update(self, form, params):
                mid = int((form.get("id") or ["0"])[0] or 0)
                conv = (form.get("conv") or ["self"])[0] or "self"
                kind = (form.get("kind") or ["episodic"])[0] or "episodic"
                weight = float((form.get("weight") or ["1.0"])[0] or 1.0)
                text = (form.get("text") or [""])[0].strip()
                if mid > 0 and text:
                    scope = conv if conv in ("self", "journal", "legacy") else ("private" if conv.startswith("private:") else "group" if conv.startswith("group:") else "other")
                    outer.store.db.execute(
                        "UPDATE memory SET conv=?, scope=?, kind=?, weight=?, text=? WHERE id=?",
                        (conv, scope, kind, weight, text[:2000], mid)
                    )
                    outer.store.db.commit()
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                self.send_response(303)
                self.send_header("Location", f"/memory?{q}")
                self.end_headers()

            def _memory_batch_delete(self, form, params):
                ids = form.get("ids") or []
                conv = (form.get("conv") or [""])[0]
                scope = (form.get("scope") or [""])[0]
                page = (form.get("page") or ["1"])[0]
                conv_type = (form.get("type") or [""])[0]
                search = (form.get("q") or [""])[0]
                date_from = (form.get("from") or [""])[0]
                date_to = (form.get("to") or [""])[0]
                for raw_id in ids:
                    try:
                        mid = int(raw_id)
                        if mid > 0:
                            outer.store.delete_memory(mid)
                    except (TypeError, ValueError):
                        continue
                q = urllib.parse.urlencode({"token": outer.cfg.admin_token})
                filter_qs = urllib.parse.urlencode({k: v for k, v in [("conv", conv), ("scope", scope), ("type", conv_type), ("q", search), ("from", date_from), ("to", date_to), ("page", page)] if v})
                self.send_response(303)
                self.send_header("Location", f"/memory?{filter_qs}&{q}")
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
                        f"<button class='btn-outline btn-sm' type='submit'>恢复已隐藏的内置指令（{len(hidden)}）</button></form>"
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
    <button type="button" class="btn-outline btn-sm" data-edit data-file="{_esc(name)}"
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
                    outer.store.db.execute("DELETE FROM state WHERE key LIKE 'tune_%'")
                    outer.store.db.commit()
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
