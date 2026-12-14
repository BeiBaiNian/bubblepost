"""家庭与社交配置：家人角色、群聊策略、主动搭话目标池、屏蔽名单。

所有数据以一份 JSON 存在 ``state`` 表的 ``social_config`` 键里，面板保存后即时生效、重启不丢。
数据库里还没有这份配置时，从 ``.env``（FAMILY_ROLES / OWNER_IDS / GROUP_* …）平滑导入，
所以老部署升级后行为不变。
"""
from __future__ import annotations

import copy
import json
import re
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Callable

from .brain import read_text
from .config import Config
from .conversation import chat_key

STATE_KEY = "social_config"
PRESET_ROLES = ("爸爸", "妈妈", "爷爷", "奶奶", "姥姥", "姥爷", "哥哥", "姐姐", "弟弟", "妹妹")
MODES = ("at_only", "free", "silent")
MODE_LABELS = {"at_only": "仅 @我 时回复", "free": "免 @ 自由接话", "silent": "仅旁听不回复"}

_QQ = re.compile(r"[0-9]{5,12}")
_CONV_PEER = re.compile(r"(private|group):(?:(?:onebot|telegram):[0-9]+:)?(-?[0-9]+)")
CACHE_SECONDS = 2.0


class SocialError(ValueError):
    """面板提交的内容不合法；消息可以直接展示给用户。"""


@dataclass(frozen=True)
class Target:
    """主动搭话的一个候选目标。"""
    conv: str
    scene: str          # private | group
    peer: str           # QQ 号或群号
    label: str          # 展示名：妈妈 / 赛博小家
    role: str           # 私聊目标的称呼；群聊为空
    note: str           # 私聊目标的人物设定
    weight: float


def _clean(value: Any, limit: int) -> str:
    return str(value if value is not None else "").replace("\r", "").strip()[:limit]


def _flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "on", "yes", "y")
    return bool(value)


def _number(value: Any, default: float, lo: float, hi: float, field: str, strict: bool) -> float:
    try:
        number = float(value)
        if number != number:  # NaN
            raise ValueError
    except (TypeError, ValueError):
        if strict and str(value).strip() != "":
            raise SocialError(f"{field}需要填数字")
        return default
    if strict and not lo <= number <= hi:
        raise SocialError(f"{field}要在 {lo:g} ~ {hi:g} 之间")
    return max(lo, min(hi, number))


