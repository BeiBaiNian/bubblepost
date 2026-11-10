"""链接内容的安全获取、正文提取、平台字幕与分块。

核心只使用标准库。平台解析是公开能力降级链：字幕/正文优先，简介只标记为
metadata，绝不把简介伪装成完整视频内容。
"""
from __future__ import annotations

import html
import http.client
import ipaddress
import json
import re
import socket
import ssl
import urllib.parse
import zlib
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable

from . import __version__


class ContentError(RuntimeError):
    def __init__(self, message: str, code: str = "fetch_failed") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class ContentChunk:
    seq: int
    text: str
    start_ms: int = 0
    end_ms: int = 0


@dataclass
class FetchResult:
    url: str
    final_url: str
    content_type: str
    data: bytes
    encoding: str = "utf-8"

    @property
    def text(self) -> str:
        try:
            return self.data.decode(self.encoding, "replace")
        except LookupError:
            return self.data.decode("utf-8", "replace")


@dataclass
class ExtractedContent:
    canonical_url: str
    platform: str
    title: str
    author: str
    text: str
    content_kind: str
    chunks: list[ContentChunk] = field(default_factory=list)
    media_url: str = ""


_URL_RE = re.compile(r"https?://[^\s<>\]\)）】\"'，。；]+")
_TRACKING = {
    "from", "from_source", "share_source", "share_medium", "share_plat", "share_session_id",
    "share_tag", "share_from", "timestamp", "vd_source", "spm_id_from",
}
_MEDIA_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".zip", ".apk", ".exe", ".pdf")


def extract_urls(text: str, limit: int = 2) -> list[str]:
    out: list[str] = []
    for raw in _URL_RE.findall(text or ""):
        url = raw.rstrip(".,!?;:~")
        if url not in out:
            out.append(url)
        if len(out) >= max(1, limit):
            break
    return out


def canonicalize_url(url: str) -> str:
    try:
        p = urllib.parse.urlsplit((url or "").strip())
        if p.scheme.lower() not in ("http", "https") or not p.hostname or p.username or p.password:
            raise ValueError
        host = p.hostname.encode("idna").decode("ascii").lower().rstrip(".")
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = p.port
        netloc = host + (f":{port}" if port and not (
            (p.scheme.lower() == "http" and port == 80) or
            (p.scheme.lower() == "https" and port == 443)
        ) else "")
        query = []
        for key, value in urllib.parse.parse_qsl(p.query, keep_blank_values=True):
            low = key.lower()
            if low.startswith("utm_") or low in _TRACKING:
                continue
            query.append((key, value))
        path = p.path or "/"
        if re.search(r"%(?:2f|5c)", path, re.I):
            raise ValueError
        decoded_path = path
        for _ in range(3):
            decoded_path = urllib.parse.unquote(decoded_path)
        if "\\" in decoded_path or any(seg in (".", "..") for seg in decoded_path.split("/")):
            raise ValueError
        return urllib.parse.urlunsplit((p.scheme.lower(), netloc, path, urllib.parse.urlencode(query), ""))
    except (ValueError, UnicodeError) as exc:
        raise ContentError("链接格式无效", "invalid_url") from exc


def _resolve_public_url(url: str) -> tuple[str, int, str]:
    """解析并选定唯一公网IP，实际连接必须固定使用这个IP，防止DNS重绑定。"""
    try:
        p = urllib.parse.urlsplit(url)
        host = p.hostname or ""
        port = p.port or (443 if p.scheme == "https" else 80)
    except ValueError as exc:
        raise ContentError("链接端口无效", "invalid_url") from exc
    if port not in (80, 443) or host.lower() == "localhost" or host.lower().endswith(".localhost"):
        raise ContentError("目标地址不在允许的公网范围", "private_url")
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
        addresses = [literal]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
        except (OSError, ValueError) as exc:
            raise ContentError("无法解析目标网站地址", "fetch_failed") from exc
    if not addresses or any(not ip.is_global for ip in addresses):
        raise ContentError("目标地址不在允许的公网范围", "private_url")
    return host, port, str(addresses[0])


