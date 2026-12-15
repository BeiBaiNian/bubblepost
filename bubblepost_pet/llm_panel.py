"""管理面板中的渠道选择、模型选择与 DeepSeek 用量视图。"""
from __future__ import annotations

from datetime import date, timedelta
from html import escape
import time
from urllib.parse import urlencode

from .llm import deepseek_prices
from .quota import spending
from .report import fmt_cny


CONFIRM = """
<dialog id="llm-confirm" aria-labelledby="llm-confirm-title">
<h3 id="llm-confirm-title">确认变更</h3><p></p>
<div class="llm-row"><button type="button" class="btn-outline" data-cancel>取消</button>
<button type="button" data-accept>确认切换</button></div></dialog>"""


def hidden(target, csrf):
    return (f'<input type="hidden" name="csrf" value="{escape(csrf)}">'
            f'<input type="hidden" name="provider" value="{target.provider}">'
            f'<input type="hidden" name="revision" value="{escape(target.revision)}">')


def model_card(target, status, q, csrf):
    controls = ""
    heading = '<span class="chip chip-violet">离线</span>'
    if target.api_key:
        heading = f'<span class="chip chip-cyan">{target.label}</span><strong>{escape(target.model)}</strong>'
        controls = f"""
<form action="/llm/model?{q}" method="post" class="llm-row" data-llm="model"
      data-current="{escape(target.model)}" data-label="{target.label}">
{hidden(target, csrf)}
<button type="button" class="btn-outline" data-load-models="/llm/models?{q}&revision={target.revision or 'initial'}">获取可用模型</button>
<select name="model" aria-label="可用聊天模型" required hidden></select>
<button type="submit" hidden disabled>切换模型</button>
</form>"""
    return f"""
<section class="card llm-card">
<div class="card-title">聊天模型<a class="muted" href="/quota?{q}">管理渠道 →</a></div>
<div class="llm-row">{heading}
<span class="muted">{escape(status)}</span></div>
{controls}<p class="llm-message" role="status"></p></section>{CONFIRM}"""


def channels(cfg, target, q, csrf):
    items = []
    for provider in ("opencode", "deepseek"):
        channel = cfg.channel(provider)
        active = provider == target.provider
        state = "已配置" if channel.api_key else "未配置"
        tag = '<span class="chip chip-cyan">当前使用</span>' if active and channel.api_key else ""
        button = ""
        if not active and channel.api_key:
            button = f"""<form method="post" action="/llm/provider?{q}" data-llm="provider"
            data-current="{target.label}" data-label="{channel.label}">{hidden(target, csrf)}
            <input type="hidden" name="target" value="{provider}">
            <button class="btn-outline btn-sm" type="submit">切换到 {channel.label}</button></form>"""
        items.append(f"""<div class="llm-channel{' active' if active and channel.api_key else ''}">
        <div><strong>{channel.label}</strong>{tag}<p class="muted">Key {state}</p></div>{button}</div>""")
    return f"""
<section class="card llm-card"><div class="card-title">模型渠道<a class="muted" href="/?{q}">选择聊天模型 →</a></div>
<div class="llm-channels">{''.join(items)}</div>
<p class="llm-message" role="status"></p></section>{CONFIRM}"""


def balance_view(report, compact=False):
    value = report["balance"]
    rows = []
    if value.get("error"):
        note = "，下方显示上次成功查询的结果" if "checked_at" in value else ""
        rows.append(f'<p class="llm-alert">{escape(value["error"])}{note}。</p>')
    if "is_available" in value:
        state, style = ("可用", "cyan") if value["is_available"] else ("不可用", "red")
        when = time.strftime("%m-%d %H:%M:%S", time.localtime(value["checked_at"]))
        rows.append(f'<div class="llm-row"><span class="chip chip-{style}">账户{state}</span>'
                    f'<span class="muted">官方余额 · 更新于 {when}</span></div>')
        for item in value["balances"]:
            symbol = "¥" if item["currency"] == "CNY" else "$"
            rows.append(f"""<div class="llm-balance">
            <span>总余额 · {item['currency']}<b>{symbol}{item['total_balance']}</b></span>
            <span>充值余额<b>{symbol}{item['topped_up_balance']}</b></span>
            <span>赠送余额<b>{symbol}{item['granted_balance']}</b></span></div>""")
    else:
        rows.append('<p class="muted">暂无官方余额数据，可在额度页刷新。</p>')
    if compact:
        rows.append(f"""<p class="muted">本实例已计价 · 今日 {fmt_cny(report['today']['cost'])}
                    · 本月 {fmt_cny(report['month']['cost'])}</p>""")
    return "".join(rows)


def _chart(daily):
    peak = max((r["cost"] for r in daily.values()), default=0) or 1
    bars = []
    for day, row in daily.items():
        height = 100 * row["cost"] / peak
        detail = (f"{day} · {fmt_cny(row['cost'])} · 输入 {row['prompt_tokens']:,} · "
                  f"输出 {row['completion_tokens']:,} tokens · {row['calls']} 次")
        bars.append(f'<button type="button" data-day="{detail}" aria-label="{detail}" '
                    f'style="--bar-height:{max(0, height):.4f}%"><i></i><span>{day[5:]}</span></button>')
    return f"""<div class="llm-chart-heading"><b>按日花费</b><span class="muted">人民币 / 天</span></div>
<output id="llm-day">选择柱形查看当天花费与 Token 数</output>
<div class="llm-plot{' dense' if len(daily)>16 else ''}" tabindex="0" aria-label="每日消费，可横向滚动">{''.join(bars)}</div>"""


