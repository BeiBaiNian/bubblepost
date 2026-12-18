"""管理面板中的记忆范围、压缩预览和替换核对页。"""
from __future__ import annotations

import html
import time
from urllib.parse import urlencode

from .memory_compression import MAX_SOURCES, MAX_SUMMARY, CompressionError, recommended_chars, summary_text
from .memory_filter import memory_list_params, memory_where, read_memory_filters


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


def _change(before, after):
    if not before or before == after:
        return "字数不变" if before == after else f"增加 {after} 字"
    direction = "缩减" if after < before else "增加"
    return f"{direction} {abs(before - after) * 100 / before:.1f}%"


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
        return self.service.prepare(rows, {**memory_list_params(params), "page": page, "selection": selection})

    def generate(self, draft_id, form):
        values = form.get("target_chars")
        if values is None:  # 兼容已经打开的旧表单
            self.service.start(draft_id)
            return
        if len(values) != 1 or not values[0].isascii() or not values[0].isdigit() or len(values[0]) > 4:
            raise CompressionError(f"目标字数须为 1 至 {MAX_SUMMARY} 的整数")
        self.service.start(draft_id, int(values[0]))

    def _form(self, action, draft_id, contents, params=None):
        url = self.url("/memory/compress/" + action, **(params or {}))
        return (f'<form method="post" action="{_h(url)}">' + _hidden("csrf", self.csrf)
                + _hidden("draft", draft_id) + contents + '</form>')

    def _group_title(self, group):
        sources = group["sources"]
        first, last = (time.strftime("%Y-%m-%d", time.localtime(r["ts"])) for r in (sources[0], sources[-1]))
        dates = first if first == last else f"{first} 至 {last}"
        return f'{_h(self.conv_label(group["conv"]))} · {dates}'

    def _settings(self, draft):
        group, = draft["groups"]
        before = sum(len(row["text"]) for row in group["sources"])
        suggested = recommended_chars(group["sources"])
        target = group.get("target_chars", suggested)
        presets = (("精简", max(1, suggested * 2 // 3)), ("智能推荐", suggested),
                   ("详细保留", max(1, min(before, MAX_SUMMARY, suggested * 3 // 2))))
        buttons = "".join(
            f'<button type="button" class="btn-outline btn-sm" data-target="{value}">{label}</button>'
            for label, value in presets if label == "智能推荐" or value != suggested
        )
        submit = "重新生成预览" if draft["status"] == "failed" else "生成预览"
        return self._form("generate", draft["id"], f"""
<div class="compression-settings" data-before="{before}">
  <div class="compression-presets">{buttons}</div>
  <div class="compression-target">
    <label for="target-chars">目标上限</label>
    <input id="target-chars" name="target_chars" type="number" inputmode="numeric"
           min="1" max="{MAX_SUMMARY}" value="{target}" required> 字
    <span class="muted" id="target-change">按目标{_change(before, target)}</span>
  </div>
  <p class="muted">推荐上限 {suggested} 字，可手动调整。内容简单时模型可以写得更短，保存上限为 {MAX_SUMMARY} 字。</p>
  <button>{submit}</button>
</div>""")

    def show(self, draft):
        groups, context = draft["groups"], draft["context"]
        draft_id, status = draft["id"], draft["status"]
        back = f'<a class="btn btn-outline" href="{_h(self.list_url(draft))}">返回记忆列表</a>'
        cancel = self._form("cancel", draft_id, '<button class="btn-outline">取消本次压缩</button>')
        if status in ("prepared", "failed"):
            group, = groups
            count = len(group["sources"])
            before = sum(len(row["text"]) for row in group["sources"])
            error = f'<p class="flash" role="alert">{_h(draft["error"])}</p>' if status == "failed" else ""
            actions = []
            if context.get("conv") and context["selection"] == "勾选的记忆":
                filters = {k: v for k, v in context.items() if k != "selection"}
                actions.append(self._form("prepare", "", '<button class="btn-outline">改用当前筛选结果（含所有页）</button>',
                                          filters))
            model = _h(draft["model"]) if draft["model"] else "未配置。请设置 OPENCODE_API_KEY 或 DEEPSEEK_API_KEY 后重新加载服务。"
            settings = self._settings(draft) if draft["model"] else ""
            return (f'<div class="card compression-card"><h2 class="card-title">压缩范围</h2>{error}'
                    f'<p><b>{_h(context["selection"])}</b> · {count} 条记忆 · 原文 {before} 字</p>'
                    f'<p>{self._group_title(group)}</p><p class="muted">模型 · {model}</p>'
                    '<p class="muted">生成预览会把所有选中的原文交给当前模型，浓缩为一条记忆。可先编辑，确认后才会替换原文。</p>'
                    f'{settings}'
                    f'<div class="toolbar">{"".join(actions)}{cancel}{back}</div></div>')
        if status == "running":
            return ('<div class="card" data-compression-pending><h2 class="card-title">正在生成预览</h2>'
                    '<p role="status">模型正在提炼记忆，本页会自动更新。若输出被截断，会自动重试一次。</p>'
                    f'<div class="toolbar"><a class="btn" href="{_h(self.url("/memory/compress", draft=draft_id))}">'
                    f'刷新进度</a>{cancel}{back}</div></div>')
        if status == "ready":
            group, = groups
            rows = group["sources"]
            before = sum(len(r["text"]) for r in rows)
            after = len(group["summary"])
            target = group.get("target_chars") or recommended_chars(rows)
            preview = f"""<section class="card compression-card"><h2 class="card-title">浓缩预览</h2>
<p>{self._group_title(group)}</p>
<p>{len(rows)} 条 / {before} 字 → 1 条 / <b id="summary-count">{after} 字 · {_change(before, after)}</b></p>
<label for="summary-text">编辑浓缩记忆 <span class="muted">目标 {target} 字，最多 {MAX_SUMMARY} 字</span></label>
<textarea name="text" id="summary-text" rows="8" data-before="{before}" data-target="{target}"
          data-max="{MAX_SUMMARY}" aria-describedby="summary-hint" required>{_h(group["summary"])}</textarea>
<p id="summary-hint" class="muted" role="status">{"正文超出目标，可编辑或保留完整内容。" if after > target else ""}</p>
<details><summary>核对 {len(rows)} 条原文</summary>{_sources(rows)}</details>
<button>核对替换</button></section>"""
            return self._form("review", draft_id, preview) + f'<div class="toolbar">{cancel}{back}</div>'
        if status == "applied":
            result = draft["result"]
            message = f'已用 {result["inserted"]} 条新记忆替换 {result["removed"]} 条原记忆。'
        else:
            message = draft.get("error") or {
                "expired": "草稿已过期，请重新生成预览。",
                "cancelled": "已取消本次压缩。", "conflict": "来源已变动，请重新生成预览。",
            }.get(status, "草稿已失效。")
        return (f'<div class="card"><h2 class="card-title">压缩记忆</h2><p>{_h(message)}</p>'
                f'<div class="toolbar">{back}</div></div>')

    def review(self, draft, text):
        if draft["status"] != "ready":
            raise CompressionError("请先生成有效预览")
        text = summary_text(text)
        group, = draft["groups"]
        before = sum(len(row["text"]) for row in group["sources"])
        submit = self._form("confirm", draft["id"], _hidden("text", text)
                            + '<button class="btn-danger">确认替换</button>')
        preview_url = self.url("/memory/compress", draft=draft["id"])
        return (f'<div class="card"><h2 class="card-title">将用 1 条替换 {len(group["sources"])} 条</h2>'
                f'<p>原文 {before} 字 → {len(text)} 字 · {_change(before, len(text))}</p>'
                f'<p>{self._group_title(group)}</p><pre class="memory-detail-text">{_h(text)}</pre>'
                f'<div class="toolbar">{submit}<a class="btn btn-outline" href="{_h(preview_url)}">返回预览</a>'
                '</div></div>')

    def confirm(self, draft, text):
        result = self.service.confirm(draft["id"], text)
        return self.list_url(draft, flash=f'已用 {result["inserted"]} 条新记忆替换 {result["removed"]} 条原记忆。')