def _validate_public_url(url: str) -> None:
    _resolve_public_url(url)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, ip: str, port: int, timeout: int) -> None:
        super().__init__(host, port, timeout=timeout)
        self._pinned_ip = ip

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._pinned_ip, self.port), self.timeout, self.source_address
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, ip: str, port: int, timeout: int) -> None:
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._pinned_ip = ip

    def connect(self) -> None:
        raw = socket.create_connection((self._pinned_ip, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


class SafeFetcher:
    def __init__(self, max_bytes: int = 2 * 1024 * 1024, timeout: int = 15,
                 allowed: Callable[[str], bool] | None = None,
                 auth_headers: Callable[[str], dict[str, str]] | None = None,
                 auth_business_errors: bool = True) -> None:
        self.max_bytes = max(1024, int(max_bytes))
        self.timeout = max(1, int(timeout))
        self.allowed = allowed
        self.auth_headers = auth_headers
        self.auth_business_errors = bool(auth_business_errors)

    def _check(self, url: str) -> str:
        canonical = canonicalize_url(url)
        if self.allowed is not None and not self.allowed(canonical):
            raise ContentError("链接不在自主访问白名单内", "not_allowed")
        return canonical

    @staticmethod
    def _read_body(resp: Any, content_encoding: str, limit: int) -> bytes:
        """按解压后的内容执行大小限制，不把压缩字节当成 UTF-8 文本。"""
        encoding = (content_encoding or "identity").strip().lower()
        if encoding in ("", "identity"):
            return resp.read(limit + 1)
        if encoding not in ("gzip", "deflate"):
            raise ContentError(f"网站返回暂不支持的压缩编码：{encoding}", "unsupported_encoding")
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS)
        parts: list[bytes] = []
        size = 0
        try:
            while not decoder.eof:
                raw = resp.read(16384)
                if not raw:
                    break
                pending = raw
                while pending and not decoder.eof:
                    out = decoder.decompress(pending, max(1, limit + 1 - size))
                    parts.append(out)
                    size += len(out)
                    if size > limit:
                        raise ContentError("内容超过下载大小限制", "too_large")
                    pending = decoder.unconsumed_tail
            if not decoder.eof:
                raise ContentError("压缩响应不完整或无法解码", "decode_failed")
        except zlib.error as exc:
            raise ContentError("压缩响应无法解码", "decode_failed") from exc
        return b"".join(parts)

    def fetch(self, url: str, headers: dict[str, str] | None = None,
              max_bytes: int | None = None, allow_media: bool = False) -> FetchResult:
        current = self._check(url)
        original = current
        limit = max(1024, int(max_bytes or self.max_bytes))
        for _redirect in range(6):
            host, port, pinned_ip = _resolve_public_url(current)
            parsed = urllib.parse.urlsplit(current)
            connection_cls = _PinnedHTTPSConnection if parsed.scheme == "https" else _PinnedHTTPConnection
            conn = connection_cls(host, pinned_ip, port, self.timeout)
            try:
                conn.connect()
                peer = conn.sock.getpeername()[0] if conn.sock else ""
                if not peer or ipaddress.ip_address(peer) != ipaddress.ip_address(pinned_ip):
                    raise ContentError("实际连接地址未通过公网校验", "private_url")
                req_headers = {
                    "Host": parsed.netloc,
                    "User-Agent": f"BubblePost/{__version__} (+content-reader)",
                    "Accept": "text/html,application/xhtml+xml,application/json,text/plain,*/*;q=0.2",
                    "Accept-Encoding": "gzip",
                    "Connection": "close",
                }
                if self.auth_headers is not None:
                    # 每次请求和重定向都按当前域名重新计算，绝不跨站转发 Cookie。
                    req_headers.update(self.auth_headers(current))
                if headers:
                    req_headers.update(headers)
                path = parsed.path or "/"
                if parsed.query:
                    path += "?" + parsed.query
                conn.request("GET", path, headers=req_headers)
                resp = conn.getresponse()
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.getheader("Location", "")
                    if not location or _redirect >= 5:
                        raise ContentError("网站重定向次数过多", "fetch_failed")
                    current = self._check(urllib.parse.urljoin(current, location))
                    continue
                content_encoding = resp.getheader("Content-Encoding", "identity")
                if resp.status >= 400:
                    # 少量读取错误页用于区分登录墙、人工验证和限流，不继续抓取挑战接口。
                    try:
                        error_body = self._read_body(resp, content_encoding, 65536).decode("utf-8", "replace")
                    except ContentError:
                        error_body = ""
                    challenge = detect_access_challenge(
                        current, error_body, resp.status,
                        bilibili_auth_business=self.auth_business_errors,
                    )
                    if challenge is not None:
                        raise challenge
                    raise ContentError(f"网站返回 HTTP {resp.status}", "fetch_failed")
                ctype = resp.getheader("Content-Type", "")
                mime = ctype.split(";", 1)[0].strip().lower()
                textual = (
                    not mime or mime.startswith("text/") or "json" in mime or "xml" in mime
                    or mime in ("application/xhtml+xml", "application/x-subrip", "application/vtt")
                )
                media = allow_media and (
                    mime.startswith("audio/") or mime.startswith("video/")
                    or mime in ("application/octet-stream", "binary/octet-stream")
                )
                if not textual and not media:
                    raise ContentError("链接不是可读取的文本或媒体内容", "unsupported")
                declared = resp.getheader("Content-Length")
                if declared:
                    try:
                        if int(declared) > limit:
                            raise ContentError("内容超过下载大小限制", "too_large")
                    except ValueError:
                        pass
                data = self._read_body(resp, content_encoding, limit)
                if len(data) > limit:
                    raise ContentError("内容超过下载大小限制", "too_large")
                match = re.search(r"charset=([\w.-]+)", ctype, re.I)
                encoding = match.group(1) if match else "utf-8"
                return FetchResult(original, current, ctype, data, encoding)
            except ContentError:
                raise
            except (OSError, TimeoutError, http.client.HTTPException) as exc:
                raise ContentError("网站连接失败或读取超时", "fetch_failed") from exc
            finally:
                conn.close()
        raise ContentError("网站重定向次数过多", "fetch_failed")


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str] = []
        self.title_parts: list[str] = []
        self.description = ""
        self.video_src = ""
        self._skip = 0
        self._title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        values = {k.lower(): (v or "") for k, v in attrs}
        if tag in ("script", "style", "noscript", "svg", "nav", "footer", "form"):
            self._skip += 1
        if tag == "title":
            self._title = True
        if tag == "meta":
            key = (values.get("name") or values.get("property") or "").lower()
            if key in ("description", "og:description") and values.get("content"):
                self.description = values["content"].strip()
        if tag == "a" and values.get("href"):
            self.links.append(values["href"])
        if tag == "video" and values.get("src") and not self.video_src:
            self.video_src = values["src"]
        if tag == "source" and values.get("src") and not self.video_src:
            self.video_src = values["src"]
        if tag in ("p", "div", "section", "article", "br", "li", "h1", "h2", "h3", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "noscript", "svg", "nav", "footer", "form") and self._skip:
            self._skip -= 1
        if tag == "title":
            self._title = False
        if tag in ("p", "div", "section", "article", "li", "h1", "h2", "h3", "tr"):
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._title:
            self.title_parts.append(data)
        if not self._skip and not self._title:
            self.parts.append(data)

    @property
    def title(self) -> str:
        return re.sub(r"\s+", " ", "".join(self.title_parts)).strip()

    @property
    def text(self) -> str:
        lines = []
        for raw in "".join(self.parts).splitlines():
            line = re.sub(r"\s+", " ", html.unescape(raw)).strip()
            if line:
                lines.append(line)
        return "\n".join(lines)