def _breakdown(title, rows):
    body = []
    for name, row in sorted(rows.items(), key=lambda item: (-item[1]["cost"], -item[1]["calls"], item[0])):
        body.append(f"""<tr><td>{escape(name or '未标注')}</td><td data-title="调用次数">{row['calls']:,}</td>
        <td data-title="输入">{row['prompt_tokens']:,}</td><td data-title="缓存命中">{row['cached_tokens']:,}</td>
        <td data-title="输出">{row['completion_tokens']:,}</td><td>{fmt_cny(row['cost'])}</td></tr>""")
    empty = '<tr><td colspan="6" class="muted">这段时间还没有 DeepSeek 调用</td></tr>'
    return f"""
<div class="llm-breakdown"><h3>按{title}统计</h3><div class="llm-scroll"><table>
<thead><tr><th>{title}</th><th>调用次数</th><th>输入</th><th>缓存命中</th><th>输出</th><th>花费</th></tr></thead>
<tbody>{''.join(body) or empty}</tbody></table></div></div>"""


def _prices(target, q, csrf):
    rates = deepseek_prices(target.model)
    note = ("当前时段内置单价为 " + " / ".join(rates) + " 元。"
            if rates else "此模型缺少内置单价，在设置前只统计用量。")
    if target.prices:
        note += "正在采用自定义固定单价。"
    fields = []
    for key, label, price in zip(("hit", "miss", "output"), ("缓存命中输入", "缓存未命中输入", "输出"),
                                 target.prices or rates or ("", "", "")):
        fields.append(f'<label>{label}<input type="number" name="{key}" min="0" max="1000000" step="any" '
                      f'required value="{escape(price)}"></label>')
    reset = ('<button type="submit" name="reset" value="1" class="btn-outline" formnovalidate>恢复默认</button>'
             if target.prices else "")
    return f"""
<details class="card llm-card"><summary>核对与调整单价 · {escape(target.model)}</summary>
<p class="muted">{note}单位为元 / 百万 Token。内置单价按北京时间区分高峰与空闲时段。
自定义单价适用于该模型之后的所有时段，历史用量保持原记录。</p>
<form method="post" action="/llm/prices?{q}" data-llm="prices" data-label="{escape(target.model)}">
{hidden(target, csrf)}<div class="llm-fields">{''.join(fields)}</div>
<div class="llm-row"><button type="submit">保存固定单价</button>{reset}</div></form>
<p class="llm-message" role="status"></p></details>"""


def deepseek_page(store, target, report, params, token, csrf):
    today = date.today()
    ranges = {"今天": today, "近 7 天": today - timedelta(days=6), "本月": today.replace(day=1),
              "近 30 天": today - timedelta(days=29)}
    error = ""
    try:
        start = date.fromisoformat(params.get("start", [ranges["近 7 天"].isoformat()])[0])
        end = date.fromisoformat(params.get("end", [today.isoformat()])[0])
        if not 0 <= (end - start).days < 366:
            raise ValueError
    except ValueError:
        error = '<p class="llm-alert">请检查日期顺序，单次最多查询 366 天。下方显示近 7 天。</p>'
        start, end = ranges["近 7 天"], today
    data = spending(store, start, end)
    total = data["total"]
    hit = total["cached_tokens"] / total["prompt_tokens"] if total["prompt_tokens"] else 0
    note = (f'<p class="llm-alert">有 {total["unrated"]} 次调用缺少单价，未计入总花费。</p>'
            if total["unrated"] else "")
    q = urlencode({"token": token})
    filters = f"start={start}&end={end}"
    presets = "".join(f'<a class="{"active" if start == first and end == today else ""}" '
                      f'href="/quota?{q}&start={first}&end={today}">{label}</a>' for label, first in ranges.items())
    return f"""
<section class="card llm-card">
<div class="card-title">DeepSeek 额度<a class="btn btn-outline btn-sm" href="/quota?{q}&{filters}&refresh=1">刷新余额</a></div>
{balance_view(report)}</section>
<section class="card llm-card">
<div class="card-title">花费与用量<span class="muted">本实例 · DeepSeek</span></div>
<div class="llm-row llm-filters"><div class="llm-periods">{presets}</div>
<form method="get" action="/quota" class="llm-dates">
<input type="hidden" name="token" value="{escape(token)}">
<input type="date" aria-label="开始日期" name="start" value="{start}" required>
<span>至</span><input type="date" aria-label="结束日期" name="end" value="{end}" required>
<button type="submit" class="btn-sm btn-outline">查询</button></form></div>
{error}<div class="llm-metrics">
<div>总花费<b>{fmt_cny(total['cost'])}</b><small>人民币 · 已计价</small></div>
<div>API 调用次数<b>{total['calls']:,}</b><small>含所有用途</small></div>
<div>输入 Tokens<b>{total['prompt_tokens']:,}</b><small>缓存命中 {hit:.1%} · {total['cached_tokens']:,}</small></div>
<div>输出 Tokens<b>{total['completion_tokens']:,}</b><small>含推理 {total['reasoning_tokens']:,}</small></div></div>
{note}{_chart(data['daily'])}
{_breakdown("模型", data["models"])}{_breakdown("用途", data["purposes"])}
<p class="muted">余额来自官方接口。花费按本实例保留的调用记录和请求时单价估算，以官方账单为准。</p></section>
{_prices(target, q, csrf)}"""
