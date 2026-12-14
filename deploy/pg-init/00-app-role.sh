#!/bin/sh
# 首次初始化：创建应用登录角色 bubblepost_app。密码来自只读密钥文件，不写入仓库或环境变量。
set -eu
# 由 PG 进程直接读取只读挂载，避免把密码放进 psql 参数。
psql -X -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
DO $init$
DECLARE
  password_text text := rtrim(pg_read_file('/run/bubblepost-pg/app-password'), E'\r\n');
BEGIN
  IF password_text = '' THEN
    RAISE EXCEPTION 'empty app-password';
  END IF;
  EXECUTE format('CREATE ROLE bubblepost_app LOGIN PASSWORD %L', password_text);
EXCEPTION WHEN OTHERS THEN
  -- 不把包含密码的动态 SQL 作为错误上下文记录。
  RAISE EXCEPTION 'could not create bubblepost_app, check app-password and role state';
END
$init$;
SQL