def detect_bilibili_api_challenge(payload: Any) -> ContentError | None:
    """只映射平台明确的未登录业务码，其他业务错误仍走公开内容降级。"""
    if not isinstance(payload, dict):
        return None
    try:
        code = int(payload.get("code", 0))
    except (TypeError, ValueError):
        return None
    if code == -101:
        return ContentError("哔哩哔哩接口明确返回账号未登录", "auth_required")
    return None


def detect_access_challenge(url: str, page_text: str, http_status: int = 200,
                            bilibili_auth_business: bool = True) -> ContentError | None:
    """保守识别登录墙和人工挑战；普通页面里的登录链接不算登录墙。"""
    if http_status == 401:
        return ContentError("网站需要本人登录授权", "auth_required")
    if http_status == 429:
        return ContentError("网站请求过于频繁，已暂停自动重试", "rate_limited")
    parsed = urllib.parse.urlsplit(url)
    path = (parsed.path or "/").lower()
    host = (parsed.hostname or "").lower()
    if bilibili_auth_business and (host == "bilibili.com" or host.endswith(".bilibili.com")):
        try:
            payload = json.loads(page_text or "")
        except (json.JSONDecodeError, TypeError):
            payload = None
        challenge = detect_bilibili_api_challenge(payload)
        if challenge is not None:
            return challenge
    parser = _PageParser()
    try:
        parser.feed(page_text or "")
    except Exception:
        pass
    body = parser.text[:5000]
    title = parser.title[:300]
    visible = (title + "\n" + body).strip()
    lowered = visible.lower()
    verification = (
        "请完成安全验证", "滑动完成验证", "验证您的身份", "确认您是真人",
        "verify you are human", "unusual traffic", "complete the security check",
        "cf-chl", "captcha verification",
    )
    if re.search(r"/(?:captcha|challenge|verify|verification)(?:/|$)", path):
        return ContentError("网站需要本人完成安全验证", "manual_verification_required")
    if any(marker.lower() in lowered for marker in verification) and len(body) < 2500:
        return ContentError("网站需要本人完成安全验证", "manual_verification_required")
    login_path = bool(re.search(r"/(?:login|signin|passport)(?:/|$)", path)) or host.startswith("passport.")
    if login_path:
        return ContentError("网站需要本人登录授权", "auth_required")
    login_markers = ("请登录后查看", "登录后继续查看", "登录以继续", "sign in to continue", "login to continue")
    if len(body) < 1200 and any(marker.lower() in lowered for marker in login_markers):
        return ContentError("网站需要本人登录授权", "auth_required")
    if len(body) < 500 and re.search(r"^(?:登录|登 录|sign in|log in)$", title.strip(), re.I):
        return ContentError("网站需要本人登录授权", "auth_required")
    return None