def normalize(raw: Any, strict: bool = False) -> dict[str, Any]:
    """把任意输入整理成标准结构。strict=True 时遇到不合法内容抛 SocialError，否则尽量宽容。"""
    raw = raw if isinstance(raw, dict) else {}
    members: list[dict[str, Any]] = []
    qqs: set[str] = set()
    roles: set[str] = set()
    for item in raw.get("members") or []:
        if not isinstance(item, dict):
            continue
        qq = _clean(item.get("qq"), 20)
        role = _clean(item.get("role"), 13)
        if strict and len(role) > 12:
            raise SocialError("家人称呼最多 12 个字")
        role = role[:12]
        if not qq and not role and not _clean(item.get("note"), 1):
            continue  # 完全空白的行
        if not _QQ.fullmatch(qq):
            if strict:
                raise SocialError(f"家庭成员的 QQ 号「{qq or '空'}」不对，应是 5~12 位数字")
            continue
        if re.search(r"[\s@,，:：]", role):
            if strict:
                raise SocialError(f"称呼「{role}」不能含空格、@ 或标点")
            role = re.sub(r"[\s@,，:：]", "", role)
        if qq in qqs:
            if strict:
                raise SocialError(f"QQ 号 {qq} 重复了")
            continue
        if role and role in roles:
            if strict:
                raise SocialError(f"称呼「{role}」重复了，不同家人的称呼不能一样（否则没法准确 @）")
            continue
        qqs.add(qq)
        if role:
            roles.add(role)
        members.append({
            "qq": qq, "role": role, "note": _clean(item.get("note"), 600),
            "dm": _flag(item.get("dm", True)),
            "proactive": _flag(item.get("proactive", True)),
            "weight": _number(item.get("weight", 1), 1.0, 0.0, 1000.0, f"{role or qq} 的主动权重", strict),
            "admin": _flag(item.get("admin", False)),
        })
    groups: list[dict[str, Any]] = []
    gids: set[str] = set()
    for item in raw.get("groups") or []:
        if not isinstance(item, dict):
            continue
        gid = _clean(item.get("id"), 20)
        if not gid and not _clean(item.get("name"), 1):
            continue
        if not _QQ.fullmatch(gid):
            if strict:
                raise SocialError(f"群号「{gid or '空'}」不对，应是 5~12 位数字")
            continue
        if gid in gids:
            if strict:
                raise SocialError(f"群号 {gid} 重复了")
            continue
        gids.add(gid)
        mode = _clean(item.get("mode"), 10)
        if mode not in MODES:
            mode = "at_only"
        groups.append({
            "id": gid, "name": _clean(item.get("name"), 30), "mode": mode,
            "chance": _number(item.get("chance", 0.7), 0.7, 0.0, 1.0, f"群 {gid} 的接话概率", strict),
            "cooldown": int(_number(item.get("cooldown", 6), 6, 0, 3600, f"群 {gid} 的冷却秒数", strict)),
            "proactive": _flag(item.get("proactive", False)),
            "weight": _number(item.get("weight", 1), 1.0, 0.0, 1000.0, f"群 {gid} 的主动权重", strict),
        })
    blocked: list[dict[str, str]] = []
    blocked_ids: set[str] = set()
    for item in raw.get("blocked") or []:
        if not isinstance(item, dict):
            continue
        qq = _clean(item.get("qq"), 20)
        if not qq and not _clean(item.get("note"), 1):
            continue
        if not _QQ.fullmatch(qq):
            if strict:
                raise SocialError(f"屏蔽名单里的 QQ 号「{qq or '空'}」不对，应是 5~12 位数字")
            continue
        if qq in blocked_ids:
            continue
        blocked_ids.add(qq)
        blocked.append({"qq": qq, "note": _clean(item.get("note"), 60)})
    return {
        "version": 2,
        "members": members,
        "groups": groups,
        "blocked": blocked,
        "restrict_groups": _flag(raw.get("restrict_groups", False)),
        "default_mode": raw.get("default_mode") if raw.get("default_mode") in MODES else "at_only",
        "family_note": str(raw.get("family_note") or "").replace("\r", "").strip(),
        "learned_imported": _flag(raw.get("learned_imported", False)),
    }


def seed_from_config(cfg: Config) -> dict[str, Any]:
    """首次使用：把 .env 里的家人、群、主人 QQ 变成初始配置。"""
    owners = tuple(getattr(cfg, "owner_ids", ()) or ())
    members: list[dict[str, Any]] = []
    for qq, role in (getattr(cfg, "family", None) or {}).items():
        members.append({"qq": str(qq), "role": role, "dm": True, "proactive": True,
                        "weight": 1.0, "admin": str(qq) in owners})
    known = {m["qq"] for m in members}
    for qq in owners:
        if qq not in known:
            members.append({"qq": qq, "role": "", "dm": True, "proactive": True,
                            "weight": 1.0, "admin": True})
    allow = tuple(getattr(cfg, "group_allow_ids", ()) or ())
    reply_all = tuple(getattr(cfg, "group_reply_all_ids", ()) or ())
    require_at = bool(getattr(cfg, "group_require_at", True))
    # 免 @ 是白名单内的回复策略，不能借此放行额外群号。
    ids = list(dict.fromkeys(allow or reply_all))
    chance = float(getattr(cfg, "group_proactive_chance", 0.4))
    privates = sum(1 for m in members if m["proactive"])
    group_weight = 1.0
    if 0 < chance < 1 and privates and ids:
        group_weight = round(chance / (1 - chance) * privates / len(ids), 2) or 0.01
    elif chance >= 1 and ids and cfg.group_enabled and cfg.onebot_group_reply:
        for member in members:
            member["proactive"] = False
    groups = []
    for gid in ids:
        free = gid in reply_all or not require_at
        groups.append({
            "id": gid, "name": "", "mode": "free" if free else "at_only",
            "chance": float(getattr(cfg, "group_reply_chance", 0.7)) if gid in reply_all else 1.0,
            "cooldown": int(getattr(cfg, "group_cooldown", 6)) if gid in reply_all else 0,
            "proactive": chance > 0, "weight": group_weight,
        })
    return normalize({
        "members": members, "groups": groups, "blocked": [],
        "family_note": read_text(cfg.family_file),
        "restrict_groups": bool(allow),
        "default_mode": "at_only" if require_at else "free",
    })


