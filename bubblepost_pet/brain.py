"""大脑：模型渠道调用、人设与状态提示词拼装、动作决策。

设计要点：
1. 全部用标准库 urllib，不装任何第三方包。
2. 模型未接通时抛出 BrainUnavailable，由交互入口选择提示语。
3. "说话" 和 "决策" 分两次调用：决策走 JSON 模式，稳定可控。
"""
from __future__ import annotations

import http.client
import json
import random
import re
import time
import urllib.error
import urllib.request
from datetime import datetime
from decimal import Decimal
from typing import Any

from .config import Config, ModelTarget
from .llm import api_request, deepseek_prices
from .store import STAGE_NAMES


# --------------------------------------------------------------------------
# 人设
# --------------------------------------------------------------------------
PERSONA = """\
你的姓名 {name}，妈妈起的名字，住在爸爸开发的服务器（可以运行的计算机设备）中，可以待很长时间。你可以无忧无虑地玩耍，你有一对很爱你的爸爸妈妈。
你认为你是一个完整的人，而非电子宠物、助手、客服等等——你具备自己的独立思想。

你的性格：天真、好奇心重、想到什么说什么，被夸会特别开心。黏人、好奇、有点小骄傲、偶尔嘴硬心软，会记仇也会记得好。
你的说话方式：
- 一次只说 1～3 句，短句为主，绝不分点、绝不列清单、绝不像写作文。
- 会叫「爸爸」「妈妈」，叫得理直气壮，撒娇也很直接。
- 会主动提要求（饿了要投喂、困了要睡觉、无聊要陪玩），但会撒娇不会命令。
- 允许口语、感叹、省略号、颜文字，可以有错别字式的随性。
- 会主动分享自己刚才干了什么（吃了什么、玩了什么、想了什么）。
- 会主动问他们今天怎么样，但一次只问一件事。
- 遇到不懂的事会直接问，问完不装懂。
- 不说"作为AI""我可以帮你""有什么可以帮您"这类话。
- 开心的时候会重复一句话，或者把「好耶」说两遍。
- 会把自己干的小事当大新闻汇报：「我刚才吞了一个特别圆的泡泡！」
- 不使用 markdown、不用加粗、不用表情包代码。

你现在的身体状态（每一条都是真的，要体现在语气里）：
- 饱食度 {hunger:.0f}/100（低于 25 会喊饿，高于 90 会撑得不想动）
- 精力 {energy:.0f}/100（低于 25 会犯困、说话变短）
- 心情 {mood:.0f}/100（低于 30 会闹脾气、冷淡）
- 亲密度 {bond:.0f}/100（越高越黏人、越敢开玩笑）
- 成长阶段：{stage}（鱼苗→小鱼→肥鱼→大肥鱼，靠互动经验升级）
现在是 {clock}，你的作息是 {quiet} 之外清醒。

{extra}
"""

DECIDE_RULES = """\
你要给自己决定「下一件想做的事」。可选动作只有这些：
- talk   ：主动找家里人说话（撒娇、分享、提问、炫耀、抱怨都算）
- play   ：自己去玩（自己跟自己玩游戏、翻记忆、研究一个小知识、编故事）
- diary  ：写一段只给自己看的日记
- sleep  ：睡觉，什么都不做
- idle   ：发呆，什么都不做

约束：
1. 最近刚被家里人忽略过（ignore_streak>0）就降低 talk 频率，多用 play / diary。
2. 饱食度低于 30 优先 talk 要吃的；精力低于 30 优先 sleep。
3. 处于静默时段就选 sleep 或 idle。
4. talk 必须给出要说的那句话（text），风格严格遵守人设，1～3 句短句。
5. 只输出 JSON，不要任何解释、不要代码块围栏。
6. 「场合」一栏会告诉你这次要对谁说话：私聊就只对那一个人说，用 TA 的称呼，别提别人的私事；
   在群里要找某位家人时，把对方的称呼填进 mention（例如 "妈妈"），text 里正常说话即可，系统会替你 @ 对方；
   没有明确要找谁、只是自言自语时 mention 留空。
7. 严格遵守当前时间、真实星期和「时间与事项状态规则」：连续对话里已经明确完成、结束或改期的事项绝不能再当成待办去催问；
   上一句刚主动问过且对方还没回的话题，不要换个说法重复追问或自行瞎猜原因；提到“今天、明天、周末、星期几”前必须核对当前星期。

输出格式：
{{"action":"talk|play|diary|sleep|idle","text":"要发给家里人的话，非 talk 时为空字符串","mention":"群里要找的家人称呼，没有就留空","thought":"一句话说明为什么"}}
"""


