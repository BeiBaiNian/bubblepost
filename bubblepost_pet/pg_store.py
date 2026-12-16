"""Persist business transactions in the encrypted PostgreSQL import schema.

The existing repositories use SQLite expressions on plaintext fields. For those
expressions only, build a transaction-local, in-memory relation from the tables
they reference. PostgreSQL owns the identities, encrypted rows and commit.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
import json
import re
import secrets
import sqlite3
import threading
import time
from uuid import UUID, uuid4

from . import article_dependencies
from .conversation import chat_route, onebot_key, qualify_legacy, shared_scope, target_peer
from .pg_records import CONTEXT, ENVELOPE, FORMAT, IDS, KEYS, SCHEMA, RecordKeys, canonical, projection, visibility
from .pg_tls import connect_verified
from .store import HISTORY_MEMORY_KINDS, SCHEMA as LOGICAL_SCHEMA, Store, scope_of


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


def pg_driver():
    try:
        import psycopg as driver
    except ImportError:
        try:
            import psycopg2 as driver
        except ImportError:
            raise RuntimeError("请安装 requirements/pg.txt") from None
    return driver


def memory_scope_filter(keys, conv, legacy_recall=False, *, before=None):
    where, args = _memory_scope(keys, conv, legacy_recall)
    where = f"({where}) AND m.kind_tag<>%s"
    args.append(keys.tag("memory.kind", "say"))
    if before is not None:
        where += " AND (NOT (m.kind_tag=ANY(%s::bytea[])) OR m.ts<%s)"
        args.extend(([keys.tag("memory.kind", k) for k in HISTORY_MEMORY_KINDS], before))
    return where, args


def _memory_scope(keys, conv, legacy_recall):
    tag = keys.tag
    route = chat_route(conv)
    if route:
        where = ("m.conv_tag=%s OR (m.scope_tag=%s AND (m.conv_tag=%s OR "
                 "(m.conv_tag=%s AND m.kind_tag=ANY(%s::bytea[]))))")
        return where, [tag("conversation", conv), tag("memory.scope", "self"),
                       tag("conversation", shared_scope(route)), tag("conversation", "self"),
                       [tag("memory.kind", k) for k in ("play", "study", "sticker", "feed", "rest")]]
    where = "(m.scope_tag=%s AND m.conv_tag=%s) OR m.conv_tag=%s"
    args = [tag("memory.scope", "self"), tag("conversation", "self"), tag("conversation", conv)]
    if legacy_recall:
        where += " OR m.scope_tag=%s"
        args.append(tag("memory.scope", "legacy"))
    return where, args


class PgConnection:
    def __init__(self, dsn, keys, *, ca_file="", importing=False):
        driver = pg_driver()
        self._connect = lambda: connect_verified(dsn, ca_file, driver=driver, application_name="bubblepost-pet")
        self.binary_results = driver.__name__ == "psycopg"
        self.disconnect_errors = (driver.InterfaceError, driver.OperationalError)
        self.importing = importing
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
            if info and info[0]["format"] == FORMAT + "-importing" and not self.importing:
                raise ValueError("PG 导入尚未完成，请用原快照续迁")
            formats = (FORMAT, FORMAT + "-importing") if self.importing else (FORMAT,)
            if len(info) != 1 or info[0]["format"] not in formats:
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

    def query(self, sql, args=(), *, binary=False):
        with self.raw.cursor(**({"binary": True} if binary and self.binary_results else {})) as cur:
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
                    self.query("BEGIN")
                self.query("SELECT pg_advisory_xact_lock(426184021, 1)")
                if hasattr(self, "columns") and not self.importing and self.query(
                    f"SELECT 1 FROM {SCHEMA}.schema_info WHERE format<>%s", (FORMAT,)
                ):
                    raise ValueError("PG 导入尚未完成，请先续迁并对账")
                self.original = {}
                self.touched = defaultdict(set)
                self.inherited_reviews = set()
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
                self.inherited_reviews.clear()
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
        return dict(item_id=record["item_id"], target=target, record_id=str(record_id["id"]),
                    evidence_generation=record.get("evidence_generation"))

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
                # After RESTART WITH, an uncalled sequence's last_value is its next ID.
                last = seq["last_value"] - int(not seq["is_called"])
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

    def remember_review_origin(self, table, record_id, origin):
        refs = {name + "_id": record_id if name == table else None for name in CONTEXT}
        self._write_envelope("context_review", origin, refs, None)

    def can_read_persisted_articles(self):
        with self.mutex:
            return not self.depth or not any(self.touched.get(t) for t in
                                             ("content_item", "content_binding", "content_chunk"))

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
            generation = row.get("evidence_generation")
            if generation is not None and "evidence_generation" not in self.columns[table]:
                raise ValueError("请应用 deploy/01_init.sql 并重启，启用发送时的文章版本校验")
            if previous:
                if generation != previous.get("evidence_generation"):
                    self.query(f"UPDATE {SCHEMA}.content_dependency SET evidence_generation=%s "
                               "WHERE item_id=%s AND target_table=%s AND target_object=%s",
                               (generation, row["item_id"], target, previous["target_object"]))
                return
            key, value = "id", row["record_id"]
            if target == "memory_compression_draft":
                key, value = "id_tag", self.keys.tag(target + ".id", value)
            target_row, = self.query(f"SELECT object_id FROM {SCHEMA}.{target} WHERE {key}=%s", (value,))
            fields = {"item_id": row["item_id"], target + "_object": target_row["object_id"]}
            if generation is not None:
                fields["evidence_generation"] = generation
            self._insert(table, fields)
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
        if table == "memory" and row["id"] in self.inherited_reviews:
            self.remember_review_origin(table, row["id"], {k: row[k] for k in ("conv", "scope")})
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
        old_bindings = []
        for table in reversed(KEYS):
            for key in sorted(self.touched.get(table, ())):
                where = " AND ".join(f'"{k}"=?' for k in KEYS[table])
                row = self.local.execute(f"SELECT * FROM {table} WHERE {where}", key).fetchone()
                previous = self.original.get(table, {}).get(key)
                if row is not None:
                    writes[table].append((dict(row), previous))
                elif (previous and table == "content_binding" and self.touched.get("content_request")
                      and not self.touched.get("content_item")):
                    # 先创建新绑定并移动请求，防止旧绑定的级联删除误删请求。
                    old_bindings.append(previous)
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
                self.query(f"SELECT setval(%s,%s,true) FROM {seq} WHERE last_value<%s "
                           "OR (last_value=%s AND NOT is_called)",
                           (seq, highest, highest, highest))
        for previous in old_bindings:
            self._delete("content_binding", previous)


def _check_review_destination(table, origin, destination, kind):
    old = str(origin.get("conv") or "")
    prior_scope = origin.get("scope") or old.partition(":")[0]
    route = chat_route(destination)
    scope = visibility(destination)
    if len(destination) > 64 or not route:
        raise ValueError("请填写含通道、机器人账号和对应范围的完整标识")
    if table == "diary" or prior_scope == "journal" or (table == "memory" and kind == "diary"):
        allowed = scope == "journal"
    elif table == "memory" and prior_scope == "self":
        allowed = scope == "self"
    else:
        allowed = target_peer(destination, route) is not None
    if not allowed or (chat_route(old) and old != destination):
        raise ValueError("目标与记录的原有用途或账号不符")
    if old.startswith(("group:", "private:")) and qualify_legacy(old, route) != destination:
        raise ValueError("目标与原记录的私聊或群聊编号不符")


class PgStore(Store):
    def __init__(self, dsn, keyring, *, ca_file="", isolation=True, legacy_recall=False, history_keep=200):
        if not dsn or not keyring:
            raise ValueError("PG 模式需要 BP_PG_DSN 或 BP_PG_DSN_FILE，以及 BP_PG_KEYRING_FILE")
        self.isolation = bool(isolation)
        self.legacy_recall = bool(legacy_recall)
        self.history_keep = max(20, int(history_keep))
        self._reading_sources = ContextVar("reading_sources", default=())
        self.db = self._lock = PgConnection(dsn, RecordKeys(keyring), ca_file=ca_file)
        self.memory_index = None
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
            rows = self._admin_context_rows("memory", "WHERE r.id=%s", (mid,))
            return rows[0] if rows else None

    def state_value(self, key):
        with self.db:
            if self.db.touched.get("state"):
                return super().state_value(key)
            rows = self.db.query(f"SELECT * FROM {SCHEMA}.state WHERE key_tag=%s", (self.db.keys.tag("state.key", key),))
            if not rows:
                return ""
            row = self.db.keys.open("state", rows[0])
            if row["key"] != key:
                raise ValueError("PG 状态键不匹配")
            return row["value"]

    def _admin_context_rows(self, table, clause, args):
        installed = "context_review" in self.db.columns
        managed = (f"EXISTS (SELECT 1 FROM {SCHEMA}.context_review v WHERE v.{table}_id=r.id)"
                   if installed else "false")
        records = self.db.query(f"SELECT r.*, {managed} AS managed FROM {SCHEMA}.{table} r {clause}", args)
        rows = []
        for record in records:
            tracked = record.pop("managed")
            rows.append(dict(self.db.keys.open(table, record), pg_visibility=record["visibility"],
                             pg_version=record["row_version"],
                             pg_reviewable=installed and (tracked or record["visibility"] == "review")))
        return rows

    def admin_record_page(self, table, page, size):
        if table not in CONTEXT:
            raise ValueError("未知的记忆分类")
        with self.db:
            total = self.db.query(f"SELECT count(*) AS n FROM {SCHEMA}.{table}")[0]["n"]
            page = max(1, min(page, (total + size - 1) // size))
            rows = self._admin_context_rows(table, "ORDER BY r.id DESC LIMIT %s OFFSET %s", (size, (page - 1) * size))
            return total, page, rows

    def review_context(self, table, record_id, version, action, destination=""):
        if table not in CONTEXT or action not in ("release", "revoke"):
            raise ValueError("请选择有效的记录和复核操作")
        if "context_review" not in self.db.columns:
            raise ValueError("请先应用项目的 PG 建表升级并重启面板")
        with self.db:
            rows = self.db.query(f"SELECT * FROM {SCHEMA}.{table} WHERE id=%s FOR UPDATE", (record_id,))
            if not rows:
                raise ValueError("记录已删除，请刷新列表")
            previous = rows[0]
            data = self.db.keys.open(table, previous)
            reviews = self.db.query(f"SELECT * FROM {SCHEMA}.context_review WHERE {table}_id=%s", (record_id,))
            origin = (self.db.keys.open("context_review", reviews[0]) if reviews else
                      {key: data[key] for key in ("conv", "scope") if key in data})
            destination = destination.strip()
            released = previous["visibility"] != "review"
            if reviews and ((action == "release" and released and data.get("conv") == destination)
                            or (action == "revoke" and not released)):
                if previous["row_version"] in (version, version + 1):
                    return
            if previous["row_version"] != version or released != (action == "revoke") or (released and not reviews):
                raise ValueError("记录归属已变动，请刷新后核对")
            if action == "release":
                _check_review_destination(table, origin, destination, data.get("kind", ""))
                if not reviews:
                    self.db.remember_review_origin(table, record_id, origin)
                data["conv"] = destination
                if table == "memory":
                    data["scope"] = scope_of(destination)
                overrides = {}
            else:
                for key in ("conv", "scope"):
                    data.pop(key, None)
                data.update(origin)
                overrides = dict(visibility="review", conv_tag=None)
            columns = projection(self.db.keys, table, data, self.db.columns[table], **overrides)
            self.db._write_envelope(table, data, columns, previous)
            if table == "memory" and action == "revoke":
                drafts = self.db.execute("SELECT id,groups_json FROM memory_compression_draft "
                                         "WHERE status IN ('prepared','running','ready','failed')").fetchall()
                for draft in drafts:
                    groups = json.loads(draft["groups_json"])
                    if any(s["id"] == record_id for group in groups for s in group["sources"]):
                        self.db.execute("UPDATE memory_compression_draft SET status='conflict',groups_json='[]',"
                                        "error='来源记忆已撤销放行，请重新预览' WHERE id=?", (draft["id"],))
            self.record_event("pg_review_" + action, conv=destination if action == "release" else "",
                              detail=f"{table} #{record_id} v{version}")

    def bind_old_context(self, route):
        for table in ("memory", "history", "diary"):
            managed = "context_review" in self.db.columns
            exclude = (f" AND NOT EXISTS (SELECT 1 FROM {SCHEMA}.context_review c WHERE c.{table}_id=r.id)"
                       if managed else "")
            rows = self.db.query(f"SELECT r.* FROM {SCHEMA}.{table} r WHERE "
                                 f"r.visibility IN ('review','self','journal'){exclude} FOR UPDATE")
            for previous in rows:
                data = self.db.keys.open(table, previous)
                old = data.get("conv") or ""
                new = onebot_key(old, route)
                if old == new:
                    continue
                if managed and previous["visibility"] == "review":
                    origin = {k: data[k] for k in ("conv", "scope") if k in data}
                    self.db.remember_review_origin(table, data["id"], origin)
                data["conv"] = new
                if table == "memory":
                    data["scope"] = scope_of(new)
                cols = projection(self.db.keys, table, data, self.db.columns[table])
                self.db._write_envelope(table, data, cols, previous)

    def inherit_memory_review(self, merged_id, source_ids):
        # _replace runs in one transaction. The original FK rows still exist until _flush.
        if "context_review" in self.db.columns and self.db.query(
            f"SELECT 1 FROM {SCHEMA}.context_review WHERE memory_id=ANY(%s::bigint[]) LIMIT 1", (source_ids,)
        ):
            self.db.inherited_reviews.add(merged_id)

    def admin_update_memory(self, mid, conv, scope, kind, weight, text):
        with self.db:
            records = self.db.query(f"SELECT * FROM {SCHEMA}.memory WHERE id=%s FOR UPDATE", (mid,))
            if records:
                previous = records[0]
                row = self.db.keys.open("memory", previous)
                if "context_review" in self.db.columns and (previous["visibility"] == "review" or
                        self.db.query(f"SELECT 1 FROM {SCHEMA}.context_review WHERE memory_id=%s", (mid,))):
                    if conv != row.get("conv"):
                        raise ValueError("请在记忆详情复核会话归属")
                    scope = row.get("scope") or scope_of(conv)
                row.update(conv=conv, scope=scope, kind=kind, weight=weight, text=text[:2000])
                self.db._save("memory", row, previous)

    def admin_delete_memories(self, ids):
        with self.db:
            self.db.query(f"DELETE FROM {SCHEMA}.memory WHERE id=ANY(%s::bigint[])", (list(ids),))

    def add_memory(self, kind, text, weight=1.0, conv="self"):
        conv = onebot_key((conv or "self").strip() or "self", self.onebot_route)
        with self.db:
            # A plain INSERT can join the outer PG transaction until a caller has
            # materialized memory locally. Later logical reads will see the inserted row.
            if "memory" in self.db.original or self._reading_sources.get():
                return super().add_memory(kind, text, weight, conv)
            mid = self.db.query(f"SELECT nextval('{SCHEMA}.memory_id_seq') AS id")[0]["id"]
            self.db._save("memory", dict(id=mid, ts=time.time(), kind=kind, text=text[:2000],
                                         weight=float(weight), scope=scope_of(conv), conv=conv), None)

    def _recall_candidates(self, conv, before=None):
        route = chat_route(conv)
        with self.db:
            if self.db.depth > 1 or (not self.isolation and not route):
                return super()._recall_candidates(conv, before)
            where, args = memory_scope_filter(self.db.keys, conv, self.legacy_recall, before=before)
            records = self.db.query(f"SELECT m.* FROM {SCHEMA}.reviewed_memory m WHERE ({where}) AND NOT EXISTS "
                                    f"(SELECT 1 FROM {SCHEMA}.content_dependency d WHERE d.memory_object=m.object_id) "
                                    "ORDER BY ts DESC,id DESC LIMIT 400", args)
            return [self.db.keys.open("memory", r) for r in records]

    def recall_timed(self, query, limit=6, conv="", *, before=None):
        index = self.memory_index
        conv = (conv or "").strip()
        if limit > 0 and index and index.mode(conv):
            # Logical writes inside an outer transaction may not have reached the PG views.
            with self.db.mutex:
                nested = self.db.depth > 0
            if not nested:
                return index.recall(query, limit, conv, super().recall_timed, before=before)
        return super().recall_timed(query, limit, conv, before=before)

    def history(self, turns=12, conv="", *, for_model=False, include_readings=True, versions=None):
        conv = (conv or "").strip()
        if not conv:
            return []
        with self.db:
            if self.db.depth > 1 or (not self.isolation and not chat_route(conv)):
                return super().history(turns, conv, for_model=for_model, include_readings=include_readings,
                                       versions=versions)
            records = self.db.query(f"SELECT * FROM {SCHEMA}.reviewed_history WHERE conv_tag=%s "
                                    "ORDER BY id DESC LIMIT %s", (self.db.keys.tag("conversation", conv), max(1, turns)*2))
            rows = [self.db.keys.open("history", r) for r in records]
            sources = {}
            if for_model and rows:
                for link in self.db.query(
                        f"SELECT h.id,d.item_id FROM {SCHEMA}.content_dependency d "
                        f"JOIN {SCHEMA}.history h ON h.object_id=d.history_object WHERE h.id=ANY(%s::bigint[])",
                        ([r["id"] for r in rows],)):
                    sources.setdefault(str(link["id"]), set()).add(link["item_id"])
            return self._history_rows(rows, sources, conv, include_readings, versions)

    def _pg_usage_filter(self, provider):
        def tag(name):
            return self.db.keys.tag("usage.billing_source", name)
        if provider == "deepseek":
            return " AND billing_source_tag IN (%s,%s)", (tag("deepseek"), tag("deepseek_unrated"))
        if provider == "opencode":
            return (" AND (billing_source_tag IN (%s,%s) OR (billing_source_tag=%s AND allowance>0))",
                    (tag("go"), tag("opencode"), tag("")))
        return "", ()

    def usage_summary(self, since, provider=None):
        with self.db:
            if "usage" in self.db.touched:
                return super().usage_summary(since, provider)
            counters = ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens", "reasoning_tokens")
            sums = ", ".join(f"COALESCE(SUM({k}),0) AS {k}" for k in (*counters, "cost", "allowance"))
            where, args = self._pg_usage_filter(provider)
            unrated = self.db.keys.tag("usage.billing_source", "deepseek_unrated")
            row, = self.db.query(f"SELECT count(*) AS calls, {sums}, "
                                 f"count(*) FILTER (WHERE billing_source_tag=%s) AS unrated "
                                 f"FROM {SCHEMA}.usage WHERE ts >= %s{where}", (unrated, since, *args))
            for k in counters:
                row[k] = int(row[k])
            return row

    def deepseek_groups(self, start, end):
        with self.db:
            if "usage" in self.db.touched:
                return super().deepseek_groups(start, end)
            where, args = self._pg_usage_filter("deepseek")
            # 按加密标签分组，每组只解密一条记录来取显示名。
            groups = self.db.query(
                "SELECT min(id) AS sample, day, count(*) AS calls, sum(cost) AS cost, "
                "sum(prompt_tokens) AS prompt_tokens, sum(completion_tokens) AS completion_tokens, "
                "sum(cached_tokens) AS cached_tokens, sum(reasoning_tokens) AS reasoning_tokens "
                f"FROM {SCHEMA}.usage WHERE day BETWEEN %s AND %s{where} "
                "GROUP BY day,model_tag,purpose_tag,billing_source_tag", (start, end, *args))
            if groups:
                rows = self.db.query(f"SELECT * FROM {SCHEMA}.usage WHERE id=ANY(%s::bigint[])",
                                     ([g["sample"] for g in groups],))
                names = {row["id"]: self.db.keys.open("usage", row) for row in rows}
                for group in groups:
                    row = names[group.pop("sample")]
                    group.update(day=str(group["day"]), model=row["model"], purpose=row["purpose"],
                                 billing_source=row["billing_source"])
            return groups

    def oldest_usage_ts(self, since, provider=None):
        with self.db:
            if "usage" in self.db.touched:
                return super().oldest_usage_ts(since, provider)
            where, args = self._pg_usage_filter(provider)
            return self.db.query(f"SELECT min(ts) AS t FROM {SCHEMA}.usage WHERE ts >= %s{where}",
                                 (since, *args))[0]["t"]

    def overview(self, now=None, provider=None):
        with self.db:
            return super().overview(now, provider)

    def usage_windows(self, now=None):
        with self.db:
            return super().usage_windows(now)