class SocialConfig:
    """运行时社交配置中心：读（带 2 秒缓存）、写（立即生效）、查询。"""

    def __init__(self, cfg: Config, store: Any) -> None:
        self.cfg = cfg
        self.store = store
        self._lock = threading.RLock()
        self._data: dict[str, Any] | None = None
        self._loaded_at = 0.0
        self._customized = False
        self._fingerprint_seen: tuple = ()
        # 适配器注入：目前已观察到的群号（供面板「发现的群」一键加入）
        self.discovered: Callable[[], list[str]] | None = None

    # ---------------- 读写 ----------------
    def _fingerprint(self) -> tuple:
        c = self.cfg
        return (tuple((getattr(c, "family", None) or {}).items()), tuple(getattr(c, "owner_ids", ()) or ()),
                tuple(getattr(c, "group_allow_ids", ()) or ()), tuple(getattr(c, "group_reply_all_ids", ()) or ()),
                getattr(c, "group_require_at", True), getattr(c, "group_reply_chance", 0.7),
                getattr(c, "group_cooldown", 6), getattr(c, "group_proactive_chance", 0.4), c.family_file)

    def data(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            fingerprint = self._fingerprint()
            if (self._data is not None and now - self._loaded_at < CACHE_SECONDS
                    and fingerprint == self._fingerprint_seen):
                return self._data
        # 业务事务中也会查权限。缓存未命中和面板写入时统一先拿存储锁，避免相互等待。
        with (self.store._lock if self.store is not None else nullcontext()), self._lock:
            # 读取失败不能当成未配置，否则会悄悄放行已屏蔽账号、恢复已撤销的权限。
            raw = self.store.state_value(STATE_KEY) if self.store is not None else ""
            if raw:
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise SocialError("社交配置无法读取")
                data = normalize(parsed)
                # 旧面板只保存了补充说明。首次升级合并文件内容，之后以面板为准。
                if parsed.get("version", 1) == 1:
                    parts = (read_text(self.cfg.family_file), data["family_note"])
                    data["family_note"] = "\n\n".join(part for part in parts if part)
            else:
                data = seed_from_config(self.cfg)
            self._data = data
            self._customized = bool(raw)
            self._fingerprint_seen = fingerprint
            self._loaded_at = now
            return self._data

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self.data())

    def is_customized(self) -> bool:
        self.data()
        return self._customized

    def save(self, raw: Any) -> dict[str, Any]:
        """严格校验后持久化。保存后下一条消息即生效。"""
        data = normalize(raw, strict=True)
        data["learned_imported"] = True
        with self.store._lock, self._lock:
            self.store.set_state({STATE_KEY: json.dumps(data, ensure_ascii=False)})
            self._data = data
            self._customized = True
            self._fingerprint_seen = self._fingerprint()
            self._loaded_at = time.monotonic()
        return copy.deepcopy(data)

    def reset(self) -> None:
        with self.store.atomic(), self._lock:
            self.store.db.execute("DELETE FROM state WHERE key=?", (STATE_KEY,))
            self._data = None

    def import_learned_groups(self, group_ids: list[str]) -> None:
        """一次性把适配器历史上见过的群并进主动目标池，保证升级后主动群聊不丢。"""
        data = self.snapshot()
        if data["learned_imported"] or data["restrict_groups"] or self.store is None:
            return
        known = {g["id"] for g in data["groups"]}
        chance = float(getattr(self.cfg, "group_proactive_chance", 0.4))
        added = False
        for gid in group_ids:
            gid = str(gid)
            if _QQ.fullmatch(gid) and gid not in known:
                known.add(gid)
                data["groups"].append({"id": gid, "name": "", "mode": data["default_mode"], "chance": 1.0,
                                       "cooldown": 0, "proactive": chance > 0, "weight": 1.0})
                added = True
        if not added:
            return
        with self.store.atomic():
            if not self.store.state_value(STATE_KEY):
                self.save(data)

    # ---------------- 家人 ----------------
    def members(self) -> list[dict[str, Any]]:
        return self.data()["members"]

    def member(self, qq: Any) -> dict[str, Any] | None:
        qq = str(qq or "")
        return next((m for m in self.members() if m["qq"] == qq), None)

    def family_map(self) -> dict[str, str]:
        """QQ 号 -> 称呼（只含有称呼的成员）。"""
        return {m["qq"]: m["role"] for m in self.members() if m["role"]}

    def role_of(self, qq: Any) -> str:
        member = self.member(qq)
        return member["role"] if member else ""

    def note_of(self, qq: Any) -> str:
        member = self.member(qq)
        return member["note"] if member else ""

    def dm_allowed(self, qq: Any) -> bool:
        qq = str(qq or "")
        if self.is_blocked(qq):
            return False
        members = self.members()
        if members or self.is_customized():
            member = self.member(qq)
            return bool(member and member["dm"])
        owners = tuple(getattr(self.cfg, "owner_ids", ()) or ())
        return not owners or qq in owners

    def is_admin(self, qq: Any) -> bool:
        return str(qq or "") in self.owner_qqs()

    def owner_qqs(self) -> tuple[str, ...]:
        if self.members() or self.is_customized():
            return tuple(m["qq"] for m in self.members() if m["admin"] and not self.is_blocked(m["qq"]))
        return tuple(getattr(self.cfg, "owner_ids", ()) or ())

    def primary_owner(self) -> str:
        owners = self.owner_qqs()
        return owners[0] if owners else ""

    # ---------------- 屏蔽 ----------------
    def is_blocked(self, qq: Any) -> bool:
        qq = str(qq or "")
        return bool(qq) and any(b["qq"] == qq for b in self.data()["blocked"])

    # ---------------- 群 ----------------
    def group(self, gid: Any) -> dict[str, Any] | None:
        gid = str(gid or "")
        return next((g for g in self.data()["groups"] if g["id"] == gid), None)

    def group_policy(self, gid: Any) -> dict[str, Any]:
        """返回 {allowed, mode, chance, cooldown, name}。"""
        data = self.data()
        group = self.group(gid)
        if group is None:
            if data["restrict_groups"]:
                return {"allowed": False, "mode": "silent", "chance": 0.0, "cooldown": 0, "name": ""}
            return {"allowed": True, "mode": data["default_mode"], "chance": 1.0, "cooldown": 0, "name": ""}
        return {"allowed": True, "mode": group["mode"], "chance": group["chance"],
                "cooldown": group["cooldown"], "name": group["name"]}

    # ---------------- 展示名 ----------------
    def conv_label(self, conv: str) -> str | None:
        match = _CONV_PEER.fullmatch(conv or "")
        if not match:
            return None
        scene, peer = match.groups()
        if scene == "private":
            return f"私聊·{self.role_of(peer) or peer}"
        group = self.group(peer)
        return f"群·{group['name']}" if group and group["name"] else f"群 {peer}"

    # ---------------- 主动搭话目标池 ----------------
    def proactive_targets(self, route: str) -> list[Target]:
        out: list[Target] = []
        data = self.data()
        blocked = {b["qq"] for b in data["blocked"]}
        for m in data["members"]:
            if m["proactive"] and m["dm"] and m["weight"] > 0 and m["qq"] not in blocked:
                try:
                    conv = chat_key(route, "private", m["qq"])
                except ValueError:
                    continue
                out.append(Target(conv, "private", m["qq"], m["role"] or m["qq"], m["role"], m["note"], m["weight"]))
        if getattr(self.cfg, "group_enabled", True) and getattr(self.cfg, "onebot_group_reply", True):
            for g in data["groups"]:
                if g["proactive"] and g["mode"] != "silent" and g["weight"] > 0:
                    try:
                        conv = chat_key(route, "group", g["id"])
                    except ValueError:
                        continue
                    out.append(Target(conv, "group", g["id"], g["name"] or f"群{g['id']}", "", "", g["weight"]))
        return out

    @staticmethod
    def percentages(targets: list[Target]) -> list[float]:
        total = sum(t.weight for t in targets)
        return [round(t.weight * 100 / total, 1) if total else 0.0 for t in targets]

    def pick_target(self, route: str, *, penalized: dict[str, float] | None = None,
                    rng: Callable[[], float] | None = None) -> Target | None:
        """按权重抽一个主动目标。penalized：conv -> 权重倍率（未回冷却期的会话降权）。"""
        import random
        targets = self.proactive_targets(route)
        if not targets:
            return None
        penalized = penalized or {}
        weights = [t.weight * max(0.0, penalized.get(t.conv, 1.0)) for t in targets]
        total = sum(weights)
        if total <= 0:
            return None
        point = (rng() if rng else random.random()) * total
        for target, weight in zip(targets, weights):
            point -= weight
            if point < 0:
                return target
        return targets[-1]
