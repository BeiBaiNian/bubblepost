"""QQ 敏感入口的来源判断；转发头只有精确受信任代理才能提供。"""
import ssl
from urllib.parse import urlsplit


def origin(value):
    try:
        u = urlsplit(value)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.path not in ("", "/") or u.query or u.fragment:
            return ""
        host = u.hostname.lower()
        host = "[" + host + "]" if ":" in host else host
        port = u.port or (443 if u.scheme == "https" else 80)
        return f"{u.scheme}://{host}:{port}"
    except ValueError:
        return ""


def request_origin(cfg, headers, peer, connection=None):
    scheme = "https" if isinstance(connection, ssl.SSLSocket) else "http"
    trusted = {v.strip() for v in cfg.admin_trusted_proxies.split(",") if v.strip()}
    if peer in trusted and headers.get("X-Forwarded-Proto", "") == "https":
        scheme = "https"
    return origin(scheme + "://" + headers.get("Host", ""))


def password_request_allowed(cfg, headers, peer, connection=None):
    """HTTP 和 HTTPS 均可用；配置公开来源时仍精确匹配，防止误接其他入口。"""
    actual = request_origin(cfg, headers, peer, connection)
    public = origin(cfg.admin_public_origin)
    return bool(actual and (not cfg.admin_public_origin or public == actual))


def secure_request(cfg, headers, peer, connection=None):
    """只描述传输是否加密，用于 Cookie 和提示；不是密码登录的准入条件。"""
    return request_origin(cfg, headers, peer, connection).startswith("https://")
