#!/usr/bin/env bash
# 初始化或更新内网配置，然后拉起 NapCat+QQNT 与 BubblePost。
# 数据库后端由 .env 的 BP_STORAGE_BACKEND 决定；PG 的连接方式由 BP_PG_NETWORK 决定（host、service、external 三选一）。
set -euo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
# 渲染与挂载使用同一宿主机目录。应用容器的工作路径始终为 /app/data。
BP_DATA_DIR=$(python3 deploy/render_config.py --print-data-dir)
export BP_DATA_DIR
chown 10001:10001 "$BP_DATA_DIR" "$BP_DATA_DIR"/*.db* 2>/dev/null || true
chown -R 10001:10001 "$BP_DATA_DIR/content-auth" "$BP_DATA_DIR/secrets" "$BP_DATA_DIR/stickers" 2>/dev/null || true
# NapCat 镜像的 WebUI 接口需要环境变量；取与已渲染配置相同的令牌。
NAPCAT_WEBUI_TOKEN=$(python3 -c 'import json, sys; from pathlib import Path; print(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["token"])' "$BP_DATA_DIR/napcat/config/webui.json")
export NAPCAT_WEBUI_TOKEN

# 与 Compose 注入容器的配置保持一致：先看 shell 环境变量，再看 .env；未设置时为空。
setting() {
  python3 -c 'import os, sys; from bubblepost_pet.config import load_dotenv; load_dotenv(); print(os.environ.get(sys.argv[1], "").strip())' "$1"
}
die() { echo "错误：$*" >&2; exit 1; }
need_file() { [ -f "$1" ] && [ -s "$1" ] || die "需要非空文件：$1"; }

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
        [ -d "$BP_PG_SERVICE_DATA_DIR" ] || die "service 模式需要已有的 BP_PG_SERVICE_DATA_DIR 目录，首次建库使用空目录"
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
    "${COMPOSE[@]}" run --rm --no-deps bubblepost python -m bubblepost_pet.pg_migrate check >/dev/null \
      || die "PG 连接或密钥校验失败：请核对 dsn、keyring.json、ca.pem 与 BP_PG_NETWORK 的设置；若是新建的 PostgreSQL，须先完成一次性首次初始化（见 README「PG 首次初始化」）"
    exec "${COMPOSE[@]}" up -d --no-build "$@"
    ;;
  *)
    die "未知的 BP_STORAGE_BACKEND：$BACKEND（应为 sqlite 或 postgres）"
    ;;
esac
