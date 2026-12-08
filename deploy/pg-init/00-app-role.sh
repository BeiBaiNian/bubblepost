#!/bin/sh
# 首次初始化：创建应用登录角色 bubblepost_app。密码来自只读密钥文件，不写入仓库或环境变量。
app_password=$(cat /run/bubblepost-pg/app-password)
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v role=bubblepost_app -v pw="$app_password" <<'SQL'
CREATE ROLE :"role" LOGIN PASSWORD :'pw';
SQL
