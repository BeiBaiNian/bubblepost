"""DeepSeek 账户余额与本地花费，OpenCode Go 的 5 小时 / 每周 / 每月额度。

官方规则（2026-11 核对）：
- Go 的额度是「美元」而不是 token；每个模型有自己的月度上限。
- 每个模型的三档限制：5 小时 = 月额度 20%，每周 = 50%，每月 = 100%。
- 每次响应都会带 `usage.opencode.allowance`，表示这次请求吃掉了多少美元额度
  （`usage.cost` 是扣余额的钱，走 Go 时为 0，别拿它算额度）。
- `glm-5.3-flash` 在 Go 计划里月额度 $60 → 5h $12 / 周 $30 / 月 $60。

因此本地只要把每次响应的 allowance 记下来，就能精确算出三个窗口的余额。
同一个 Key 还在别处用时本地会偏低，这时可以配 GO_USAGE_URL 拉官方用量做校准。
"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
import threading
import time
from typing import Any

from .config import DEEPSEEK_URL, Config, is_opencode
from .llm import ModelError, get_json
from .store import Store, day_key, day_start, month_start

# Go 计划每模型月度额度（美元）。不在表里的模型按 fallback 估算。
MODEL_MONTHLY_LIMIT: dict[str, float] = {
    "glm-5.3-flash": 60.0,
    "glm-5.3": 15.0,
    "glm-5.2": 60.0,
    "kimi-k3.1-pro": 15.0,
    "kimi-k3": 15.0,
    "kimi-k2.7-code": 60.0,
    "longcat-2.0": 60.0,
    "step-5-preview": 15.0,
    "mimo-v2.6-flash": 60.0,
    "mimo-v2.6-pro": 15.0,
    "mimo-v2.5": 60.0,
    "mimo-v2.5-pro": 15.0,
    "minimax-m3.1-flash": 20.0,
    "minimax-m3": 60.0,
    "qwen3.8-max": 15.0,
    "qwen3.8-flash": 30.0,
    "qwen3.7-plus": 60.0,
    "deepseek-v4.1-flash": 100.0,
    "deepseek-v4-pro": 15.0,
    "hy4-preview": 30.0,
    "hy3": 60.0,
    "grok-4.7": 15.0,
    "gpt-6-luna": 15.0,
    "gpt-5.6-luna": 15.0,
    "claude-haiku-5-5": 15.0,
    "gemini-4-argon": 30.0,
}

WINDOW_LABELS = {
    "5h": "5小时",
    "week": "本周(7天)",
    "month": "本月",
    "30d": "30天滚动",
}

# OpenCode 官方 Go 用量接口（2026-11-06 从官方客户端源码确认：
# anomalyco/opencode packages/core/src/usage-limits.ts → GET {origin}/zen/go/v1/usage，
# 无认证请求返回 401 而非 404，端点真实存在；403 = 该工作区没订阅 Go）。
ZEN_USAGE_URL = "https://opencode.ai/zen/go/v1/usage"

# 没有显式 GO_USAGE_URL 时探测的候选接口：现在就是官方这一个。
PROBE_URLS = (ZEN_USAGE_URL,)

_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _iso_ts(value: Any) -> float | None:
    """把 ISO 时间串（2026-11-06T15:04:05Z 或带时区）转成 epoch 秒。"""
    if not value:
        return None
    try:
        from datetime import datetime

        s = str(value).strip().replace("Z", "+00:00")
        return datetime.fromisoformat(s).timestamp()
    except (ValueError, TypeError):
        return None


def parse_zen_usage(data: Any, caps: dict[str, float]) -> dict[str, dict[str, Any]]:
    """解析官方 /zen/go/v1/usage 响应：

    {"usage": {"rolling":  {"status": "ok"|"rate-limited", "percent": 12.3, "resetsAt": "ISO"},
               "weekly":   {...},
               "monthly":  {...}}}

    rolling=5小时窗口、weekly=周、monthly=月。percent 是该窗口已用百分比（0-100）。
    返回 {window: {used, limit, percent, reset_at, limited}}，认不出就返回空。
    """
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return {}
    mapping = {"rolling": "5h", "weekly": "week", "monthly": "month"}
    out: dict[str, dict[str, Any]] = {}
    for name, win in mapping.items():
        node = usage.get(name)
        if not isinstance(node, dict):
            continue
        pct = _num(node.get("percent"))
        if pct is None:
            continue
        limit = float(caps.get(win) or 0.0)
        entry: dict[str, Any] = {
            "percent": pct,
            "limit": limit,
            "used": max(0.0, pct) / 100.0 * limit,
        }
        if str(node.get("status", "")).lower() == "rate-limited":
            entry["limited"] = True
        resets = _iso_ts(node.get("resetsAt"))
        if resets:
            entry["reset_at"] = resets
        out[win] = entry
    return out


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        m = _NUM_RE.search(value.replace(",", ""))
        if m:
            try:
                return float(m.group(0))
            except ValueError:
                return None
    return None


def _pick(d: dict[str, Any], names: tuple[str, ...]) -> float | None:
    for n in names:
        if n in d:
            v = _num(d.get(n))
            if v is not None:
                return v
    return None


def canonical_window(name: Any) -> str | None:
    n = re.sub(r"[^a-z0-9]", "", str(name or "").lower())
    if not n:
        return None
    if n in ("5h", "5hr", "5hrs", "5hour", "5hours", "fivehour", "fivehours",
             "rolling5h", "r5h", "300m"):
        return "5h"
    if n in ("week", "weekly", "7d", "7day", "7days", "rolling7d", "weekrolling"):
        return "week"
    if n in ("month", "monthly", "monthtomonth", "calendar month".replace(" ", ""),
             "thismonth", "mon"):
        return "month"
    if n in ("30d", "30day", "30days", "rolling30d"):
        return "30d"
    return None


def parse_remote_usage(data: Any) -> dict[str, dict[str, float]]:
    """把各种可能的官方用量响应压成 {window: {used, limit}}，认不出就返回空。"""
    out: dict[str, dict[str, float]] = {}

    def walk(node: Any, hint: str = "") -> None:
        if isinstance(node, dict):
            name = (
                node.get("window") or node.get("period") or node.get("name")
                or node.get("key") or node.get("label") or hint
            )
            win = canonical_window(name)
            used = _pick(node, ("used", "usage", "spent", "consumed", "current",
                                "used_usd", "usage_usd", "allowance_used", "cost"))
            limit = _pick(node, ("limit", "max", "cap", "total", "quota",
                                 "allowance", "limit_usd", "monthly_limit"))
            remaining = _pick(node, ("remaining", "left", "available", "balance"))
            if win and used is None and limit is not None and remaining is not None:
                used = max(0.0, limit - remaining)
            if win and used is not None:
                entry = out.setdefault(win, {})
                entry["used"] = used
                if limit:
                    entry["limit"] = limit
            for k, v in node.items():
                walk(v, str(k))
        elif isinstance(node, list):
            for item in node:
                walk(item, hint)

    walk(data)
    return {k: v for k, v in out.items() if "used" in v}


def parse_balance(data):
    if not isinstance(data, dict) or not isinstance(data.get("is_available"), bool):
        raise ModelError("余额接口没有返回可用状态")
    balances = []
    items = data.get("balance_infos") or []
    if not isinstance(items, list):
        raise ModelError("余额接口返回的账户列表无效")
    for item in items:
        if not isinstance(item, dict) or item.get("currency") not in ("CNY", "USD"):
            continue
        entry = {"currency": item["currency"]}
        for name in ("total_balance", "topped_up_balance", "granted_balance"):
            try:
                amount = Decimal(str(item[name]))
                if not amount.is_finite() or abs(amount) > 10**15:
                    raise ValueError
                entry[name] = format(amount, ".6f").rstrip("0").rstrip(".")
                if "." not in entry[name] or len(entry[name].split(".")[1]) < 2:
                    entry[name] = format(amount, ".2f")
            except (KeyError, ValueError, InvalidOperation):
                raise ModelError("余额接口返回的金额无效") from None
        balances.append(entry)
    if not balances and data["is_available"]:
        raise ModelError("余额接口没有返回人民币或美元余额")
    return {"is_available": data["is_available"], "balances": balances, "checked_at": time.time()}


def spending(store, start: date, end: date):
    count = (end - start).days + 1
    if not 1 <= count <= 366:
        raise ValueError("起始日期不能晚于结束日期，单次查询最多 366 天")

    def empty():
        return dict(calls=0, cost=0.0, prompt_tokens=0, completion_tokens=0, cached_tokens=0,
                    reasoning_tokens=0, unrated=0)

    daily = {(start + timedelta(days=i)).isoformat(): empty() for i in range(count)}
    total, models, purposes = empty(), {}, {}
    for row in store.deepseek_groups(start.isoformat(), end.isoformat()):
        for group in (total, daily[row["day"]], models.setdefault(row["model"], empty()),
                      purposes.setdefault(row["purpose"], empty())):
            for key in ("calls", "prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens"):
                group[key] += int(row[key])
            group["cost"] += float(row["cost"])
            if row["billing_source"] == "deepseek_unrated":
                group["unrated"] += int(row["calls"])
    return dict(total=total, daily=daily, models=models, purposes=purposes)


class Quota:
    def __init__(self, cfg: Config, store: Store) -> None:
        self.cfg = cfg
        self.store = store
        self._refresh_lock = threading.Lock()

    # ---------- 上限 ----------
    def monthly_limit(self, target=None) -> tuple[float, bool]:
        """返回 (月度上限美元, 是否估算值)。GO_MONTHLY_LIMIT 优先。"""
        if float(getattr(self.cfg, "go_monthly_limit", 0) or 0) > 0:
            return float(self.cfg.go_monthly_limit), False
        model = (target or self.cfg.model_target()).model.strip().lower()
        model = model.split("/")[-1]  # opencode-go/glm-5.3-flash -> glm-5.3-flash
        if model in MODEL_MONTHLY_LIMIT:
            return MODEL_MONTHLY_LIMIT[model], False
        return 60.0, True

    def limits(self, target=None) -> dict[str, float]:
        monthly, _ = self.monthly_limit(target)
        return {
            "5h": monthly * float(getattr(self.cfg, "go_limit_5h_ratio", 0.2)),
            "week": monthly * float(getattr(self.cfg, "go_limit_week_ratio", 0.5)),
            "month": monthly,
            "30d": monthly,
        }

    # ---------- 本地累计 ----------
    def local_windows(self, now: float | None = None) -> dict[str, dict[str, Any]]:
        return self.store.usage_windows(now)

    # ---------- 远程（可选） ----------
    def _http_get(self, url, target):
        return get_json(self.cfg, target, url)

    def remote_enabled(self, target=None) -> bool:
        target = target or self.cfg.model_target()
        return bool(target.api_key and (target.provider == "deepseek" or self.cfg.go_usage_url
                                        or (self.cfg.go_usage_probe and is_opencode(target.base_url))))

    def cache_key(self, target):
        identity = [target.base_url, target.api_key]
        if target.provider == "opencode":
            identity.extend((self.cfg.go_org_id, self.cfg.go_usage_url, target.model))
        digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]
        return target.provider + "_quota_" + digest

    def balance(self, target, refresh=False, allow_remote=True):
        key = self.cache_key(target)
        with self._refresh_lock if allow_remote else nullcontext():
            cached = self.store.get_cache(key)
            value = {}
            if cached:
                try:
                    value = json.loads(cached[0])
                except ValueError:
                    pass
            fresh = cached and time.time() - cached[1] < 120
            if not allow_remote or not target.api_key or (not refresh and fresh):
                return value
            try:
                base = DEEPSEEK_URL if target.base_url == DEEPSEEK_URL + "/v1" else target.base_url
                payload = self._http_get(base + "/user/balance", target)
                value = parse_balance(payload)
            except ModelError as exc:
                value["error"] = str(exc)
            self.store.set_cache(key, json.dumps(value, ensure_ascii=False))
            return value

    def remote_windows(self, refresh: bool = False, target=None) -> dict[str, dict[str, float]]:
        """同时打开多个面板时，共用同一次刷新结果。"""
        target = target or self.cfg.model_target()
        if target.provider != "opencode" or not self.remote_enabled(target):
            return {}
        with self._refresh_lock:
            return self._read_remote_windows(refresh, target)

    def _read_remote_windows(self, refresh, target):
        ttl = max(30, int(getattr(self.cfg, "go_usage_cache_seconds", 300)))
        cached = self.store.get_cache(self.cache_key(target))
        if cached and not refresh:
            payload, ts = cached
            if time.time() - ts < ttl:
                try:
                    obj = json.loads(payload)
                    return obj.get("windows") or {}
                except json.JSONDecodeError:
                    pass

        urls = [self.cfg.go_usage_url] if getattr(self.cfg, "go_usage_url", "") else list(PROBE_URLS)
        found: dict[str, dict[str, Any]] = {}
        error = ""
        for url in urls:
            try:
                payload = self._http_get(url, target)
                # 官方 zen 结构优先（带 percent/resetsAt），认不出再走通用猜测解析
                parsed = parse_zen_usage(payload, self.limits(target)) or parse_remote_usage(payload)
            except (ModelError, OSError, ValueError, TypeError) as e:
                error = str(e) if isinstance(e, ModelError) else "无法读取官方额度"
                continue
            if parsed:
                found = parsed
                break
        self.store.set_cache(
            self.cache_key(target),
            json.dumps(
                {"ok": bool(found), "windows": found, "error": error, "at": day_key()},
                ensure_ascii=False,
            ),
        )
        return found

    # ---------- 汇总 ----------
    def report(self, refresh_remote: bool = False, allow_remote: bool = True, *, target=None) -> dict[str, Any]:
        now = time.time()
        target = target or self.cfg.model_target()
        if target.provider == "deepseek":
            return {"provider": target.provider, "model": target.model,
                    "balance": self.balance(target, refresh_remote, allow_remote),
                    "today": self.store.usage_summary(day_start(now), "deepseek"),
                    "month": self.store.usage_summary(month_start(now), "deepseek")}
        monthly, estimated = self.monthly_limit(target)
        caps = self.limits(target)
        local = self.local_windows(now)
        remote = self.remote_windows(refresh_remote, target) if allow_remote else {}

        windows: dict[str, dict[str, Any]] = {}
        remote_used = 0
        for key in ("5h", "week", "month", "30d"):
            lw = local.get(key) or {}
            rw = remote.get(key) or {}
            used = float(rw.get("used", lw.get("allowance", 0.0)) or 0.0)
            if rw:
                remote_used += 1
            limit = float(rw.get("limit") or caps[key] or 0.0)
            remaining = max(0.0, limit - used)
            if rw.get("percent") is not None:
                pct = max(0.0, float(rw["percent"])) / 100.0
            else:
                pct = (used / limit) if limit > 0 else 0.0
            # 官方接口直接给 resetsAt，比本地「最早记录+窗口」推出来的准
            reset_at = rw.get("reset_at") or self._reset_at(key, now, lw.get("oldest"))
            windows[key] = {
                "key": key,
                "label": WINDOW_LABELS[key],
                "used": used,
                "limit": limit,
                "remaining": remaining,
                "pct": pct,
                "reset_at": reset_at,
                "reset_text": self._reset_text_from_at(key, now, reset_at),
                "source": "remote" if rw else "local",
                "limited": bool(rw.get("limited")),
            }

        if remote_used >= 3:
            source = "remote"
        elif remote_used:
            source = "mixed"
        else:
            source = "local"

        return {
            "plan": str(getattr(self.cfg, "go_plan", "go") or "go"),
            "provider": target.provider,
            "model": target.model,
            "monthly_limit": monthly,
            "limit_estimated": estimated,
            "windows": windows,
            "source": source,
            "checked_at": now,
            "notes": self._notes(source, estimated, target.model),
        }

    def _reset_at(self, key: str, now: float, oldest: float | None) -> float | None:
        if key == "5h":
            return (oldest + 5 * 3600) if oldest else None
        if key == "week":
            return (oldest + 7 * 86400) if oldest else None
        if key == "month":
            t = time.localtime(now)
            year, month = (t.tm_year + 1, 1) if t.tm_mon == 12 else (t.tm_year, t.tm_mon + 1)
            return time.mktime((year, month, 1, 0, 0, 0, 0, 0, -1))
        if key == "30d":
            return (oldest + 30 * 86400) if oldest else None
        return None

    def _reset_text(self, key: str, now: float, oldest: float | None) -> str:
        return self._reset_text_from_at(key, now, self._reset_at(key, now, oldest))

    def _reset_text_from_at(self, key: str, now: float, at: float | None) -> str:
        if not at:
            return "—"
        if key == "month":
            return time.strftime("%m-%d 00:00", time.localtime(at))
        remain = max(0.0, at - now)
        hours = remain / 3600.0
        if hours < 1:
            return f"{int(remain / 60)} 分钟后释放"
        if hours < 48:
            return f"{hours:.1f} 小时后释放"
        return f"{hours / 24:.1f} 天后释放"

    def _notes(self, source: str, estimated: bool, model: str) -> list[str]:
        notes: list[str] = []
        if source == "local":
            notes.append("按本地 allowance 累计（每次响应 usage.opencode.allowance）")
            notes.append("官方接口暂不可用；同一 Key 在别处用过时本地会偏低")
        elif source == "mixed":
            notes.append("部分窗口来自官方接口（zen/go/v1/usage），其余按本地累计")
        else:
            notes.append("5h/周/月来自官方接口 opencode.ai/zen/go/v1/usage；30天按本地累计")
        if estimated:
            notes.append(f"模型 {model} 不在已知额度表，月度上限按 $60 估算，可用 GO_MONTHLY_LIMIT 覆盖")
        return notes

    def guard_pct(self) -> float:
        """额度保护用：取 5 小时和本月里更紧张的那个（只读本地，不发网络请求）。"""
        target = self.cfg.model_target()
        if target.provider == "deepseek":
            value = self.balance(target, allow_remote=False)
            if value.get("is_available") is False:
                return 1.0
            for row in value.get("balances", []):
                if row["currency"] == "CNY" and float(row["total_balance"]) < self.cfg.deepseek_min_balance:
                    return 1.0
            return 0.0
        rep = self.report(allow_remote=False, target=target)
        w = rep["windows"]
        return max(float(w["5h"]["pct"]), float(w["month"]["pct"]))

    def remaining_5h(self) -> float:
        return float(self.report(allow_remote=False).get("windows", {}).get("5h", {}).get("remaining", 0))

    def short_line(self) -> str:
        rep = self.report(allow_remote=False)
        if rep["provider"] == "deepseek":
            from .report import quota_text
            return " · ".join(quota_text(rep).splitlines())
        parts = []
        for key in ("5h", "week", "month"):
            w = rep["windows"][key]
            parts.append(
                f"{w['label']} ${w['used']:.2f}/${w['limit']:.2f}"
                f"（{w['pct'] * 100:.0f}%，剩 ${w['remaining']:.2f}）"
            )
        return " · ".join(parts)
