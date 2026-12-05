"""Exercise the real panel against a new disposable PG database and synthetic keys."""
from __future__ import annotations

import argparse
import base64
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
import html
import json
import os
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import urlencode
from urllib.request import build_opener, ProxyHandler
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bubblepost_pet.__main__ import _make
from bubblepost_pet.admin import AdminServer
from bubblepost_pet.config import Config
from bubblepost_pet.pg_store import PgStore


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
        with client.open(url, data=urlencode(form, doseq=True).encode() if form else None, timeout=10) as response:
            assert response.status == 200
            return html.unescape(response.read().decode("utf-8"))

    try:
        page("/memory/add", dict(conv="group:1", text="held memory", kind="chat", weight=1))
        held = store.admin_record_page("memory", 1, 10)[2][0]
        assert held["pg_visibility"] == "review" and "held memory" in page("/memory/detail", id=held["id"])
        page("/memory/update", dict(id=held["id"], conv=first, text="edited held memory", kind="chat", weight=2))
        assert store.admin_memory(held["id"])["pg_visibility"] == "review"
        page("/memory/add", dict(conv=first, text="fresh <memory>", kind="chat", weight=1))
        total, _, entries = store.admin_record_page("memory", 1, 10)
        mid = entries[0]["id"]
        assert total == 2 and "fresh <memory>" in page("/memory/detail", id=mid)
        assert "共 1 条" in page("/memory", q="<memory>")
        assert store.recall("", conv=first) == ["fresh <memory>"] and not store.recall("", conv=other)
        page("/memory/update", dict(id=mid, conv=first, text="after restart", kind="chat", weight=1))
        store.add_history("user", "visible turn", first)
        store.add_history("user", "held turn", "group:1")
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("schema", type=Path, nargs="?",
                        default=Path(__file__).resolve().parents[1] / "deploy" / "01_init.sql",
                        help="encrypted schema DDL (defaults to the packaged deploy/01_init.sql)")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="bp-panel-test-") as tmp:
        key_id = str(uuid4())
        keyring = Path(tmp) / "keyring.json"
        keyring.write_text(json.dumps(dict(format="bubblepost-local-keyring/v1", key_id=key_id,
            wrapping_key_base64=base64.b64encode(secrets.token_bytes(32)).decode(),
            index_key_base64=base64.b64encode(secrets.token_bytes(32)).decode())), encoding="utf-8")
        with database(args.schema, key_id) as dsn:
            cfg = Config(storage_backend="postgres", pg_dsn=dsn, pg_keyring_file=str(keyring),
                         db_path=str(Path(tmp) / "unused.db"), go_usage_probe=False, admin_enabled=True,
                         admin_host="127.0.0.1", admin_port=0, admin_token="synthetic-panel-token")
            exercise(cfg)
    print("PASS: PG panel CRUD, ciphertext, reconnect, rollback, concurrent IDs, account isolation and source deletion")
