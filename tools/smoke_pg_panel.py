"""Exercise the real panel against a new disposable PG database and synthetic keys."""
from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
import html
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bubblepost_pet.__main__ import _make
from bubblepost_pet.admin import AdminServer
from bubblepost_pet.config import Config
from bubblepost_pet.content import ContentChunk
from bubblepost_pet.pg_store import PgStore
from bubblepost_pet.memory_compression import MemoryCompression
from bubblepost_pet.qq_credentials import QQCredentials
from smoke_auth import FakeWorker
from smoke_memory_compression import Model
from smoke_rag_transition import ready


@contextmanager
def database(schema_path, key_id):
    try:
        from psycopg import connect
        from psycopg.conninfo import make_conninfo
    except ImportError:
        from psycopg2 import connect
        from psycopg2.extensions import make_dsn as make_conninfo
    admin = os.environ["BP_TEST_PG_ADMIN_DSN"]
    name = "bp_panel_test_" + uuid4().hex
    with closing(connect(admin)) as control, control.cursor() as sql:
        control.autocommit = True
        sql.execute(f'CREATE DATABASE "{name}"')
        try:
            dsn = make_conninfo(admin, dbname=name)
            with closing(connect(dsn)) as target, target.cursor() as init:
                target.autocommit = True
                init.execute(schema_path.read_text(encoding="utf-8-sig"))
                init.execute("INSERT INTO bubblepost_v1.crypto_key VALUES(%s,'AES-256-KW')", (key_id,))
            yield dsn
        finally:
            # This name was generated here and CREATE succeeded on this connection.
            sql.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def exercise(cfg):
    store, _, pet, _ = _make(cfg)
    server = AdminServer(cfg, store, pet)
    client = build_opener(ProxyHandler({}))
    listener = server.start()
    assert listener is not None
    base = f"http://127.0.0.1:{listener.server_port}"
    first, other = "group:onebot:10:1", "group:onebot:20:1"

    def page(path, form=None, **params):
        url = base + path + "?" + urlencode(dict(params, token=cfg.admin_token))
        request = Request(url, data=urlencode(form, doseq=True).encode() if form else None,
                          headers={"Origin": base} if form else {})
        with client.open(request, timeout=10) as response:
            assert response.status == 200
            return html.unescape(response.read().decode("utf-8"))

    try:
        page("/memory/add", dict(conv="group:1", text="held memory", kind="chat", weight=1))
        held = store.admin_record_page("memory", 1, 10)[2][0]
        assert held["pg_visibility"] == "review" and "held memory" in page("/memory/detail", id=held["id"])
        edit = dict(id=held["id"], conv=held["conv"], text="edited held memory", kind="chat", weight=2)
        page("/memory/update", edit)
        try:
            page("/memory/update", dict(edit, conv=first))
        except HTTPError as error:
            assert error.code == 409
        else:
            raise AssertionError("ordinary edit changed original ownership")
        assert store.admin_memory(held["id"])["pg_visibility"] == "review"
        page("/memory/add", dict(conv=first, text="fresh <memory>", kind="chat", weight=1))
        total, _, entries = store.admin_record_page("memory", 1, 10)
        mid = entries[0]["id"]
        assert total == 2 and "fresh <memory>" in page("/memory/detail", id=mid)
        assert "共 1 条" in page("/memory", q="<memory>")
        assert store.recall("", conv=first) == ["fresh <memory>"] and not store.recall("", conv=other)
        page("/memory/update", dict(id=mid, conv=first, text="after restart", kind="chat", weight=1))
        store.add_history("user", "held turn", "group:1")
        with store.db:
            store.db.query("ALTER TABLE bubblepost_v1.history ALTER COLUMN id RESTART WITH 100")
        store.add_history("user", "visible turn", first)
        with store.db:
            history_ids = store.db.query("SELECT id FROM bubblepost_v1.history ORDER BY id")
            assert [row["id"] for row in history_ids] == [1, 100]
        store.add_diary("private journal", "journal:onebot:10")
        assert [r["content"] for r in store.history(conv=first, for_model=True)] == ["visible turn"]
        assert not store.history(conv=other) and not store.history(conv="group:1")
        assert "held turn" in page("/memory/records", source="history")
        assert "private journal" in page("/memory/records", source="diary")
        with store.db:
            record, = store.db.query("SELECT * FROM bubblepost_v1.memory WHERE id=%s", (mid,))
            assert record["row_version"] == 2 and b"after restart" not in bytes(record["ciphertext"])
            assert record["conv_tag"] and "text" not in record
        second = PgStore(cfg.pg_dsn, cfg.pg_keyring_file)
        try:
            assert second.admin_memory(mid)["text"] == "after restart"
            try:
                with second.atomic():
                    second.set_state({"must_rollback": "true"})
                    second.add_memory("chat", "rolled back", conv=first)
                    raise ValueError("rollback fixture")
            except ValueError:
                pass
            assert "must_rollback" not in second.state() and second.recall("", conv=first) == ["after restart"]
            with ThreadPoolExecutor(2) as pool:
                work = [pool.submit(db.add_history, "user", label, first)
                        for db, label in ((store, "parallel A"), (second, "parallel B"))]
                for future in work:
                    future.result()
            assert len(second.history(conv=first)) == 3
            with second.db:
                backend = second.db.query("SELECT pg_backend_pid() AS pid")[0]["pid"]
            with store.db:
                store.db.query("SELECT pg_terminate_backend(%s, 3000)", (backend,))
            assert second.admin_memory(mid)["text"] == "after restart"
        finally:
            second.db.close()
        item, created = pet.content.db.enqueue("https://example.invalid/article", first, route="onebot:10")
        assert created
        item_id, generation = item["id"], item["generation"]
        article = SimpleNamespace(seq=0, text="article body")
        pet.content.db.save_fetched(item_id, platform="web", title="a", author="b", text=article.text,
            content_kind="text", content_hash="sample", chunks=[article], expected_generation=generation)
        pet.content.db.mark_ready(item_id, "summary", "note", [], generation)
        pet.content.db.update_item(item_id, title="new title", author="b", summary="new summary", reflection="note",
                                   topics=[], text=article.text)
        with store.reading_from([item_id]):
            store.add_memory("chat", "linked reading", conv=first)
        assert "linked reading" not in store.recall("", conv=first)
        with store.db:
            assert [r["revision"] for r in store.db.query(
                "SELECT revision FROM bubblepost_v1.content_version ORDER BY revision")] == [1, 2]
            assert store.db.query("SELECT revision FROM bubblepost_v1.content_chunk")[0]["revision"] == 2
        assert pet.content.db.delete(item_id) and not pet.content.db.get(item_id)
        receipt, new = pet.inbox.accept("onebot:10", first, "1", {"hello": "world"})
        assert new and pet.inbox.accept("onebot:10", first, "1", {}) == (receipt, False)
        assert pet.inbox.start(receipt)
        store.record_usage({"total_tokens": 12, "cost": 1.25}, purpose="test", conv=first)
        store.record_event("msg_in", conv=first, chars=8)
        assert store.usage_summary(0)["total_tokens"] == 12 and store.event_summary(0)["chars_in"] == 8
        assert server.qq_channel.password.credentials.status()["available"]
        assert "revision" in server.qq_channel.password.credentials.status(initialize=True)
        page("/memory/batch-delete", {"ids": [mid, held["id"]]})
        assert store.admin_record_page("memory", 1, 10)[0] == 0
        exercise_review(store, server, page, cfg)
        assert not Path(cfg.db_path).exists()
        wrong = Path(cfg.pg_keyring_file).with_name("wrong-index.json")
        keys = json.loads(Path(cfg.pg_keyring_file).read_text(encoding="utf-8"))
        keys["index_key_base64"] = base64.b64encode(secrets.token_bytes(32)).decode()
        wrong.write_text(json.dumps(keys), encoding="utf-8")
        try:
            PgStore(cfg.pg_dsn, wrong)
        except ValueError as error:
            assert "索引密钥" in str(error)
        else:
            raise AssertionError("PG accepted a different index key")
    finally:
        listener.shutdown()
        listener.server_close()
        server.qq_channel.close()
        store.db.close()


