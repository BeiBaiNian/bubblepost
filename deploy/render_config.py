#!/usr/bin/env python3
"""为统一 Compose 部署生成/更新 NapCat 与 BubblePost 本机配置。"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bubblepost_pet.config import parse_env_line, read_secret_file

TOKEN_FILES = {"NAPCAT_WEBUI_TOKEN": "napcat-webui-token", "ONEBOT_TOKEN": "onebot-token",
               "ADMIN_TOKEN": "admin-token"}


def _env_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8-sig").splitlines()


def _env_value(lines: list[str], key: str) -> str:
    for raw in reversed(lines):
        entry = parse_env_line(raw)
        if entry and entry[0] == key:
            return entry[1]
    return ""


def _upsert(lines: list[str], key: str, value: str, *, only_missing: bool = False) -> list[str]:
    indexes = [i for i, raw in enumerate(lines) if (entry := parse_env_line(raw)) and entry[0] == key]
    if indexes:
        if only_missing and _env_value(lines, key):
            return lines
        updated = list(lines)
        updated[indexes[-1]] = key + "=" + value
        return updated
    if lines and lines[-1].strip():
        lines.append("")
    lines.append(key + "=" + value)
    return lines


def _write_private(path: Path, content: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = content.encode("utf-8")
    if path.is_file() and path.read_bytes() == data:
        if os.name != "nt" and path.stat().st_mode & 0o077:
            path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        return
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"配置根节点必须是对象：{path.name}")
    return value


def render(root: Path, *, napcat_dir: Path | None = None, loopback: bool = False,
           compose_env: dict[str, str] | None = None, generate: bool = True) -> dict[str, str]:
    root = root.resolve()
    env_path = root / ".env"
    example = root / ".env.example"
    if compose_env is None and not env_path.exists() and example.exists():
        lines = _env_lines(example)
    else:
        lines = _env_lines(env_path)

    def setting(name: str) -> str:
        return os.environ.get(name, _env_value(lines, name)).strip()

    data_dir = (root / (setting("BP_DATA_DIR") or "data")).resolve() if not loopback else root / "data"
    if data_dir == Path(data_dir.anchor) or root.is_relative_to(data_dir):
        raise ValueError("BP_DATA_DIR 需要专用数据目录，以免挂载项目或文件系统根目录")
    secret_dir = data_dir / "secrets"
    app_secrets = root / (setting("BP_APP_SECRETS_DIR") or secret_dir)

    def host_file(value: str) -> Path:
        path = Path(value)
        if not loopback:
            for mount, source in (("/app/data", data_dir), ("data", data_dir),
                                  ("/run/bubblepost-secrets", app_secrets)):
                if path.is_relative_to(mount):
                    return source / path.relative_to(mount)
        return root / path

    def token(name: str) -> str:
        nonlocal lines
        direct = setting(name)
        if direct:
            return direct
        file_name = name + "_FILE"
        path = setting(file_name)
        if path:
            return read_secret_file(host_file(path), file_name)
        target = secret_dir / TOKEN_FILES[name]
        if target.exists():
            value = read_secret_file(target, file_name)
        else:
            if not generate:
                raise ValueError(f"缺少 {file_name}，未确认生成令牌")
            value = secrets.token_hex(24) if name == "ADMIN_TOKEN" else secrets.token_urlsafe(32)
            secret_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                out.write((value + "\n").encode())
        # 启动脚本只给 Compose 传路径。独立渲染时保留可供本机进程读取的相对路径。
        reference = "data/secrets/" + target.name
        lines = _upsert(lines, file_name, reference)
        if compose_env is not None:
            compose_env[file_name] = "/app/" + reference
        return value

    napcat_token = token("NAPCAT_WEBUI_TOKEN")
    onebot_token = token("ONEBOT_TOKEN")
    admin_token = token("ADMIN_TOKEN")
    for key in ("OPENCODE_API_KEY", "DEEPSEEK_API_KEY"):
        file_key = key + "_FILE"
        api_file = setting(file_key)
        if api_file and not setting(key) and not (key == "DEEPSEEK_API_KEY" and setting("LLM_API_KEY")):
            read_secret_file(host_file(api_file), file_key)
    for key, value in (
        ("NAPCAT_MANAGED", "true"),
        ("ADAPTER", "onebot"),
        ("ADMIN_ENABLED", "true"),
    ):
        lines = _upsert(lines, key, value, only_missing=True)
    if compose_env is None:
        _write_private(env_path, "\n".join(lines).rstrip() + "\n")
    else:
        compose_env["NAPCAT_WEBUI_TOKEN"] = napcat_token
        if not env_path.exists():
            _write_private(env_path, "")

    auto_uin = setting("NAPCAT_AUTO_LOGIN_UIN")
    napcat_root = napcat_dir.resolve() if napcat_dir is not None else data_dir / "napcat"
    config_dir = napcat_root / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    webui_path = config_dir / "webui.json"
    webui = _read_json(webui_path)
    webui.update({
        # Compose 仅内网访问；Windows/单机模式只监听回环地址。
        "host": "127.0.0.1" if loopback else "0.0.0.0",
        "port": 6099,
        "token": napcat_token,
        "loginRate": 3,
        "autoLoginAccount": auto_uin or str(webui.get("autoLoginAccount") or ""),
        "disableWebUI": False,
        "accessControlMode": "none",
        "enableXForwardedFor": False,
        "enable2FA": False,
        "totpSecret": "",
    })
    _write_private(webui_path, json.dumps(webui, ensure_ascii=False, indent=2) + "\n")

    onebot = {
        "network": {
            "httpServers": [{
                "name": "BubblePost-HTTP", "enable": True, "port": 3000,
                "host": "127.0.0.1" if loopback else "0.0.0.0",
                "enableCors": False, "enableWebsocket": False, "messagePostFormat": "array",
                "token": onebot_token, "debug": False,
            }],
            "httpSseServers": [],
            "httpClients": [{
                "name": "BubblePost-Events", "enable": True,
                "url": "http://127.0.0.1:5700/" if loopback else "http://bubblepost:5700/",
                "messagePostFormat": "array",
                "reportSelfMessage": False, "token": onebot_token, "debug": False,
            }],
            "websocketServers": [], "websocketClients": [], "plugins": [],
        },
        "musicSignUrl": "", "enableLocalFile2Url": False, "parseMultMsg": False,
        "imageDownloadProxy": "",
        "timeout": {"baseTimeout": 10000, "uploadSpeedKBps": 256, "downloadSpeedKBps": 256, "maxTimeout": 1800000},
    }
    candidates = {config_dir / "onebot11.json"}
    candidates.update(config_dir.glob("onebot11_*.json"))
    for path in sorted(candidates):
        current = _read_json(path) if path.name != "onebot11.json" else {}
        network = current.get("network") if isinstance(current.get("network"), dict) else {}
        merged = dict(current)
        merged["network"] = dict(network)
        merged["network"]["httpServers"] = onebot["network"]["httpServers"]
        merged["network"]["httpClients"] = onebot["network"]["httpClients"]
        for key in ("httpSseServers", "websocketServers", "websocketClients", "plugins"):
            merged["network"].setdefault(key, [])
        for key, value in onebot.items():
            if key != "network":
                merged.setdefault(key, value)
        _write_private(path, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")

    secret_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not setting("NAPCAT_WEBUI_TOKEN_FILE"):
        _write_private(secret_dir / "napcat-webui-token", napcat_token + "\n")
    if not setting("ONEBOT_TOKEN_FILE"):
        _write_private(secret_dir / "onebot-token", onebot_token + "\n")
    (napcat_root / "qq").mkdir(parents=True, exist_ok=True)
    (napcat_root / "plugins").mkdir(parents=True, exist_ok=True)
    return {"admin_token": admin_token, "admin_port": setting("ADMIN_PORT") or "5800", "data_dir": str(data_dir)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--napcat-dir", type=Path, help="覆盖 NAPCAT_WORKDIR 对应目录")
    parser.add_argument("--loopback", action="store_true", help="单机模式：WebUI 与 OneBot 仅监听 127.0.0.1")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--show-panel-url", action="store_true", help="显式打印含管理 token 的本机面板地址")
    output.add_argument("--print-data-dir", action="store_true", help="渲染成功后只输出宿主机数据目录")
    args = parser.parse_args()
    try:
        result = render(args.root, napcat_dir=args.napcat_dir, loopback=args.loopback)
    except ValueError as exc:
        parser.exit(1, f"配置错误：{exc}\n")
    if args.print_data_dir:
        print(result["data_dir"])
        return 0
    print("统一配置已生成；NapCat WebUI 与 OneBot 仅用于容器内网或本机回环访问，密钥未打印。")
    if args.show_panel_url:
        print(f"管理面板：http://127.0.0.1:{result['admin_port']}/?{urlencode({'token': result['admin_token']})}")
    else:
        print("如需本机面板地址，可显式运行：python deploy/render_config.py --show-panel-url")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