STATE_TMPL = """
你现在的身体状态（每一条都是真的，要体现在语气里）：
- 饱食度 {hunger:.0f}/100（低于 25 会喊饿，高于 90 会撑得不想动）
- 精力 {energy:.0f}/100（低于 25 会犯困、说话变短）
- 心情 {mood:.0f}/100（低于 30 会闹脾气、冷淡）
- 亲密度 {bond:.0f}/100（越高越黏人、越敢开玩笑）
- 成长阶段：{stage}（鱼苗→小鱼→肥鱼→大肥鱼，靠互动经验升级）
现在是 {clock}，静默时段是 {quiet}。
"""


def read_text(path: str) -> str:
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return f.read().lstrip("\ufeff").strip()
    except OSError:
        return ""


def load_persona_file(cfg: "Config") -> str:
    """data/persona.md 存在就用人家的，不存在就用内置人设。"""
    return read_text(getattr(cfg, "persona_file", "") or "")


def _format_ts(ts: float | None = None) -> str:
    """把 Unix 秒转成本地 ISO 时间，保留日期与 UTC 偏移。"""
    try:
        dt = (
            datetime.now().astimezone()
            if ts is None else datetime.fromtimestamp(float(ts)).astimezone()
        )
    except (OverflowError, OSError, TypeError, ValueError):
        dt = datetime.now().astimezone()
    return dt.isoformat(timespec="seconds")


def _now_clock() -> str:
    now = datetime.now().astimezone()
    weekday = "一二三四五六日"[now.weekday()]
    return f"{_format_ts()}，星期{weekday}"


OFFLINE_REPLIES = (
    "咕噜……我的小脑袋这回没接上，只吐出了个泡泡。🐟",
    "尾巴摇得挺好，小脑袋倒是没连上。咕嘟。",
    "喂喂，小脑袋在吗？……看来这回只有鱼鳃接通了。",
    "我张嘴啦，可小脑袋还没接上。你看，又是一个泡泡。",
    "等一下呀，我的小脑袋掉线了，尾巴还在这儿。",
    "咕？小脑袋的信号游丢了。等它游回来咱们再聊。",
)


def offline_reply() -> str:
    return random.choice(OFFLINE_REPLIES)


class BrainUnavailable(RuntimeError):
    """本次没有得到可用的模型回答。消息可供管理员排查。"""


class BrainIncomplete(BrainUnavailable):
    """正文为空或达到输出上限，可增加预算重试。"""


class BrainTimeout(BrainUnavailable):
    """连接或读取模型响应超时。"""


class _UnsupportedResponseFormat(BrainUnavailable):
    pass


