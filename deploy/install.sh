#!/usr/bin/env bash
# bubblepost-pet 服务器一键部署脚本（OpenCloudOS / RHEL 系）
# 用法：bash /opt/bubblepost-pet/deploy/install.sh
set -euo pipefail

NAPCAT_DIR=/opt/napcat
APP_DIR=/opt/bubblepost-pet
WEBUI_HOST=127.0.0.1    # 默认仅本机访问，通过 SSH 隧道管理；不要直接暴露扫码页面
WEBUI_PORT=16099        # 非标端口，减少扫描命中
API_PORT=3000

say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m[!] %s\033[0m\n' "$*"; }

say "0/6 系统信息"
. /etc/os-release 2>/dev/null || true
echo "发行版: ${PRETTY_NAME:-unknown}"
echo "内核  : $(uname -r)"
echo "内存  : $(free -m | awk '/Mem:/{print $2" MB"}')"
echo "磁盘  : $(df -h / | awk 'NR==2{print $4" 可用"}')"

if command -v python3 >/dev/null 2>&1; then
  PYV=$(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])')
  echo "Python: $PYV"
  case "$PYV" in
    3.10|3.11|3.12|3.13|3.14) ;;
    *) warn "Python 版本 $PYV 可能不兼容，建议 3.10+" ;;
  esac
else
  warn "未找到 python3，稍后安装"
fi

say "1/6 安装 Docker（已装则跳过）"
if ! command -v docker >/dev/null 2>&1; then
  dnf install -y dnf-plugins-core >/dev/null 2>&1 || true
  if dnf install -y docker >/dev/null 2>&1; then
    echo "已通过系统源安装 docker"
  else
    warn "系统源没有 docker，改用 docker-ce 源（阿里云镜像）"
    dnf config-manager --add-repo https://mirrors.aliyun.com/docker-ce/linux/centos/docker-ce.repo >/dev/null
    dnf install -y docker-ce docker-ce-cli containerd.io >/dev/null
  fi
else
  echo "docker 已存在：$(docker --version)"
fi
systemctl enable --now docker
systemctl is-active docker

say "2/6 配置镜像加速（腾讯云内网源）"
mkdir -p /etc/docker
if [ ! -f /etc/docker/daemon.json ]; then
  cat > /etc/docker/daemon.json <<'JSON'
{
  "registry-mirrors": ["https://mirror.ccs.tencentyun.com"],
  "log-driver": "json-file",
  "log-opts": { "max-size": "20m", "max-file": "3" }
}
JSON
  systemctl restart docker
  echo "已写入 daemon.json"
else
  echo "daemon.json 已存在，跳过（如需加速请手动合并 registry-mirrors）"
fi

say "3/6 启动 NapCat 容器"
TOKEN_FILE=$NAPCAT_DIR/webui_token.txt
mkdir -p "$NAPCAT_DIR/data/qq" "$NAPCAT_DIR/data/config" "$NAPCAT_DIR/data/plugins"

if [ -f "$TOKEN_FILE" ]; then
  TOKEN=$(cat "$TOKEN_FILE")
else
  TOKEN=$(head -c 16 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)
  echo "$TOKEN" > "$TOKEN_FILE"
  chmod 600 "$TOKEN_FILE"
fi

# WebUI 只监听 127.0.0.1，公网扫不到
cat > "$NAPCAT_DIR/data/config/webui.json" <<JSON
{
  "host": "$WEBUI_HOST",
  "port": $WEBUI_PORT,
  "token": "$TOKEN",
  "loginRate": 3
}
JSON

if docker ps -a --format '{{.Names}}' | grep -qx napcat; then
  echo "容器已存在，重建中…"
  docker rm -f napcat >/dev/null
fi

echo "拉取镜像（首次约 1 GB，会显示进度）…"
docker pull mlikiowa/napcat-docker:latest

docker run -d --name napcat \
  --restart unless-stopped \
  --network host \
  -e MODE=ws \
  -e WEBUI_TOKEN="$TOKEN" \
  -v "$NAPCAT_DIR/data/qq:/app/.config/QQ" \
  -v "$NAPCAT_DIR/data/config:/app/napcat/config" \
  -v "$NAPCAT_DIR/data/plugins:/app/napcat/plugins" \
  mlikiowa/napcat-docker:latest >/dev/null

echo "等待容器启动…"
sleep 12
docker ps --filter name=napcat --format 'STATUS: {{.Status}}'
echo "--- 最近日志 ---"
docker logs --tail 25 napcat 2>&1 || true

say "4/6 生成 bubblepost-pet 配置"
if [ ! -f "$APP_DIR/.env" ]; then
  cat > "$APP_DIR/.env" <<'ENV'
# ===== 大脑（必填）=====
DEEPSEEK_API_KEY=
DEEPSEEK_BASE_URL=https://opencode.ai/inference/go/openai/v1
DEEPSEEK_MODEL=glm-5.3-flash
LLM_MAX_TOKENS=900

# ===== OpenCode Go 额度 =====
GO_PLAN=go
GO_MONTHLY_LIMIT=0
GO_LIMIT_5H_RATIO=0.2
GO_LIMIT_WEEK_RATIO=0.5
GO_USAGE_URL=
GO_USAGE_PROBE=false
QUOTA_GUARD=true
QUOTA_GUARD_RATIO=0.95

