"""Persist business transactions in the encrypted PostgreSQL import schema.

The existing repositories use SQLite expressions on plaintext fields. For those
expressions only, build a transaction-local, in-memory relation from the tables
they reference. PostgreSQL owns the identities, encrypted rows and commit.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
import re
import secrets
import sqlite3
import threading
import time
from uuid import UUID, uuid4

from . import article_dependencies
from .conversation import chat_route, shared_scope
from .pg_records import CONTEXT, ENVELOPE, FORMAT, IDS, KEYS, SCHEMA, RecordKeys, canonical, projection
from .store import SCHEMA as LOGICAL_SCHEMA, Store, scope_of


_RELATION = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE)\s+(?:OR\s+\w+\s+)?(\w+)", re.I)
_ARCHIVE = """CREATE TABLE legacy_context_archive (
    id INTEGER PRIMARY KEY AUTOINCREMENT, source_table TEXT NOT NULL, source_id TEXT NOT NULL,
    payload TEXT NOT NULL, released_at REAL, reviewed INTEGER NOT NULL DEFAULT 0,
    UNIQUE(source_table,source_id))"""


def _empty_schema():
    template = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        template.executescript(LOGICAL_SCHEMA)
        template.execute(_ARCHIVE)
        article_dependencies.install(template)
        template.execute("DELETE FROM state")
        template.execute("DELETE FROM ingress_control")
        for table, fields in KEYS.items():
            for action, ref in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
                args = ",".join(f'{ref}."{field}"' for field in fields)
                template.execute(f"""CREATE TRIGGER track_{table}_{action} AFTER {action} ON {table}
                    BEGIN SELECT bp_touch('{table}',{args}); END""")
        template.commit()
        return template
    except BaseException:
        template.close()
        raise


class Result:
    """Materialize the result before the connection's transaction-local relations close."""
    def __init__(self, cursor=None):
        self.lastrowid = cursor.lastrowid if cursor else None
        self.rowcount = cursor.rowcount if cursor else -1
        self._rows = iter(cursor.fetchall() if cursor and cursor.description else ())

    def __iter__(self):
        return self._rows

    def fetchone(self):
        return next(self._rows, None)

    def fetchall(self):
        return list(self._rows)


