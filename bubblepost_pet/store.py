"""SQLite 持久化：状态、记忆、日记、收藏、对话历史、用量统计。

v0.2 起两件事变了：
1. 记忆和历史都带会话归属（`conv` / `scope`），群聊和私聊不再共用一份上下文。
   - self      ：鱼自己的生活（自己玩、研究、表情包），任何场合都能提
   - journal   ：日记，只进 diary 表，聊天时不召回
   - private:X ：私聊 X 的对话
   - group:X   ：群 X 的对话
   - legacy    ：升级前的老数据，归属不明，默认不召回
2. 每次模型调用都落一条 usage（token/费用/Go 额度），每条消息落一条 event，
   于是「今天说了几句、花了多少 token」随时查得到。
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS qq_login_credential (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    state    TEXT NOT NULL,
    envelope BLOB
);
CREATE TABLE IF NOT EXISTS memory (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     REAL NOT NULL,
    kind   TEXT NOT NULL,
    text   TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 1.0,
    scope  TEXT NOT NULL DEFAULT 'self',
    conv   TEXT NOT NULL DEFAULT 'self'
);
CREATE TABLE IF NOT EXISTS diary (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts    REAL NOT NULL,
    text  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_compression_draft (
    id          TEXT PRIMARY KEY,
    status      TEXT NOT NULL,
    model       TEXT NOT NULL,
    expires_at  REAL NOT NULL,
    context     TEXT NOT NULL,
    groups_json TEXT NOT NULL,
    error       TEXT NOT NULL DEFAULT '',
    removed     INTEGER NOT NULL DEFAULT 0,
    inserted    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS collect (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts    REAL NOT NULL,
    name  TEXT NOT NULL,
    note  TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS history (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts    REAL NOT NULL,
    role  TEXT NOT NULL,
    text  TEXT NOT NULL,
    conv  TEXT NOT NULL DEFAULT 'legacy'
);
CREATE TABLE IF NOT EXISTS usage (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                REAL NOT NULL,
    day               TEXT NOT NULL,
    purpose           TEXT NOT NULL DEFAULT '',
    conv              TEXT NOT NULL DEFAULT '',
    scene             TEXT NOT NULL DEFAULT '',
    model             TEXT NOT NULL DEFAULT '',
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens      INTEGER NOT NULL DEFAULT 0,
    cached_tokens     INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens  INTEGER NOT NULL DEFAULT 0,
    cost              REAL NOT NULL DEFAULT 0,
    allowance         REAL NOT NULL DEFAULT 0,
    billing_source    TEXT NOT NULL DEFAULT '',
    ok                INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS event (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     REAL NOT NULL,
    day    TEXT NOT NULL,
    kind   TEXT NOT NULL,
    conv   TEXT NOT NULL DEFAULT '',
    scene  TEXT NOT NULL DEFAULT '',
    chars  INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS quota_cache (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    ts    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS content_item (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_url TEXT NOT NULL UNIQUE,
    platform      TEXT NOT NULL DEFAULT 'web',
    title         TEXT NOT NULL DEFAULT '',
    author        TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'queued',
    content_kind  TEXT NOT NULL DEFAULT '',
    text          TEXT NOT NULL DEFAULT '',
    summary       TEXT NOT NULL DEFAULT '',
    reflection    TEXT NOT NULL DEFAULT '',
    topics_json   TEXT NOT NULL DEFAULT '[]',
    content_hash  TEXT NOT NULL DEFAULT '',
    generation    INTEGER NOT NULL DEFAULT 0,
    attempts      INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL DEFAULT 0,
    last_error    TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    fetched_at    REAL NOT NULL DEFAULT 0,
    summarized_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS content_chunk (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id  INTEGER NOT NULL,
    seq      INTEGER NOT NULL,
    text     TEXT NOT NULL,
    start_ms INTEGER NOT NULL DEFAULT 0,
    end_ms   INTEGER NOT NULL DEFAULT 0,
    UNIQUE(item_id, seq)
);
CREATE TABLE IF NOT EXISTS content_binding (
    item_id            INTEGER NOT NULL,
    conv               TEXT NOT NULL,
    origin             TEXT NOT NULL DEFAULT 'user',
    request_text       TEXT NOT NULL DEFAULT '',
    request_generation INTEGER NOT NULL DEFAULT 0,
    requested_at       REAL NOT NULL,
    last_referenced_at REAL NOT NULL DEFAULT 0,
    notify_status      TEXT NOT NULL DEFAULT 'none',
    notify_attempts    INTEGER NOT NULL DEFAULT 0,
    next_notify_at     REAL NOT NULL DEFAULT 0,
    last_error         TEXT NOT NULL DEFAULT '',
    is_current         INTEGER NOT NULL DEFAULT 1,
    last_reported_at   REAL NOT NULL DEFAULT 0,
    notes_saved        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(item_id, conv)
);
CREATE TABLE IF NOT EXISTS content_report (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kind          TEXT NOT NULL,
    period        TEXT NOT NULL,
    conv          TEXT NOT NULL DEFAULT 'self',
    item_ids_json TEXT NOT NULL DEFAULT '[]',
    text          TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'pending',
    attempts      INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL DEFAULT 0,
    created_at    REAL NOT NULL,
    sent_at       REAL NOT NULL DEFAULT 0,
    last_error    TEXT NOT NULL DEFAULT '',
    UNIQUE(kind, period, conv)
);
CREATE TABLE IF NOT EXISTS content_auth_account (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    provider           TEXT NOT NULL UNIQUE,
    platform           TEXT NOT NULL DEFAULT 'web',
    domain_scope       TEXT NOT NULL,
    auth_method        TEXT NOT NULL DEFAULT 'browser',
    status             TEXT NOT NULL DEFAULT 'unauthorized',
    credential_id      TEXT NOT NULL DEFAULT '',
    created_at         REAL NOT NULL,
    updated_at         REAL NOT NULL,
    last_authorized_at REAL NOT NULL DEFAULT 0,
    last_verified_at   REAL NOT NULL DEFAULT 0,
    expires_at         REAL NOT NULL DEFAULT 0,
    last_error         TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS content_auth_session (
    id         TEXT PRIMARY KEY,
    account_id INTEGER NOT NULL,
    provider   TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending',
    auth_url   TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    last_error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_content_auth_session_account ON content_auth_session(account_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_content_auth_session_status ON content_auth_session(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_content_item_status ON content_item(status, next_retry_at, id);
CREATE INDEX IF NOT EXISTS idx_content_item_created ON content_item(created_at, id);
CREATE INDEX IF NOT EXISTS idx_content_chunk_item ON content_chunk(item_id, seq);
CREATE INDEX IF NOT EXISTS idx_content_binding_conv ON content_binding(conv, is_current, last_referenced_at);
CREATE INDEX IF NOT EXISTS idx_content_binding_notify ON content_binding(notify_status, next_notify_at);
CREATE INDEX IF NOT EXISTS idx_content_report_status ON content_report(kind, status, created_at);
CREATE INDEX IF NOT EXISTS idx_memory_ts ON memory(ts);
CREATE INDEX IF NOT EXISTS idx_history_ts ON history(ts);
CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage(ts);
CREATE INDEX IF NOT EXISTS idx_usage_day ON usage(day);
CREATE INDEX IF NOT EXISTS idx_event_ts ON event(ts);
CREATE INDEX IF NOT EXISTS idx_event_day ON event(day);
"""

