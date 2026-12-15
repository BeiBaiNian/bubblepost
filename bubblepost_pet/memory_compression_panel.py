"""管理面板中的记忆范围、压缩预览和替换核对页。"""
from __future__ import annotations

import html
import time
from urllib.parse import urlencode

from .memory_compression import CompressionError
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
        if ids:
            if len(ids) > 100:
                raise CompressionError("勾选范围超过一页，请改用筛选结果。")
            where += (" AND " if where else " WHERE ") + "id IN (" + ",".join("?" for _ in ids) + ")"
            args = [*args, *ids]
        with self.store._lock:
            rows = self.store.db.execute(
                "SELECT id, ts, scope, conv, kind, text, weight FROM memory" + where + " ORDER BY id", args
            ).fetchall()
        if ids and len(rows) != len(ids):
            raise CompressionError("勾选的记忆已变动，请返回列表重新选择。")
        if not rows:
            raise CompressionError("当前范围没有记忆。")
        page = params.get("page", ["1"])[0]
        selection = "勾选的记忆" if ids else ("当前筛选结果（含所有页）" if filters else "全部记忆")
        return self.service.prepare(rows, {**filters, "page": page, "selection": selection})

    def _form(self, action, draft_id, contents, params=None):
        url = self.url("/memory/compress/" + action, **(params or {}))
        return (f'<form method="post" action="{_h(url)}">' + _hidden("csrf", self.csrf)
                + _hidden("draft", draft_id) + contents + '</form>')

    def _group_title(self, group):
        return (_h(self.conv_label(group["conv"])) + " · " + _h(memory_kind_label(group["kind"]))
                + f' <small class="muted">({_h(group["scope"])})</small>')

    def _preview_group(self, group):
        sources = {row["id"]: row for row in group["sources"]}
        used = set()
        parts = []
        proposals = group["proposals"]
        for proposal in proposals:
            ids = proposal["source_ids"]
            used.update(ids)
            parts.append('<div class="compression-proposal"><p><b>原记忆</b></p>'
                         + _sources(sources[i] for i in ids)
                         + '<p><b>建议的新记忆</b></p>'
                         + f'<pre class="memory-detail-text">{_h(proposal["text"])}</pre></div>')
        kept = [row for i, row in sources.items() if i not in used]
        if kept:
            parts.append(f'<details><summary>原样保留 {len(kept)} 条</summary>{_sources(kept)}</details>')
        before = sum(len(row["text"]) for row in sources.values())
        after = sum(len(row["text"]) for row in kept) + sum(len(p["text"]) for p in proposals)
        title = self._group_title(group)
        if proposals:
            title = (f'<label><input type="checkbox" name="groups" value="{group["id"]}" checked> '
                     f'采用此组 · {title}</label>')
        return (f'<section class="card"><h3 class="card-title">{title}</h3>'
                f'<p class="muted">{len(sources)} 条 / {before} 字 → {len(proposals) + len(kept)} 条 / {after} 字</p>'
                + "".join(parts) + '</section>')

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
            if context["selection"] == "勾选的记忆":
                filters = {k: v for k, v in context.items() if k not in ("selection", "page")}
                label = "改用当前筛选结果（含所有页）" if filters else "改用全部记忆"
                actions.append(self._form("prepare", "", f'<button class="btn-outline">{label}</button>',
                                          {**filters, "page": context["page"]}))
            model = _h(draft["model"]) if draft["model"] else "未配置。请设置 OPENCODE_API_KEY 或 DEEPSEEK_API_KEY 后重新加载服务。"
            return (f'<div class="card"><h2 class="card-title">压缩范围</h2>'
                    f'<p><b>{_h(context["selection"])}</b> · {count} 条记忆</p><p>模型 · {model}</p>'
                    f'<ul class="compression-groups">{group_list}</ul>'
                    '<p class="muted">生成预览会将这些记忆按组发给模型。核对建议后可选择要替换的组。</p>'
                    f'<div class="toolbar">{"".join(actions)}{cancel}{back}</div></div>')
        if status == "running":
            return ('<div class="card" data-compression-pending><h2 class="card-title">正在生成预览</h2>'
                    '<p role="status">模型正在分批整理记忆，本页会自动更新。</p>'
                    f'<div class="toolbar"><a class="btn" href="{_h(self.url("/memory/compress", draft=draft_id))}">'
                    f'刷新进度</a>{cancel}{back}</div></div>')
        if status == "ready":
            any_change = any(g["proposals"] for g in groups)
            summary = "展开来源逐字核对。取消勾选即可跳过整组。" if any_change else "没有可合并的记忆，全部原样保留。"
            preview = "".join(self._preview_group(g) for g in groups)
            if any_change:
                preview = self._form("review", draft_id, preview + '<button>核对所选组</button>')
            return (f'<div class="card"><h2 class="card-title">压缩预览</h2><p>{summary}</p></div>'
                    f'{preview}<div class="toolbar">{cancel}{back}</div>')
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

    def review(self, draft, values):
        ids = _ids(values)
        groups = [g for g in draft["groups"] if g["id"] in ids and g["proposals"]]
        if draft["status"] != "ready" or not groups or len(ids) != len(groups):
            raise CompressionError("请在有效预览中选择至少一组可替换的记忆。")
        proposals = [p for g in groups for p in g["proposals"]]
        removed = sum(len(p["source_ids"]) for p in proposals)
        labels = "".join(f'<li>{self._group_title(g)}</li>' for g in groups)
        submit = self._form("confirm", draft["id"], "".join(_hidden("groups", i) for i in ids)
                            + '<button class="btn-danger">确认替换</button>')
        preview_url = self.url("/memory/compress", draft=draft["id"])
        return (f'<div class="card"><h2 class="card-title">将用 {len(proposals)} 条替换 {removed} 条</h2>'
                f'<ul class="compression-groups">{labels}</ul>'
                f'<div class="toolbar">{submit}<a class="btn btn-outline" href="{_h(preview_url)}">返回预览</a>'
                '</div></div>')

    def confirm(self, draft, values):
        result = self.service.confirm(draft["id"], _ids(values))
        return self.list_url(draft, flash=f'已用 {result["inserted"]} 条新记忆替换 {result["removed"]} 条原记忆。')