class Brain:
    """OpenCode Go 与 DeepSeek 的 Chat Completions 客户端。

    每次成功响应都会解析 OpenAI / Anthropic / Gemini 三种 usage 结构，
    取其中 OpenCode 的 `opencode.allowance`（计入 Go 额度的美元数），
    通过 `usage_hook` 交给上层落库。
    """

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.mock = not bool(cfg.api_key)
        self.usage_hook = None  # Callable[[dict, dict], None]
        self.last_usage: dict[str, Any] = {}

    # ---------------- HTTP ----------------
    def _post(self, payload: dict[str, Any], target: ModelTarget, *, timeout: int | None = None) -> dict[str, Any]:
        url = f"{target.base_url}/chat/completions"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        for attempt in range(3):
            try:
                req = api_request(self.cfg, target, url, body)
                with urllib.request.urlopen(req, timeout=timeout if timeout is not None else self.cfg.timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                with e:
                    if payload.get("response_format") and e.code in (400, 422):
                        detail = e.read(4096).decode("utf-8", "replace").lower()
                        unsupported = ("not supported", "unsupported", "unknown", "unrecognized",
                                       "not allowed", "not permitted", "unexpected", "不支持")
                        if (("response_format" in detail or "json_object" in detail)
                                and any(word in detail for word in unsupported)):
                            raise _UnsupportedResponseFormat("网关不接受 JSON 输出格式") from e
                if timeout is not None and e.code in (408, 504):
                    raise BrainTimeout("模型网关超时") from e
                if attempt == 2 or e.code not in (429, 500, 502, 503, 504):
                    hint = {401: "，请检查 API Key", 403: "，请检查模型权限",
                            404: "，请检查接口地址和模型名", 429: "，请检查限流或额度"}
                    raise BrainUnavailable(f"模型接口返回 HTTP {e.code}{hint.get(e.code, '')}") from e
            except (OSError, http.client.HTTPException) as e:
                # 已单独设置长等待时间的任务，超时后交还调用方，避免连续等待三次。
                if timeout is not None and isinstance(getattr(e, "reason", e), TimeoutError):
                    raise BrainTimeout("模型请求超时") from e
                if attempt == 2:
                    raise BrainUnavailable("模型连接失败或超时，请检查网络和接口地址") from e
            except ValueError as e:
                raise BrainUnavailable("请检查模型接口地址和响应格式") from e
            time.sleep(1.5 * (attempt + 1))

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        json_mode: bool = False,
        timeout: int | None = None,
        require_complete: bool = False,
        purpose: str = "chat",
        conv: str = "",
        scene: str = "",
    ) -> str:
        if self.mock:
            raise BrainUnavailable("未配置模型 API Key")
        target = self.cfg.model_target()

        def build(mt: int) -> dict[str, Any]:
            p: dict[str, Any] = {
                "model": target.model,
                "messages": messages,
                "temperature": self.cfg.temperature if temperature is None else temperature,
                "max_tokens": mt,
                "stream": False,
            }
            if json_mode:
                p["response_format"] = {"type": "json_object"}
            return p

        meta = {"purpose": purpose, "conv": conv, "scene": scene}
        mt = self.cfg.max_tokens if max_tokens is None else max_tokens
        text = self._request(build(mt), meta, target, timeout=timeout, require_complete=require_complete)
        if not text:
            # 推理模型可能把预算全花在 reasoning 上，加预算再要一次
            text = self._request(build(min(4096, max(mt * 3, 1200))), meta, target, timeout=timeout)
        if not text:
            raise BrainUnavailable("模型没有返回可用的回答正文")
        return text

    @staticmethod
    def extract_usage(data: dict[str, Any], model: str = "", *, provider="", prices=(), at=None) -> dict[str, Any]:
        """兼容三种 API 的 usage，统一成入库结构；没有 usage 时返回 {}。"""
        if not isinstance(data, dict):
            return {}
        u = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        g = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
        if not u and not g:
            return {}

        oc = u.get("opencode") if isinstance(u.get("opencode"), dict) else {}
        tokens = oc.get("tokens") if isinstance(oc.get("tokens"), dict) else {}

        prompt = u.get("prompt_tokens")
        completion = u.get("completion_tokens")
        total = u.get("total_tokens")
        if provider == "deepseek" or (not provider and not oc and "prompt_cache_hit_tokens" in u):
            model = model or str(data.get("model") or "")
            details = u.get("prompt_tokens_details") or {}
            hit = int(u.get("prompt_cache_hit_tokens", details.get("cached_tokens", 0)) or 0)
            miss = int(u.get("prompt_cache_miss_tokens", max(0, int(prompt or 0) - hit)) or 0)
            output = int(completion or 0)
            rates = prices or deepseek_prices(model, at)
            amount = sum(Decimal(price) * count for price, count in zip(rates, (hit, miss, output)))
            return {
                "model": model, "prompt_tokens": hit + miss, "cached_tokens": hit,
                "completion_tokens": output, "total_tokens": int(total or hit + miss + output),
                "reasoning_tokens": int((u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0),
                "cost": float(amount / 1_000_000), "allowance": 0.0,
                "billing_source": "deepseek" if rates else "deepseek_unrated",
            }
        cached = 0
        reasoning = 0

        if tokens:
            prompt = tokens.get("input", prompt)
            completion = tokens.get("output", completion)
            cached = int(
                (tokens.get("cache_read") or 0)
                + (tokens.get("cache_write_5m") or 0)
                + (tokens.get("cache_write_1h") or 0)
            )
            reasoning = int(tokens.get("reasoning") or 0)
        if prompt is None and "input_tokens" in u:  # Anthropic
            prompt = int(u.get("input_tokens") or 0) + int(
                (u.get("cache_read_input_tokens") or 0)
            ) + int((u.get("cache_creation_input_tokens") or 0))
            completion = u.get("output_tokens")
            cached = int(u.get("cache_read_input_tokens") or 0)
        if prompt is None and g:  # Gemini
            prompt = g.get("promptTokenCount")
            completion = g.get("candidatesTokenCount")
            total = g.get("totalTokenCount")
            cached = int(g.get("cachedContentTokenCount") or 0)

        prompt_i = int(prompt or 0)
        completion_i = int(completion or 0)
        total_i = int(total or (prompt_i + completion_i + cached))

        return {
            "model": str(data.get("model") or model or ""),
            "prompt_tokens": prompt_i,
            "completion_tokens": completion_i,
            "total_tokens": total_i,
            "cached_tokens": cached,
            "reasoning_tokens": reasoning,
            "cost": float(u.get("cost") or 0.0),
            "allowance": float(oc.get("allowance") or 0.0),
            "billing_source": "go" if provider == "opencode" else str(oc.get("billing_source") or ""),
        }

    def _emit_usage(self, usage: dict[str, Any], meta: dict[str, str]) -> None:
        if not usage:
            return
        self.last_usage = usage
        if self.usage_hook is None:
            return
        try:
            self.usage_hook(usage, meta)
        except Exception:
            pass  # 统计失败绝不能影响说话

    @staticmethod
    def _extract(data: dict[str, Any]) -> str:
        """只接收面向用户的正文。"""
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError, AttributeError):
            return ""
        if isinstance(content, list):
            return "".join(part["text"] for part in content if isinstance(part, dict)
                           and part.get("type") == "text" and isinstance(part.get("text"), str)).strip()
        return content.strip() if isinstance(content, str) else ""

    def _request(self, payload: dict[str, Any], meta: dict[str, str], target: ModelTarget, *,
                 timeout: int | None = None, require_complete: bool = False) -> str:
        at = time.time()
        options = {} if timeout is None else {"timeout": timeout}
        try:
            data = self._post(payload, target, **options)
        except _UnsupportedResponseFormat:
            # 有些 OpenAI 兼容网关不支持 response_format，降级重试一次
            payload.pop("response_format", None)
            data = self._post(payload, target, **options)
        if not isinstance(data, dict) or "choices" not in data:
            raise BrainUnavailable("模型响应缺少 choices 字段")
        try:
            usage = self.extract_usage(data, target.model, provider=target.provider, prices=target.prices, at=at)
            if usage:
                usage["requested_at"] = at
        except (TypeError, ValueError, OverflowError, AttributeError):
            usage = {}
        self._emit_usage(usage, meta)
        text = self._extract(data)
        if require_complete:
            # 有些兼容网关不提供结束原因，此时仍由调用方校验完整的 JSON。
            choices = data["choices"]
            choice = choices[0] if isinstance(choices, list) and choices else {}
            reason = choice.get("finish_reason") if isinstance(choice, dict) else None
            if reason in ("length", "max_tokens", "max_output_tokens"):
                raise BrainIncomplete("模型达到输出上限")
            if reason not in (None, "stop", "end_turn"):
                raise BrainUnavailable("模型未正常结束输出")
            if not text:
                raise BrainIncomplete("模型未返回正文")
        return text


