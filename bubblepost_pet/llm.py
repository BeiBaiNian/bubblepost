"""模型渠道、一次调用的计价和面板选择。凭据只来自进程配置。"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import http.client
import json
import secrets
import threading
import urllib.error
import urllib.request

from . import __version__
from .config import Config, ModelTarget


class ModelError(ValueError):
    """只包含允许在面板显示的错误。"""


def api_request(cfg: Config, target: ModelTarget, url: str, body=None):
    headers = {"User-Agent": f"bubblepost-pet/{__version__}", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    # 不转发到 HTTP 重定向的其他主机。
    req.add_unredirected_header("Authorization", f"Bearer {target.api_key}")
    if target.provider == "opencode":
        if cfg.session_id:
            req.add_unredirected_header("x-opencode-session", cfg.session_id)
        if cfg.go_org_id:
            req.add_unredirected_header("x-opencode-org-id", cfg.go_org_id)
    return req


def get_json(cfg: Config, target: ModelTarget, url: str):
    if not target.api_key:
        raise ModelError("当前渠道尚未配置 API Key")
    try:
        with urllib.request.urlopen(api_request(cfg, target, url), timeout=8) as response:
            # 重定向请求不会携带认证头，公开模型列表不能用来确认当前 Key 的权限。
            if getattr(response, "url", url) != url:
                raise ModelError("渠道接口发生重定向，请核对网关地址")
            return json.loads(response.read(2 * 1024 * 1024))
    except ModelError:
        raise
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code in (401, 403):
            raise ModelError("当前 Key 无效或没有访问权限") from None
        raise ModelError(f"渠道接口返回 HTTP {exc.code}，请稍后重试") from None
    except (OSError, ValueError, http.client.HTTPException):
        raise ModelError("无法读取渠道接口，请核对地址和网络后重试") from None


def list_models(cfg: Config, target: ModelTarget) -> list[str]:
    payload = get_json(cfg, target, target.base_url + "/models")
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ModelError("模型列表格式不正确")
    models = {}
    for item in items:
        name = item.get("id") if isinstance(item, dict) else None
        if (isinstance(name, str) and 0 < len(name) <= 128 and name == name.strip()
                and name.isprintable() and name != target.api_key
                and (len(target.api_key) < 8 or target.api_key not in name)):
            models[name] = None
    if not models:
        raise ModelError("该 Key 没有返回可用模型，请核对模型权限")
    return list(models)


# 官方人民币单价，单位为每百万 token。按命中输入、未命中输入、输出排列。
# https://api-docs.deepseek.com/zh-cn/quick_start/pricing/
FLASH = ("0.04", "2", "8")
PRO = ("0.30", "9", "27")
BEIJING = timezone(timedelta(hours=8))
# 国务院办公厅 2026、2027 年节假日安排，日期按 MMDD 表示。
HOLIDAYS = {
    2026: ((101, 103), (215, 223), (404, 406), (501, 505), (619, 621), (925, 927), (1001, 1007)),
    2027: ((101, 103), (205, 213), (403, 405), (501, 505), (609, 609), (915, 915), (1001, 1007)),
}


def deepseek_prices(model, at=None):
    """按请求时刻返回每百万 token 单价。未知模型留待用户配置，不猜测计费。"""
    if model in ("deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp",
                 "deepseek-v4.1-flash", "deepseek-chat", "deepseek-reasoner"):
        prices = FLASH
    elif model == "deepseek-v4-pro":
        prices = PRO
    else:
        return ()
    now = datetime.now(BEIJING) if at is None else datetime.fromtimestamp(at, BEIJING)
    day = now.month * 100 + now.day
    holiday = any(first <= day <= last for first, last in HOLIDAYS.get(now.year, ()))
    if now.weekday() < 5 and not holiday and (9 <= now.hour < 12 or 14 <= now.hour < 18):
        return prices
    return tuple(str(Decimal(rate) / 2) for rate in prices)


def validated_prices(values):
    try:
        if len(values) == 3 and all(isinstance(s, str) and 0 < len(s) <= 20 for s in values):
            rates = [Decimal(s) for s in values]
            if all(r.is_finite() and 0 <= r <= 1_000_000 and r.as_tuple().exponent >= -8 for r in rates):
                return tuple(str(r) for r in rates)
    except (InvalidOperation, ValueError):
        pass
    raise ModelError("请填写三项有效的非负单价，最多保留 8 位小数")


class ModelSettings:
    """写入成功后原子发布，模型发现和聊天请求不持有数据库锁。"""
    def __init__(self, cfg: Config, store):
        self.cfg, self.store = cfg, store
        self._lock = threading.Lock()
        self.raw = store.state_value("llm_runtime")
        self.settings = json.loads(self.raw) if self.raw else {}
        provider = self.settings.get("provider", cfg.provider)
        if provider not in ("opencode", "deepseek") or not cfg.channel(provider).api_key:
            provider = cfg.provider
        if cfg.channel(provider).api_key:
            cfg.publish_model(self._target(provider, self.settings))

    def _target(self, provider, settings):
        base = self.cfg.channel(provider)
        model = settings.get(provider, base.model)
        prices = settings.get("prices", {}).get(model, ()) if provider == "deepseek" else ()
        return replace(base, model=model, prices=tuple(prices), revision=settings.get("revision", ""))

    def change(self, action, values):
        current = self.cfg.model_target()
        if values.get("revision") != current.revision or values.get("provider") != current.provider:
            raise ModelError("渠道或模型已变化，请刷新页面后重新选择")
        if action == "model":
            model = values.get("model", "")
            if not model or model not in list_models(self.cfg, current):
                raise ModelError("所选模型不在当前 Key 的可用列表中")
            changes = {current.provider: model}
        elif action == "provider":
            provider = values.get("target")
            if provider not in ("opencode", "deepseek") or not self.cfg.channel(provider).api_key:
                raise ModelError("该渠道尚未配置 Key，无法切换")
            changes = {"provider": provider}
        elif action == "prices" and current.provider == "deepseek":
            prices = dict(self.settings.get("prices", {}))
            if values.get("reset") == "1":
                prices.pop(current.model, None)
            else:
                prices[current.model] = validated_prices([values.get(k, "") for k in ("hit", "miss", "output")])
            changes = {"prices": prices}
        else:
            raise ModelError("不支持的模型设置")
        with self._lock:
            if self.cfg.model_target() != current:
                raise ModelError("当前设置已改变，请刷新页面后重试")
            settings = {**self.settings, **changes, "revision": secrets.token_hex(12)}
            target = self._target(changes.get("provider", current.provider), settings)
            raw = json.dumps(settings, ensure_ascii=False)
            with self.store.atomic():
                if self.store.state_value("llm_runtime") != self.raw:
                    raise ModelError("已有其他进程修改了模型配置，请重新载入设置")
                updates = {"llm_runtime": raw}
                if action != "prices":
                    updates["model_reply_status"] = ""
                self.store.set_state(updates)
            self.raw, self.settings = raw, settings
            self.cfg.publish_model(target)
            return target
