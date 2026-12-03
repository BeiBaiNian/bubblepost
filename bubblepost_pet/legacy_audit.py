"""Read-only inventory of SQLite data whose reading provenance may need review."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

from . import article_dependencies as dependencies
from .conversation import account_route, chat_route, qualify_legacy, shared_scope


def audit_legacy_db(path: Path) -> dict:
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"memory", "history", "state"} <= tables:
            raise ValueError("所选文件不是可识别的 BubblePost 业务库")
        columns = {r[1] for r in db.execute("PRAGMA table_info(content_item)")}
        if not columns:
            unknown = 0
        elif "source_scope" in columns:
            unknown = db.execute("SELECT COUNT(*) FROM content_item WHERE source_scope='legacy'").fetchone()[0]
        else:
            unknown = db.execute(
                "SELECT COUNT(*) FROM content_item WHERE status<>'queued' OR text<>'' OR fetched_at<>0"
            ).fetchone()[0]
        counts = {
            table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("history", "memory", "diary", "memory_compression_draft", "content_report")
            if table in tables
        }
        reading_memories = db.execute(
            "SELECT COUNT(*) FROM memory WHERE kind IN ('content','content_result','content_report')"
        ).fetchone()[0]
        return {"sources_recorded": "source_scope" in columns, "review_required": needs_context_review(db),
                "unknown_source_articles": unknown,
                "reading_memories": reading_memories, "inventory": counts}


class LegacyReviewRequired(ValueError):
    pass


# Old replies and compressed memories have no source IDs. Keep complete rows,
# including their original conversation and primary key, in the reviewed copy.
CONTEXT_TABLES = ("memory", "history", "diary", "content_report", "memory_compression_draft")


def needs_context_review(db: sqlite3.Connection) -> bool:
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "content_item" not in tables:
        return False
    if "content_dependency" not in tables and db.execute("SELECT 1 FROM content_item LIMIT 1").fetchone():
        if any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in CONTEXT_TABLES if table in tables):
            return True
    if "legacy_context_archive" in tables:
        return False
    if "state" in tables and db.execute("SELECT 1 FROM state WHERE key='account_conversations_v1'").fetchone():
        return False
    for table in ("history", "memory", "content_binding"):
        if table not in tables or "conv" not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
            continue
        if db.execute(f"SELECT 1 FROM {table} WHERE conv GLOB 'private:[0-9]*' OR conv GLOB 'group:[0-9]*' "
                      "OR conv GLOB 'private:tg[0-9]*' OR conv GLOB 'group:tg-*' LIMIT 1").fetchone():
            return True
    columns = {r[1] for r in db.execute("PRAGMA table_info(content_item)")}
    if "source_scope" in columns:
        return bool(db.execute("SELECT 1 FROM content_item WHERE source_scope='legacy' LIMIT 1").fetchone())
    if db.execute("SELECT 1 FROM content_item WHERE status<>'queued' OR text<>'' OR fetched_at<>0 LIMIT 1").fetchone():
        return True
    # Articles can have been deleted while their notes, reports and conversations survive.
    checks = {
        "memory": "kind IN ('content','content_report','content_result')",
        "content_report": "1=1",
        "history": "text LIKE '% [链接任务]' OR text LIKE '% [链接]'",
        "diary": "text LIKE '% [阅读] %'",
    }
    if "content_auth_account" in tables:
        auth_cols = {r[1] for r in db.execute("PRAGMA table_info(content_auth_account)")}
        if "last_authorized_at" in auth_cols:
            checks["content_auth_account"] = "last_authorized_at>0"
    return any(db.execute(f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1").fetchone()
               for table, condition in checks.items() if table in tables)


def isolate_context(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS legacy_context_archive (
            id INTEGER PRIMARY KEY, source_table TEXT NOT NULL, source_id TEXT NOT NULL,
            payload TEXT NOT NULL, released_at REAL, reviewed INTEGER NOT NULL DEFAULT 0, UNIQUE(source_table,source_id)
        )
    """)
    if "reviewed" not in {r[1] for r in db.execute("PRAGMA table_info(legacy_context_archive)")}:
        db.execute("ALTER TABLE legacy_context_archive ADD COLUMN reviewed INTEGER NOT NULL DEFAULT 0")
    tracked = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='content_dependency'").fetchone())
    if not tracked:
        db.execute("UPDATE legacy_context_archive SET reviewed=0,released_at=NULL")
    for table in CONTEXT_TABLES:
        rows = db.execute(f"SELECT * FROM {table} ORDER BY id")
        for row in rows:
            source_id = str(row["id"])
            previous = db.execute("SELECT id FROM legacy_context_archive WHERE source_table=? AND source_id=?",
                                  (table, source_id)).fetchone()
            if previous:
                source_id = "active:" + source_id
            archive = db.execute("INSERT INTO legacy_context_archive(source_table,source_id,payload,reviewed) "
                                 "VALUES(?,?,?,?)", (table, source_id, json.dumps(dict(row), ensure_ascii=False), int(tracked)))
            if tracked:
                dependencies.link(db, "legacy_context_archive", archive.lastrowid,
                                  dependencies.source_ids(db, table, [row["id"]]))
        db.execute(f"DELETE FROM {table}")


