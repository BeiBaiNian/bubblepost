"""Record the sources of saved reading results in the same transaction as the result."""
from __future__ import annotations

import hmac
import time
from uuid import uuid4


TABLES = ("history", "memory", "diary", "event", "content_report", "memory_compression_draft",
          "message_receipt", "legacy_context_archive")


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS content_dependency(
        item_id INTEGER NOT NULL, target TEXT NOT NULL, record_id TEXT NOT NULL,
        evidence_generation INTEGER,
        PRIMARY KEY(target,record_id,item_id))""")
    if "evidence_generation" not in {r[1] for r in db.execute("PRAGMA table_info(content_dependency)")}:
        db.execute("ALTER TABLE content_dependency ADD COLUMN evidence_generation INTEGER")
    db.execute("CREATE INDEX IF NOT EXISTS idx_dependency_item ON content_dependency(item_id,target)")
    db.execute("""CREATE TABLE IF NOT EXISTS content_erasure(
        article_key TEXT PRIMARY KEY, erased_at REAL NOT NULL, url_tag TEXT NOT NULL DEFAULT '')""")
    if "url_tag" not in {r[1] for r in db.execute("PRAGMA table_info(content_erasure)")}:
        db.execute("ALTER TABLE content_erasure ADD COLUMN url_tag TEXT NOT NULL DEFAULT ''")
    db.execute("CREATE INDEX IF NOT EXISTS idx_erasure_url ON content_erasure(url_tag)")
    db.execute("INSERT OR IGNORE INTO state(key,value) VALUES('content_url_tag_key',lower(hex(randomblob(32))))")
    db.execute("INSERT OR IGNORE INTO state(key,value) VALUES('content_database_identity',?)", (uuid4().hex,))
    if "erasure_key" not in {r[1] for r in db.execute("PRAGMA table_info(content_item)")}:
        db.execute("ALTER TABLE content_item ADD COLUMN erasure_key TEXT NOT NULL DEFAULT ''")
        db.execute("UPDATE content_item SET erasure_key=lower(hex(randomblob(16)))")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_article_key ON content_item(erasure_key) WHERE erasure_key<>''")
    db.execute("""CREATE TRIGGER IF NOT EXISTS assign_article_key AFTER INSERT ON content_item
        WHEN NEW.erasure_key='' BEGIN
        UPDATE content_item SET erasure_key=lower(hex(randomblob(16))) WHERE id=NEW.id; END""")
    present = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "legacy_context_archive" in present:
        if "reviewed" not in {r[1] for r in db.execute("PRAGMA table_info(legacy_context_archive)")}:
            db.execute("ALTER TABLE legacy_context_archive ADD COLUMN reviewed INTEGER NOT NULL DEFAULT 0")
        db.execute("INSERT OR IGNORE INTO state(key,value) SELECT 'content_legacy_review_through',"
                   "CAST(COALESCE(MAX(id),0) AS TEXT) FROM content_item")
    for table in TABLES:
        if table in present:
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS unlink_{table} AFTER DELETE ON {table} BEGIN
                DELETE FROM content_dependency WHERE target='{table}' AND record_id=CAST(OLD.id AS TEXT); END""")


def link(db, table, record_id, item_ids):
    if table not in TABLES:
        raise ValueError("未知的阅读资料关联类型")
    db.executemany("INSERT OR IGNORE INTO content_dependency(target,record_id,item_id) VALUES(?,?,?)",
                   ((table, str(record_id), item_id) for item_id in set(item_ids)))


def source_map(db, table, records):
    ids = list({str(record) for record in records})
    result = {}
    for index in range(0, len(ids), 400):
        batch = ids[index:index + 400]
        placeholders = ",".join("?" for _ in batch)
        rows = db.execute(f"SELECT record_id,item_id FROM content_dependency WHERE target=? "
                          f"AND record_id IN ({placeholders})", (table, *batch))
        for record, item in rows:
            result.setdefault(record, set()).add(item)
    return result


def source_ids(db, table, records):
    return {item for items in source_map(db, table, records).values() for item in items}


def without_readings(table):
    if table not in TABLES:
        raise ValueError("未知的阅读资料关联类型")
    return (f"NOT EXISTS (SELECT 1 FROM content_dependency d WHERE d.target='{table}' "
            f"AND d.record_id=CAST({table}.id AS TEXT))")


def sending(db, item_id):
    for table in ("content_report", "message_receipt"):
        if db.execute(f"SELECT 1 FROM {table} WHERE status='sending' AND id IN "
                      "(SELECT record_id FROM content_dependency WHERE target=? AND item_id=?) LIMIT 1",
                      (table, item_id)).fetchone():
            return True
    return False


def old_article_limit(db):
    row = db.execute("SELECT value FROM state WHERE key='content_legacy_review_through'").fetchone()
    return int(row[0]) if row else 0


def pending_review(db, item_id):
    return item_id <= old_article_limit(db) and bool(db.execute(
        "SELECT 1 FROM legacy_context_archive WHERE reviewed=0 LIMIT 1").fetchone())


def url_tag(db, url):
    key = db.execute("SELECT value FROM state WHERE key='content_url_tag_key'").fetchone()[0]
    return hmac.digest(bytes.fromhex(key), url.encode("utf-8"), "sha256").hex()


def auto_blocked(db, url):
    return bool(db.execute("SELECT 1 FROM content_erasure WHERE url_tag IN (?,'') LIMIT 1",
                           (url_tag(db, url),)).fetchone())


def erase(db, item_id):
    """Caller owns the write transaction and has checked in-flight deliveries."""
    row = db.execute("SELECT erasure_key,canonical_url FROM content_item WHERE id=?", (item_id,)).fetchone()
    db.execute("INSERT OR IGNORE INTO content_erasure(article_key,erased_at,url_tag) VALUES(?,?,?)",
               (row[0], time.time(), url_tag(db, row[1])))
    for table in TABLES:
        selection = "SELECT record_id FROM content_dependency WHERE target=? AND item_id=?"
        if table == "message_receipt":
            db.execute(f"UPDATE message_receipt SET payload='{{}}',reply='',sticker='',updated_at=?, "
                       "status=CASE WHEN status IN ('sent','unknown','ignored') THEN status ELSE 'ignored' END "
                       f"WHERE id IN ({selection})", (time.time(), table, item_id))
        elif table != "legacy_context_archive" or db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='legacy_context_archive'").fetchone():
            db.execute(f"DELETE FROM {table} WHERE id IN ({selection})", (table, item_id))
    db.execute("DELETE FROM content_dependency WHERE item_id=?", (item_id,))
    for table in ("content_chunk", "content_binding", "content_request"):
        db.execute(f"DELETE FROM {table} WHERE item_id=?", (item_id,))
    db.execute("DELETE FROM content_item WHERE id=?", (item_id,))