def chunk_text(text: str, max_chars: int = 3500) -> list[ContentChunk]:
    size = max(500, int(max_chars))
    paragraphs = [p.strip() for p in re.split(r"\n{2,}|\n", text or "") if p.strip()]
    pieces: list[str] = []
    current = ""
    for paragraph in paragraphs:
        while len(paragraph) > size:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(paragraph[:size])
            paragraph = paragraph[size:]
        candidate = current + ("\n" if current else "") + paragraph
        if current and len(candidate) > size:
            pieces.append(current)
            current = paragraph
        else:
            current = candidate
    if current:
        pieces.append(current)
    return [ContentChunk(i, piece) for i, piece in enumerate(pieces) if piece]


def is_allowed_url(url: str, sources: list[dict[str, Any]]) -> bool:
    try:
        canonical = canonicalize_url(url)
        p = urllib.parse.urlsplit(canonical)
        host = (p.hostname or "").lower().rstrip(".")
    except ContentError:
        return False
    for source in sources:
        if not source.get("enabled", True):
            continue
        kind = str(source.get("kind") or "")
        value = str(source.get("value") or "").strip()
        if not value:
            continue
        try:
            if kind == "domain":
                domain = value.lower().rstrip(".")
                if domain.startswith("."):
                    domain = domain[1:]
                    if host == domain or host.endswith("." + domain):
                        return True
                elif host == domain:
                    return True
            elif kind == "url" and canonical == canonicalize_url(value):
                return True
            elif kind == "prefix":
                prefix = canonicalize_url(value)
                if canonical == prefix:
                    return True
                pp = urllib.parse.urlsplit(prefix)
                if p.scheme == pp.scheme and p.netloc == pp.netloc:
                    base_path = pp.path if pp.path.endswith("/") else pp.path + "/"
                    if p.path.startswith(base_path):
                        return True
        except ContentError:
            continue
    return False