def prepare_legacy_copy(source: Path, destination: Path) -> dict:
    from .store import Store

    uri = source.resolve(strict=True).as_uri() + "?mode=ro"
    if destination.exists():
        raise FileExistsError("目标已存在，请为独立副本指定新文件")
    # Publish only after all copying, migration and quarantine have committed.
    # A hard link on the destination filesystem provides atomic no-overwrite.
    with tempfile.TemporaryDirectory(prefix=".bubblepost-review-", dir=destination.parent) as directory:
        tmp = Path(directory) / "review.db"
        tmp.touch(mode=0o600)
        with closing(sqlite3.connect(uri, uri=True)) as old, closing(sqlite3.connect(tmp)) as clone:
            old.backup(clone)
        with closing(sqlite3.connect(tmp)) as clone:
            tables = {r[0] for r in clone.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"state", "history", "memory"} <= tables or (
                    "legacy_context_archive" in tables and "content_dependency" in tables):
                raise ValueError("请指定尚未隔离的 BubblePost 业务库")
        store = Store(str(tmp), isolate_old_context=True)
        with closing(store.db):
            counts = dict(store.db.execute("SELECT source_table,COUNT(*) FROM legacy_context_archive GROUP BY source_table"))
            check = store.db.execute("PRAGMA quick_check").fetchall()
            if [r[0] for r in check] != ["ok"]:
                raise ValueError("新副本未通过 SQLite 完整性检查")
            store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        os.link(tmp, destination)
    return counts


def archived_records(store, after: int = 0) -> list[dict]:
    with store._lock:
        if not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='legacy_context_archive'").fetchone():
            return []
        rows = store.db.execute("SELECT id,source_table,source_id,reviewed,released_at FROM legacy_context_archive "
                                "WHERE id>? ORDER BY id LIMIT 100", (after,))
        return [dict(row) for row in rows]


def archived_record(store, record_id: int, *, release: bool, route: str = "") -> dict:
    with store.atomic():
        row = store.db.execute("SELECT * FROM legacy_context_archive WHERE id=?", (record_id,)).fetchone()
        if row is None:
            raise ValueError("找不到这条待核对记录")
        record = json.loads(row["payload"])
        if not release:
            return {"source_table": row["source_table"], "record": record}
        table = row["source_table"]
        if table not in ("history", "memory", "diary"):
            raise ValueError("旧汇报与压缩草稿仅供核对，请用已确认的资料重新生成")
        if row["released_at"] is None:
            if not row["reviewed"] and dependencies.old_article_limit(store.db):
                raise ValueError("先用 --legacy-classify 核实这条存档关联的文章")
            old_conv = record.get("conv") or "journal"
            if not chat_route(old_conv) and old_conv not in ("private:console", "private:cli"):
                if old_conv in ("self", "journal") and account_route(route):
                    record["conv"] = shared_scope(route) if old_conv == "self" else "journal:" + route
                else:
                    destination = qualify_legacy(old_conv, route)
                    if not destination:
                        raise ValueError("请用 --legacy-account 指定已核对的机器人账号和匹配的原会话")
                    record["conv"] = destination
            elif route and chat_route(old_conv) != route:
                raise ValueError("指定账号与记录中已核实的账号不一致")
            columns = [col[1] for col in store.db.execute(f"PRAGMA table_info({table})")]
            store.db.execute(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                             [record[column] for column in columns])
            dependencies.link(store.db, table, record["id"],
                              dependencies.source_ids(store.db, "legacy_context_archive", [record_id]))
            store.db.execute("UPDATE legacy_context_archive SET released_at=? WHERE id=?", (time.time(), record_id))
        return {"id": record_id, "source_table": table, "released": True}


def classify_archived(store, record_id, article_ids):
    """An empty collection means the operator explicitly verified the record is independent."""
    with store.atomic():
        row = store.db.execute("SELECT id,released_at FROM legacy_context_archive WHERE id=?", (record_id,)).fetchone()
        if row is None or row["released_at"] is not None:
            raise ValueError("请选择仍在存档中、尚未恢复的记录")
        if any(not store.db.execute("SELECT 1 FROM content_item WHERE id=?", (i,)).fetchone() for i in article_ids):
            raise ValueError("有文章编号不存在，请重新核对")
        store.db.execute("DELETE FROM content_dependency WHERE target='legacy_context_archive' AND record_id=?",
                         (str(record_id),))
        dependencies.link(store.db, "legacy_context_archive", record_id, article_ids)
        store.db.execute("UPDATE legacy_context_archive SET reviewed=1 WHERE id=?", (record_id,))
    return {"id": record_id, "reviewed": True}