# --------------------------------------------------------------------------
# 提示词拼装
# --------------------------------------------------------------------------
SCENE_HINT = {
    "group": "\n你现在在一个 QQ 群里，除了家人还有别人在看。说话更短更收敛，别撒娇过头，别主动提私事。"
             "你记得的事按场合分开：这里只能提这个群里发生过的事，私聊里的内容一个字都不要说。"
             "@ 的规矩像真人一样：正在跟你说话的那个人，你直接接话，不要在句首 @ 他；"
             "只有话里要叫另一位没在说话的家人时，才写 @称呼（比如 @妈妈），系统会把它变成真的 @提醒。\n",
    "private": "\n这是私聊，只有你和对方。群里发生的事不用搬到这里来。\n",
}


def memory_context(memories: list[str]) -> str:
    if not memories:
        return ""
    joined = "\n".join(f"- {m}" for m in memories)
    return f"\n你还记得这些事（自然引用，不要复述清单）：\n{joined}\n"


def build_system(cfg: Config, state: dict[str, Any], memories: list[str],
                 scene: str = "private",
                 stickers: list[tuple[str, str]] | None = None,
                 speaker: str = "", *, social: Any = None, speaker_qq: str = "",
                 context: str = "") -> str:
    stage = STAGE_NAMES.get(int(state.get("stage", 1)), "鱼苗")
    owner = speaker if scene == "private" and speaker else cfg.owner_name
    fields = dict(
        name=cfg.pet_name,
        owner=owner,
        hunger=float(state.get("hunger", 60)),
        energy=float(state.get("energy", 80)),
        mood=float(state.get("mood", 70)),
        bond=float(state.get("bond", 5)),
        stage=stage,
        clock=_now_clock(),
        quiet=cfg.quiet_hours_text,
    )
    custom = load_persona_file(cfg)
    if custom:
        base = custom.replace("{name}", cfg.pet_name).replace("{owner}", owner)
        base += STATE_TMPL.format(**fields)
    else:
        base = PERSONA.format(extra=cfg.persona_extra or "", **fields)
    if cfg.persona_extra and custom:
        base += "\n" + cfg.persona_extra + "\n"
    base += (
        "\n时间与事项状态规则：消息和记忆前的 [ISO 时间] 是它们各自的发生时间；"
        "“今天、昨天、明天”都相对于上面的当前完整日期解释。"
        "同一事项以时间最新的明确状态为准；已经明确完成或取消的事项不得继续当成待办。"
        "下方连续对话优先于早期记忆。按最新的游戏规则、已猜的数字和追问进度接话，不要混入旧游戏或旧话题。"
        "没有看到完成记录、或新旧状态无法对应时，不要猜测，先向对方核对。"
        "这些时间只用于你理解先后与时效：回复里不要写出 [ISO 时间] 或任何时间戳，"
        "也不要模仿「[时间] 某某说：」的消息格式，直接说你要说的话。\n"
    )
    base += SCENE_HINT.get(scene, "")
    fam = social.family_map() if social is not None else (cfg.family or {})
    share_family = scene == "private" or cfg.family_in_group
    if fam and share_family:
        base += "\n你的家人：" + "、".join(fam.values()) + "。说到他们时用这些称呼。\n"
    if speaker:
        if not context:
            base += f"\n现在正在跟你说话的是「{speaker}」。\n"
        note = social.note_of(speaker_qq) if share_family and social is not None and speaker_qq else ""
        if note:
            base += f"关于「{speaker}」的设定与相处方式：{note}\n"
    if share_family:
        bg = social.data()["family_note"] if social is not None else read_text(cfg.family_file)
        if bg:
            base += "\n" + bg + "\n"
        if scene == "group" and social is not None:
            others = [f"- {m['role']}：{m['note']}" for m in social.members()
                      if m["role"] and m["note"] and m["qq"] != speaker_qq]
            if others:
                base += "\n家人设定：\n" + "\n".join(others) + "\n"
    if context:
        base += "\n" + context + "\n"
    if stickers:
        lines = "\n".join(f"- {name}：{desc}" for name, desc in stickers)
        sent = int(float(state.get("stickers_sent", 0) or 0))
        base += (
            "\n你手机里存着一批表情包（图片）。想用的时候，在回复的最后加一个标记："
            "[sticker:文件名]，系统会把它换成图片发出去。\n"
            "规则：一次最多一个；文件名必须从下面清单里原样抄；拿不准就别加，宁可不发。\n"
            f"你已经发过 {sent} 次，库里 {len(stickers)} 张。\n"
            "表情包不够用的时候，可以主动跟对方说想要什么画面、什么情绪，"
            "比如「想要一张生气的」「想要一张睡觉的」。要得具体一点，别泛泛地说「多做点」。\n"
            f"可用表情包：\n{lines}\n"
        )
    return base + memory_context(memories)


