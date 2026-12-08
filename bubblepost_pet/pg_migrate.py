"""Import a consistent SQLite snapshot into an empty, encrypted BubblePost PostgreSQL database."""
from __future__ import annotations

import argparse
import base64
from contextlib import closing
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
from uuid import UUID, uuid4

from .config import Config
from .conversation import chat_route
from .legacy_audit import needs_context_review
from .pg_records import CONTEXT, FORMAT, IDS, KEYS, SCHEMA, RecordKeys, canonical, packed, projection
from .pg_store import PgConnection, _empty_schema, pg_driver
from .pg_tls import connect_verified
from .qq_credentials import _private


DDL = Path(__file__).resolve().parents[1] / "deploy" / "01_init.sql"
IMPORTING = FORMAT + "-importing"
BATCH_SIZE = 250


def new_keyring(path):
    path = Path(path)
    data = {"format": "bubblepost-local-keyring/v1", "key_id": str(uuid4()),
            "wrapping_key_base64": base64.b64encode(secrets.token_bytes(32)).decode("ascii"),
            "index_key_base64": base64.b64encode(secrets.token_bytes(32)).decode("ascii")}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            _private(path)
            json.dump(data, file)
            file.flush()
            os.fsync(file.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def source_rows(source, table, defaults, offset=0):
    # Table and column names come exclusively from the supported logical schema.
    order = ",".join(KEYS[table])
    for record in source.execute(f"SELECT * FROM {table} ORDER BY {order} LIMIT -1 OFFSET ?", (offset,)):
        row = {**defaults, **dict(record)}
        if table == "content_erasure":
            row["article_key"] = UUID(row["article_key"]).hex
        yield row


def table_digest(rows):
    # PG string keys use HMAC indexes, so the physical row order differs from SQLite.
    hashes = sorted(hashlib.sha256(packed(row)).digest() for row in rows)
    return len(hashes), hashlib.sha256(b"".join(hashes)).hexdigest()


def inventory(source, keys):
    tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    unknown = tables - KEYS.keys() - {"sqlite_sequence", "sqlite_stat1", "sqlite_stat4"}
    if unknown or not {"state", "history", "memory"} <= tables:
        raise ValueError("无法识别全部业务表，请核对 SQLite 来源与当前版本")
    if [row[0] for row in source.execute("PRAGMA quick_check")] != ["ok"]:
        raise ValueError("源库未通过 SQLite 完整性检查")
    if needs_context_review(source):
        raise ValueError("旧阅读资料需要隔离，请先用 --prepare-legacy-copy 生成副本，再迁移该副本")
    if "content_item" in tables:
        columns = {r[1] for r in source.execute("PRAGMA table_info(content_item)")}
        if not {"source_scope", "generation", "erasure_key"} <= columns:
            raise ValueError("请先用 --prepare-legacy-copy 升级旧阅读表，再迁移同一个副本")
    counts, digests, defaults = {}, {}, {}
    with closing(_empty_schema()) as template:
        for table in KEYS:
            if table not in tables:
                continue
            fields = {r[1] for r in source.execute(f"PRAGMA table_info({table})")}
            layout = template.execute(f"PRAGMA table_info({table})").fetchall()
            if fields - {r[1] for r in layout} or not set(KEYS[table]) <= fields:
                raise ValueError(f"{table} 的字段或主键与当前版本不兼容")
            defaults[table] = {}
            for _, name, _, required, default, _ in layout:
                if name not in fields:
                    if required and default is None:
                        raise ValueError(f"{table} 缺少必要字段 {name}，请先升级独立副本")
                    defaults[table][name] = template.execute("SELECT " + default).fetchone()[0] if default else None
            counts[table], digests[table] = table_digest(source_rows(source, table, defaults[table]))
    sequences = ({r[0]: r[1] for r in source.execute("SELECT name,seq FROM sqlite_sequence") if r[0] in IDS}
                 if "sqlite_sequence" in tables else {})
    fingerprint = keys.tag("sqlite.import.v1", canonical([counts, digests, sequences]).decode("utf-8"))
    return counts, digests, sequences, fingerprint, defaults


def begin_import(dsn, keys, fingerprint, *, ca_file=""):
    """Publish the incomplete marker before committing any business row, including across restarts."""
    conn = connect_verified(dsn, ca_file, driver=pg_driver(), application_name="bubblepost-migrate")
    with closing(conn) as raw, raw.cursor() as cur:
        cur.execute("SELECT to_regnamespace(%s)", (SCHEMA,))
        if cur.fetchone()[0] is None:
            cur.execute(DDL.read_text(encoding="utf-8-sig"))
        raw.autocommit = False
        cur.execute("SELECT pg_advisory_xact_lock(426184021, 1)")
        cur.execute(f"SELECT format FROM {SCHEMA}.schema_info WHERE singleton")
        marker = cur.fetchone()
        if not marker or marker[0] not in (FORMAT, IMPORTING):
            raise ValueError("目标 PG 格式不匹配")
        cur.execute(f"SELECT key_id,source_fingerprint,table_counts FROM {SCHEMA}.import_batch")
        batches = cur.fetchall()
        if batches:
            if (len(batches) == 1 and marker[0] == FORMAT and str(batches[0][0]) == keys.id
                    and bytes(batches[0][1]) == fingerprint):
                return batches[0][2]
            raise ValueError("目标已有其他导入批次，请使用独立空库")
        cur.execute("SELECT to_regclass(%s)", (SCHEMA + ".import_checkpoint",))
        if cur.fetchone()[0] is None:
            raise ValueError("请先在空目标库应用 deploy/01_init.sql")
        cur.execute(f"SELECT key_id,source_fingerprint FROM {SCHEMA}.import_checkpoint WHERE singleton")
        checkpoint = cur.fetchone()
        if checkpoint:
            if marker[0] != IMPORTING or str(checkpoint[0]) != keys.id or bytes(checkpoint[1]) != fingerprint:
                raise ValueError("续迁需要相同的 SQLite 快照和密钥")
        else:
            if marker[0] != FORMAT:
                raise ValueError("目标缺少续迁记录")
            for table in KEYS:
                # deploy/01_init.sql seeds the unpaused ingress singleton in an otherwise empty schema.
                condition = " WHERE paused" if table == "ingress_control" else ""
                cur.execute(f"SELECT 1 FROM {SCHEMA}.{table}{condition} LIMIT 1")
                if cur.fetchone():
                    raise ValueError("目标 PG 含有业务记录，请使用独立空库")
            cur.execute(f"SELECT key_id FROM {SCHEMA}.crypto_key")
            if any(str(row[0]) != keys.id for row in cur.fetchall()):
                raise ValueError("目标 PG 已登记其他密钥")
            cur.execute(f"INSERT INTO {SCHEMA}.crypto_key VALUES(%s,'AES-256-KW') ON CONFLICT DO NOTHING",
                        (keys.id,))
            cur.execute(f"INSERT INTO {SCHEMA}.import_checkpoint(key_id,source_fingerprint) VALUES(%s,%s)",
                        (keys.id, fingerprint))
            cur.execute(f"UPDATE {SCHEMA}.schema_info SET format=%s WHERE singleton", (IMPORTING,))
        raw.commit()
    return None


def import_rows(source, db, table, count, modern, defaults):
    while True:
        with db:
            state = db.query(f"SELECT rows_done FROM {SCHEMA}.import_checkpoint WHERE singleton FOR UPDATE")
            if not state:
                return
            done = state[0]["rows_done"]
            offset = done.get(table, 0)
            if offset >= count:
                return
            rows = source_rows(source, table, defaults, offset)
            for row in islice(rows, BATCH_SIZE):
                conv = str(row.get("conv") or "")
                if table in CONTEXT and (not modern or (not chat_route(conv) and conv != "private:cli")):
                    cols = projection(db.keys, table, row, db.columns[table], visibility="review", conv_tag=None)
                    db._write_envelope(table, row, cols, None)
                else:
                    db._save(table, row, None)
                offset += 1
            done[table] = offset
            db.query(f"UPDATE {SCHEMA}.import_checkpoint SET rows_done=%s WHERE singleton", (json.dumps(done),))


def database_rows(db, table):
    with db.raw.cursor() as cursor:
        cursor.execute(f"SELECT * FROM {SCHEMA}.{table}")
        names = [c[0] for c in cursor.description]
        while batch := cursor.fetchmany(BATCH_SIZE):
            for values in batch:
                yield db._decode(table, dict(zip(names, values)))


def verify_rows(db, counts, digests):
    for table in KEYS:
        actual, digest = table_digest(database_rows(db, table))
        if table == "ingress_control" and table not in counts:
            if (actual, digest) != table_digest([{"id": 1, "paused": 0}]):
                raise ValueError("初始受理开关对账不符")
            continue
        if actual != counts.get(table, 0) or (actual and digest != digests.get(table)):
            raise ValueError(f"{table} 主键或业务行对账不符")


def migrate(source_path, dsn, keys, *, ca_file="", verify_only=False):
    uri = Path(source_path).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as source:
        source.row_factory = sqlite3.Row
        source.execute("PRAGMA query_only=ON")
        source.execute("BEGIN")
        counts, digests, sequences, fingerprint, defaults = inventory(source, keys)
        if not verify_only and begin_import(dsn, keys, fingerprint, ca_file=ca_file) is not None:
            with closing(PgConnection(dsn, keys, ca_file=ca_file)):
                return {"status": "already_imported", "tables": counts, "rows": sum(counts.values())}
        with closing(PgConnection(dsn, keys, ca_file=ca_file, importing=not verify_only)) as db:
            if not verify_only:
                modern = source.execute("SELECT 1 FROM state WHERE key='account_conversations_v1'").fetchone()
                for table, count in counts.items():
                    import_rows(source, db, table, count, modern, defaults[table])
            with db:
                if not verify_only and not db.query(f"SELECT 1 FROM {SCHEMA}.import_checkpoint WHERE singleton"):
                    return {"status": "already_imported", "tables": counts}
                verify_rows(db, counts, digests)
                for table in IDS & counts.keys():
                    highest = db.query(f"SELECT coalesce(max(id),0) AS n FROM {SCHEMA}.{table}")[0]["n"]
                    last = max(sequences.get(table, 0), highest)
                    sequence = f"{SCHEMA}.{table}_id_seq"
                    if last and not verify_only:
                        db.query("SELECT setval(%s,%s,true)", (sequence, last))
                    seq = db.query(f"SELECT last_value,is_called FROM {sequence}")[0]
                    if (seq["last_value"] if seq["is_called"] else 0) != last:
                        raise ValueError(f"{table} 自增序号对账不符")
                if not verify_only:
                    db.query(f"INSERT INTO {SCHEMA}.import_batch(batch_id,key_id,source_fingerprint,"
                             "table_counts,source_sequences) VALUES(%s,%s,%s,%s,%s)",
                             (str(uuid4()), keys.id, fingerprint, json.dumps(counts), json.dumps(sequences)))
                    db.query(f"DELETE FROM {SCHEMA}.import_checkpoint WHERE singleton")
                    db.query(f"UPDATE {SCHEMA}.schema_info SET format=%s WHERE singleton", (FORMAT,))
    return {"status": "verified" if verify_only else "imported", "tables": counts, "rows": sum(counts.values())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("check", help="检查应用连接、库结构、密钥与运行角色，不启动业务服务")
    commands.add_parser("keygen").add_argument("path", type=Path, help="新 keyring 路径")
    for action in ("import", "verify"):
        commands.add_parser(action).add_argument("path", type=Path, help="只读 SQLite 快照")
    args = parser.parse_args()
    if args.action == "keygen":
        new_keyring(args.path)
        return
    cfg = Config.from_env()
    if cfg.storage_backend not in ("pg", "postgres", "postgresql") or not cfg.pg_dsn or not cfg.pg_keyring_file:
        raise ValueError("请配置目标 PG 后端、DSN 和 keyring")
    keys = RecordKeys(cfg.pg_keyring_file)
    if args.action == "check":
        with closing(PgConnection(cfg.pg_dsn, keys, ca_file=cfg.pg_ca_file)) as db, db:
            access = db.query("SELECT current_setting('transaction_read_only') = 'off' "
                              "AND has_table_privilege(%s, 'INSERT') AND has_table_privilege(%s, 'UPDATE') "
                              "AND has_table_privilege(%s, 'INSERT') AS writable",
                              (f"{SCHEMA}.state", f"{SCHEMA}.state", f"{SCHEMA}.message_receipt"))
            if not access[0]["writable"]:
                raise ValueError("PG 连接只读或运行角色缺少状态、回执写入权限")
        print("PG 连接、业务密钥及基本运行权限通过检查")
        return
    print(json.dumps(migrate(args.path, cfg.pg_dsn, keys,
                             ca_file=cfg.pg_ca_file, verify_only=args.action == "verify"), ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error) as error:
        sys.exit(str(error))