def exercise_review(store, server, page, cfg):
    group, other = "group:onebot:10:42", "group:onebot:20:42"
    store.add_memory("chat", "review fixture", conv="group:42")
    row = store.admin_record_page("memory", 1, 1)[2][0]
    mid = row["id"]
    detail = page("/memory/detail", id=mid)
    assert "确认归属并放行" in detail
    csrf = re.search(r'name="csrf" value="([^"]+)"', detail)[1]
    form = dict(source="memory", id=mid, version=row["pg_version"], csrf=csrf, action="release", destination=group)
    for bad, status in ((dict(csrf="wrong"), 403), (dict(destination="group:onebot:10:999"), 409),
                        (dict(version=20), 409)):
        try:
            page("/memory/review", dict(form, **bad))
        except HTTPError as error:
            assert error.code == status
        else:
            raise AssertionError("invalid review was accepted")
    assert "撤销放行" in page("/memory/review", form)
    page("/memory/review", form)
    assert "review fixture" in store.recall("", conv=group) and "review fixture" not in store.recall("", conv=other)
    released = store.admin_memory(mid)
    assert released["pg_version"] == row["pg_version"] + 1
    store.add_memory("chat", "same conversation", conv=group)
    peer = store.admin_record_page("memory", 1, 1)[2][0]
    draft = server.compression.prepare([released, peer], {"selection": "测试"})
    second = PgStore(cfg.pg_dsn, cfg.pg_keyring_file)
    try:
        assert "review fixture" in second.recall("", conv=group)
        revoke = dict(form, action="revoke", version=released["pg_version"], destination="")
        page("/memory/review", revoke)
        page("/memory/review", revoke)
        assert "review fixture" not in second.recall("", conv=group)
        assert second.admin_memory(mid)["conv"] == "group:42"
        assert server.compression.get(draft)["status"] == "conflict"
        # Correct a bot assignment only after revocation, using the original peer.
        page("/memory/review", dict(form, version=second.admin_memory(mid)["pg_version"], destination=other))
        assert "review fixture" in second.recall("", conv=other) and "review fixture" not in second.recall("", conv=group)
        store.add_memory("chat", "second review fixture", conv=other)
        sources = [r for r in store.admin_record_page("memory", 1, 10)[2] if r["conv"] == other]
        model = Model()
        model.respond = lambda rows: {"summary": "合并后的复核记忆"}
        compression = MemoryCompression(store, model)
        merged_draft = compression.prepare(sources, {"selection": "合成测试"})
        compression.start(merged_draft)
        deadline = time.monotonic() + 8
        while (details := compression.get(merged_draft))["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert details["status"] == "ready", details["error"]
        assert compression.confirm(merged_draft, details["groups"][0]["summary"]) == {"removed": 2, "inserted": 1}
        merged = second.admin_record_page("memory", 1, 1)[2][0]
        assert merged["pg_reviewable"] and "合并后的复核记忆" in second.recall("", conv=other)
        assert not second.admin_memory(mid) and "合并后的复核记忆" not in second.recall("", conv=group)
        page("/memory/review", dict(form, id=merged["id"], version=merged["pg_version"], action="revoke"))
        assert "合并后的复核记忆" not in second.recall("", conv=other)
        store.add_history("user", "review history", "private:91")
        store.add_diary("review journal", "legacy")
        # Earlier SQLite diary exports had no conv field at all.
        with store.db:
            raw, = store.db.query("SELECT * FROM bubblepost_v1.diary ORDER BY id DESC LIMIT 1")
            legacy = store.db.keys.open("diary", raw)
            legacy.pop("conv")
            store.db._save("diary", legacy, raw)
        for table, dest, marker in (("history", "private:onebot:10:91", "review history"),
                                    ("diary", "journal:onebot:10", "review journal")):
            old = store.admin_record_page(table, 1, 1)[2][0]
            assert marker in page("/memory/records", source=table)
            fields = dict(form, source=table, id=old["id"], version=old["pg_version"], destination=dest)
            page("/memory/review", fields)
            values = second.history(conv=dest) if table == "history" else second.recent_diary(conv=dest)
            assert marker in str(values)
            page("/memory/review", dict(fields, action="revoke", version=old["pg_version"] + 1))
            values = second.history(conv=dest) if table == "history" else second.recent_diary(conv=dest)
            assert marker not in str(values)
            if table == "diary":
                assert "conv" not in second.admin_record_page("diary", 1, 1)[2][0]
    finally:
        second.db.close()
    print("PASS: ownership review, stale forms, idempotency, draft invalidation and revocation after confirmed compression")


@contextmanager
def fixture_config(schema, model_dir=""):
    with TemporaryDirectory(prefix="bp-panel-test-") as tmp:
        key_id = str(uuid4())
        keyring = Path(tmp) / "keyring.json"
        keyring.write_text(json.dumps(dict(format="bubblepost-local-keyring/v1", key_id=key_id,
            wrapping_key_base64=base64.b64encode(secrets.token_bytes(32)).decode(),
            index_key_base64=base64.b64encode(secrets.token_bytes(32)).decode())), encoding="utf-8")
        with database(schema, key_id) as dsn:
            yield Config(storage_backend="postgres", pg_dsn=dsn, pg_keyring_file=str(keyring),
                         db_path=str(Path(tmp) / "unused.db"), go_usage_probe=False, admin_enabled=True,
                         admin_host="127.0.0.1", admin_port=0, admin_token="synthetic-panel-token",
                         article_model_dir=model_dir)


def restart_services(cfg):
    cfg.content_auth_enabled = True
    cfg.content_auth_key_file = str(Path(cfg.db_path).with_name("site-master.key"))
    group, parent = "group:onebot:700:42", "synthetic-restart"
    url = "https://www.bilibili.com/video/BVfixture"
    cookies = [dict(name="SESSDATA", value="synthetic-cookie", domain=".bilibili.com", path="/",
                    secure=True, expires=time.time() + 3600)]
    store, _, pet, _ = _make(cfg)
    with closing(store.db):
        qq = QQCredentials(Path(cfg.db_path), store=store)
        qq.save("10001", "a" * 32, expected_revision=qq.status(initialize=True)["revision"])
        auth = pet.content.auth
        auth.worker_factory = FakeWorker
        with patch.object(auth, "availability", return_value=(True, "")):
            session = auth.start("bilibili")
        auth.session_succeeded(session["id"], cookies)
        cred_id = auth.db.account("bilibili")["credential_id"]
        saved = Path(auth.secrets.root) / (cred_id + ".bin")
        assert b"synthetic-cookie" not in saved.read_bytes()
        ready(pet.content.db, "https://example.invalid/restart", group, "延迟回执",
              [ContentChunk(0, "合成投递")], parent=parent)
        assert pet.content.db.claim_notification("onebot:700", parent, prepare=True)["binding_conv"] == group
    store, _, pet, _ = _make(cfg)
    with closing(store.db):
        qq = QQCredentials(Path(cfg.db_path), store=store)
        assert qq.read()["password_md5"] == "a" * 32 and qq.status()["uin"] == "10001"
        qq.forget()
        auth = pet.content.auth
        assert "synthetic-cookie" in auth.headers_for(url)["Cookie"]
        auth.revoke("bilibili")
        auth.session_succeeded(session["id"], cookies)
        assert not saved.exists() and auth.db.account("bilibili")["status"] == "revoked"
        pet.content.db.recover()
        pet.conv_sender = AsyncMock(return_value=True)
        pet.content.delivery_route = lambda: "onebot:701"
        assert not asyncio.run(pet.content.run_once(pet, parent))
        pet.conv_sender.assert_not_awaited()
        pet.content.delivery_route = lambda: "onebot:700"
        with patch.object(pet.content, "render_notification", return_value="原会话测试回执"):
            assert asyncio.run(pet.content.run_once(pet, parent))
        assert not asyncio.run(pet.content.run_once(pet, parent))
        pet.conv_sender.assert_awaited_once_with("原会话测试回执", group)
    store, _, pet, _ = _make(cfg)
    with closing(store.db):
        assert not QQCredentials(Path(cfg.db_path), store=store).status()["saved"]
        assert not pet.content.auth.headers_for(url) and pet.content.auth.db.account("bilibili")["status"] == "revoked"
        assert not pet.content.db.claim_notification("onebot:700", parent)
        assert not Path(cfg.db_path).exists()
    print("PASS: synthetic QQ credential reuse/forget, site revoke and late callback, restart delivery once to original group")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("schema", type=Path, nargs="?",
                        default=Path(__file__).resolve().parents[1] / "deploy" / "01_init.sql",
                        help="encrypted schema DDL (defaults to the packaged deploy/01_init.sql)")
    args = parser.parse_args()
    with fixture_config(args.schema) as cfg:
        exercise(cfg)
    with fixture_config(args.schema) as cfg:
        restart_services(cfg)
    print("PASS: PG panel CRUD, ciphertext, reconnect, rollback, concurrent IDs, account isolation and source deletion")