class PgConnection:
    def __init__(self, dsn, keys):
        try:
            from psycopg import connect, InterfaceError, OperationalError
        except ImportError:
            try:
                from psycopg2 import connect, InterfaceError, OperationalError
            except ImportError:
                raise RuntimeError("请为运行面板的 Python 安装 requirements-pg.txt") from None
        self._connect = lambda: connect(dsn, connect_timeout=5, application_name="bubblepost-pet")
        self.disconnect_errors = (InterfaceError, OperationalError)
        self.keys = keys
        self.mutex = threading.RLock()
        self.depth = 0
        self.raw = self.local = None
        self.review = ContextVar("pg_admin_review", default=False)
        self.template = None
        try:
            self._verify(keys)
        except BaseException:
            self.close()
            raise

    def _verify(self, keys):
        with self:
            info = self.query(f"SELECT format, current_database() AS db FROM {SCHEMA}.schema_info WHERE singleton")
            if len(info) != 1 or info[0]["format"] != FORMAT:
                raise ValueError("PostgreSQL schema 格式与服务不匹配")
            self.database = info[0]["db"]
            if not self.query(f"SELECT 1 FROM {SCHEMA}.crypto_key WHERE key_id=%s", (keys.id,)):
                raise ValueError("PostgreSQL 中没有登记此密钥编号")
            self.columns = defaultdict(list)
            for col in self.query("SELECT table_name,column_name FROM information_schema.columns "
                                  "WHERE table_schema=%s ORDER BY ordinal_position", (SCHEMA,)):
                if col["column_name"] not in ENVELOPE:
                    self.columns[col["table_name"]].append(col["column_name"])
            missing = (set(KEYS) | {"content_version"}) - self.columns.keys()
            if missing:
                raise ValueError("PG 缺少业务表：" + ", ".join(sorted(missing)))
            sample = self.query(f"SELECT * FROM {SCHEMA}.state LIMIT 1")
            if sample:
                row = keys.open("state", sample[0])
                if keys.tag("state.key", row["key"]) != bytes(sample[0]["key_tag"]):
                    raise ValueError("PostgreSQL 索引密钥与已导入的数据不匹配")

    def query(self, sql, args=()):
        with self.raw.cursor() as cur:
            cur.execute(sql, args)
            if cur.description is None:
                return []
            names = [c[0] for c in cur.description]
            return [dict(zip(names, values)) for values in cur.fetchall()]

    def __enter__(self):
        self.mutex.acquire()
        try:
            if self.depth == 0:
                # An idle socket may still look open after the server restarted.
                # Reconnect only before executing the first business statement.
                if self.raw is not None and not self.raw.closed:
                    try:
                        self.query("BEGIN")
                    except self.disconnect_errors:
                        self.raw.close()
                if self.raw is None or self.raw.closed:
                    self.raw = self._connect()
                    self.raw.autocommit = True
                    self.query("BEGIN")
                self.query("SELECT pg_advisory_xact_lock(426184021, 1)")
                self.original = {}
                self.touched = defaultdict(set)
                self.local = None
                self.loading = self.failed = False
            self.depth += 1
            return self
        except BaseException:
            self.close()
            self.mutex.release()
            raise

    def __exit__(self, kind, value, traceback):
        try:
            self.failed |= kind is not None
            self.depth -= 1
            if self.depth:
                return
            try:
                if not self.failed:
                    self._flush()
                    self.query("COMMIT")
                elif kind is None:
                    raise RuntimeError("业务事务中的操作失败，已回滚")
                else:
                    self.query("ROLLBACK")
            except BaseException:
                if not self.raw.closed:
                    self.query("ROLLBACK")
                raise
            finally:
                if self.local is not None:
                    self.local.close()
                    self.local = None
                self.original.clear()
                self.touched.clear()
        finally:
            self.mutex.release()

    def close(self):
        with self.mutex:
            if self.raw is not None:
                self.raw.close()
            if self.template is not None:
                self.template.close()
                self.template = None

    def commit(self):
        # The enclosing business operation owns the PG commit, including nested writes.
        pass

    def _touch(self, table, *key):
        if not self.loading:
            self.touched[table].add(key)

    def _execute(self, sql, args, many):
        with self:
            if sql.strip().upper() == "BEGIN IMMEDIATE":
                return Result()
            if self.local is None:
                if self.template is None:
                    self.template = _empty_schema()
                self.local = sqlite3.connect(":memory:")
                self.template.backup(self.local)
                self.local.execute("PRAGMA temp_store=MEMORY")
                self.local.row_factory = sqlite3.Row
                self.local.create_function("bp_touch", -1, self._touch)
            for table in dict.fromkeys(_RELATION.findall(sql)):
                if table in KEYS and table not in self.original:
                    self._load(table)
            delete = re.match(r"\s*DELETE\s+FROM\s+(\w+)", sql, re.I)
            if (delete and delete[1] in article_dependencies.TABLES
                    and "content_dependency" not in self.original):
                self._load("content_dependency")
            op = self.local.executemany if many else self.local.execute
            return Result(op(sql, args))

    def execute(self, sql, args=()):
        return self._execute(sql, args, False)

    def executemany(self, sql, args):
        return self._execute(sql, args, True)

    def _dependency_row(self, record):
        target = record["target_table"]
        if target not in article_dependencies.TABLES:
            raise ValueError("无法识别 PG 阅读关联类型")
        field = "*" if target == "memory_compression_draft" else "id"
        record_id, = self.query(f"SELECT {field} FROM {SCHEMA}.{target} WHERE object_id=%s",
                                (record["target_object"],))
        if field == "*":
            record_id = self.keys.open(target, record_id)
        return dict(item_id=record["item_id"], target=target, record_id=str(record_id["id"]))

    def _decode(self, table, record):
        if table == "content_dependency":
            return self._dependency_row(record)
        if table == "content_erasure":
            return dict(article_key=UUID(str(record["article_key"])).hex, erased_at=record["erased_at"],
                        url_tag=bytes(record["url_tag"]).hex() if record["url_tag"] else "")
        if table == "ingress_control":
            return dict(id=record["id"], paused=int(record["paused"]))
        return self.keys.open(table, record)

    def _load(self, table):
        self.original[table] = originals = {}
        source = "reviewed_" + table if table in CONTEXT and not self.review.get() else table
        sql = f"SELECT * FROM {SCHEMA}.{source}"
        if table == "content_chunk":
            sql = (f"SELECT c.* FROM {SCHEMA}.content_chunk c JOIN {SCHEMA}.content_item i "
                   "ON i.id=c.item_id AND i.current_revision=c.revision")
        self.loading = True
        try:
            for record in self.query(sql):
                row = self._decode(table, record)
                originals[tuple(row[k] for k in KEYS[table])] = record
                names = ",".join(f'"{k}"' for k in row)
                placeholders = ",".join("?" for _ in row)
                self.local.execute(f"INSERT INTO {table} ({names}) VALUES ({placeholders})", tuple(row.values()))
            if table in IDS:
                seq = self.query(f"SELECT last_value,is_called FROM {SCHEMA}.{table}_id_seq")[0]
                last = seq["last_value"] if seq["is_called"] else 0
                self.local.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
                self.local.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)", (table, last))
        finally:
            self.loading = False

    def _insert(self, table, record):
        names = ",".join(record)
        placeholders = ",".join("%s" for _ in record)
        self.query(f"INSERT INTO {SCHEMA}.{table} ({names}) VALUES ({placeholders})", tuple(record.values()))

    def _write_envelope(self, table, row, cols, previous):
        record = self.keys.seal(table, row, cols, previous)
        if not previous:
            self._insert(table, record)
            return
        assignments = ",".join(f"{k}=%s" for k in record)
        changed = self.query(f"UPDATE {SCHEMA}.{table} SET {assignments} WHERE object_id=%s "
                             "AND row_version=%s RETURNING 1", (*record.values(), previous["object_id"],
                                                               previous["row_version"]))
        if not changed:
            raise RuntimeError("数据已被其他事务更新，请重新读取")

    def _delete(self, table, previous):
        if table == "content_dependency":
            fields = ("item_id", "target_table", "target_object")
        elif table in ("ingress_control", "content_erasure"):
            fields = KEYS[table]
        else:
            fields = ("object_id", "row_version")
        where = " AND ".join(f"{k}=%s" for k in fields)
        if not self.query(f"DELETE FROM {SCHEMA}.{table} WHERE {where} RETURNING 1",
                          tuple(previous[k] for k in fields)):
            raise RuntimeError("数据已被其他事务更新，请重新读取")

    def _save(self, table, row, previous):
        if table == "content_dependency":
            target = row["target"]
            if target not in article_dependencies.TABLES:
                raise ValueError("无法识别阅读关联类型")
            key, value = "id", row["record_id"]
            if target == "memory_compression_draft":
                key, value = "id_tag", self.keys.tag(target + ".id", value)
            target_row, = self.query(f"SELECT object_id FROM {SCHEMA}.{target} WHERE {key}=%s", (value,))
            if not previous:
                self._insert(table, {"item_id": row["item_id"], target + "_object": target_row["object_id"]})
            return
        if table == "content_erasure":
            if previous:
                self._delete(table, previous)
            self._insert(table, dict(row, article_key=str(UUID(row["article_key"])),
                                     url_tag=bytes.fromhex(row["url_tag"]) or None))
            return
        if table == "ingress_control":
            self.query(f"INSERT INTO {SCHEMA}.ingress_control(id,paused) VALUES(%s,%s) "
                       "ON CONFLICT(id) DO UPDATE SET paused=excluded.paused", (row["id"], bool(row["paused"])))
            return
        overrides = {}
        version = None
        if table == "content_item":
            revision = previous["current_revision"] if previous else None
            inputs = {k: row[k] for k in ("canonical_url", "source_scope", "title", "author", "platform",
                                           "text", "content_hash", "content_kind")}
            if row["text"] or row["status"] == "ready":
                tag = self.keys.tag("content_version.input", canonical(inputs).decode("utf-8"))
                old = self.query(f"SELECT input_tag FROM {SCHEMA}.content_version WHERE item_id=%s AND revision=%s",
                                 (row["id"], revision)) if revision else []
                if not old or bytes(old[0]["input_tag"]) != tag:
                    revision = (revision or 0) + 1
                    version = (inputs, dict(item_id=row["id"], revision=revision,
                                            input_tag=tag, created_at=float(row["updated_at"])))
            overrides["current_revision"] = revision
        elif table in ("content_request", "content_chunk"):
            parent, = self.query(f"SELECT current_revision FROM {SCHEMA}.content_item WHERE id=%s", (row["item_id"],))
            overrides["revision"] = (previous["revision"] if previous and table == "content_request"
                                     and previous["revision"] else parent["current_revision"])
        cols = projection(self.keys, table, row, self.columns[table], previous, **overrides)
        self._write_envelope(table, row, cols, previous)
        if version:
            self._write_envelope("content_version", *version, None)
            # Title/author-only edits also advance the input version; authenticate existing chunks against it.
            old_revision = previous["current_revision"] if previous else None
            for chunk in self.query(f"SELECT * FROM {SCHEMA}.content_chunk WHERE item_id=%s AND revision=%s",
                                    (row["id"], old_revision)):
                if (chunk["id"],) not in self.touched.get("content_chunk", ()):
                    self._save("content_chunk", self.keys.open("content_chunk", chunk), chunk)

    def _flush(self):
        writes = defaultdict(list)
        for table in reversed(KEYS):
            for key in sorted(self.touched.get(table, ())):
                where = " AND ".join(f'"{k}"=?' for k in KEYS[table])
                row = self.local.execute(f"SELECT * FROM {table} WHERE {where}", key).fetchone()
                previous = self.original.get(table, {}).get(key)
                if row is not None:
                    writes[table].append((dict(row), previous))
                elif previous:
                    self._delete(table, previous)
        for table in KEYS:
            highest = 0
            for row, previous in writes[table]:
                self._save(table, row, previous)
                if table in IDS and not previous:
                    highest = max(highest, row["id"])
            if highest:
                seq = f"{SCHEMA}.{table}_id_seq"
                self.query(f"SELECT setval(%s,%s,true) FROM {seq} WHERE last_value<%s OR NOT is_called",
                           (seq, highest, highest))