DEFAULT_STATE: dict[str, float | str] = {
    "hunger": 65.0,        # 0 饿扁了 / 100 撑
    "energy": 80.0,        # 0 困死 / 100 满电
    "mood": 72.0,          # 心情
    "bond": 5.0,           # 亲密度
    "xp": 0.0,             # 经验
    "stage": 1.0,          # 1 鱼苗 2 小鱼 3 肥鱼 4 大肥鱼
    "last_tick": 0.0,
    "last_user_msg": 0.0,
    "last_proactive": 0.0,
    "proactive_today": 0.0,
    "proactive_day": "",
    "ignored_streak": 0.0,
    "stickers_sent": 0.0,
    "awake": 1.0,
}

STAGE_NAMES = {1: "鱼苗", 2: "小鱼", 3: "肥鱼", 4: "大肥鱼"}
STAGE_XP = {1: 0, 2: 120, 3: 450, 4: 1200}

MEMORY_SCOPES = ("self", "journal", "private", "group", "legacy")

_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]")


def _tokens(text: str) -> list[str]:
    if not text:
        return []
    raw = _TOKEN_RE.findall(text.lower())
    grams = list(raw)
    for i in range(len(raw) - 1):
        grams.append(raw[i] + raw[i + 1])
    return grams


def day_start(ts: float | None = None) -> float:
    t = time.localtime(ts if ts is not None else time.time())
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def month_start(ts: float | None = None) -> float:
    t = time.localtime(ts if ts is not None else time.time())
    return time.mktime((t.tm_year, t.tm_mon, 1, 0, 0, 0, 0, 0, -1))


