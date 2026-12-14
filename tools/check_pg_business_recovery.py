"""Rehearse SQLite migration and physical PostgreSQL recovery using new, loopback-only clusters."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest.mock import AsyncMock, patch

from psycopg import OperationalError, errors, sql
from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bubblepost_pet.__main__ import _make
from bubblepost_pet.config import Config
from bubblepost_pet.content import ContentChunk
from bubblepost_pet.pg_records import RecordKeys
from bubblepost_pet.pg_store import PgConnection, PgStore, pg_driver
from check_pg_recovery import certificate
from smoke_rag_transition import ready

GROUP = "group:onebot:700:42"
PRIVATE = "private:onebot:700:10"
TARGET = "bubblepost_after_revoke"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def setting(value):
    return "'" + str(value).replace("\\", "/").replace("'", "''") + "'"


class LocalPostgres:
    def __init__(self, root, *, port=None):
        self.root = root
        self.bin = Path(os.environ.get("PG_BIN") or Path(shutil.which("pg_ctl")).parent)
        self.port = port or free_port()
        self.password = secrets.token_urlsafe()
        certificate(root)
        self.ca = root / "cert.pem"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("PG", "BP_TEST_"))}
        self.env.update(PGHOST="127.0.0.1", PGPORT=str(self.port), PGUSER="bp_fixture",
                        PGPASSWORD=self.password, PGDATABASE="postgres", PGSSLMODE="verify-full",
                        PGSSLROOTCERT=str(self.ca))

    def dsn(self, database="postgres", port=None):
        return make_conninfo(host="127.0.0.1", port=port or self.port, dbname=database, user="bp_fixture",
                             password=self.password, sslmode="verify-full", sslrootcert=str(self.ca))

    def run(self, utility, *args):
        with tempfile.TemporaryFile(dir=self.root) as output:
            result = subprocess.run([str(self.bin / utility), *map(str, args)], env=self.env,
                                    stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                    timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if result.returncode:
                output.seek(0)
                detail = output.read().decode("utf-8", "replace").replace(self.password, "[redacted]")
                raise RuntimeError(f"{utility}: {detail[-1200:]}")

    def initialize(self, directory, archive):
        pwfile = self.root / "fixture-password"
        pwfile.write_text(self.password, encoding="ascii")
        self.run("initdb", "-D", directory, "-U", "bp_fixture", "-A", "scram-sha-256", "--pwfile", pwfile,
                 "--no-locale", "--encoding=UTF8", "--wal-segsize=1")
        shutil.copyfile(self.ca, directory / "server.crt")
        shutil.copyfile(self.root / "key.pem", directory / "server.key")
        (directory / "server.key").chmod(0o600)
        with (directory / "postgresql.conf").open("a", encoding="utf-8") as config:
            config.write(f"\nlisten_addresses='127.0.0.1'\nport={self.port}\nunix_socket_directories=''\n"
                         f"ssl=on\narchive_mode=on\narchive_library='basic_archive'\nbasic_archive.archive_directory="
                         f"{setting(archive)}\n")

    @contextmanager
    def running(self, directory, *, tls=True):
        log = self.root / (directory.name + ".log")
        try:
            extra = () if tls else ("-o", "-c ssl=off")
            self.run("pg_ctl", "-D", directory, "-l", log, "-w", "-t", "40", *extra, "start")
            yield
        except Exception:
            if log.exists():
                print(log.read_bytes()[-1500:].decode("utf-8", "replace").replace(self.password, "[redacted]"),
                      file=sys.stderr)
            raise
        finally:
            if (directory / "postmaster.pid").exists():
                self.run("pg_ctl", "-D", directory, "-m", "fast", "-w", "stop")

    def sql(self, statement, args=(), *, port=None):
        with closing(pg_driver().connect(self.dsn(port=port))) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(statement, args)
                return cur.fetchone()[0] if cur.description else None


def fixture(root):
    source = root / "source.db"
    store, _, pet, _ = _make(Config(db_path=str(source), persona_file="", family_file=""))
    with closing(store.db):
        store.add_memory("chat", "待核对样本", conv="group:42")
        mid = store.db.execute("SELECT id FROM memory").fetchone()[0]
        article = ready(pet.content.db, "https://example.invalid/erase", GROUP, "撤回样本",
                        [ContentChunk(0, "旧资料样本")], parent="before")
        with store.reading_from([article]):
            store.add_memory("chat", "随文章删除的记忆", conv=GROUP)
        for i in range(6):
            store.record_event("sample", conv=GROUP, chars=i)
        # Simulate a deleted high-water ID, which must never be reissued.
        with store.atomic():
            store.db.execute("UPDATE sqlite_sequence SET seq=999 WHERE name='event'")
    return source, mid, article


def migrate_fixture(source, dsn, keys):
    from bubblepost_pet import pg_migrate
    from bubblepost_pet.pg_migrate import migrate
    original = PgConnection._save
    def interrupt(db, table, row, previous):
        if table == "event" and row["id"] == 4:
            raise InterruptedError("fixture")
        return original(db, table, row, previous)

    with patch.object(pg_migrate, "BATCH_SIZE", 2), patch.object(PgConnection, "_save", interrupt):
        try:
            migrate(source, dsn, keys)
        except InterruptedError:
            pass
        else:
            raise AssertionError("expected interrupted import")
    try:
        PgConnection(dsn, keys).close()
    except ValueError:
        pass
    else:
        raise AssertionError("application opened an incomplete import")
    with closing(PgConnection(dsn, keys, importing=True)) as db, db:
        progress, = db.query("SELECT rows_done FROM bubblepost_v1.import_checkpoint")
        assert progress["rows_done"]["event"] == 2
    changed = source.with_name("changed-source.db")
    with closing(sqlite3.connect(source)) as original_db, closing(sqlite3.connect(changed)) as other:
        original_db.backup(other)
        other.execute("UPDATE event SET chars=chars+1 WHERE id=1")
        other.commit()
    try:
        migrate(changed, dsn, keys)
    except ValueError as exc:
        assert "相同的 SQLite 快照" in str(exc)
    else:
        raise AssertionError("resumed a different SQLite snapshot")
    assert migrate(source, dsn, keys)["status"] == "imported"
    assert migrate(source, dsn, keys)["status"] == "already_imported"
    assert migrate(source, dsn, keys, verify_only=True)["status"] == "verified"
    print("PASS: persisted import checkpoint, different snapshot refused, interrupted batch, resume, "
          "idempotency, row and sequence reconciliation")


def reject_pg(dsn, keys, expected_error, expected_message, *, ca_file=""):
    try:
        PgConnection(dsn, keys, ca_file=ca_file).close()
    except expected_error as exc:
        assert expected_message in str(exc), str(exc)
    else:
        raise AssertionError("unexpected PostgreSQL connection")


def verify_tls(root, cfg, keys):
    dsn = make_conninfo(cfg.pg_dsn, sslrootcert="")
    with closing(PgConnection(dsn, keys, ca_file=cfg.pg_ca_file)) as db, db:
        assert db.query("SELECT ssl FROM pg_catalog.pg_stat_ssl WHERE pid=pg_backend_pid()")[0]["ssl"]
    reject_pg(dsn, keys, ValueError, "BP_PG_CA_FILE")
    reject_pg(make_conninfo(dsn, sslmode="disable"), keys, ValueError, "verify-full", ca_file=cfg.pg_ca_file)
    untrusted = root / "untrusted"
    untrusted.mkdir()
    certificate(untrusted)
    reject_pg(dsn, keys, OperationalError, "certificate verify failed", ca_file=untrusted / "cert.pem")
    misnamed = make_conninfo(dsn, host="different.invalid", hostaddr="127.0.0.1")
    reject_pg(misnamed, keys, OperationalError, "does not match host name", ca_file=cfg.pg_ca_file)
    print("PASS: runtime PG requires TLS, correct CA and matching host; downgrade and wrong CA refused")


def verify_application_role(pg, cfg):
    role = "bp_runtime_fixture"
    pg.sql(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(pg.password)))
    app_dsn = make_conninfo(cfg.pg_dsn, user=role)

    def grant():
        pg.run("psql", "-X", "-d", "bp_business", "-v", f"app_role={role}", "-f", ROOT / "deploy/grants.sql")

    driver = pg_driver()
    with closing(driver.connect(cfg.pg_dsn, autocommit=True)) as owner:
        owner.execute("GRANT USAGE ON SCHEMA bubblepost_v1 TO bp_runtime_fixture")
        with closing(driver.connect(app_dsn, autocommit=True)) as app:
            try:
                app.execute("SELECT 1 FROM bubblepost_v1.article_index")
            except errors.InsufficientPrivilege:
                pass
            else:
                raise AssertionError("ungranted upgrade table was readable")

        grant()
        for privileges in ("SELECT, UPDATE", "UPDATE"):
            owner.execute(sql.SQL("REVOKE {} ON SEQUENCE bubblepost_v1.event_id_seq FROM bp_runtime_fixture")
                          .format(sql.SQL(privileges)))
            with closing(PgStore(app_dsn, cfg.pg_keyring_file).db) as db:
                try:
                    with db:
                        db.execute("INSERT INTO event(ts,day,kind) VALUES(0,'1970-01-01','grant_fixture')")
                except errors.InsufficientPrivilege as exc:
                    assert "event_id_seq" in str(exc)
                else:
                    raise AssertionError("PgStore wrote with insufficient sequence privileges")
            grant()

        owner.execute("CREATE TABLE bubblepost_v1.grant_fixture (id bigint GENERATED BY DEFAULT AS IDENTITY)")
        with closing(driver.connect(app_dsn, autocommit=True)) as app:
            assert app.execute("INSERT INTO bubblepost_v1.grant_fixture DEFAULT VALUES RETURNING id").fetchone() == (1,)
            assert app.execute("SELECT setval('bubblepost_v1.grant_fixture_id_seq',2)").fetchone() == (2,)
            for table in ("context_review", "article_index", "article_vector", "memory_index", "memory_vector"):
                privileges = app.execute("SELECT has_table_privilege(%s,'SELECT') AND has_table_privilege(%s,'INSERT') "
                                         "AND has_table_privilege(%s,'UPDATE') AND has_table_privilege(%s,'DELETE')",
                                         (f"bubblepost_v1.{table}",) * 4).fetchone()
                assert privileges == (True,), table
            for ddl in ("CREATE SCHEMA should_fail", "CREATE TABLE bubblepost_v1.should_fail(id integer)",
                        "ALTER TABLE bubblepost_v1.state ADD COLUMN should_fail integer"):
                try:
                    app.execute(ddl)
                except errors.InsufficientPrivilege:
                    pass
                else:
                    raise AssertionError(f"runtime role executed DDL: {ddl}")
    store = PgStore(app_dsn, cfg.pg_keyring_file)
    with closing(store.db):
        assert not store.db.execute("SELECT 1 FROM event WHERE kind='grant_fixture'").fetchone()
        store.record_event("grant_fixture")
        assert store.db.execute("SELECT 1 FROM event WHERE kind='grant_fixture'").fetchone()
    print("PASS: PgStore sequence permissions, upgrade and future grants, runtime DDL denied")
    return app_dsn


def run_app(cfg, mid, article, *, before_backup):
    store, _, pet, _ = _make(cfg)
    with closing(store.db):
        if before_backup:
            store.review_context("memory", mid, store.admin_memory(mid)["pg_version"], "release", GROUP)
            assert "待核对样本" in store.recall("", conv=GROUP)
            provider = pet.content.auth.providers["bilibili"]
            account = pet.content.auth.db.ensure_account(provider)
            credential = pet.content.auth.secrets.save({"cookies": [{"value": "synthetic-recovery-cookie"}]})
            with store.atomic():
                store.db.execute("UPDATE content_auth_account SET status='authorized',credential_id=? WHERE id=?",
                                 (credential, account["id"]))
            return
        assert pet.content.db.delete(article)
        store.review_context("memory", mid, store.admin_memory(mid)["pg_version"], "revoke")
        pet.content.auth.revoke("bilibili")
        ready(pet.content.db, "https://example.invalid/after", GROUP, "备份后收录",
              [ContentChunk(0, "原群资料")], parent="after")
        notice = pet.content.db.claim_notification("onebot:700", "after")
        request = notice["request_generation"]
        pet.content.db.finish_notification_unknown(notice["id"], GROUP, "fixture", request)
        assert pet.inbox.reconcile_delivery("reading", request, "not_sent", "原群未收到通知") == "pending"
        stale, fresh = pet.inbox.accept("700", GROUP, "old-version", {})
        assert fresh and pet.inbox.start(stale)
        with patch.object(pet.brain, "mock", False), patch.object(pet.brain, "chat", return_value="原群资料"):
            asyncio.run(pet.reply("备份后收录讲了什么", "group", conv=GROUP, receipt=stale))
        assert pet.inbox.claim_send(stale, "700") is not None
        pet.inbox.finish(stale, "unknown")
        assert pet.inbox.reconcile_delivery("message", stale, "not_sent", "原群未收到回复") == "prepared"
        item = next(pet.content.db.visible_titles(GROUP))["id"]
        pet.content.db.update_item(item, title="备份后收录", author="", summary="修订", reflection="", topics=[],
                                   text="修订资料", chunks=[ContentChunk(0, "修订资料")])
        receipt, fresh = pet.inbox.accept("700", PRIVATE, "after-backup", {})
        assert fresh and pet.inbox.start(receipt)
        pet.inbox.prepare(receipt, "待发回复")


def verify_deploy_check(cfg, root, pg_env):
    store, _, pet, _ = _make(cfg)
    with closing(store.db):
        auth = pet.content.auth
        provider = auth.providers["bilibili"]
        account = auth.db.ensure_account(provider)
        session = auth.db.create_session(account["id"], provider, 600)
        dsn_file = root / "deploy-dsn"
        dsn_file.write_text(cfg.pg_dsn, encoding="utf-8")
        env = dict(pg_env, PYTHONPATH=str(ROOT), BP_STORAGE_BACKEND="postgres", BP_PG_DSN="",
                   BP_PG_DSN_FILE=str(dsn_file), BP_PG_KEYRING_FILE=cfg.pg_keyring_file, BP_PG_CA_FILE=cfg.pg_ca_file)
        cmd = [sys.executable, "-B", "-X", "utf8", "-m", "bubblepost_pet.pg_migrate", "check"]
        subprocess.run(cmd, cwd=root, env=env, check=True)
        assert auth.db.session(session["id"]) == session
        dsn_file.write_text(make_conninfo(cfg.pg_dsn, options="-c default_transaction_read_only=on"), encoding="utf-8")
        refused = subprocess.run(cmd, cwd=root, env=env, capture_output=True)
        assert refused.returncode != 0 and "只读" in refused.stderr.decode("utf-8")
    print("PASS: deployment preflight preserves pending authorization and rejects a read-only connection")


def verify_recovered(cfg, mid, article):
    store, _, pet, _ = _make(cfg)
    with closing(store.db):
        assert "past_recovery_point" not in store.state()
        assert not pet.content.db.get(article)
        assert store.admin_memory(mid)["pg_visibility"] == "review"
        assert "待核对样本" not in store.recall("", conv=GROUP)
        assert pet.content.auth.db.account("bilibili")["status"] == "revoked"
        assert not pet.content.auth.db.account("bilibili")["credential_id"]
        assert pet.content.article_index is None
        assert not pet.content.select_evidence("备份后收录讲了什么", "private:onebot:700:42").context
        assert "修订资料" in pet.content.select_evidence("备份后收录讲了什么", GROUP).context
        rows = pet.inbox.receipts(0)
        stale = next(row["id"] for row in rows if row["upstream"] == "old-version")
        assert pet.inbox.claim_send(stale, "700") is None
        saved = next(row["id"] for row in rows if row["upstream"] == "after-backup")
        assert pet.inbox.claim_send(saved, "701") is None
        assert pet.inbox.claim_send(saved, "700") == {"conv": PRIVATE, "reply": "待发回复", "sticker": ""}
        pet.inbox.finish(saved, "sent")
        assert pet.inbox.claim_send(saved, "700") is None
        pet.conv_sender = AsyncMock(return_value=True)
        pet.content.delivery_route = lambda: "onebot:700"
        with patch.object(pet.content, "render_notification", return_value="阅读通知"):
            assert asyncio.run(pet.content.run_once(pet, "after"))
        pet.conv_sender.assert_awaited_once_with("阅读通知", GROUP)
        assert not asyncio.run(pet.content.run_once(pet, "after"))
        new, fresh = pet.inbox.accept("700", GROUP, "after-restore", {})
        assert fresh and new > saved and not pet.inbox.accept("700", GROUP, "after-restore", {})[1]
        assert pet.inbox.start(new)
        pet.inbox.prepare(new, "新回复")
        assert pet.inbox.claim_send(new, "700")["conv"] == GROUP
        pet.inbox.finish(new, "sent")
        print("PASS: recovered erasure, site and memory revocation, stale citation rejection, original-group "
              "notification and reply once, deduplication and new writes")


def rehearsal(root, args):
    from bubblepost_pet.pg_migrate import migrate, new_keyring
    pg = LocalPostgres(root)
    source, base, archive, restored = (root / name for name in ("cluster", "base", "archive", "restored"))
    archive.mkdir()
    pg.initialize(source, archive)
    keyring = root / "keyring.json"
    new_keyring(keyring)
    keys = RecordKeys(keyring)
    cfg = Config(storage_backend="postgres", pg_keyring_file=str(keyring),
                 pg_ca_file=str(pg.ca), pg_dsn=pg.dsn("bp_business"), db_path=str(root / "unused.db"), go_usage_probe=False)
    with pg.running(source, tls=False):
        reject_pg(pg.dsn(), keys, OperationalError, "does not support SSL")
    with pg.running(source):
        if args.smokes:
            env = dict(pg.env, BP_TEST_PG_ADMIN_DSN=pg.dsn(), PYTHONUTF8="1")
            entries = [["tools/smoke_pg_panel.py"], ["tools/smoke_pg_articles.py"], ["tools/smoke_pg_memories.py"]]
            if args.model_dir:
                for entry in entries[1:]:
                    entry.extend(["--model-dir", str(args.model_dir.resolve())])
            if args.capacity:
                entries.append(["tools/bench_pg_articles.py", str(args.model_dir.resolve())])
                entries.append(["tools/bench_pg_memories.py", str(args.model_dir.resolve())])
            for entry in entries:
                subprocess.run([sys.executable, "-B", "-X", "utf8", *entry], cwd=ROOT, env=env, check=True)
        pg.sql("CREATE DATABASE bp_business")
        sqlite, mid, article = fixture(root)
        migrate_fixture(sqlite, cfg.pg_dsn, keys)
        verify_tls(root, cfg, keys)
        if args.sqlite_snapshot:
            pg.sql("CREATE DATABASE bp_snapshot_rehearsal")
            target = pg.dsn("bp_snapshot_rehearsal")
            result = migrate(args.sqlite_snapshot, target, keys)
            assert migrate(args.sqlite_snapshot, target, keys, verify_only=True)["status"] == "verified"
            print("PASS: read-only SQLite snapshot reconciled in separate PG:", json.dumps(result, sort_keys=True))
        cfg.pg_dsn = verify_application_role(pg, cfg)
        verify_deploy_check(cfg, root, pg.env)
        run_app(cfg, mid, article, before_backup=True)
        pg.run("pg_basebackup", "-D", base, "-X", "stream", "-c", "fast")
        pg.run("pg_verifybackup", base)
        run_app(cfg, mid, article, before_backup=False)
        segment = pg.sql("SELECT pg_walfile_name(pg_create_restore_point(%s))", (TARGET,))
        store, _, _, _ = _make(cfg)
        with closing(store.db):
            store.set_state({"past_recovery_point": 1})
        pg.sql("SELECT pg_switch_wal()")
        deadline = time.monotonic() + 35
        while not (archive / segment).is_file():
            if time.monotonic() >= deadline:
                raise RuntimeError("未归档恢复点所在的 WAL 段")
            time.sleep(0.2)
    start = time.monotonic()
    shutil.copytree(base, restored)
    restore_port = free_port()
    helper = ROOT / "deploy" / "restore_wal.py"
    command = f'"{sys.executable}" "{helper.as_posix()}" "{archive.as_posix()}" "%f" "%p"'
    with (restored / "postgresql.auto.conf").open("a", encoding="utf-8") as file:
        file.write(f"\nport={restore_port}\narchive_mode=off\nrestore_command={setting(command)}\n"
                   f"recovery_target_name={setting(TARGET)}\nrecovery_target_action='promote'\n")
    (restored / "recovery.signal").touch()
    with pg.running(restored):
        deadline = time.monotonic() + 40
        while pg.sql("SELECT pg_is_in_recovery()", port=restore_port):
            if time.monotonic() >= deadline:
                raise RuntimeError("恢复库未到达指定恢复点")
            time.sleep(0.2)
        print(f"PASS: verified base backup and archived WAL to named restore point in {time.monotonic()-start:.1f}s")
        cfg.pg_dsn = make_conninfo(cfg.pg_dsn, port=restore_port)
        if args.fallback_root:
            # Import the actual unpacked release, keeping the harness out of its application module path.
            code = ("import os,sys; from pathlib import Path; sys.path.insert(0,os.getcwd()); "
                    "from bubblepost_pet.config import Config; import bubblepost_pet; "
                    "assert Path(bubblepost_pet.__file__).resolve().parents[1]==Path.cwd(); "
                    "sys.path.append(sys.argv[1]); from check_pg_business_recovery import verify_recovered; "
                    "verify_recovered(Config.from_env(),int(sys.argv[2]),int(sys.argv[3]))")
            env = dict(pg.env, BP_STORAGE_BACKEND="postgres", BP_PG_DSN=cfg.pg_dsn, BP_PG_DSN_FILE="",
                       BP_PG_KEYRING_FILE=str(keyring), BP_PG_CA_FILE=cfg.pg_ca_file,
                       BP_ARTICLE_MODEL_DIR=str(root / "unused-model"),
                       DB_PATH=cfg.db_path)
            subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code, str(ROOT / "tools"), str(mid), str(article)],
                           cwd=args.fallback_root, env=env, check=True)
        else:
            verify_recovered(cfg, mid, article)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite-snapshot", type=Path, help="只读核对额外的旧 SQLite 快照")
    parser.add_argument("--smokes", action="store_true", help="在新实例同时运行面板与索引回归")
    parser.add_argument("--model-dir", type=Path)
    parser.add_argument("--capacity", action="store_true", help="同时测量本机候选规模与并发")
    parser.add_argument("--fallback-root", type=Path, help="已解包的兼容回退版本目录")
    args = parser.parse_args()
    if args.capacity and not (args.smokes and args.model_dir):
        parser.error("--capacity 需要 --smokes 和 --model-dir")
    with tempfile.TemporaryDirectory(prefix="bp-business-recovery-") as temporary:
        root = Path(temporary).resolve()
        assert root.parent == Path(tempfile.gettempdir()).resolve() and root.name.startswith("bp-business-recovery-")
        rehearsal(root, args)