# ===== 人格 =====
PET_NAME=
OWNER_NAME=主人
PERSONA_EXTRA=

# ===== 作息与行为 =====
QUIET_HOURS=23:30-07:30
TICK_SECONDS=60
AUTONOMY_MIN_MINUTES=20
AUTONOMY_MAX_MINUTES=55
ENERGY_DRAIN_PER_MIN=0.03
ENERGY_RECOVER_PER_MIN=0.15
VISION_ENABLED=true
STICKER_COLLECT_CHANCE=0.3

# ===== 内容阅读（自主访问默认关闭，在面板“内容”里配置白名单）=====
CONTENT_ENABLED=true
CONTENT_AUTO_ENABLED=false
CONTENT_ALLOWED_SOURCES=
CONTENT_AUTO_INTERVAL_MINUTES=45
CONTENT_AUTO_DAILY_CAP=4
CONTENT_SHARE_DAILY_CAP=2
CONTENT_DAILY_REPORT_TIME=
CONTENT_ASR_ENABLED=false
CONTENT_AUTH_ENABLED=false
CONTENT_AUTH_SESSION_SECONDS=600
CONTENT_AUTH_KEY_FILE=
CONTENT_AUTH_HEADLESS=true

# ===== 管理面板 =====
ADMIN_ENABLED=false
ADMIN_HOST=127.0.0.1
ADMIN_PORT=5800
ADMIN_TOKEN=
PROACTIVE_DAILY_CAP=8
IGNORE_COOLDOWN_MINUTES=90

# ===== 接入 NapCat（同机 127.0.0.1）=====
ADAPTER=onebot
ONEBOT_API=http://127.0.0.1:3000
ONEBOT_LISTEN_HOST=127.0.0.1
ONEBOT_LISTEN_PORT=5700
ONEBOT_TOKEN=
OWNER_IDS=
ONEBOT_GROUP_REPLY=true

# ===== 群聊 =====
GROUP_ENABLED=true
GROUP_REQUIRE_AT=true
GROUP_PROACTIVE_CHANCE=0.4
GROUP_REPLY_ALL_IDS=
GROUP_REPLY_CHANCE=0.75
GROUP_COOLDOWN=8

# ===== 记忆隔离 / 统计 =====
MEMORY_ISOLATION=true
LEGACY_MEMORY_RECALL=false
HISTORY_KEEP=200
STATS_RETENTION_DAYS=180

# ===== 数据 =====
DB_PATH=data/bubblepost-pet.db
HISTORY_TURNS=12
MEMORY_RECALL=6
DEBUG=false
ENV
  chmod 600 "$APP_DIR/.env"
  echo "已生成 $APP_DIR/.env"
else
  echo ".env 已存在，保留不动"
fi

# 老部署升级：只补齐统一登录所需字段，不覆盖既有模型、主人和群策略。
if ! grep -q '^NAPCAT_WEBUI_TOKEN_FILE=' "$APP_DIR/.env" && ! grep -q '^NAPCAT_WEBUI_TOKEN=' "$APP_DIR/.env"; then
  cat >> "$APP_DIR/.env" <<ENV

# ===== NapCat 统一登录（由 BubblePost 服务端持有密钥）=====
NAPCAT_MANAGED=true
NAPCAT_WEBUI_URL=http://127.0.0.1:$WEBUI_PORT
NAPCAT_WEBUI_TOKEN_FILE=$TOKEN_FILE
NAPCAT_WATCHDOG_SECONDS=15
NAPCAT_RECONNECT_GRACE_SECONDS=90
NAPCAT_RESTART_COOLDOWN_SECONDS=300
NAPCAT_MAX_RESTARTS_PER_HOUR=3
ENV
fi

say "5/6 注册 systemd 服务"
cat > /etc/systemd/system/bubblepost-pet.service <<UNIT
[Unit]
Description=bubblepost-pet QQ pet
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$APP_DIR
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONIOENCODING=utf-8
Environment=TZ=Asia/Shanghai
ExecStart=/usr/bin/python3 -m bubblepost_pet
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable bubblepost-pet >/dev/null 2>&1
systemctl restart bubblepost-pet
sleep 3
systemctl --no-pager --lines=8 status bubblepost-pet || true

say "6/6 汇总"
echo "NapCat WebUI : http://127.0.0.1:$WEBUI_PORT（仅 BubblePost 服务端访问，不对用户开放）"
echo "WebUI token  : 已保存在 $TOKEN_FILE，不在终端显示"
echo "NapCat API   : http://127.0.0.1:$API_PORT（仅本机）"
echo "bubblepost-pet 配置 : $APP_DIR/.env"
echo "bubblepost-pet 日志 : journalctl -u bubblepost-pet -f"
echo
echo "下一步："
echo "  1) 不要对公网放行 $WEBUI_PORT 或 $API_PORT"
echo "  2) 编辑 $APP_DIR/.env 填 DEEPSEEK_API_KEY、ADMIN_TOKEN 和 OWNER_IDS"
echo "  3) systemctl restart bubblepost-pet，然后打开 BubblePost 管理面板"
echo "  4) 在「设置 → QQ 通道」扫码或快速登录，无需再手工配置 NapCat WebUI"
