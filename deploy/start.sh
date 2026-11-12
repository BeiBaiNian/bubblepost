#!/usr/bin/env bash
# 初始化或更新内网配置，然后一次拉起 NapCat+QQNT 与 BubblePost。
set -euo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
python3 deploy/render_config.py
exec docker compose --project-directory "$ROOT" -f "$ROOT/docker-compose.yml" up -d --build "$@"