def discover_links(html_text: str, base_url: str, sources: list[dict[str, Any]],
                   limit: int = 30) -> list[str]:
    parser = _PageParser()
    try:
        parser.feed(html_text)
    except Exception:
        return []
    out: list[str] = []
    for href in parser.links:
        if not href or href.lower().startswith(("javascript:", "mailto:", "tel:")):
            continue
        try:
            url = canonicalize_url(urllib.parse.urljoin(base_url, href))
        except ContentError:
            continue
        low = urllib.parse.urlsplit(url).path.lower()
        if low.endswith(_MEDIA_EXT) or re.search(r"/(login|signin|register|comment|comments)(/|$)", low):
            continue
        if is_allowed_url(url, sources) and url not in out:
            out.append(url)
        if len(out) >= max(1, limit):
            break
    return out


def _json_after(page: str, marker: str) -> dict[str, Any]:
    pos = page.find(marker)
    if pos < 0:
        return {}
    start = page.find("{", pos + len(marker))
    if start < 0:
        return {}
    try:
        value, _end = json.JSONDecoder().raw_decode(page[start:])
        return value if isinstance(value, dict) else {}
    except (json.JSONDecodeError, ValueError):
        return {}


def _subtitle_entries(playinfo: dict[str, Any]) -> list[dict[str, Any]]:
    data = playinfo.get("data") or playinfo.get("result") or playinfo
    subtitle = data.get("subtitle") or {}
    rows = subtitle.get("subtitles") or []
    return [r for r in rows if isinstance(r, dict)]


def _audio_url(playinfo: dict[str, Any]) -> str:
    data = playinfo.get("data") or playinfo.get("result") or playinfo
    dash = data.get("dash") or {}
    rows = dash.get("audio") or []
    if not isinstance(rows, list):
        return ""
    urls = []
    for row in rows:
        if isinstance(row, dict):
            url = row.get("baseUrl") or row.get("base_url") or ""
            if url:
                urls.append((int(row.get("bandwidth") or 0), str(url)))
    return sorted(urls, key=lambda pair: pair[0])[0][1] if urls else ""


