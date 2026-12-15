"""把统计和额度渲染成人能看的中文文本（CLI 与 QQ 指令共用）。"""
from __future__ import annotations

import time
import unicodedata
from typing import Any

from . import PROJECT_NAME
from .config import Config
from .quota import Quota
from .store import Store, day_start

WINDOW_ORDER = ("today", "5h", "7d", "month", "30d", "all")
WINDOW_LABELS = {
    "today": "今天",
    "5h": "5小时",
    "7d": "7天",
    "month": "本月",
    "30d": "30天",
    "all": "累计",
}
BAR = "▁▂▃▄▅▆▇█"


def _w(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def pad(text: str, width: int, align: str = "left") -> str:
    gap = max(0, width - _w(text))
    if align == "right":
        return " " * gap + text
    return text + " " * gap


def fmt_int(n: float | int) -> str:
    return f"{int(round(float(n))):,}"


def fmt_tokens(n: float | int) -> str:
    v = float(n or 0)
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if v >= 1_000:
        return f"{v / 1_000:.1f}k"
    return str(int(v))


def fmt_usd(v: float) -> str:
    v = float(v or 0)
    if v == 0:
        return "$0"
    if abs(v) < 1:
        return f"${v:.4f}"
    return f"${v:.2f}"


def fmt_pct(p: float) -> str:
    pct = float(p) * 100
    if 0 < pct < 1:
        return f"{pct:.1f}%"
    return f"{pct:.0f}%"


def _row(cells: list[tuple[str, int, str]]) -> str:
    return "  ".join(pad(t, w, a) for t, w, a in cells).rstrip()


def fmt_cny(amount: float) -> str:
    value = f"{amount:.8f}".rstrip("0").rstrip(".")
    return "¥" + (f"{amount:.2f}" if "." not in value or len(value.split(".")[1]) < 2 else value)


def stats_line(store: Store, now: float | None = None, *, cfg=None) -> str:
    """一行摘要，塞在 describe() 里。"""
    since = day_start(now)
    ev = store.event_summary(since)
    provider = cfg.model_target().provider if cfg else "opencode"
    us = store.usage_summary(since, provider)
    amount = "花费 " + fmt_cny(us["cost"]) if provider == "deepseek" else "额度 " + fmt_usd(us["allowance"])
    return (
        f"今日 收{ev['in']}/发{ev['out']} 句｜tokens {fmt_tokens(us['total_tokens'])}"
        f"｜{amount}"
    )


def stats_text(
    store: Store, cfg: Config, now: float | None = None, full: bool = True
) -> str:
    target = cfg.model_target()
    deep = target.provider == "deepseek"
    ov = store.overview(now, target.provider)

    def money(row):
        return fmt_cny(row["cost"]) if deep else fmt_usd(row["allowance"])
    ts = time.localtime(ov["now"])
    lines: list[str] = [f"—— {PROJECT_NAME}统计 · {target.label} · {time.strftime('%Y-%m-%d %H:%M', ts)} ——"]
    today_ev = ov["windows"]["today"]["events"]
    today_us = ov["windows"]["today"]["usage"]
    lines.append(
        f"今天：你说了 {today_ev['in']} 句，它说了 {today_ev['out']} 句 · "
        f"表情 {today_ev['sticker']} · 调用 {today_us['calls']} 次 · "
        f"{fmt_tokens(today_us['total_tokens'])} tokens · {money(today_us)}"
    )
    lines.append("")
    lines.append(f"各窗口（收/发句 · 调用 · tokens · {'花费' if deep else '额度'}）：")
    for key in WINDOW_ORDER:
        w = ov["windows"][key]
        ev, us = w["events"], w["usage"]
        lines.append(
            f"{WINDOW_LABELS[key]}：{fmt_int(ev['in'])}/{fmt_int(ev['out'])}"
            f" · 表情{fmt_int(ev['sticker'])}"
            f" · {fmt_int(us['calls'])} 次"
            f" · {fmt_tokens(us['total_tokens'])}"
            f" · {money(us)}"
        )

    if full:
        lines.append("")
        lines.append("今天按会话：")
        if ov["by_conv"]:
            for r in ov["by_conv"]:
                lines.append(
                    f"· {r['conv'] or '(未标)'}：{fmt_int(r['calls'])} 次"
                    f" · {fmt_tokens(r['tokens'])} tok · {money(r)}"
                )
        else:
            lines.append("  （今天还没有模型调用）")

        hours = [h for h in ov["hours"] if h["out"] or h["in"]]
        lines.append("")
        lines.append("今天按小时（发/收）：")
        if hours:
            peak = max(h["out"] + h["in"] for h in hours) or 1
            for h in hours:
                n = h["out"] + h["in"]
                level = min(len(BAR) - 1, int(n / peak * (len(BAR) - 1)))
                lines.append(
                    f"  {h['hour']:02d}  {BAR[level]}  {h['out']}/{h['in']}"
                )
        else:
            lines.append("  （还没有消息）")

        if ov["purposes"]:
            lines.append("")
            parts = [
                f"{r['purpose'] or '?'} {r['calls']}次/{fmt_tokens(r['tokens'])}tok"
                for r in ov["purposes"][:6]
            ]
            lines.append("近 7 天用途：" + " · ".join(parts))

        if ov["recent"]:
            lines.append("")
            lines.append("最近调用：")
            for r in ov["recent"]:
                when = time.strftime("%H:%M", time.localtime(r["ts"]))
                lines.append(
                    f"  {when} {r['purpose'] or '?'} @ {r['conv'] or '-'}"
                    f"：{fmt_tokens(r['total_tokens'])} tok · {money(r)}"
                    f" · {r['billing_source'] or '-'}"
                )

    lines.append("")
    if deep:
        lines.append("花费按本实例已计价的 DeepSeek 调用累计，未设置单价的调用只统计用量。")
        return "\n".join(lines)
    lines.append(
        "说明：额度=计入 OpenCode Go 的美元消耗（usage.opencode.allowance），"
        "不是扣余额的 cost。"
    )
    return "\n".join(lines)


def quota_text(rep: dict[str, Any]) -> str:
    """窄行格式：手机 QQ 上没有等宽字体，表格会错位，改成一窗口一行。"""
    if rep.get("provider") == "deepseek":
        value = rep["balance"]
        lines = [f"🐟 DeepSeek 额度 · {rep['model']}"]
        if "is_available" in value:
            when = time.strftime("%m-%d %H:%M", time.localtime(value["checked_at"]))
            lines.append(f"账户{'可用' if value['is_available'] else '不可用'} · {when}")
            for item in value["balances"]:
                symbol = "¥" if item["currency"] == "CNY" else "$"
                lines.append(f"余额 {symbol}{item['total_balance']} · 充值 {symbol}{item['topped_up_balance']} "
                             f"· 赠送 {symbol}{item['granted_balance']}")
        else:
            lines.append("暂无余额数据，可用 /quota 刷新")
        if value.get("error"):
            lines.append(value["error"] + "，余额以最近一次成功查询为准")
        for label, key in (("今日", "today"), ("本月", "month")):
            usage = rep[key]
            note = f"（{usage['unrated']} 次未计价）" if usage["unrated"] else ""
            lines.append(f"{label}花费 {fmt_cny(usage['cost'])} · {usage['calls']} 次{note}")
        return "\n".join(lines)
    lines = [
        "🐟 OpenCode Go 额度",
        f"套餐 {rep['plan']} · 模型 {rep['model']} · "
        f"月额度 ${rep['monthly_limit']:.2f}"
        + ("（估算）" if rep.get("limit_estimated") else ""),
        "",
    ]
    for key in ("5h", "week", "month", "30d"):
        w = rep["windows"][key]
        line = (
            f"{w['label']}：{fmt_usd(w['used'])} / {fmt_usd(w['limit'])}"
            f"（{fmt_pct(w['pct'])}）"
        )
        reset = (w.get("reset_text") or "").strip()
        line += f"\n　剩 {fmt_usd(w['remaining'])}"
        if reset and reset != "—":
            line += f" · {reset}"
        if w.get("limited"):
            line += " · ⚠已限流"
        lines.append(line)
    checked = time.strftime("%H:%M:%S", time.localtime(rep["checked_at"]))
    lines.append("")
    source_cn = {"remote": "官方接口", "local": "本地累计", "mixed": "官方+本地"}
    lines.append(f"数据源：{source_cn.get(rep['source'], rep['source'])}（更新于 {checked}）")
    for note in rep.get("notes", []):
        lines.append(f"· {note}")
    return "\n".join(lines)


def memory_text(store: Store, limit: int = 10, conv: str = "") -> str:
    scopes = store.memory_scopes(conv)
    lines = ["—— 记忆分布 ——"]
    if scopes:
        header = _row([("scope", 8, "left"), ("conv", 24, "left"),
                       ("条数", 6, "right"), ("最近", 16, "left")])
        lines.append(header)
        lines.append("-" * _w(header))
        for s in scopes:
            lines.append(_row([
                (str(s["scope"]), 8, "left"),
                (str(s["conv"]), 24, "left"),
                (fmt_int(s["n"]), 6, "right"),
                (time.strftime("%m-%d %H:%M", time.localtime(s["last"])), 16, "left"),
            ]))
    else:
        lines.append("（还没有记忆）")

    rows = store.recent_memories(limit, conv=conv)
    if rows:
        lines.append("")
        lines.append(f"最近 {len(rows)} 条：")
        for r in rows:
            text = str(r["text"]).replace("\n", " ")
            if len(text) > 42:
                text = text[:42] + "…"
            when = time.strftime("%m-%d %H:%M", time.localtime(r["ts"]))
            lines.append(f"  {when} [{r['kind']}/{r['conv']}] {text}")
    return "\n".join(lines)


def quota_short(quota: Quota) -> str:
    return quota.short_line()
