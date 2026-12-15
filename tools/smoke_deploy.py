"""统一 Compose 与单机 NapCat 配置渲染的离线测试。"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, os.fspath(ROOT))
from bubblepost_pet.config import Config
from tools.smoke_wizard import wizard_checks

spec = importlib.util.spec_from_file_location("render_config", ROOT / "deploy" / "render_config.py")
module = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(module)

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, note: str = "") -> None:
    CHECKS.append((name, bool(ok), note))


PRIVATE_DIRS = ("data/", "secrets/", "backups/", "pg-keys/")
PRIVATE_NAMES = {".env", "dsn", "dsn-migrate", "server.key", "postgres-superuser-password", "app-password"}
PRIVATE_SUFFIXES = (".db", ".db-wal", ".db-shm", ".pem", ".key", ".p12", ".pfx", ".crt", ".pgpass", ".env")


def is_private_path(path: str) -> bool:
    """真实私有文件名不得被版本库跟踪；公开模板必须带 .example 后缀。"""
    name = path.rsplit("/", 1)[-1]
    if name.endswith(".example") or name.endswith(".example.md"):
        return False
    if path.startswith(PRIVATE_DIRS) or "/secrets/" in path:
        return True
    if name in PRIVATE_NAMES or name.endswith(PRIVATE_SUFFIXES):
        return True
    if "keyring" in name and name.endswith(".json"):
        return True
    return name.endswith(".md") and path != "README.md" and not (
        path.startswith("docs/") and name.endswith(".example.md"))


def git_tracked() -> list[str] | None:
    """返回 Git 跟踪的文件列表；不是 Git 检出时返回 None。"""
    try:
        result = subprocess.run(["git", "-C", os.fspath(ROOT), "ls-files"], capture_output=True,
                                text=True, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return [line for line in result.stdout.splitlines() if line]


def file_settings(root: Path) -> None:
    project = root / "checkout"
    project.mkdir()
    data = root / "persisted data"
    private = root / "private files"
    private.mkdir()
    (data / "secrets").mkdir(parents=True)
    files = {
        "ADMIN_TOKEN": private / "admin",
        "ONEBOT_TOKEN": data / "secrets" / "onebot-token",
        "DEEPSEEK_API_KEY": private / "model",
        "OPENCODE_API_KEY": private / "go-key",
    }
    for name, path in files.items():
        path.write_bytes(("\ufefffixture-" + name + "\r\n").encode())
    env_path = project / ".env"
    env_path.write_text(
        "BP_DATA_DIR='./unused'\nBP_APP_SECRETS_DIR='../private files'\n"
        "ADMIN_TOKEN_FILE=/run/bubblepost-secrets/admin\n"
        "ONEBOT_TOKEN_FILE=/app/data/secrets/onebot-token\n"
        "DEEPSEEK_API_KEY_FILE=/run/bubblepost-secrets/model\n"
        "OPENCODE_API_KEY_FILE=/run/bubblepost-secrets/go-key\n", encoding="utf-8",
    )
    originals = {name: path.read_bytes() for name, path in files.items()}
    with patch.object(os, "environ", {"BP_DATA_DIR": ".."}):
        try:
            module.render(project)
        except ValueError as exc:
            check("数据卷拒绝挂载整个项目的上级目录", "BP_DATA_DIR" in str(exc))
        else:
            check("数据卷拒绝挂载整个项目的上级目录", False)
    with patch.object(os, "environ", {"BP_DATA_DIR": "../persisted data"}):
        first = module.render(project)
        env = env_path.read_bytes()
        again = module.render(project)
        config = json.loads((data / "napcat/config/onebot11.json").read_bytes())
        check("自定义数据卷用于渲染，环境覆盖 .env", Path(first["data_dir"]) == data
              and all((data / "napcat" / child).is_dir() for child in ("qq", "config", "plugins"))
              and not (project / "data").exists() and not (project / "unused").exists())
        check("四个文件密钥均未写回 .env，重复渲染保留源文件", first == again
              and first["admin_token"] == "fixture-ADMIN_TOKEN" and env == env_path.read_bytes()
              and all(b"fixture-" not in line for line in env.splitlines())
              and all(path.read_bytes() == originals[name] for name, path in files.items()))
        check("NapCat 收发使用文件中的 OneBot 令牌", all(
            config["network"][side][0]["token"] == "fixture-ONEBOT_TOKEN"
            for side in ("httpServers", "httpClients")))
        before = (data / "napcat/config/onebot11.json").read_bytes()
        for key in ("OPENCODE_API_KEY", "DEEPSEEK_API_KEY"):
            files[key].write_bytes(b"")
            try:
                module.render(project)
            except ValueError as exc:
                refused = key + "_FILE" in str(exc) and "fixture-" not in str(exc)
            else:
                refused = False
            files[key].write_bytes(originals[key])
            check(f"渲染器拒绝空 {key}_FILE，保留原配置", refused and env_path.read_bytes() == env
                  and (data / "napcat/config/onebot11.json").read_bytes() == before)
        files["ONEBOT_TOKEN"].unlink()
        try:
            module.render(project)
        except ValueError as exc:
            refused = "ONEBOT_TOKEN_FILE" in str(exc) and "fixture-" not in str(exc)
        else:
            refused = False
        check("缺少已配置文件时中止且保留现有令牌", refused and env == env_path.read_bytes()
              and (data / "napcat/config/onebot11.json").read_bytes() == before and not files["ONEBOT_TOKEN"].exists())

    files["ONEBOT_TOKEN"].write_bytes(originals["ONEBOT_TOKEN"])
    runtime = {name + "_FILE": str(path) for name, path in files.items()}
    runtime["QQ_LOGIN_KEY_FILE"] = str(private / "qq.key")
    with patch.object(os, "environ", runtime), patch("bubblepost_pet.config.load_dotenv"):
        cfg = Config.from_env()
        check("应用读取双渠道凭据，默认使用 OpenCode",
              (cfg.admin_token, cfg.onebot_token, cfg.deepseek_api_key, cfg.opencode_api_key)
              == tuple("fixture-" + name for name in files) and cfg.api_key == cfg.opencode_api_key
              and cfg.qq_login_key_file == runtime["QQ_LOGIN_KEY_FILE"])
        with patch.dict(os.environ, {name: "direct-" + name for name in files}):
            cfg = Config.from_env()
            check("旧明文设置优先", (cfg.admin_token, cfg.onebot_token, cfg.deepseek_api_key, cfg.opencode_api_key)
                  == tuple("direct-" + name for name in files))
            with patch.dict(os.environ, {"LLM_API_KEY": "alias"}):
                check("保留 LLM_API_KEY 优先级", Config.from_env().deepseek_api_key == "alias")
        for bad in (b" \n", b"x" * 4097, b"\xff"):
            files["ONEBOT_TOKEN"].write_bytes(bad)
            try:
                Config.from_env()
            except ValueError as exc:
                if "ONEBOT_TOKEN_FILE" in str(exc):
                    continue
            check("损坏的 OneBot 文件阻止无鉴权启动", False)
            break
        else:
            check("空、过长和非 UTF-8 文件都阻止无鉴权启动", True)


def compose_configs(root: Path, command: list[str]) -> None:
    project = root / "compose-project"
    (project / "deploy").mkdir(parents=True)
    shutil.copy2(ROOT / "docker-compose.yml", project)
    for path in (ROOT / "deploy").glob("compose.*.yml"):
        shutil.copy2(path, project / "deploy")
    data = root / "persisted data"
    private = root / "private files"
    for mode in ("sqlite", "host", "external", "service"):
        data_setting = "" if mode == "sqlite" else data.as_posix()
        private_setting = "" if mode in ("sqlite", "host") else private.as_posix()
        host_data = data if data_setting else project / "data"
        host_secrets = private if private_setting else host_data / "secrets"
        (project / ".env").write_text(
            f"BP_DATA_DIR='{data_setting}'\nBP_APP_SECRETS_DIR='{private_setting}'\n"
            "BP_PG_SECRETS_DIR=./pg-secrets\nBP_PG_SERVICE_DATA_DIR=./pg-data\nNAPCAT_WEBUI_TOKEN=fixture-ui\n"
            "ONEBOT_TOKEN_FILE=/app/data/secrets/onebot-token\nADMIN_TOKEN_FILE=/run/bubblepost-secrets/admin\n"
            "DEEPSEEK_API_KEY_FILE=/run/bubblepost-secrets/model\n"
            "OPENCODE_API_KEY_FILE=/run/bubblepost-secrets/go-key\n", encoding="utf-8")
        flags = ["-f", "docker-compose.yml"]
        if mode != "sqlite":
            flags.extend(["-f", "deploy/compose.pg.yml"])
        if mode in ("host", "service"):
            flags.extend(["-f", f"deploy/compose.pg-{mode}.yml"])
        result = subprocess.run([*command, *flags, "config", "--format", "json"], cwd=project,
                                env=os.environ.copy(), capture_output=True, check=True, timeout=30)
        services = json.loads(result.stdout)["services"]
        app = services["bubblepost"]
        mounts = {m["target"]: m for m in app["volumes"]}
        site = mounts["/run/bubblepost-secrets"]
        env = app["environment"]
        check(f"Compose {mode} 场景的卷和文件令牌", Path(mounts["/app/data"]["source"]) == host_data
              and Path(site["source"]) == host_secrets and site["read_only"]
              and {Path(m["source"]) for m in services["napcat"]["volumes"]} == {
                  host_data / "napcat" / name for name in ("qq", "config", "plugins")}
              and all(not env[name] and env[name + "_FILE"] for name in
                      ("ADMIN_TOKEN", "ONEBOT_TOKEN", "DEEPSEEK_API_KEY", "OPENCODE_API_KEY"))
              and env["BP_STORAGE_BACKEND"] == ("sqlite" if mode == "sqlite" else "postgres")
              and ("postgres" in services) == (mode == "service")
              and ("/run/bubblepost-pg/keyring.json" in mounts) == (mode != "sqlite"))
        if mode != "sqlite":
            flags[1] = "deploy/compose.pg-setup.yml"
            result = subprocess.run([*command, "--project-directory", str(project), *flags,
                                     "config", "--format", "json"], cwd=project, env=os.environ.copy(),
                                    capture_output=True, check=True, timeout=30)
            setup = json.loads(result.stdout)["services"]
            probe = setup["bubblepost"]
            check(f"Compose {mode} 预检隔离数据卷和应用令牌", "napcat" not in setup
                  and probe["build"] == app["build"] and "ADMIN_TOKEN" not in probe["environment"]
                  and {v["target"] for v in probe["volumes"]} == {
                      "/run/bubblepost-pg/" + name for name in ("dsn", "ca.pem", "keyring.json")})


def run_checks(root: Path, compose_bin: str | None) -> int:
    (root / ".env.example").write_text(
        "ADMIN_PORT=5800\nNAPCAT_AUTO_LOGIN_UIN=\n"
        "NAPCAT_WEBUI_TOKEN=   # 空值注释不能成为 token\n"
        "ONEBOT_TOKEN=   # 空值注释不能成为 token\n"
        "ADMIN_TOKEN=   # 空值注释不能成为 token\n", encoding="utf-8",
    )
    first = module.render(root)
    env = (root / ".env").read_text(encoding="utf-8")
    webui_path = root / "data" / "napcat" / "config" / "webui.json"
    onebot_path = root / "data" / "napcat" / "config" / "onebot11.json"
    webui = json.loads(webui_path.read_text(encoding="utf-8"))
    onebot = json.loads(onebot_path.read_text(encoding="utf-8"))
    token = webui["token"]
    check("渲染器只将新令牌的文件路径写入 .env",
          all(value not in env for value in (token, first["admin_token"],
              onebot["network"]["httpServers"][0]["token"]))
          and all(key + "_FILE=data/secrets/" in env for key in module.TOKEN_FILES))
    check("首次生成管理凭据", len(token) >= 32 and len(first["admin_token"]) >= 32)
    check("Compose WebUI 仅容器监听", webui["host"] == "0.0.0.0" and webui["port"] == 6099
          and webui["enable2FA"] is False)
    server = onebot["network"]["httpServers"][0]
    client = onebot["network"]["httpClients"][0]
    check("OneBot 服务端与事件闭环", server["host"] == "0.0.0.0" and server["port"] == 3000
          and client["url"] == "http://bubblepost:5700/" and client["token"] == server["token"])
    check("密钥不硬编码进 Compose", token not in (ROOT / "docker-compose.yml").read_text(encoding="utf-8"))

    per_uin = root / "data" / "napcat" / "config" / "onebot11_12345678.json"
    per_uin.write_text(json.dumps({"network": {"websocketServers": [{"name": "保留"}]}, "musicSignUrl": "https://example.invalid"}), encoding="utf-8")
    webui["autoLoginAccount"] = "12345678"
    webui_path.write_text(json.dumps(webui), encoding="utf-8")
    module.render(root)
    check("重复渲染不轮换密钥", json.loads(webui_path.read_text(encoding="utf-8"))["token"] == token)
    merged = json.loads(per_uin.read_text(encoding="utf-8"))
    check("已有账号配置保留无关项", merged["network"]["websocketServers"][0]["name"] == "保留"
          and merged["musicSignUrl"] == "https://example.invalid"
          and merged["network"]["httpClients"][0]["url"] == "http://bubblepost:5700/")
    check("未指定自动账号时保留已有值", json.loads(webui_path.read_text(encoding="utf-8"))["autoLoginAccount"] == "12345678")

    windows_dir = root / "data" / "windows-napcat"
    module.render(root, napcat_dir=windows_dir, loopback=True)
    windows_webui = json.loads((windows_dir / "config" / "webui.json").read_text(encoding="utf-8"))
    windows_onebot = json.loads((windows_dir / "config" / "onebot11.json").read_text(encoding="utf-8"))
    check("单机仅回环监听", windows_webui["host"] == "127.0.0.1"
          and windows_onebot["network"]["httpServers"][0]["host"] == "127.0.0.1"
          and windows_onebot["network"]["httpClients"][0]["url"] == "http://127.0.0.1:5700/")

    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    template = (ROOT / ".env.example").read_text(encoding="utf-8")
    check("双渠道模型、网关和凭据配置穿透 Compose", all(
        key + "=" in template and key + ": $" + "{" + key + ":-}" in compose
        for provider in ("OPENCODE", "DEEPSEEK") for key in (
            provider + "_API_KEY", provider + "_API_KEY_FILE", provider + "_BASE_URL", provider + "_MODEL")))
    check("NapCat 和 OneBot 不发布主机端口", compose.count("ports:") == 1
          and "${BUBBLEPOST_BIND:-127.0.0.1}" in compose and "6099:" not in compose and "3000:" not in compose)
    check("BubblePost 与 NapCat 数据持久化", "source: ${BP_DATA_DIR:-./data}" in compose
          and all(f"source: ${{BP_DATA_DIR:-./data}}/napcat/{part}" in compose for part in ("qq", "config", "plugins"))
          and "bubblepost-data:/app/data" not in compose
          and "/app/.config/QQ" in compose and "/app/napcat/config" in compose)
    check("NapCat 健康检查不依赖 Node", '["CMD", "bash", "-c", "exec 3<>/dev/tcp/127.0.0.1/6099"]' in compose
          and '["CMD", "node"' not in compose)
    wizard_checks(root, check)
    pg_host = (ROOT / "deploy" / "compose.pg-host.yml").read_text(encoding="utf-8")
    pg_service = (ROOT / "deploy" / "compose.pg-service.yml").read_text(encoding="utf-8")
    pg_overlay = (ROOT / "deploy" / "compose.pg.yml").read_text(encoding="utf-8")
    check("PG 三种连接方式各有覆盖配置", "host.docker.internal:host-gateway" in pg_host
          and "pg_internal" in pg_service and "service_healthy" in pg_service)
    check("PG 服务模式不发布端口且只读挂载密钥", "ports:" not in pg_service
          and "read_only: true" in pg_service and "create_host_path: false" in pg_service)
    setup = (ROOT / "deploy" / "compose.pg-setup.yml").read_text(encoding="utf-8")
    check("PG 预检同源码构建且隔离应用数据与令牌", "BP_PG_IMAGE" not in pg_overlay
          and "dockerfile: deploy/Dockerfile" in setup and "env_file:" not in setup
          and "volumes:" not in setup and "napcat:" not in setup)
    check("PG 服务只挂载自身需要的凭据", all(
        f"target: /run/bubblepost-pg/{name}" in pg_overlay and f"target: /run/bubblepost-pg/{name}" not in pg_service
        for name in ("dsn", "keyring.json", "ca.pem")) and all(
        f"target: /run/bubblepost-pg/{name}" in pg_service and f"target: /run/bubblepost-pg/{name}" not in pg_overlay
        for name in ("server.key", "server.crt", "postgres-superuser-password", "app-password")))
    file_settings(root)
    if compose_bin:
        compose_configs(root, [compose_bin])
    elif shutil.which("docker") and subprocess.run(["docker", "compose", "version"], capture_output=True).returncode == 0:
        compose_configs(root, ["docker", "compose"])
    tracked = git_tracked()
    if tracked is None:
        check("版本库未跟踪私有文件名", not (ROOT / ".git").exists(), "未取得 Git 清单")
    else:
        leaked = [path for path in tracked if is_private_path(path)]
        check("版本库未跟踪私有文件名（真实文件不得进入版本库）", not leaked, ", ".join(leaked[:5]))

    ok_all = True
    for name, ok, note in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {note}")
        ok_all = ok_all and ok
    print(f"\n{len(CHECKS)} 项检查｜SMOKE: {'PASS' if ok_all else 'FAIL'}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compose", help="用指定的独立 Compose v2 可执行文件校验配置")
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("BP_", "ADMIN_", "ONEBOT_", "NAPCAT_", "OPENCODE_", "DEEPSEEK_", "LLM_", "BUBBLEPOST_", "COMPOSE_"))}
    with tempfile.TemporaryDirectory(prefix="bubblepost-deploy-") as tmp, patch.object(os, "environ", clean_env):
        raise SystemExit(run_checks(Path(tmp), parser.parse_args().compose))