class PgStore(Store):
    def __init__(self, dsn, keyring, *, isolation=True, legacy_recall=False, history_keep=200):
        if not dsn or not keyring:
            raise ValueError("PG 模式需要 BP_PG_DSN 或 BP_PG_DSN_FILE，以及 BP_PG_KEYRING_FILE")
        self.isolation = bool(isolation)
        self.legacy_recall = bool(legacy_recall)
        self.history_keep = max(20, int(history_keep))
        self._reading_sources = ContextVar("reading_sources", default=())
        self.db = self._lock = PgConnection(dsn, RecordKeys(keyring))
        self.path = self.storage_label = f"PostgreSQL · {self.db.database} / {SCHEMA}"
        with self.atomic():
            self._seed()
            self.db.executemany("INSERT OR IGNORE INTO state(key,value) VALUES(?,?)", (
                ("content_url_tag_key", secrets.token_hex(32)), ("content_database_identity", uuid4().hex),
                ("account_conversations_v1", "1")))

    @contextmanager
    def atomic(self):
        with self.db:
            yield

    @contextmanager
    def admin_memories(self):
        token = self.db.review.set(True)
        try:
            yield
        finally:
            self.db.review.reset(token)

    def admin_memory(self, mid):
        with self.db:
            records = self.db.query(f"SELECT * FROM {SCHEMA}.memory WHERE id=%s", (mid,))
            if not records:
                return None
            record = records[0]
            return dict(self.db.keys.open("memory", record), pg_visibility=record["visibility"])

    def admin_record_page(self, table, page, size):
        if table not in CONTEXT:
            raise ValueError("未知的记忆分类")
        with self.db:
            total = self.db.query(f"SELECT count(*) AS n FROM {SCHEMA}.{table}")[0]["n"]
            page = max(1, min(page, (total + size - 1) // size))
            records = self.db.query(f"SELECT * FROM {SCHEMA}.{table} ORDER BY id DESC LIMIT %s OFFSET %s",
                                    (size, (page - 1) * size))
            rows = [dict(self.db.keys.open(table, r), pg_visibility=r["visibility"]) for r in records]
            return total, page, rows

    def admin_update_memory(self, mid, conv, scope, kind, weight, text):
        with self.db:
            records = self.db.query(f"SELECT * FROM {SCHEMA}.memory WHERE id=%s FOR UPDATE", (mid,))
            if records:
                previous = records[0]
                row = self.db.keys.open("memory", previous)
                row.update(conv=conv, scope=scope, kind=kind, weight=weight, text=text[:2000])
                self.db._save("memory", row, previous)

    def admin_delete_memories(self, ids):
        with self.db:
            self.db.query(f"DELETE FROM {SCHEMA}.memory WHERE id=ANY(%s::bigint[])", (list(ids),))

    def add_memory(self, kind, text, weight=1.0, conv="self"):
        conv = (conv or "self").strip() or "self"
        with self.db:
            if self.db.depth > 1 or self._reading_sources.get():
                return super().add_memory(kind, text, weight, conv)
            mid = self.db.query(f"SELECT nextval('{SCHEMA}.memory_id_seq') AS id")[0]["id"]
            self.db._save("memory", dict(id=mid, ts=time.time(), kind=kind, text=text[:2000],
                                         weight=float(weight), scope=scope_of(conv), conv=conv), None)

    def _recall_candidates(self, conv):
        route = chat_route(conv)
        with self.db:
            if self.db.depth > 1 or (not self.isolation and not route):
                return super()._recall_candidates(conv)
            tag = self.db.keys.tag
            if route:
                where = ("conv_tag=%s OR (scope_tag=%s AND (conv_tag=%s OR "
                         "(conv_tag=%s AND kind_tag=ANY(%s::bytea[]))))")
                args = [tag("conversation", conv), tag("memory.scope", "self"), tag("conversation", shared_scope(route)),
                        tag("conversation", "self"), [tag("memory.kind", k) for k in ("play","study","sticker","feed","rest")]]
            else:
                where = "(scope_tag=%s AND conv_tag=%s) OR conv_tag=%s"
                args = [tag("memory.scope", "self"), tag("conversation", "self"), tag("conversation", conv)]
                if self.legacy_recall:
                    where += " OR scope_tag=%s"
                    args.append(tag("memory.scope", "legacy"))
            records = self.db.query(f"SELECT m.* FROM {SCHEMA}.reviewed_memory m WHERE ({where}) AND NOT EXISTS "
                                    f"(SELECT 1 FROM {SCHEMA}.content_dependency d WHERE d.memory_object=m.object_id) "
                                    "ORDER BY ts DESC,id DESC LIMIT 400", args)
            return [self.db.keys.open("memory", r) for r in records]

    def history(self, turns=12, conv="", *, for_model=False):
        conv = (conv or "").strip()
        if not conv:
            return []
        with self.db:
            if self.db.depth > 1 or (not self.isolation and not chat_route(conv)):
                return super().history(turns, conv, for_model=for_model)
            exclude = (f" AND NOT EXISTS (SELECT 1 FROM {SCHEMA}.content_dependency d "
                       "WHERE d.history_object=h.object_id)") if for_model else ""
            records = self.db.query(f"SELECT h.* FROM {SCHEMA}.reviewed_history h WHERE conv_tag=%s{exclude} "
                                    "ORDER BY id DESC LIMIT %s", (self.db.keys.tag("conversation", conv), max(1, turns)*2))
            rows = [self.db.keys.open("history", r) for r in reversed(records)]
            return [dict(role=r["role"], content=r["text"], ts=float(r["ts"])) for r in rows]

    def usage_summary(self, since):
        with self.db:
            if "usage" in self.db.touched:
                return super().usage_summary(since)
            counters = ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens", "reasoning_tokens")
            sums = ", ".join(f"COALESCE(SUM({k}),0) AS {k}" for k in (*counters, "cost", "allowance"))
            row, = self.db.query(f"SELECT count(*) AS calls, {sums} FROM {SCHEMA}.usage WHERE ts >= %s", (since,))
            for k in counters:
                row[k] = int(row[k])
            return row

    def oldest_usage_ts(self, since):
        with self.db:
            if "usage" in self.db.touched:
                return super().oldest_usage_ts(since)
            return self.db.query(f"SELECT min(ts) AS t FROM {SCHEMA}.usage WHERE ts >= %s", (since,))[0]["t"]

    def overview(self, now=None):
        with self.db:
            return super().overview(now)

    def usage_windows(self, now=None):
        with self.db:
            return super().usage_windows(now)
