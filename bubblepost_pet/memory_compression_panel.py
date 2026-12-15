"""管理面板中的记忆范围、压缩预览和替换核对页。"""
from __future__ import annotations

import html
import time
from urllib.parse import urlencode

from .memory_compression import MAX_SOURCES, MAX_SUMMARY, CompressionError, summary_text
from .memory_filter import memory_kind_label, memory_where, read_memory_filters


def _h(value):
    return html.escape(str(value), quote=True)


def _hidden(name, value):
    return f'<input type="hidden" name="{name}" value="{_h(value)}">'


def _ids(values):
    if any(not value.isascii() or not value.isdigit() or len(value) > 19
           or not 0 < int(value) < 2**63 for value in values):
        raise CompressionError("选项无效，请返回后重新选择。")
    return list(dict.fromkeys(int(value) for value in values))


def _sources(rows):
    entries = []
    for row in rows:
        date = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["ts"]))
        entries.append(
            f'<details><summary>#{row["id"]} · {date} · {len(row["text"])} 字</summary>'
            f'<pre class="memory-detail-text">{_h(row["text"])}</pre></details>'
        )
    return "".join(entries)


class CompressionPanel:
    def __init__(self, service, store, token, csrf, conv_label):
        self.service = service
        self.store = store
        self.token = token
        self.csrf = csrf
        self.conv_label = conv_label

    def url(self, path, **params):
        return path + "?" + urlencode({"token": self.token, **params})

    def list_url(self, draft, **extra):
        context = {k: v for k, v in draft["context"].items() if k != "selection"}
        return self.url("/memory", **context, **extra)

    def prepare(self, params, form):
        filters = read_memory_filters(params)
        where, args = memory_where(filters)
        ids = _ids(form.get("ids", []))
        if not ids and not filters.get("conv"):
            raise CompressionError("请勾选记忆，或先筛选单一会话再浓缩筛选结果。")
        if ids:
            if len(ids) > MAX_SOURCES:
                raise CompressionError(f"最多可选择 {MAX_SOURCES} 条记忆。")
            where += (" AND " if where else " WHERE ") + "id IN (" + ",".join("?" for _ in ids) + ")"
            args = [*args, *ids]
        with self.store._lock:
            rows = self.store.db.execute(
                "SELECT id, ts, scope, conv, kind, text, weight FROM memory" + where + " ORDER BY id LIMIT ?", [*args, MAX_SOURCES + 1]
            ).fetchall()
        if ids and len(rows) != len(ids):
            raise CompressionError("勾选的记忆已变动，请返回列表重新选择。")
        if not rows:
            raise CompressionError("当前范围没有记忆。")
        page = params.get("page", ["1"])[0]
        selection = "勾选的记忆" if ids else "当前筛选结果（含所有页）"
        return self.service.prepare(rows, {**filters, "page": page, "selection": selection})

    def _form(self, action, draft_id, contents, params=None):
        url = self.url("/memory/compress/" + action, **(params or {}))
        return (f'<form method="post" action="{_h(url)}">' + _hidden("csrf", self.csrf)
                + _hidden("draft", draft_id) + contents + '</form>')

    def _group_title(self, group):
        return (_h(self.conv_label(group["conv"])) + " · " + _h(memory_kind_label(group["kind"]))
                + f' <small class="muted">({_h(group["scope"])})</small>')

    def show(self, draft):
        groups, context = draft["groups"], draft["context"]
        draft_id, status = draft["id"], draft["status"]
        back = f'<a class="btn btn-outline" href="{_h(self.list_url(draft))}">返回记忆列表</a>'
        cancel = self._form("cancel", draft_id, '<button class="btn-outline">取消本次压缩</button>')
        if status == "prepared":
            count = sum(len(g["sources"]) for g in groups)
            group_list = "".join(f'<li>{self._group_title(g)} · {len(g["sources"])} 条</li>' for g in groups)
            actions = []
            if draft["model"]:
                actions.append(self._form("generate", draft_id, '<button>生成预览</button>'))
            if context.get("conv") and context["selection"] == "勾选的记忆":
                filters = {k: v for k, v in context.items() if k != "selection"}
                actions.append(self._form("prepare", "", '<button class="btn-outline">改用当前筛选结果（含所有页）</button>',
                                          filters))
            model = _h(draft["model"]) if draft["model"] else "未配置。请设置 OPENCODE_API_KEY 或 DEEPSEEK_API_KEY 后重新加载服务。"
            return (f'<div class="card"><h2 class="card-title">压缩范围</h2>'
                    f'<p><b>{_h(context["selection"])}</b> · {count} 条记忆</p><p>模型 · {model}</p>'
                    f'<ul class="compression-groups">{group_list}</ul>'
                    '<p class="muted">生成预览会把所有选中的原文交给当前模型，浓缩为一条记忆。你可先编辑，确认后才会替换原文。</p>'
                    f'<div class="toolbar">{"".join(actions)}{cancel}{back}</div></div>')
        if status == "running":
            return ('<div class="card" data-compression-pending><h2 class="card-title">正在生成预览</h2>'
                    '<p role="status">模型正在提炼一条记忆，本页会自动更新。</p>'
                    f'<div class="toolbar"><a class="btn" href="{_h(self.url("/memory/compress", draft=draft_id))}">'
                    f'刷新进度</a>{cancel}{back}</div></div>')
        if status == "ready":
            group, = groups
            rows = group["sources"]
            before = sum(len(r["text"]) for r in rows)
            preview = f"""<section class="card"><h2 class="card-title">浓缩预览 · {self._group_title(group)}</h2>
<p>{len(rows)} 条 / {before} 字 → 1 条</p>
<label for="summary-text">编辑浓缩记忆（最多 {MAX_SUMMARY} 字）</label>
<textarea name="text" id="summary-text" rows="8" maxlength="{MAX_SUMMARY}" required>{_h(group["summary"])}</textarea>
<details><summary>核对 {len(rows)} 条原文</summary>{_sources(rows)}</details>
<button>核对替换</button></section>"""
            return self._form("review", draft_id, preview) + f'<div class="toolbar">{cancel}{back}</div>'
        if status == "applied":
            result = draft["result"]
            message = f'已用 {result["inserted"]} 条新记忆替换 {result["removed"]} 条原记忆。'
        else:
            message = draft.get("error") or {
                "failed": "生成失败，请返回重新生成预览。", "expired": "草稿已过期，请重新生成预览。",
                "cancelled": "已取消本次压缩。", "conflict": "来源已变动，请重新生成预览。",
            }.get(status, "草稿已失效。")
        retry = ""
        if status == "failed":
            retry = self._form("generate", draft_id, "<button>重新生成预览</button>") + cancel
        return (f'<div class="card"><h2 class="card-title">压缩记忆</h2><p>{_h(message)}</p>'
                f'<div class="toolbar">{retry}{back}</div></div>')

    def review(self, draft, text):
        if draft["status"] != "ready":
            raise CompressionError("请先生成有效预览")
        text = summary_text(text)
        group, = draft["groups"]
        submit = self._form("confirm", draft["id"], _hidden("text", text)
                            + '<button class="btn-danger">确认替换</button>')
        preview_url = self.url("/memory/compress", draft=draft["id"])
        return (f'<div class="card"><h2 class="card-title">将用 1 条替换 {len(group["sources"])} 条</h2>'
                f'<p>{self._group_title(group)}</p><pre class="memory-detail-text">{_h(text)}</pre>'
                f'<div class="toolbar">{submit}<a class="btn btn-outline" href="{_h(preview_url)}">返回预览</a>'
                '</div></div>')

    def confirm(self, draft, text):
        result = self.service.confirm(draft["id"], text)
        return self.list_url(draft, flash=f'已用 {result["inserted"]} 条新记忆替换 {result["removed"]} 条原记忆。')