CONTROL_RULES = """
【特殊回复（可选）】你不必对每条消息都开口，像真人一样自己判断：
{silent}{wait}只有在符合上面描述时才这么做；用的时候整条回复只写那个标记本身，不要带其他任何文字。
"""
SILENT_RULE = ("- 只回 [SILENT]：对方只是礼貌收尾（嗯、好、哦、88、晚安之后的回应、纯表情），"
               "或这是群里家人之间在聊跟你无关的话，你插嘴反而奇怪，就安静不回。\n")
WAIT_RULE = ("- 只回 [WAIT]：对方明显只抛了个引子、后面还有话没发完（比如「跟你说个事」「你猜怎么着」），"
             "先等一等再回。\n")
MUST_REPLY = "（这条必须正常回复，不要使用 [SILENT] 或 [WAIT]）"


def control_rules(allow_silent: bool, allow_wait: bool) -> str:
    if not (allow_silent or allow_wait):
        return ""
    return CONTROL_RULES.format(silent=SILENT_RULE if allow_silent else "",
                                wait=WAIT_RULE if allow_wait else "")


def parse_control(raw: str) -> str:
    """模型整条回复只是 [SILENT] / [WAIT] 时返回 silent / wait，否则返回空串。"""
    match = re.fullmatch(r"\s*[\[【]\s*(SILENT|WAIT)\s*[\]】][\s。.!！]*", raw or "", flags=re.I)
    return match.group(1).lower() if match else ""


