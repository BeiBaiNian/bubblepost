#!/bin/sh
# 首次初始化：按最小权限授予应用角色访问 bubblepost_v1 的权限（与 deploy/grants.sql 相同）。
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v app_role=bubblepost_app -f /opt/bubblepost/grants.sql
