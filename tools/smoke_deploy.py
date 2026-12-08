"""统一 Compose 与单机 NapCat 配置渲染的离线测试。"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, os.fspath(ROOT))
spec = importlib.util.spec_from_file_location("render_config", ROOT / "deploy" / "render_config.py")
module = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(module)

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, note: str = "") -> None:
    CHECKS.append((name, bool(ok), note))


PRIVATE_DIRS = ("data/", "secrets/", "backups/", "pg-keys/")
PRIVATE_NAMES = {".env", "dsn", "server.key", "postgres-superuser-password", "app-password"}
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
    import subprocess

    try:
        result = subprocess.run(["git", "-C", os.fspath(ROOT), "ls-files"], capture_output=True,
                                text=True, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return [line for line in result.stdout.splitlines() if line]


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="bubblepost-deploy-"))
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
    check("NapCat 和 OneBot 不发布主机端口", compose.count("ports:") == 1
          and "${BUBBLEPOST_BIND:-127.0.0.1}" in compose and "6099:" not in compose and "3000:" not in compose)
    check("BubblePost 与 NapCat 数据持久化", "./data:/app/data" in compose
          and "bubblepost-data:/app/data" not in compose
          and "/app/.config/QQ" in compose and "/app/napcat/config" in compose)
    check("NapCat 健康检查不依赖 Node", '["CMD", "bash", "-c", "exec 3<>/dev/tcp/127.0.0.1/6099"]' in compose
          and '["CMD", "node"' not in compose)
    start_script = (ROOT / "deploy" / "start.sh").read_text(encoding="utf-8")
    check("统一启动先渲染配置并指定 Compose 文件", "render_config.py" in start_script
          and '-f "$ROOT/docker-compose.yml"' in start_script)
    pg_host = (ROOT / "deploy" / "compose.pg-host.yml").read_text(encoding="utf-8")
    pg_service = (ROOT / "deploy" / "compose.pg-service.yml").read_text(encoding="utf-8")
    pg_overlay = (ROOT / "deploy" / "compose.pg.yml").read_text(encoding="utf-8")
    check("PG 三种连接方式各有覆盖配置", "host.docker.internal:host-gateway" in pg_host
          and "pg_internal" in pg_service and "service_healthy" in pg_service
          and all(f"compose.pg-{mode}.yml" in start_script for mode in ("host", "service"))
          and "BP_PG_NETWORK" in start_script and "external" in start_script)
    check("PG 服务模式不发布端口且只读挂载密钥", "ports:" not in pg_service
          and "read_only: true" in pg_service and "create_host_path: false" in pg_service)
    check("PG 覆盖层不要求固定镜像，由源码构建", "image: ${BP_PG_IMAGE" not in pg_overlay
          and "BP_PG_IMAGE" not in start_script)
    tracked = git_tracked()
    if tracked is None:
        check("版本库未跟踪私有文件名", True, "非 Git 检出，跳过")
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
    raise SystemExit(main())