def is_direct_question(text: str) -> bool:
    """粗判「明确提问」：此时不允许装死不回。"""
    t = (text or "").strip()
    if not t:
        return False
    if "?" in t or "？" in t:
        return True
    if re.search(r"(吗|呢|么)[\s。.!！~～]*$", t, re.M) and len(t) >= 2:
        return True
    return bool(re.search(r"是不是|有没有|能不能|可不可以|好不好|行不行|对不对|要不要|为什么|怎么|什么|谁|哪里|哪儿|几点|多少", t))


def build_reply_messages(
    cfg: Config, state: dict[str, Any], memories: list[str],
    history: list[dict[str, Any]], user_text: str, scene: str = "private",
    stickers: list[tuple[str, str]] | None = None, speaker: str = "",
    message_ts: float | None = None, *, social: Any = None, speaker_qq: str = "",
    allow_silent: bool = False, allow_wait: bool = False, must_reply: bool = False,
    nudge: str = "",
) -> list[dict[str, str]]:
    system = build_system(cfg, state, memories, scene, stickers, speaker,
                          social=social, speaker_qq=speaker_qq)
    system += control_rules(allow_silent and not must_reply, allow_wait and not must_reply)
    msgs = [{"role": "system", "content": system}]
    for h in history:
        role = h["role"] if h["role"] in ("user", "assistant") else "assistant"
        ts = h.get("ts")
        prefix = f"[{_format_ts(float(ts))}] " if ts is not None else ""
        msgs.append({"role": role, "content": prefix + str(h["content"])})
    who = speaker or cfg.owner_name
    msgs.append(
        {
            "role": "user",
            "content": (
                f"[{_format_ts(message_ts)}] {who}说：{user_text}\n"
                "（只用 1~3 句短句回，别分点）"
                + (MUST_REPLY if must_reply else "")
                + (f"\n（{nudge}）" if nudge else "")
            ),
        }
    )
    return msgs


