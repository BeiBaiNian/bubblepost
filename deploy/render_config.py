#!/usr/bin/env python3
"""为统一 Compose 部署生成/更新 NapCat 与 BubblePost 本机配置。"""
from __future__ import annotations

import argparse
import json
import re
import secrets
import stat
from pathlib import Path
from typing import Any


def _env_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8-sig").splitlines()


def _env_value(lines: list[str], key: str) -> str:
    prefix = key + "="
    for raw in reversed(lines):
        line = raw.strip()
        if line.startswith(prefix):
            value = line[len(prefix):].strip()
            if value.startswith(('"', "'")):
                quote = value[0]
                end = value.rfind(quote)
                if end > 0:
                    value = value[1:end]
            elif value.startswith("#"):
                value = ""
            else:
                value = re.split(r"\s+#", value, maxsplit=1)[0]
            return value.strip()
    return ""


def _upsert(lines: list[str], key: str, value: str, *, only_missing: bool = False) -> list[str]:
    prefix = key + "="
    indexes = [i for i, raw in enumerate(lines) if raw.strip().startswith(prefix)]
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
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    try:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"配置根节点必须是对象：{path.name}")
    return value


def render(root: Path, *, napcat_dir: Path | None = None, loopback: bool = False) -> dict[str, str]:
    root = root.resolve()
    env_path = root / ".env"
    example = root / ".env.example"
    if not env_path.exists() and example.exists():
        lines = _env_lines(example)
    else:
        lines = _env_lines(env_path)
    napcat_token = _env_value(lines, "NAPCAT_WEBUI_TOKEN") or secrets.token_urlsafe(32)
    onebot_token = _env_value(lines, "ONEBOT_TOKEN") or secrets.token_urlsafe(32)
    admin_token = _env_value(lines, "ADMIN_TOKEN") or secrets.token_hex(24)
    for key, value in (
        ("NAPCAT_WEBUI_TOKEN", napcat_token),
        ("ONEBOT_TOKEN", onebot_token),
        ("ADMIN_TOKEN", admin_token),
        ("NAPCAT_MANAGED", "true"),
        ("ADAPTER", "onebot"),
        ("ADMIN_ENABLED", "true"),
    ):
        lines = _upsert(lines, key, value, only_missing=True)
    _write_private(env_path, "\n".join(lines).rstrip() + "\n")

    auto_uin = _env_value(lines, "NAPCAT_AUTO_LOGIN_UIN")
    napcat_root = napcat_dir.resolve() if napcat_dir is not None else root / "data" / "napcat"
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

    secret_dir = root / "data" / "secrets"
    _write_private(secret_dir / "napcat-webui-token", napcat_token + "\n")
    _write_private(secret_dir / "onebot-token", onebot_token + "\n")
    (napcat_root / "qq").mkdir(parents=True, exist_ok=True)
    (napcat_root / "plugins").mkdir(parents=True, exist_ok=True)
    return {"admin_token": admin_token, "admin_port": _env_value(lines, "ADMIN_PORT") or "5800"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--napcat-dir", type=Path, help="覆盖 NAPCAT_WORKDIR 对应目录")
    parser.add_argument("--loopback", action="store_true", help="单机模式：WebUI 与 OneBot 仅监听 127.0.0.1")
    parser.add_argument("--show-panel-url", action="store_true", help="显式打印含管理 token 的本机面板地址")
    args = parser.parse_args()
    result = render(args.root, napcat_dir=args.napcat_dir, loopback=args.loopback)
    print("统一配置已生成；NapCat WebUI 与 OneBot 仅用于容器内网或本机回环访问，密钥未打印。")
    if args.show_panel_url:
        print(f"管理面板：http://127.0.0.1:{result['admin_port']}/?token={result['admin_token']}")
    else:
        print("如需本机面板地址，可显式运行：python deploy/render_config.py --show-panel-url")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
