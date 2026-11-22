#!/usr/bin/env bash
# 初始化或更新内网配置，然后一次拉起 NapCat+QQNT 与 BubblePost。
set -euo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
# 数据目录绑定挂载到容器 /app/data；容器内以 uid 10001 运行，先确保可写。
mkdir -p "$ROOT/data"
chown 10001:10001 "$ROOT/data" 2>/dev/null || true
chown 10001:10001 "$ROOT"/data/*.db* 2>/dev/null || true
chown -R 10001:10001 "$ROOT/data/content-auth" "$ROOT/data/secrets" "$ROOT/data/stickers" 2>/dev/null || true
python3 deploy/render_config.py
exec docker compose --project-directory "$ROOT" -f "$ROOT/docker-compose.yml" up -d --build "$@"
