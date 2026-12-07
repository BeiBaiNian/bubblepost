"""Apply the same PostgreSQL TLS policy to runtime and maintenance connections."""
from __future__ import annotations


def connect_verified(dsn, ca_file, *, driver, application_name, connect_timeout=5):
    if driver.__name__ == "psycopg":
        from psycopg.conninfo import conninfo_to_dict
    else:
        from psycopg2.extensions import parse_dsn as conninfo_to_dict

    try:
        options = conninfo_to_dict(dsn)
    except driver.Error:
        raise ValueError("PostgreSQL DSN 格式无效") from None
    host = options.get("host", "")
    if not host or host.startswith("@") or any(ch in host for ch in (",", "/", "\\")):
        raise ValueError("PostgreSQL DSN 需要一个可校验的 TCP 主机名或 IP")
    if options.get("sslmode", "verify-full") != "verify-full":
        raise ValueError("PostgreSQL DSN 的 sslmode 必须为 verify-full")
    root_cert = ca_file or options.get("sslrootcert")
    if not root_cert:
        raise ValueError("请配置 BP_PG_CA_FILE 或在 PostgreSQL DSN 中指定 sslrootcert")

    conn = driver.connect(dsn, sslmode="verify-full", sslrootcert=str(root_cert), gssencmode="disable",
                          connect_timeout=connect_timeout, application_name=application_name)
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT ssl FROM pg_catalog.pg_stat_ssl WHERE pid=pg_catalog.pg_backend_pid()")
            row = cur.fetchone()
        if not row or not row[0]:
            raise ValueError("PostgreSQL 连接未使用 TLS")
        return conn
    except BaseException:
        conn.close()
        raise