def _subtitle_chunks(rows: list[dict[str, Any]], max_chars: int) -> tuple[str, list[ContentChunk]]:
    chunks: list[ContentChunk] = []
    buf = ""
    start_ms = 0
    end_ms = 0
    total = 0
    seq = 0

    def flush() -> None:
        nonlocal buf, start_ms, end_ms, seq
        if buf.strip():
            chunks.append(ContentChunk(seq, buf.strip(), start_ms, end_ms))
            seq += 1
        buf = ""
        start_ms = end_ms = 0

    for row in rows:
        text = re.sub(r"\s+", " ", str(row.get("content") or "")).strip()
        if not text:
            continue
        begin = int(float(row.get("from") or 0) * 1000)
        finish = int(float(row.get("to") or 0) * 1000)
        seconds = max(0, begin // 1000)
        line = f"[{seconds // 60:02d}:{seconds % 60:02d}] {text}"
        if total + len(line) > max_chars:
            break
        if buf and len(buf) + len(line) > 3400:
            flush()
        if not buf:
            start_ms = begin
        buf += line + "\n"
        end_ms = finish
        total += len(line)
    flush()
    return "\n".join(c.text for c in chunks), chunks


def _bilibili(fetcher: SafeFetcher, page: FetchResult, max_chars: int) -> ExtractedContent:
    parser = _PageParser()
    parser.feed(page.text)
    initial = _json_after(page.text, "__INITIAL_STATE__")
    playinfo = _json_after(page.text, "__playinfo__")
    challenge = detect_bilibili_api_challenge(playinfo)
    if challenge is not None and getattr(fetcher, "auth_business_errors", True):
        raise challenge
    video = initial.get("videoData") or initial.get("data") or {}
    title = str(video.get("title") or parser.title).strip()
    desc = str(video.get("desc") or parser.description).strip()
    owner = video.get("owner") or {}
    author = str(owner.get("name") or "") if isinstance(owner, dict) else ""
    bvid = str(video.get("bvid") or "")
    aid = video.get("aid") or initial.get("aid")
    cid = video.get("cid") or initial.get("cid")
    if not cid:
        match = re.search(r'"cid"\s*:\s*(\d+)', page.text)
        cid = int(match.group(1)) if match else 0
    if not bvid:
        match = re.search(r"/video/(BV[\w]+)", page.final_url)
        bvid = match.group(1) if match else ""
    subtitles = _subtitle_entries(playinfo)
    if not subtitles and cid and (bvid or aid):
        query = urllib.parse.urlencode({k: v for k, v in {"bvid": bvid, "aid": aid, "cid": cid}.items() if v})
        try:
            api = fetcher.fetch(
                "https://api.bilibili.com/x/player/v2?" + query,
                headers={"Referer": page.final_url},
            )
            payload = json.loads(api.text)
            challenge = detect_bilibili_api_challenge(payload)
            if challenge is not None and getattr(fetcher, "auth_business_errors", True):
                raise challenge
            subtitles = _subtitle_entries(payload)
            if not playinfo:
                playinfo = payload
        except ContentError as exc:
            if exc.code in ("auth_required", "manual_verification_required", "rate_limited", "browser_required"):
                raise
        except json.JSONDecodeError:
            pass
    subtitle_text = ""
    chunks: list[ContentChunk] = []
    prefix = f"视频简介：{desc}\n\n" if desc else ""
    subtitle_budget = max(1000, max_chars - len(prefix))
    for subtitle in subtitles:
        url = str(subtitle.get("subtitle_url") or subtitle.get("url") or "")
        if not url:
            continue
        if url.startswith("//"):
            url = "https:" + url
        try:
            result = fetcher.fetch(url, headers={"Referer": page.final_url})
            payload = json.loads(result.text)
            challenge = detect_bilibili_api_challenge(payload)
            if challenge is not None and getattr(fetcher, "auth_business_errors", True):
                raise challenge
            subtitle_text, chunks = _subtitle_chunks(payload.get("body") or [], subtitle_budget)
        except ContentError as exc:
            if exc.code in ("auth_required", "manual_verification_required", "rate_limited", "browser_required"):
                raise
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if subtitle_text:
            break
    media_url = _audio_url(playinfo)
    if subtitle_text:
        full = (prefix + subtitle_text)[:max_chars]
        if desc:
            for index, chunk in enumerate(chunks, 1):
                chunk.seq = index
            chunks.insert(0, ContentChunk(0, prefix.strip()))
        return ExtractedContent(page.final_url, "bilibili", title, author, full, "subtitle", chunks, media_url)
    if not title and not desc:
        raise ContentError("没有读取到视频标题、简介或字幕", "empty_content")
    return ExtractedContent(
        page.final_url, "bilibili", title, author,
        f"标题：{title}\n作者：{author}\n简介：{desc}"[:max_chars],
        "metadata", chunk_text(f"标题：{title}\n作者：{author}\n简介：{desc}"[:max_chars]), media_url,
    )


def _decode_json_url(raw: str) -> str:
    try:
        return str(json.loads('"' + raw + '"'))
    except (json.JSONDecodeError, ValueError):
        return raw.replace("\\u002F", "/").replace("\\/", "/")


def _douyin(page: FetchResult, max_chars: int) -> ExtractedContent:
    parser = _PageParser()
    parser.feed(page.text)
    title = parser.title
    desc = parser.description
    body = parser.text
    text = body if len(body) >= 80 else f"标题：{title}\n文案：{desc}"
    media_url = parser.video_src
    if not media_url:
        match = re.search(r'"(?:playAddr|playApi|downloadAddr)"\s*:\s*"((?:\\.|[^"\\])*)"', page.text)
        if match:
            media_url = _decode_json_url(match.group(1))
    if media_url:
        media_url = html.unescape(media_url)
        media_url = urllib.parse.urljoin(page.final_url, media_url)
    if len(text.strip()) < 4:
        raise ContentError("页面没有可读取的公开文案", "empty_content")
    kind = "webpage" if len(body) >= 80 else "metadata"
    text = text[:max_chars]
    return ExtractedContent(page.final_url, "douyin", title, "", text, kind, chunk_text(text), media_url)


def _is_dynamic_shell(page_text: str, parser: _PageParser, body: str) -> bool:
    """仅在空正文且具有明确动态壳特征时分类，避免把普通空页面都交给浏览器。"""
    if body.strip() or parser.description:
        return False
    raw = (page_text or "")[:200000]
    lowered = raw.lower()
    if re.search(r"(?:请|please)\s*(?:开启|启用|enable)\s*javascript|javascript\s+(?:is\s+)?required", lowered):
        return True
    has_root = bool(re.search(
        r"<(?:div|main)[^>]+id=[\"'](?:app|root|__next|__nuxt)[\"']", raw, re.I,
    ))
    has_script = bool(re.search(r"<script[^>]+src=[\"'][^\"']+", raw, re.I))
    return has_root and has_script


def extract_content(url: str, max_chars: int = 120000,
                    allowed: Callable[[str], bool] | None = None,
                    fetcher: SafeFetcher | None = None) -> ExtractedContent:
    fetcher = fetcher or SafeFetcher(allowed=allowed)
    page = fetcher.fetch(url)
    challenge = detect_access_challenge(
        page.final_url, page.text,
        bilibili_auth_business=getattr(fetcher, "auth_business_errors", True),
    )
    if challenge is not None:
        raise challenge
    host = (urllib.parse.urlsplit(page.final_url).hostname or "").lower()
    original_host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host == "bilibili.com" or host.endswith(".bilibili.com") or original_host == "b23.tv":
        return _bilibili(fetcher, page, max_chars)
    if host == "douyin.com" or host.endswith(".douyin.com") or original_host in ("v.douyin.com", "iesdouyin.com"):
        return _douyin(page, max_chars)
    parser = _PageParser()
    try:
        parser.feed(page.text)
    except Exception as exc:
        raise ContentError("网页正文解析失败", "empty_content") from exc
    body = parser.text
    if not body and parser.description:
        body = parser.description
    if not body.strip():
        if _is_dynamic_shell(page.text, parser, body):
            raise ContentError("页面需要动态浏览器渲染，当前读取器未执行页面脚本", "browser_required")
        raise ContentError("网页没有可读取的正文", "empty_content")
    title = parser.title or urllib.parse.urlsplit(page.final_url).hostname or "未命名内容"
    kind = "webpage" if len(body) >= 80 else "metadata"
    text = body[:max_chars]
    return ExtractedContent(page.final_url, "web", title, "", text, kind, chunk_text(text))
