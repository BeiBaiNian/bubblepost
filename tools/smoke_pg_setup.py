"""只在全新临时集群测试部署向导的只读判定、空快照导入及 TLS 预检。"""
from __future__ import annotations

import json
from datetime import date
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from unittest.mock import patch

from psycopg.conninfo import make_conninfo

from check_pg_business_recovery import LocalPostgres, ROOT
from bubblepost_pet.pg_migrate import begin_import, check_empty, new_keyring
from bubblepost_pet.pg_records import RecordKeys
from bubblepost_pet.pg_store import PgStore
from bubblepost_pet.config import Config
from bubblepost_pet.llm import ModelSettings
from bubblepost_pet.quota import spending


def exercise(pg, root):
    # 执行与容器完全相同的建角色 SQL，只替换临时密码文件的挂载位置。
    password = root / "app-password"
    password.write_text(pg.password + "\n", encoding="ascii")
    script = (ROOT / "deploy/pg-init/00-app-role.sh").read_text(encoding="utf-8")
    sql = script.split("<<'SQL'\n", 1)[1].split("\nSQL", 1)[0]
    init = root / "role.sql"
    init.write_text(sql.replace("/run/bubblepost-pg/app-password", password.as_posix().replace("'", "''")),
                    encoding="utf-8")
    pg.run("psql", "-X", "-v", "ON_ERROR_STOP=1", "-f", init)
    pg.run("psql", "-X", "-v", "ON_ERROR_STOP=1", "-f", ROOT / "deploy/01_init.sql")
    pg.run("psql", "-X", "-v", "app_role=bubblepost_app", "-f", ROOT / "deploy/grants.sql")
    app, role, ring = root / "dsn", root / "dsn-migrate", root / "keyring.json"
    dsn = make_conninfo(pg.dsn(), user="bubblepost_app")
    app.write_text(dsn, encoding="utf-8")
    role.write_text(pg.dsn(), encoding="utf-8")
    new_keyring(ring)
    env = dict(os.environ, PYTHONPATH=str(ROOT), BP_STORAGE_BACKEND="postgres",
               BP_PG_DSN_FILE=str(app), BP_PG_KEYRING_FILE=str(ring), BP_PG_CA_FILE=str(pg.ca))

    def run(action, *, ok=True, **extra):
        command = [sys.executable, "-B", "-X", "utf8", "-m", "bubblepost_pet.pg_migrate", action]
        if action == "init":
            command.append(str(role))
        result = subprocess.run(command, env={**env, **extra}, cwd=root, capture_output=True, timeout=45)
        assert pg.password.encode() not in result.stdout + result.stderr
        if (result.returncode == 0) != ok:
            raise AssertionError((action, result.stderr.decode("utf-8", "replace")[-700:]))

    def markers():
        return pg.sql("SELECT ARRAY[(SELECT count(*) FROM bubblepost_v1.crypto_key), "
                      "(SELECT count(*) FROM bubblepost_v1.import_checkpoint), "
                      "(SELECT count(*) FROM bubblepost_v1.import_batch), "
                      "(SELECT count(*) FROM bubblepost_v1.state)]")

    run("check", ok=False)
    run("check-empty")
    app.write_text(make_conninfo(dsn, options="-c default_transaction_read_only=on"), encoding="utf-8")
    run("check-empty", ok=False)
    app.write_text(dsn, encoding="utf-8")
    run("init", ok=False)
    env["BP_SETUP_CONFIRM_INIT"] = "YES"
    target = check_empty(dsn, str(pg.ca))
    pg.sql("UPDATE bubblepost_v1.ingress_control SET paused=true")
    try:
        begin_import(pg.dsn(), RecordKeys(ring), b"x" * 32, ca_file=str(pg.ca), fresh_target=target)
    except ValueError as exc:
        assert "业务" in str(exc)
    else:
        raise AssertionError("预检后新写入的业务状态未阻止导入")
    run("check-empty", ok=False)
    run("init", ok=False)
    pg.sql("UPDATE bubblepost_v1.ingress_control SET paused=false")
    role.write_text(make_conninfo(pg.dsn(), dbname="wrong_db"), encoding="utf-8")
    run("init", ok=False)
    role.write_text(pg.dsn(), encoding="utf-8")
    assert markers() == [0, 0, 0, 0]
    pg.sql("INSERT INTO bubblepost_v1.crypto_key VALUES(%s,'AES-256-KW')", (RecordKeys(ring).id,))
    run("init", ok=False)
    wrong = root / "other.json"
    new_keyring(wrong)
    run("init", ok=False, BP_PG_KEYRING_FILE=str(wrong))
    assert markers() == [1, 0, 0, 0]
    pg.sql("DELETE FROM bubblepost_v1.crypto_key")
    print("PASS  服务建角色及授权通过，未确认、并发写入、已有状态、目标不符、已有同一或不同密钥均拒绝导入")
    run("init")
    run("check")
    before = markers()
    assert before[:3] == [1, 0, 1]
    run("init", ok=False)
    run("check-empty", ok=False)
    run("check", ok=False, BP_PG_KEYRING_FILE=str(wrong))
    other_keys = json.loads(wrong.read_bytes())
    other_keys["key_id"] = RecordKeys(ring).id
    wrong.write_text(json.dumps(other_keys), encoding="utf-8")
    run("check", ok=False, BP_PG_KEYRING_FILE=str(wrong))
    run("check", ok=False, BP_PG_CA_FILE=str(root / "missing.pem"))
    app.write_text(make_conninfo(dsn, sslmode="disable"), encoding="utf-8")
    run("check", ok=False)
    assert markers() == before
    print("PASS  空快照导入、验证、应用角色 verify-full 通过，重复初始化、错密钥、缺 CA、禁用 TLS 被拒绝")
    store = PgStore(dsn, str(ring), ca_file=str(pg.ca))
    try:
        cfg = Config(opencode_api_key="fixture-go", deepseek_api_key="fixture-deep")
        models = ModelSettings(cfg, store)
        models.change("provider", {"target": "deepseek", "provider": "opencode", "revision": ""})
        store.record_usage({"billing_source": "go", "allowance": .75, "model": "glm-5.3-flash"})
        store.record_usage({"billing_source": "deepseek", "cost": .25, "prompt_tokens": 1000,
                            "cached_tokens": 500, "model": "deepseek-flash"}, purpose="chat")
        store.record_usage({"billing_source": "deepseek_unrated", "model": "new-model"}, purpose="diary")
        assert store.usage_summary(0, "deepseek")["unrated"] == 1
        assert store.usage_windows()["month"]["calls"] == 1
        assert store.overview(provider="deepseek")["windows"]["today"]["usage"]["cost"] == .25
        stats = spending(store, date.today(), date.today())
        assert stats["models"]["deepseek-flash"]["cached_tokens"] == 500
        assert stats["total"]["calls"] == 2 and stats["purposes"]["diary"]["unrated"] == 1
    finally:
        store.db.close()
    reopened = PgStore(dsn, str(ring), ca_file=str(pg.ca))
    try:
        cfg = Config(opencode_api_key="fixture-go", deepseek_api_key="fixture-deep")
        ModelSettings(cfg, reopened)
        assert cfg.provider == "deepseek" and "fixture" not in reopened.state_value("llm_runtime")
        from smoke_memory_governance import exercise as check_governance
        check_governance(reopened, pg=True)
        print("PASS  应用角色归并密文、索引重建、连续猜数和指令无痕")
    finally:
        reopened.db.close()
    print("PASS  应用角色读写加密渠道设置、跨连接恢复、按渠道和日期统计用量")


def main():
    port = 55432
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", port))
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("PG", "BP_", "ADMIN_", "ONEBOT_"))}
    with tempfile.TemporaryDirectory(prefix="bubblepost-pg-setup-") as folder, patch.object(os, "environ", clean):
        root = Path(folder)
        pg = LocalPostgres(root, port=port)
        data, archive = root / "pgdata", root / "archive"
        archive.mkdir()
        pg.initialize(data, archive)
        with pg.running(data):
            assert pg.sql("SELECT inet_server_port()") == port
            exercise(pg, root)


if __name__ == "__main__":
    main()