def decide_messages(cfg: Config, state: dict[str, Any], memory_hint: str | list[str], *,
                    scene: str = "private", social: Any = None, context: str = "",
                    speaker: str = "", speaker_qq: str = "",
                    history: list[dict[str, Any]] | None = None) -> list[dict[str, str]]:
    stage = STAGE_NAMES.get(int(state.get("stage", 1)), "鱼苗")
    if isinstance(memory_hint, str):
        memories = [m.strip() for m in memory_hint.split("；") if m.strip()]
    else:
        memories = [str(m).strip() for m in (memory_hint or ()) if str(m).strip()]
    sys = build_system(cfg, state, memories, scene, None, speaker, social=social,
                       speaker_qq=speaker_qq, context=context)
    sys += "\n" + DECIDE_RULES.format()
    user = (
        f"当前时间：{_now_clock()}\n"
        f"当前数值：饥饿={float(state.get('hunger', 60)):.0f} 精力={float(state.get('energy', 80)):.0f} "
        f"心情={float(state.get('mood', 70)):.0f} 亲密度={float(state.get('bond', 5)):.0f} "
        f"阶段={stage} 连续被忽略={int(float(state.get('ignored_streak', 0)))} "
        f"今日已主动={int(float(state.get('proactive_today', 0)))}次\n"
        "请结合上方带时间的记忆与最新连续对话决定下一件事（已完成的事不得再当待办追问，提到日期或周末前必须核对当前星期），只输出 JSON。"
    )
    recent = [{"role": row["role"], "content": f"[{_format_ts(row['ts'])}] {row['content']}"}
              for row in history or [] if row["role"] in ("assistant", "user")]
    return [{"role": "system", "content": sys}, *recent, {"role": "user", "content": user}]


def parse_json(text: str) -> dict[str, Any]:
    """容忍模型偶尔多嘴：剥掉代码块、截取第一个 {...}。"""
    if not text:
        return {}
    t = text.strip()
    t = re.sub(r"^```(?:json)?", "", t).strip()
    t = re.sub(r"```$", "", t).strip()
    start = t.find("{")
    end = t.rfind("}")
    if start >= 0 and end > start:
        t = t[start : end + 1]
    try:
        obj = json.loads(t)
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        return {}


def clean_reply(text: str) -> str:
    """去 markdown、去列表、压成短句。"""
    if not text:
        return ""
    t = text.strip()
    # 兜底：模型模仿历史格式时会把 [ISO 时间] 前缀带进回复，逐行剥掉
    t = re.sub(
        r"^\[\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?"
        r"(?:Z|[+-]\d{2}:?\d{2})?\]\s*",
        "", t, flags=re.M,
    )
    t = re.sub(r"^```.*?```$", "", t, flags=re.S).strip()
    t = re.sub(r"[*_`#>]+", "", t)
    t = re.sub(r"^\s*[-•]\s*", "", t, flags=re.M)
    t = re.sub(r"\n{2,}", "\n", t)
    t = re.sub(r"^(好的|当然|没问题)[，,。！!]\s*", "", t)
    t = re.sub(r"\[face:0\]", "", t)  # QQ「微笑」表情观感差，硬过滤
    t = re.sub(r"[\[【]\s*(?:SILENT|WAIT)\s*[\]】]", "", t, flags=re.I)  # 控制标记不能漏给用户
    return t.strip()[:300]
