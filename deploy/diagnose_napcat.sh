#!/usr/bin/env bash
# NapCat 掉线只读诊断。只读、不重启、不改配置，输出可直接贴回来定位原因。
#
#   bash /opt/bubblepost-pet/deploy/diagnose_napcat.sh > /tmp/napcat-diag.txt 2>&1
#
# 可用环境变量覆盖：CONTAINER（默认 napcat）、NAPCAT_API（默认 127.0.0.1:5698）、
# NAPCAT_TOKEN（接口有令牌时填）。
set -uo pipefail

CONTAINER=${CONTAINER:-napcat}
API=${NAPCAT_API:-http://127.0.0.1:5698}
TOKEN=${NAPCAT_TOKEN:-}

hr() { printf '\n===== %s =====\n' "$*"; }

api() {
  if [ -n "$TOKEN" ]; then
    curl -s -m 6 -X POST "$API/$1" -H 'Content-Type: application/json' \
      -H "Authorization: Bearer $TOKEN" -d '{}'
  else
    curl -s -m 6 -X POST "$API/$1" -H 'Content-Type: application/json' -d '{}'
  fi
  echo
}

hr "采集时间与主机"
date -Is
uptime
. /etc/os-release 2>/dev/null && echo "系统: ${PRETTY_NAME:-unknown}"
echo -n "公网出口 IP: "
curl -s -m 5 https://ifconfig.me || echo "(取不到)"
echo

hr "容器状态"
docker ps -a --filter "name=$CONTAINER" \
  --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}\t{{.RunningFor}}' 2>&1
docker inspect "$CONTAINER" \
  --format 'RestartCount={{.RestartCount}} StartedAt={{.State.StartedAt}} Image={{.Image}}' 2>&1

hr "挂载（必须看到 QQ 与 config 两个持久化目录）"
docker inspect "$CONTAINER" \
  --format '{{range .Mounts}}{{.Source}} => {{.Destination}} ({{.Mode}}){{"\n"}}{{end}}' 2>&1

hr "镜像版本"
docker image inspect "$(docker inspect "$CONTAINER" --format '{{.Image}}' 2>/dev/null)" \
  --format 'Created={{.Created}} Digest={{index .RepoDigests 0}}' 2>&1

hr "QQ 数据与配置目录"
docker exec "$CONTAINER" sh -c \
  'echo "-- /app/.config/QQ"; ls -la /app/.config/QQ 2>&1 | head -40;
   echo "-- /app/napcat/config"; ls -la /app/napcat/config 2>&1 | head -40' 2>&1

hr "OneBot 接口状态"
echo -n "get_status     : "; api get_status
echo -n "get_login_info : "; api get_login_info

hr "登录 / 掉线时间线（最近 7 天，用于算单次在线时长）"
docker logs --since 168h "$CONTAINER" 2>&1 \
  | grep -aiE '登录|登入|下线|踢|offline|online|token|失败|retcode|kick|verify|风控' \
  | tail -150

hr "最近 60 行原始日志"
docker logs --tail 60 "$CONTAINER" 2>&1

hr "完成"
echo "把以上输出整段贴回来即可；里面不含 QQ 密码和 WebUI 令牌。"
