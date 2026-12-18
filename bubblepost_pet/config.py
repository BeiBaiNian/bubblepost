"""集中配置：读 .env / 环境变量，给出所有可调参数。"""
from __future__ import annotations

import hashlib
import os
import re
import socket
import threading
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import PROJECT_NAME

OPENCODE_URL = "https://opencode.ai/inference/go/v1"
DEEPSEEK_URL = "https://api.deepseek.com"


def is_opencode(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return host == "opencode.ai" or host.endswith(".opencode.ai")


@dataclass(frozen=True)
class ModelTarget:
    provider: str
    base_url: str
    api_key: str = field(repr=False)
    model: str
    prices: tuple[str, ...] = ()
    revision: str = ""

    @property
    def label(self):
        return "OpenCode Go" if self.provider == "opencode" else "DeepSeek"


def _default_session() -> str:
    """OpenCode Go 要求稳定的 session id，用主机名派生一个确定的。"""
    try:
        host = socket.gethostname()
    except Exception:
        host = "bubblepost-pet"
    return "ses_" + hashlib.md5(f"{host}|bubblepost-pet".encode("utf-8")).hexdigest()[:24]


def parse_env_line(raw: str) -> tuple[str, str] | None:
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        return None
    key, raw_value = line.removeprefix("export ").split("=", 1)
    value = raw_value.strip()
    if value.startswith(('"', "'")):
        end = value.rfind(value[0])
        if end > 0:
            value = value[1:end]
    else:
        value = re.split(r"\s+#", raw_value, maxsplit=1)[0].strip()
    return (key.strip(), value) if key.strip() else None


def load_dotenv(path: str = ".env") -> None:
    """文件内最后一次赋值生效，进程环境优先。"""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8-sig") as f:
        values = dict(entry for raw in f if (entry := parse_env_line(raw)) is not None)
    for key, value in values.items():
        os.environ.setdefault(key, value)


def _int(name: str, default: int) -> int:
    try:
        return int(str(os.environ.get(name, default)).strip())
    except (TypeError, ValueError):
        return int(default)


def _float(name: str, default: float) -> float:
    try:
        return float(str(os.environ.get(name, default)).strip())
    except (TypeError, ValueError):
        return float(default)


def _bool(name: str, default: bool) -> bool:
    v = str(os.environ.get(name, str(default))).strip().lower()
    return v in ("1", "true", "yes", "on", "y")


def read_secret_file(path: str | os.PathLike, setting: str) -> str:
    """读取短文本密钥。错误只报告配置项，避免泄露文件内容。"""
    try:
        if os.path.isfile(path):
            with open(path, "rb") as f:
                raw = f.read(4097)
            if len(raw) <= 4096:
                value = raw.decode("utf-8-sig").strip()
                if value:
                    return value
    except (OSError, ValueError):
        pass
    raise ValueError(f"{setting} 需要可读、非空且不超过 4096 字节的 UTF-8 文件")


def _secret(name: str, file_name: str, *, strict: bool = False) -> str:
    direct = os.environ.get(name, "").strip()
    if direct:
        return direct
    path = os.environ.get(file_name, "").strip()
    if not path:
        return ""
    try:
        return read_secret_file(path, file_name)
    except ValueError:
        if strict:
            raise
        return ""


def _family(raw: str) -> dict:
    """FAMILY_ROLES="10001:爸爸,10002:妈妈" -> {"10001": "爸爸", ...}"""
    out: dict[str, str] = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if ":" in item or "：" in item:
            item = item.replace("：", ":")
            qq, name = item.split(":", 1)
            qq, name = qq.strip(), name.strip()
            if qq and name:
                out[qq] = name
    return out


def _hour_range(text: str) -> tuple[float, float]:
    try:
        a, b = text.split("-")
        ah, am = a.strip().split(":")
        bh, bm = b.strip().split(":")
        return (int(ah) + int(am) / 60.0, int(bh) + int(bm) / 60.0)
    except Exception:
        return (23.5, 7.5)


@dataclass
class Config:
    # ---- LLM ----
    api_key: str = field(default="", repr=False)
    base_url: str = DEEPSEEK_URL
    model: str = "deepseek-flash"
    temperature: float = 0.95
    max_tokens: int = 900
    timeout: int = 60
    memory_compression_timeout: int = 180
    session_id: str = ""
    opencode_api_key: str = field(default="", repr=False)
    opencode_base_url: str = OPENCODE_URL
    opencode_model: str = "glm-5.3-flash"
    deepseek_api_key: str = field(default="", repr=False)
    deepseek_base_url: str = DEEPSEEK_URL
    deepseek_model: str = "deepseek-flash"
    deepseek_min_balance: float = 1.0
    provider: str = field(init=False)

    # ---- 人格 ----
    pet_name: str = PROJECT_NAME
    owner_name: str = "爸爸"
    persona_extra: str = ""
    persona_file: str = "data/persona.md"   # 存在即覆盖内置人设
    family: dict = field(default_factory=dict)  # QQ号 -> 称呼，如 {"123":"爸爸","456":"妈妈"}
    family_file: str = "data/family.md"     # 家庭背景，存在即注入
    family_in_group: bool = True            # 家庭背景是否也带进群聊
    sticker_dir: str = "data/stickers"      # 放几张图 = 表情包库
    sticker_chance: float = 0.55            # 闲聊时发表情包的概率
    face_chance: float = 0.25               # 句尾带 QQ 表情的概率

    # ---- 生活循环 ----
    tick_seconds: int = 60                 # 状态衰减间隔
    autonomy_min_minutes: int = 8          # 自主行动最短间隔
    autonomy_max_minutes: int = 20         # 自主行动最长间隔
    quiet_hours: tuple[float, float] = (23.5, 7.5)
    quiet_hours_text: str = "23:30-07:30"
    proactive_daily_cap: int = 18           # 每天主动搭话上限
    play_chance: float = 0.45              # 无事可做时自己玩的概率
    ignore_cooldown_minutes: int = 90      # 被已读不回后的冷静期
    energy_drain_per_min: float = 0.03     # 醒着每分钟掉多少精力
    energy_recover_per_min: float = 0.15   # 静默时段每分钟回多少精力
    hunger_drain_per_min: float = 0.05     # 每分钟掉多少饥饿
    # 快捷指令加值（管理面板可滑块覆盖，存 state 表 tune_*，即时生效）
    feed_normal: float = 10.0              # 加餐加餐 / 吃饭吃饭 → 饥饿
    feed_big: float = 100.0                # 吃大白饭 → 饥饿（封顶 100）
    rest_normal: float = 10.0              # 充充电 → 精力
    rest_big: float = 70.0                 # 睡一大觉 → 精力（封顶 100）
    vision_enabled: bool = True            # 收到图片时是否尝试 vision 识别（模型不支持可关）
    sticker_collect_chance: float = 0.3    # 别人发纯图表情包时，收藏进自己库里的概率
    web_fetch_enabled: bool = True         # 旧开关：兼容链接阅读
    web_fetch_max_chars: int = 3000        # 旧配置：普通对话网页摘要长度
    content_enabled: bool = True           # 用户指定链接的持久阅读与追问
    content_auto_enabled: bool = False     # 白名单自主访问，默认关闭
    content_allowed_sources: str = ""      # 逗号分隔：URL、prefix:URL、domain:域名
    content_auto_interval_minutes: int = 45
    content_auto_daily_cap: int = 4
    content_share_daily_cap: int = 2
    content_daily_report_time: str = ""    # HH:MM；留空不自动发日报
    content_max_text_chars: int = 120000
    content_fetch_timeout: int = 15
    content_fetch_max_bytes: int = 2 * 1024 * 1024
    content_worker_seconds: int = 2
    content_asr_enabled: bool = False
    content_ffmpeg_bin: str = "ffmpeg"
    content_asr_model: str = "small"
    content_asr_cache_dir: str = "data/asr-models"
    content_media_max_seconds: int = 1800
    content_media_max_bytes: int = 40 * 1024 * 1024
    content_auth_enabled: bool = False      # 本人站点授权；依赖浏览器与加密可选组件
    content_auth_session_seconds: int = 600
    content_auth_key_file: str = ""         # 默认与数据库同目录：content-auth-master.key
    content_auth_headless: bool = True

    # ---- 管理面板 ----
    admin_enabled: bool = False            # 对外开放的管理页（记忆浏览/人格编辑/重启）
    admin_host: str = "0.0.0.0"
    admin_port: int = 5800
    admin_token: str = ""                  # 不填则面板不启动

    # ---- 数据 ----
    db_path: str = "data/bubblepost-pet.db"
    storage_backend: str = "sqlite"
    pg_dsn: str = ""
    pg_keyring_file: str = ""
    pg_ca_file: str = ""
    article_model_dir: str = ""
    article_candidate_limit: int = 1000
    memory_semantic_sessions: tuple[str, ...] = ()
    memory_shadow_sessions: tuple[str, ...] = ()
    memory_token_budget: int = 512
    history_turns: int = 12                # 上下文保留轮数
    history_keep: int = 200                # 每个会话最多留多少条历史
    memory_recall: int = 6                 # 每次召回记忆条数
    memory_isolation: bool = True          # 群聊/私聊记忆隔离
    legacy_memory_recall: bool = False     # 是否召回升级前归属不明的老记忆

    # ---- 统计 / OpenCode Go 额度 ----
    go_plan: str = "go"                    # go | go-plus | go-teams（只影响显示）
    go_monthly_limit: float = 0.0          # >0 时覆盖模型默认月额度（美元）
    go_limit_5h_ratio: float = 0.2         # 5 小时窗口 = 月额度 × 20%
    go_limit_week_ratio: float = 0.5       # 每周窗口 = 月额度 × 50%
    go_usage_url: str = ""                 # 官方用量接口，留空=用内置官方地址 zen/go/v1/usage
    go_usage_probe: bool = True            # 没有显式 URL 时是否请求官方用量接口
    go_usage_cache_seconds: int = 300
    go_org_id: str = ""                    # 可选：x-opencode-org-id（个人 Key 已绑定工作区，一般不用配）
    quota_guard: bool = True               # 额度快用完时暂停自主思考
    quota_guard_ratio: float = 0.95
    stats_retention_days: int = 180        # usage/event 保留天数

    # ---- 接入 ----
    adapter: str = "console"               # console | telegram | onebot
    telegram_token: str = ""
    telegram_chat_id: str = ""
    onebot_api: str = "http://127.0.0.1:3000"
    onebot_listen_host: str = "127.0.0.1"
    onebot_listen_port: int = 5700
    onebot_token: str = ""
    onebot_group_reply: bool = True
    # ---- NapCat 托管登录（WebUI token 永不进入面板或诊断）----
    napcat_managed: bool = False
    napcat_webui_url: str = "http://127.0.0.1:6099"
    napcat_webui_token: str = ""
    napcat_auto_login_uin: str = ""
    napcat_request_timeout: float = 8.0
    napcat_watchdog_seconds: int = 15
    napcat_reconnect_grace_seconds: int = 90
    napcat_restart_cooldown_seconds: int = 300
    napcat_max_restarts_per_hour: int = 3
    napcat_start_command: str = ""
    napcat_working_dir: str = ""
    qq_password_enabled: bool = True
    qq_login_key_file: str = ""     # 默认与数据库同目录：qq-login-master.key
    qq_password_contract: str = ""  # 现场核验后设为 napcat-ni7-v1
    qq_password_image: str = ""     # 现场核验的镜像 digest，非自动版本探测
    admin_public_origin: str = ""
    admin_trusted_proxies: str = ""  # 精确 IP 列表；不默认信任转发头
    group_enabled: bool = True
    group_require_at: bool = True
    group_proactive_chance: float = 0.4
    group_allow_ids: tuple[str, ...] = ()
    group_reply_all_ids: tuple[str, ...] = ()   # 这些群里不用 @ 也回
    group_reply_chance: float = 0.7              # 免@群里的回复概率
    group_cooldown: int = 6                      # 同群回复冷却（秒）
    owner_ids: tuple[str, ...] = ()
    # 拟人化：连发合并 / 自主静默 / 引用回复。dataclass 默认全关（回归脚本直通），.env 加载时默认开启。
    reply_debounce_short: float = 0.0   # 完整句子的等后文窗口（秒），0 = 不等
    reply_debounce_long: float = 0.0    # 半截话的等后文窗口（秒）
    reply_wait_seconds: float = 0.0     # 模型判定对方还没说完（[WAIT]）时额外等待（秒）
    reply_control: bool = False         # 允许模型输出 [SILENT] / [WAIT]
    reply_quote: bool = False           # 按插队/多人/延迟自动挂 QQ 引用卡片

    debug: bool = False
    fields: dict = field(default_factory=dict)

    def __post_init__(self):
        self._llm_lock = threading.Lock()
        self._prices = ()
        self._revision = ""
        if self.api_key and not (self.opencode_api_key or self.deepseek_api_key):
            if is_opencode(self.base_url):
                self.opencode_api_key, self.opencode_base_url, self.opencode_model = self.api_key, self.base_url, self.model
            else:
                self.deepseek_api_key, self.deepseek_base_url, self.deepseek_model = self.api_key, self.base_url, self.model
        self.provider = "opencode" if self.opencode_api_key or not self.deepseek_api_key else "deepseek"
        if self.opencode_api_key or self.deepseek_api_key:
            self.publish_model(self.channel(self.provider))

    def channel(self, name: str) -> ModelTarget:
        if name not in ("opencode", "deepseek"):
            raise ValueError("未知模型渠道")
        return ModelTarget(name, getattr(self, name + "_base_url"), getattr(self, name + "_api_key"),
                           getattr(self, name + "_model"))

    def publish_model(self, target: ModelTarget):
        with self._llm_lock:
            self.provider, self.base_url, self.api_key, self.model = (
                target.provider, target.base_url, target.api_key, target.model)
            self._prices, self._revision = target.prices, target.revision

    def model_target(self) -> ModelTarget:
        with self._llm_lock:
            return ModelTarget(self.provider, self.base_url, self.api_key, self.model, self._prices, self._revision)

    @classmethod
    def from_env(cls) -> "Config":
        load_dotenv()
        qh_text = os.environ.get("QUIET_HOURS", "23:30-07:30")
        web_enabled = _bool("WEB_FETCH_ENABLED", True)
        legacy = os.environ.get("LLM_API_KEY", "").strip()
        deep_key = legacy or _secret("DEEPSEEK_API_KEY", "DEEPSEEK_API_KEY_FILE", strict=True)
        deep_url = os.environ.get("DEEPSEEK_BASE_URL", "").strip().rstrip("/") or DEEPSEEK_URL
        deep_model = os.environ.get("DEEPSEEK_MODEL", "").strip()
        go_key = _secret("OPENCODE_API_KEY", "OPENCODE_API_KEY_FILE", strict=True)
        go_url = os.environ.get("OPENCODE_BASE_URL", "").strip().rstrip("/")
        go_model = os.environ.get("OPENCODE_MODEL", "").strip()
        # 老实例把整套 OpenCode 配置放在 DEEPSEEK_* 下，绝不把这把 Key 同时当成 DeepSeek Key。
        if is_opencode(deep_url):
            go_key, go_url, go_model = go_key or deep_key, go_url or deep_url, go_model or deep_model
            deep_key, deep_url, deep_model = "", DEEPSEEK_URL, ""
        return cls(
            opencode_api_key=go_key, opencode_base_url=go_url or OPENCODE_URL,
            opencode_model=go_model or "glm-5.3-flash",
            deepseek_api_key=deep_key, deepseek_base_url=deep_url, deepseek_model=deep_model or "deepseek-flash",
            deepseek_min_balance=max(0.0, _float("DEEPSEEK_MIN_BALANCE", 1.0)),
            temperature=_float("LLM_TEMPERATURE", 0.95),
            max_tokens=_int("LLM_MAX_TOKENS", 420),
            timeout=_int("LLM_TIMEOUT", 60),
            memory_compression_timeout=max(1, _int("MEMORY_COMPRESSION_TIMEOUT", 180)),
            session_id=os.environ.get("LLM_SESSION_ID", "").strip() or _default_session(),
            pet_name=os.environ.get("PET_NAME", "").strip() or PROJECT_NAME,
            owner_name=os.environ.get("OWNER_NAME", "爸爸").strip() or "爸爸",
            persona_extra=os.environ.get("PERSONA_EXTRA", ""),
            persona_file=os.environ.get("PERSONA_FILE", "data/persona.md"),
            family=_family(os.environ.get("FAMILY_ROLES", "")),
            family_file=os.environ.get("FAMILY_FILE", "data/family.md"),
            family_in_group=_bool("FAMILY_IN_GROUP", True),
            sticker_dir=os.environ.get("STICKER_DIR", "data/stickers"),
            sticker_chance=min(1.0, max(0.0, _float("STICKER_CHANCE", 0.55))),
            face_chance=min(1.0, max(0.0, _float("FACE_CHANCE", 0.25))),
            tick_seconds=max(10, _int("TICK_SECONDS", 60)),
            autonomy_min_minutes=max(1, _int("AUTONOMY_MIN_MINUTES", 8)),
            autonomy_max_minutes=max(2, _int("AUTONOMY_MAX_MINUTES", 20)),
            quiet_hours=_hour_range(qh_text),
            quiet_hours_text=qh_text,
            proactive_daily_cap=max(0, _int("PROACTIVE_DAILY_CAP", 18)),
            play_chance=min(1.0, max(0.0, _float("PLAY_CHANCE", 0.45))),
            ignore_cooldown_minutes=max(5, _int("IGNORE_COOLDOWN_MINUTES", 90)),
            energy_drain_per_min=min(1.0, max(0.0, _float("ENERGY_DRAIN_PER_MIN", 0.03))),
            energy_recover_per_min=min(2.0, max(0.0, _float("ENERGY_RECOVER_PER_MIN", 0.15))),
            hunger_drain_per_min=min(1.0, max(0.0, _float("HUNGER_DRAIN_PER_MIN", 0.05))),
            feed_normal=min(100.0, max(0.0, _float("FEED_NORMAL", 10.0))),
            feed_big=min(100.0, max(0.0, _float("FEED_BIG", 100.0))),
            rest_normal=min(100.0, max(0.0, _float("REST_NORMAL", 10.0))),
            rest_big=min(100.0, max(0.0, _float("REST_BIG", 70.0))),
            vision_enabled=_bool("VISION_ENABLED", True),
            sticker_collect_chance=min(1.0, max(0.0, _float("STICKER_COLLECT_CHANCE", 0.3))),
            web_fetch_enabled=web_enabled,
            web_fetch_max_chars=max(500, _int("WEB_FETCH_MAX_CHARS", 3000)),
            content_enabled=_bool("CONTENT_ENABLED", web_enabled),
            content_auto_enabled=_bool("CONTENT_AUTO_ENABLED", False),
            content_allowed_sources=os.environ.get("CONTENT_ALLOWED_SOURCES", "").strip(),
            content_auto_interval_minutes=max(1, _int("CONTENT_AUTO_INTERVAL_MINUTES", 45)),
            content_auto_daily_cap=max(0, _int("CONTENT_AUTO_DAILY_CAP", 4)),
            content_share_daily_cap=max(0, _int("CONTENT_SHARE_DAILY_CAP", 2)),
            content_daily_report_time=os.environ.get("CONTENT_DAILY_REPORT_TIME", "").strip(),
            content_max_text_chars=max(5000, _int("CONTENT_MAX_TEXT_CHARS", 120000)),
            content_fetch_timeout=max(3, _int("CONTENT_FETCH_TIMEOUT", 15)),
            content_fetch_max_bytes=max(65536, _int("CONTENT_FETCH_MAX_BYTES", 2 * 1024 * 1024)),
            content_worker_seconds=max(1, _int("CONTENT_WORKER_SECONDS", 2)),
            content_asr_enabled=_bool("CONTENT_ASR_ENABLED", False),
            content_ffmpeg_bin=os.environ.get("CONTENT_FFMPEG_BIN", "ffmpeg").strip() or "ffmpeg",
            content_asr_model=os.environ.get("CONTENT_ASR_MODEL", "small").strip() or "small",
            content_asr_cache_dir=os.environ.get("CONTENT_ASR_CACHE_DIR", "data/asr-models").strip(),
            content_media_max_seconds=max(30, _int("CONTENT_MEDIA_MAX_SECONDS", 1800)),
            content_media_max_bytes=max(1024 * 1024, _int("CONTENT_MEDIA_MAX_BYTES", 40 * 1024 * 1024)),
            content_auth_enabled=_bool("CONTENT_AUTH_ENABLED", False),
            content_auth_session_seconds=max(60, _int("CONTENT_AUTH_SESSION_SECONDS", 600)),
            content_auth_key_file=os.environ.get("CONTENT_AUTH_KEY_FILE", "").strip(),
            content_auth_headless=_bool("CONTENT_AUTH_HEADLESS", True),
            admin_enabled=_bool("ADMIN_ENABLED", False),
            admin_host=os.environ.get("ADMIN_HOST", "0.0.0.0").strip() or "0.0.0.0",
            admin_port=max(1, _int("ADMIN_PORT", 5800)),
            admin_token=_secret("ADMIN_TOKEN", "ADMIN_TOKEN_FILE", strict=True),
            db_path=os.environ.get("DB_PATH", "data/bubblepost-pet.db"),
            storage_backend=os.environ.get("BP_STORAGE_BACKEND", "sqlite").strip().lower(),
            pg_dsn=_secret("BP_PG_DSN", "BP_PG_DSN_FILE"),
            pg_keyring_file=os.environ.get("BP_PG_KEYRING_FILE", "").strip(),
            pg_ca_file=os.environ.get("BP_PG_CA_FILE", "").strip(),
            article_model_dir=os.environ.get("BP_ARTICLE_MODEL_DIR", "").strip(),
            article_candidate_limit=max(1, min(1000, _int("BP_ARTICLE_CANDIDATE_LIMIT", 1000))),
            memory_semantic_sessions=tuple(os.environ.get("BP_MEMORY_SEMANTIC_SESSIONS", "").replace(",", " ").split()),
            memory_shadow_sessions=tuple(os.environ.get("BP_MEMORY_SHADOW_SESSIONS", "").replace(",", " ").split()),
            memory_token_budget=max(0, _int("BP_MEMORY_TOKEN_BUDGET", 512)),
            history_turns=max(2, _int("HISTORY_TURNS", 12)),
            history_keep=max(20, _int("HISTORY_KEEP", 200)),
            memory_recall=max(0, _int("MEMORY_RECALL", 6)),
            memory_isolation=_bool("MEMORY_ISOLATION", True),
            legacy_memory_recall=_bool("LEGACY_MEMORY_RECALL", False),
            go_plan=os.environ.get("GO_PLAN", "go").strip().lower() or "go",
            go_monthly_limit=max(0.0, _float("GO_MONTHLY_LIMIT", 0.0)),
            go_limit_5h_ratio=min(1.0, max(0.01, _float("GO_LIMIT_5H_RATIO", 0.2))),
            go_limit_week_ratio=min(1.0, max(0.01, _float("GO_LIMIT_WEEK_RATIO", 0.5))),
            go_usage_url=os.environ.get("GO_USAGE_URL", "").strip(),
            go_usage_probe=_bool("GO_USAGE_PROBE", True),
            go_usage_cache_seconds=max(30, _int("GO_USAGE_CACHE_SECONDS", 300)),
            go_org_id=os.environ.get("GO_ORG_ID", "").strip(),
            quota_guard=_bool("QUOTA_GUARD", True),
            quota_guard_ratio=min(1.0, max(0.1, _float("QUOTA_GUARD_RATIO", 0.95))),
            stats_retention_days=max(7, _int("STATS_RETENTION_DAYS", 180)),
            adapter=os.environ.get("ADAPTER", "console").strip().lower(),
            telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
            onebot_api=os.environ.get("ONEBOT_API", "http://127.0.0.1:3000").rstrip("/"),
            onebot_listen_host=os.environ.get("ONEBOT_LISTEN_HOST", "127.0.0.1"),
            onebot_listen_port=_int("ONEBOT_LISTEN_PORT", 5700),
            onebot_token=_secret("ONEBOT_TOKEN", "ONEBOT_TOKEN_FILE", strict=True),
            onebot_group_reply=_bool("ONEBOT_GROUP_REPLY", True),
            napcat_managed=_bool("NAPCAT_MANAGED", False),
            napcat_webui_url=os.environ.get("NAPCAT_WEBUI_URL", "http://127.0.0.1:6099").rstrip("/"),
            napcat_webui_token=_secret("NAPCAT_WEBUI_TOKEN", "NAPCAT_WEBUI_TOKEN_FILE"),
            napcat_auto_login_uin=os.environ.get("NAPCAT_AUTO_LOGIN_UIN", "").strip(),
            napcat_request_timeout=min(60.0, max(1.0, _float("NAPCAT_REQUEST_TIMEOUT", 8))),
            napcat_watchdog_seconds=max(2, _int("NAPCAT_WATCHDOG_SECONDS", 15)),
            napcat_reconnect_grace_seconds=max(10, _int("NAPCAT_RECONNECT_GRACE_SECONDS", 90)),
            napcat_restart_cooldown_seconds=max(30, _int("NAPCAT_RESTART_COOLDOWN_SECONDS", 300)),
            napcat_max_restarts_per_hour=max(0, _int("NAPCAT_MAX_RESTARTS_PER_HOUR", 3)),
            napcat_start_command=os.environ.get("NAPCAT_START_COMMAND", "").strip(),
            napcat_working_dir=os.environ.get("NAPCAT_WORKING_DIR", "").strip(),
            qq_password_enabled=_bool("QQ_PASSWORD_ENABLED", True),
            qq_login_key_file=os.environ.get("QQ_LOGIN_KEY_FILE", "").strip(),
            qq_password_contract=os.environ.get("QQ_PASSWORD_CONTRACT", "").strip(),
            qq_password_image=os.environ.get("QQ_PASSWORD_IMAGE", "").strip(),
            admin_public_origin=os.environ.get("ADMIN_PUBLIC_ORIGIN", "").strip().rstrip("/"),
            admin_trusted_proxies=os.environ.get("ADMIN_TRUSTED_PROXIES", "").strip(),
            group_enabled=_bool("GROUP_ENABLED", True),
            group_require_at=_bool("GROUP_REQUIRE_AT", True),
            group_proactive_chance=min(1.0, max(0.0, _float("GROUP_PROACTIVE_CHANCE", 0.4))),
            group_allow_ids=tuple(
                x.strip() for x in os.environ.get("GROUP_ALLOW_IDS", "").split(",") if x.strip()
            ),
            group_reply_all_ids=tuple(
                x.strip() for x in os.environ.get("GROUP_REPLY_ALL_IDS", "").split(",") if x.strip()
            ),
            group_reply_chance=min(1.0, max(0.0, _float("GROUP_REPLY_CHANCE", 0.7))),
            group_cooldown=max(0, _int("GROUP_COOLDOWN", 6)),
            reply_debounce_short=min(10.0, max(0.0, _float("REPLY_DEBOUNCE_SHORT", 2.0))),
            reply_debounce_long=min(20.0, max(0.0, _float("REPLY_DEBOUNCE_LONG", 6.0))),
            reply_wait_seconds=min(60.0, max(0.0, _float("REPLY_WAIT_SECONDS", 18.0))),
            reply_control=_bool("REPLY_CONTROL", True),
            reply_quote=_bool("REPLY_QUOTE", True),
            owner_ids=tuple(
                x.strip() for x in os.environ.get("OWNER_IDS", "").split(",") if x.strip()
            ),
            debug=_bool("DEBUG", False),
        )
