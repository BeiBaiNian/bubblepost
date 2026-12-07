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

# 与 Compose 注入容器的配置保持一致：先看 shell 环境变量，再看 .env；未设置时为 sqlite。
setting() {
  local name="$1" value=""
  if [ -n "${!name-}" ]; then
    value="${!name}"
  elif [ -f "$ROOT/.env" ]; then
    value=$(grep -E "^${name}=" "$ROOT/.env" | tail -n1 | cut -d= -f2- || true)
    value=$(printf '%s' "$value" | sed -e 's/[[:space:]]#.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/')
  fi
  printf '%s' "$value"
}
die() { echo "错误：$*" >&2; exit 1; }

BACKEND=$(setting BP_STORAGE_BACKEND | tr '[:upper:]' '[:lower:]')
case "$BACKEND" in
  ""|sqlite)
    exec docker compose --project-directory "$ROOT" -f "$ROOT/docker-compose.yml" up -d --build "$@"
    ;;
  postgres|postgresql|pg)
    # PG 实例：叠加只读密钥挂载，只使用已验证的镜像，不从源码重建。
    BP_PG_IMAGE=$(setting BP_PG_IMAGE)
    BP_PG_SECRETS_DIR=$(setting BP_PG_SECRETS_DIR)
    export BP_PG_IMAGE BP_PG_SECRETS_DIR
    [ -n "$BP_PG_IMAGE" ] || die "PG 实例需要在 .env 中设置 BP_PG_IMAGE（已验证的镜像）"
    [ -n "$BP_PG_SECRETS_DIR" ] || die "PG 实例需要在 .env 中设置 BP_PG_SECRETS_DIR（含 dsn、keyring.json、ca.pem 的目录）"
    for f in dsn keyring.json ca.pem; do
      [ -s "$BP_PG_SECRETS_DIR/$f" ] || die "缺少或为空：$BP_PG_SECRETS_DIR/$f"
    done
    exec docker compose --project-directory "$ROOT" -f "$ROOT/docker-compose.yml" -f "$ROOT/deploy/compose.pg.yml" up -d --no-build "$@"
    ;;
  *)
    die "未知的 BP_STORAGE_BACKEND：$BACKEND（应为 sqlite 或 postgres）"
    ;;
esac
