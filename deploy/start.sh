#!/usr/bin/env bash
# 初始化或更新内网配置，然后拉起 NapCat+QQNT 与 BubblePost。
# 数据库后端由 .env 的 BP_STORAGE_BACKEND 决定；PG 的连接方式由 BP_PG_NETWORK 决定（host、service、external 三选一）。
set -euo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
# 数据目录绑定挂载到容器 /app/data；容器内以 uid 10001 运行，先确保可写。
mkdir -p "$ROOT/data"
chown 10001:10001 "$ROOT/data" 2>/dev/null || true
chown 10001:10001 "$ROOT"/data/*.db* 2>/dev/null || true
chown -R 10001:10001 "$ROOT/data/content-auth" "$ROOT/data/secrets" "$ROOT/data/stickers" 2>/dev/null || true
python3 deploy/render_config.py

# 与 Compose 注入容器的配置保持一致：先看 shell 环境变量，再看 .env；未设置时为空。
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
need_file() { [ -s "$1" ] || die "缺少或为空：$1"; }

COMPOSE=(docker compose --project-directory "$ROOT" -f "$ROOT/docker-compose.yml")
BACKEND=$(setting BP_STORAGE_BACKEND | tr '[:upper:]' '[:lower:]')
case "$BACKEND" in
  ""|sqlite)
    exec "${COMPOSE[@]}" up -d --build "$@"
    ;;
  postgres|postgresql|pg)
    # PG 连接文件位于服务器上的私有目录（不进仓库），只读挂载进容器。
    SECRETS=$(setting BP_PG_SECRETS_DIR)
    [ -n "$SECRETS" ] || die "PG 实例需要在 .env 中设置 BP_PG_SECRETS_DIR（服务器上存放 dsn、keyring.json、ca.pem 的绝对路径）"
    for f in dsn keyring.json ca.pem; do need_file "$SECRETS/$f"; done
    export BP_PG_SECRETS_DIR="$SECRETS"
    COMPOSE+=(-f "$ROOT/deploy/compose.pg.yml")

    MODE=$(setting BP_PG_NETWORK | tr '[:upper:]' '[:lower:]')
    case "$MODE" in
      host)
        COMPOSE+=(-f "$ROOT/deploy/compose.pg-host.yml") ;;
      external)
        ;;
      service)
        for f in server.crt server.key postgres-superuser-password app-password; do need_file "$SECRETS/$f"; done
        BP_PG_SERVICE_DATA_DIR=$(setting BP_PG_SERVICE_DATA_DIR)
        [ -n "$BP_PG_SERVICE_DATA_DIR" ] || die "service 模式需要在 .env 中设置 BP_PG_SERVICE_DATA_DIR（服务器上的空目录）"
        export BP_PG_SERVICE_DATA_DIR
        COMPOSE+=(-f "$ROOT/deploy/compose.pg-service.yml")
        ;;
      "")
        die "PG 实例需要在 .env 中设置 BP_PG_NETWORK：host、service 或 external 三选一" ;;
      *)
        die "未知的 BP_PG_NETWORK：$MODE（应为 host、service 或 external）" ;;
    esac

    # 本机构建应用镜像（由 Compose 从当前源码构建）。
    if [ "$MODE" = service ]; then
      "${COMPOSE[@]}" up -d --wait postgres
    fi
    "${COMPOSE[@]}" build bubblepost
    # 启动前检查：用同一镜像读取密钥并连接 PG；失败则不启动应用。
    "${COMPOSE[@]}" run --rm --no-deps bubblepost python -m bubblepost_pet --ingress status >/dev/null \
      || die "PG 连接或密钥校验失败：请核对 dsn、keyring.json、ca.pem 与 BP_PG_NETWORK 的设置；若是新建的 PostgreSQL，须先完成一次性首次初始化（见 README「PG 首次初始化」）"
    exec "${COMPOSE[@]}" up -d --build "$@"
    ;;
  *)
    die "未知的 BP_STORAGE_BACKEND：$BACKEND（应为 sqlite 或 postgres）"
    ;;
esac