def day_key(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts if ts is not None else time.time()))


def scope_of(conv: str) -> str:
    """'private:123' -> 'private'；'self'/'journal'/'legacy' 原样返回。"""
    c = (conv or "").strip()
    if not c:
        return "self"
    head = c.split(":", 1)[0]
    return head if head in MEMORY_SCOPES else "self"


class Store:
    def __init__(
        self,
        path: str,
        *,
        isolation: bool = True,
        legacy_recall: bool = False,
        history_keep: int = 200,
    ) -> None:
        self.path = path
        self.isolation = bool(isolation)
        self.legacy_recall = bool(legacy_recall)
        self.history_keep = max(20, int(history_keep))
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self._lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript(SCHEMA)
            self._migrate()
            self.db.commit()
        self._seed()

    # ---------- 迁移 ----------
    def _migrate(self) -> None:
        """老库补列 + 给历史数据标归属。可重复执行。"""
        mem_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(memory)")}
        if "scope" not in mem_cols:
            self.db.execute("ALTER TABLE memory ADD COLUMN scope TEXT NOT NULL DEFAULT ''")
        if "conv" not in mem_cols:
            self.db.execute("ALTER TABLE memory ADD COLUMN conv TEXT NOT NULL DEFAULT ''")
        his_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(history)")}
        if "conv" not in his_cols:
            self.db.execute("ALTER TABLE history ADD COLUMN conv TEXT NOT NULL DEFAULT ''")
        binding_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(content_binding)")}
        if binding_cols and "request_text" not in binding_cols:
            self.db.execute("ALTER TABLE content_binding ADD COLUMN request_text TEXT NOT NULL DEFAULT ''")
        if binding_cols and "request_generation" not in binding_cols:
            self.db.execute("ALTER TABLE content_binding ADD COLUMN request_generation INTEGER NOT NULL DEFAULT 0")
        item_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(content_item)")}
        if item_cols and "generation" not in item_cols:
            self.db.execute("ALTER TABLE content_item ADD COLUMN generation INTEGER NOT NULL DEFAULT 0")
        report_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(content_report)")}
        if report_cols and "attempts" not in report_cols:
            self.db.execute("ALTER TABLE content_report ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        if report_cols and "next_retry_at" not in report_cols:
            self.db.execute("ALTER TABLE content_report ADD COLUMN next_retry_at REAL NOT NULL DEFAULT 0")
        auth_account_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(content_auth_account)")}
        for name, definition in (
            ("platform", "TEXT NOT NULL DEFAULT 'web'"),
            ("last_authorized_at", "REAL NOT NULL DEFAULT 0"),
            ("last_verified_at", "REAL NOT NULL DEFAULT 0"),
        ):
            if auth_account_cols and name not in auth_account_cols:
                self.db.execute(f"ALTER TABLE content_auth_account ADD COLUMN {name} {definition}")
        auth_session_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(content_auth_session)")}
        if auth_session_cols and "auth_url" not in auth_session_cols:
            self.db.execute("ALTER TABLE content_auth_session ADD COLUMN auth_url TEXT NOT NULL DEFAULT ''")

        # 自己的生活类记忆是安全的，可以在任何场合提
        self.db.execute(
            "UPDATE memory SET scope='self', conv='self' "
            "WHERE scope='' AND kind IN ('play','study','sticker')"
        )
        # 日记只留在日记本里，不进聊天召回
        self.db.execute(
            "UPDATE memory SET scope='journal', conv='journal' "
            "WHERE scope='' AND kind='diary'"
        )
        # 其余（chat / say）归属不明，一律隔离
        self.db.execute(
            "UPDATE memory SET scope='legacy', conv='legacy' WHERE scope=''"
        )
        self.db.execute("UPDATE memory SET conv=scope WHERE conv='' AND scope IN ('self','journal','legacy')")
        self.db.execute("UPDATE history SET conv='legacy' WHERE conv=''")
        # 新列的索引必须等 ALTER TABLE 之后再建，老库才升得上来
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_memory_scope ON memory(scope, conv, ts)"
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_history_conv ON history(conv, id)"
        )

    def _seed(self) -> None:
        with self._lock:
            for k, v in DEFAULT_STATE.items():
                self.db.execute(
                    "INSERT OR IGNORE INTO state(key, value) VALUES(?, ?)", (k, str(v))
                )
            self.db.commit()

    # ---------- 状态 ----------
    def state(self) -> dict[str, Any]:
        with self._lock:
            rows = self.db.execute("SELECT key, value FROM state").fetchall()
        out: dict[str, Any] = {}
        for r in rows:
            v = r["value"]
            if isinstance(v, str) and re.fullmatch(r"-?\d+(\.\d+)?", v):
                out[r["key"]] = float(v)
            else:
                out[r["key"]] = v
        return out

    def set_state(self, updates: dict[str, Any]) -> None:
        with self._lock:
            self.db.executemany(
                "INSERT INTO state(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [(k, str(v)) for k, v in updates.items()],
            )
            self.db.commit()

    # ---------- 记忆 ----------
    def add_memory(self, kind: str, text: str, weight: float = 1.0, conv: str = "self") -> None:
        conv = (conv or "self").strip() or "self"
        scope = scope_of(conv)
        if conv in ("self", "journal", "legacy"):
            scope = conv
        with self._lock:
            self.db.execute(
                "INSERT INTO memory(ts, kind, text, weight, scope, conv) VALUES(?,?,?,?,?,?)",
                (time.time(), kind, text[:2000], weight, scope, conv),
            )
            self.db.commit()

    def recall(self, query: str, limit: int = 6, conv: str = "") -> list[str]:
        return [text for _ts, text in self._recall(query, limit, conv)]

    def recall_timed(self, query: str, limit: int = 6, conv: str = "") -> list[tuple[float, str]]:
        """供聊天提示词使用：保留记忆时间，选中后按发生先后排列。"""
        return self._recall(query, limit, conv)

    def _recall(self, query: str, limit: int, conv: str) -> list[tuple[float, str]]:
        """关键词 + 二元组重合度 + 时间衰减排序。

        只召回「自己的生活」+「当前会话」；legacy 默认不召回。
        隔离关掉时才退回老行为（全库召回）。
        """
        if limit <= 0:
            return []
        conv = (conv or "").strip()
        q = set(_tokens(query))
        params: list[Any] = []
        if not self.isolation:
            where = "1=1"
        else:
            conds = ["scope='self'"]
            if conv:
                conds.append("conv=?")
                params.append(conv)
            if self.legacy_recall:
                conds.append("scope='legacy'")
            where = "(" + " OR ".join(conds) + ")"
        with self._lock:
            rows = self.db.execute(
                f"SELECT ts, text, weight FROM memory WHERE {where} "
                "ORDER BY ts DESC LIMIT 400",
                params,
            ).fetchall()
        now = time.time()
        scored: list[tuple[float, float, str]] = []
        for r in rows:
            t = set(_tokens(r["text"]))
            overlap = len(q & t)
            age_days = max(0.0, (now - r["ts"]) / 86400.0)
            recency = 1.0 / (1.0 + age_days * 0.35)
            score = overlap * 1.2 + recency * float(r["weight"])
            scored.append((score, float(r["ts"]), r["text"]))
        scored.sort(key=lambda x: x[0], reverse=True)
        selected = scored[:limit]
        selected.sort(key=lambda x: x[1])
        return [(ts, text) for _score, ts, text in selected]

    def memory_count(self, scope: str | None = None, conv: str | None = None) -> int:
        sql = "SELECT COUNT(*) c FROM memory"
        where, params = [], []
        if scope:
            where.append("scope=?")
            params.append(scope)
        if conv:
            where.append("conv=?")
            params.append(conv)
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._lock:
            return int(self.db.execute(sql, params).fetchone()["c"])

    def memory_scopes(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT scope, conv, COUNT(*) n, MAX(ts) last FROM memory "
                "GROUP BY scope, conv ORDER BY n DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_memory(self, memory_id: int) -> bool:
        with self._lock:
            cur = self.db.execute("DELETE FROM memory WHERE id=?", (memory_id,))
            self.db.commit()
            return cur.rowcount > 0

    def recent_memories(self, limit: int = 10, scope: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT ts, kind, scope, conv, text FROM memory"
        params: list[Any] = []
        if scope:
            sql += " WHERE scope=?"
            params.append(scope)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, limit))
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # ---------- 日记 / 收藏 ----------
    def add_diary(self, text: str) -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO diary(ts, text) VALUES(?,?)", (time.time(), text[:4000])
            )
            self.db.commit()

    def recent_diary(self, limit: int = 5) -> list[str]:
        with self._lock:
            rows = self.db.execute(
                "SELECT ts, text FROM diary ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
        return [r["text"] for r in rows]

    def add_collect(self, name: str, note: str = "") -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO collect(ts, name, note) VALUES(?,?,?)",
                (time.time(), name[:120], note[:400]),
            )
            self.db.commit()

    def collect_list(self, limit: int = 20) -> list[str]:
        with self._lock:
            rows = self.db.execute(
                "SELECT name FROM collect ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
        return [r["name"] for r in rows]

    # ---------- 对话历史 ----------
    def add_history(
        self, role: str, text: str, conv: str = "legacy", ts: float | None = None
    ) -> None:
        conv = (conv or "legacy").strip() or "legacy"
        with self._lock:
            self.db.execute(
                "INSERT INTO history(ts, role, text, conv) VALUES(?,?,?,?)",
                (time.time() if ts is None else float(ts), role, text[:4000], conv),
            )
            self.db.execute(
                "DELETE FROM history WHERE conv=? AND id NOT IN "
                "(SELECT id FROM history WHERE conv=? ORDER BY id DESC LIMIT ?)",
                (conv, conv, self.history_keep),
            )
            self.db.commit()

    def history(self, turns: int = 12, conv: str = "") -> list[dict[str, Any]]:
        conv = (conv or "").strip()
        if not conv:
            return []
        n = max(1, turns) * 2
        with self._lock:
            if self.isolation:
                rows = self.db.execute(
                    "SELECT role, text, ts FROM history WHERE conv=? ORDER BY id DESC LIMIT ?",
                    (conv, n),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT role, text, ts FROM history ORDER BY id DESC LIMIT ?", (n,)
                ).fetchall()
        return [
            {"role": r["role"], "content": r["text"], "ts": float(r["ts"])}
            for r in reversed(rows)
        ]

    def history_count(self, conv: str | None = None) -> int:
        sql = "SELECT COUNT(*) c FROM history"
        params: list[Any] = []
        if conv:
            sql += " WHERE conv=?"
            params.append(conv)
        with self._lock:
            return int(self.db.execute(sql, params).fetchone()["c"])

    # ---------- 用量统计 ----------
    def record_usage(
        self,
        usage: dict[str, Any],
        *,
        purpose: str = "",
        conv: str = "",
        scene: str = "",
    ) -> None:
        now = time.time()
        with self._lock:
            self.db.execute(
                "INSERT INTO usage(ts, day, purpose, conv, scene, model, prompt_tokens, "
                "completion_tokens, total_tokens, cached_tokens, reasoning_tokens, cost, "
                "allowance, billing_source, ok) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    now,
                    day_key(now),
                    (purpose or "")[:32],
                    (conv or "")[:64],
                    (scene or "")[:16],
                    str(usage.get("model") or "")[:64],
                    int(usage.get("prompt_tokens") or 0),
                    int(usage.get("completion_tokens") or 0),
                    int(usage.get("total_tokens") or 0),
                    int(usage.get("cached_tokens") or 0),
                    int(usage.get("reasoning_tokens") or 0),
                    float(usage.get("cost") or 0.0),
                    float(usage.get("allowance") or 0.0),
                    str(usage.get("billing_source") or "")[:16],
                    1 if usage.get("ok", True) else 0,
                ),
            )
            self.db.commit()

    def record_event(
        self,
        kind: str,
        *,
        conv: str = "",
        scene: str = "",
        chars: int = 0,
        detail: str = "",
        ts: float | None = None,
    ) -> None:
        now = float(ts or time.time())
        with self._lock:
            self.db.execute(
                "INSERT INTO event(ts, day, kind, conv, scene, chars, detail) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    now,
                    day_key(now),
                    (kind or "")[:24],
                    (conv or "")[:64],
                    (scene or "")[:16],
                    int(chars),
                    (detail or "")[:200],
                ),
            )
            self.db.commit()

    def event_summary(self, since: float) -> dict[str, Any]:
        with self._lock:
            rows = self.db.execute(
                "SELECT kind, COUNT(*) n, COALESCE(SUM(chars),0) chars FROM event "
                "WHERE ts >= ? GROUP BY kind",
                (since,),
            ).fetchall()
        out = {
            "in": 0, "out": 0, "sticker": 0, "action": 0, "error": 0,
            "total": 0, "chars_in": 0, "chars_out": 0,
        }
        mapping = {"msg_in": "in", "msg_out": "out", "sticker": "sticker",
                   "action": "action", "error": "error"}
        for r in rows:
            n = int(r["n"])
            out["total"] += n
            key = mapping.get(r["kind"])
            if key:
                out[key] += n
                if r["kind"] == "msg_in":
                    out["chars_in"] += int(r["chars"])
                elif r["kind"] == "msg_out":
                    out["chars_out"] += int(r["chars"])
        return out

    def usage_summary(self, since: float) -> dict[str, Any]:
        with self._lock:
            row = self.db.execute(
                "SELECT COUNT(*) calls, "
                "COALESCE(SUM(prompt_tokens),0) prompt_tokens, "
                "COALESCE(SUM(completion_tokens),0) completion_tokens, "
                "COALESCE(SUM(total_tokens),0) total_tokens, "
                "COALESCE(SUM(cached_tokens),0) cached_tokens, "
                "COALESCE(SUM(reasoning_tokens),0) reasoning_tokens, "
                "COALESCE(SUM(cost),0) cost, "
                "COALESCE(SUM(allowance),0) allowance "
                "FROM usage WHERE ts >= ?",
                (since,),
            ).fetchone()
        return {
            "calls": int(row["calls"]),
            "prompt_tokens": int(row["prompt_tokens"]),
            "completion_tokens": int(row["completion_tokens"]),
            "total_tokens": int(row["total_tokens"]),
            "cached_tokens": int(row["cached_tokens"]),
            "reasoning_tokens": int(row["reasoning_tokens"]),
            "cost": float(row["cost"]),
            "allowance": float(row["allowance"]),
        }

    def usage_by_conv(self, since: float, limit: int = 12) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT conv, COUNT(*) calls, COALESCE(SUM(total_tokens),0) tokens, "
                "COALESCE(SUM(allowance),0) allowance FROM usage WHERE ts >= ? "
                "GROUP BY conv ORDER BY calls DESC LIMIT ?",
                (since, max(1, limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def usage_by_purpose(self, since: float, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT purpose, COUNT(*) calls, COALESCE(SUM(total_tokens),0) tokens, "
                "COALESCE(SUM(allowance),0) allowance FROM usage WHERE ts >= ? "
                "GROUP BY purpose ORDER BY calls DESC LIMIT ?",
                (since, max(1, limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def hourly_events(self, since: float, until: float | None = None) -> list[dict[str, int]]:
        until = float(until or time.time())
        with self._lock:
            rows = self.db.execute(
                "SELECT CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INTEGER) AS h, "
                "SUM(CASE WHEN kind='msg_in' THEN 1 ELSE 0 END) AS in_n, "
                "SUM(CASE WHEN kind='msg_out' THEN 1 ELSE 0 END) AS out_n "
                "FROM event WHERE ts >= ? AND ts <= ? GROUP BY h",
                (since, until),
            ).fetchall()
        buckets = [{"hour": h, "in": 0, "out": 0} for h in range(24)]
        for r in rows:
            h = int(r["h"])
            if 0 <= h < 24:
                buckets[h]["in"] = int(r["in_n"] or 0)
                buckets[h]["out"] = int(r["out_n"] or 0)
        return buckets

    def recent_usage(self, limit: int = 8) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT ts, purpose, conv, model, total_tokens, allowance, billing_source "
                "FROM usage ORDER BY id DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def oldest_usage_ts(self, since: float) -> float | None:
        with self._lock:
            row = self.db.execute(
                "SELECT MIN(ts) t FROM usage WHERE ts >= ?", (since,)
            ).fetchone()
        return float(row["t"]) if row and row["t"] is not None else None

    def overview(self, now: float | None = None) -> dict[str, Any]:
        """一次查询所有窗口，给 --stats / /stats 用。"""
        now = float(now or time.time())
        today0 = day_start(now)
        month0 = month_start(now)
        windows = [
            ("5h", now - 5 * 3600),
            ("today", today0),
            ("7d", now - 7 * 86400),
            ("month", month0),
            ("30d", now - 30 * 86400),
            ("all", 0.0),
        ]
        out: dict[str, Any] = {
            "now": now,
            "windows": {},
            "by_conv": self.usage_by_conv(today0),
            "hours": self.hourly_events(today0, now),
            "purposes": self.usage_by_purpose(now - 7 * 86400),
            "recent": self.recent_usage(6),
        }
        for key, since in windows:
            out["windows"][key] = {
                "since": since,
                "events": self.event_summary(since),
                "usage": self.usage_summary(since),
            }
        return out

    def usage_windows(self, now: float | None = None) -> dict[str, dict[str, Any]]:
        """额度用：5小时 / 7天 / 自然月 / 30天 的 allowance 合计。"""
        now = float(now or time.time())
        spans = {
            "5h": now - 5 * 3600,
            "week": now - 7 * 86400,
            "month": month_start(now),
            "30d": now - 30 * 86400,
        }
        out: dict[str, dict[str, Any]] = {}
        for key, since in spans.items():
            u = self.usage_summary(since)
            out[key] = {
                "since": since,
                "allowance": u["allowance"],
                "cost": u["cost"],
                "tokens": u["total_tokens"],
                "calls": u["calls"],
                "oldest": self.oldest_usage_ts(since),
            }
        return out

    def prune(self, retention_days: int = 180) -> dict[str, int]:
        """只清统计，不动日记/记忆/收藏 —— 那些是它的一生。"""
        cutoff = time.time() - max(7, retention_days) * 86400
        with self._lock:
            u = self.db.execute("DELETE FROM usage WHERE ts < ?", (cutoff,)).rowcount
            e = self.db.execute("DELETE FROM event WHERE ts < ?", (cutoff,)).rowcount
            self.db.commit()
        return {"usage": u, "event": e}

    # ---------- 远程额度缓存 ----------
    def set_cache(self, key: str, value: str) -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO quota_cache(key, value, ts) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
                (key, value, time.time()),
            )
            self.db.commit()

    def get_cache(self, key: str) -> tuple[str, float] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT value, ts FROM quota_cache WHERE key=?", (key,)
            ).fetchone()
        if not row:
            return None
        return str(row["value"]), float(row["ts"])
