"""内容功能边界回归：安全连接、任务代际、长文归并与失败退避。"""
from __future__ import annotations

import asyncio
import gzip
import json
import os
import socket
import sqlite3
import sys
import tempfile
import time
import zlib
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bubblepost_pet.adapters import OneBotAdapter, _onebot_send_ok  # noqa: E402
from bubblepost_pet.brain import Brain  # noqa: E402
from bubblepost_pet.config import Config  # noqa: E402
from bubblepost_pet.content import (  # noqa: E402
    ContentChunk, ContentError, ExtractedContent, FetchResult, SafeFetcher, canonicalize_url, chunk_text,
    extract_content, is_allowed_url,
)
from bubblepost_pet.delivery import DeliveryUnknown  # noqa: E402
from bubblepost_pet.content_store import item_version  # noqa: E402
from bubblepost_pet.life import Pet  # noqa: E402
from bubblepost_pet.store import Store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, note: str = "") -> None:
    CHECKS.append((name, bool(ok), note))


class EdgeBrain(Brain):
    def __init__(self, cfg: Config) -> None:
        super().__init__(cfg)
        self.mock = False
        self.part_prompts: list[str] = []

    def chat(self, messages, *, max_tokens=None, temperature=None, json_mode=False,
             purpose="chat", conv="", scene=""):
        prompt = "\n".join(str(m.get("content") or "") for m in messages)
        if purpose == "content_summary" and json_mode:
            return json.dumps({"summary": "完整摘要", "reflection": "我记住了", "topics": ["测试"]}, ensure_ascii=False)
        if purpose == "content_summary":
            self.part_prompts.append(prompt)
            marker = " 末尾哨兵" if "末尾哨兵" in prompt else ""
            return "部分摘要：" + prompt[-300:] + marker
        return "测试回复"


async def main() -> int:
    cfg = Config()
    cfg.db_path = os.path.join(tempfile.mkdtemp(prefix="bubblepost-content-edge-"), "edge.db")
    cfg.api_key = ""
    cfg.owner_ids = ("10001",)
    cfg.quiet_hours = (3.0, 4.0)
    store = Store(cfg.db_path)
    brain = EdgeBrain(cfg)
    sent: list[tuple[str, str]] = []

    async def send(text: str) -> None:
        sent.append(("fallback", text))

    async def send_conv(text: str, conv: str) -> bool:
        sent.append((conv, text))
        return True

    pet = Pet(cfg, store, brain, send)
    pet.conv_sender = send_conv
    service = pet.content
    db = service.db

    # 自主来源不得把用户已读内容提升为全局self内容。
    user_url = "https://example.com/private-user-item"
    user_item, _ = db.enqueue(user_url, "private:A", "user", "web")
    claimed = db.claim_item()
    long_text = ("分段事实。" * 24000) + "末尾末尾哨兵必须参与总结"
    db.save_fetched(
        int(user_item["id"]), platform="web", title="用户长文", author="", text=long_text,
        content_kind="webpage", content_hash="hash", chunks=chunk_text(long_text),
        expected_generation=int(claimed["generation"]),
    )
    fetched = db.get(int(user_item["id"]))
    parts = service._chunk_summaries(fetched, "private:A")
    check("长文所有分组进入分层归并", len(brain.part_prompts) > 12, str(len(brain.part_prompts)))
    check("长文末尾哨兵未被截掉", any("末尾哨兵" in p for p in brain.part_prompts))
    check("最终归并输入包含末尾摘要", "末尾哨兵" in brain.part_prompts[-1],
          f"层调用={len(brain.part_prompts)} 返回组={len(parts)}")
    db.mark_ready(int(user_item["id"]), "用户摘要", "用户感想", [], int(fetched["generation"]))
    service.save_sources([{"kind": "url", "value": user_url, "enabled": True}])
    service.save_runtime({"auto_enabled": True, "auto_cap": 5, "share_cap": 2})
    service._next_auto_at = 0
    adopted = service._discover_one()
    check("自主发现不收养用户内容", not adopted and not db.is_auto(int(user_item["id"])))
    atomic_auto = db.enqueue_auto_new(user_url, "web")
    check("原子自主新建拒绝并发收养", atomic_auto is None and not db.is_auto(int(user_item["id"])))
    check("其他会话看不到用户私有内容", all(int(i["id"]) != int(user_item["id"])
                                         for i in db.recent_for_conv("private:B", 20)))

    prefix = [{"kind": "prefix", "value": "https://example.com/allowed/", "enabled": True}]
    check("编码目录穿越被白名单拒绝", not is_allowed_url("https://example.com/allowed/%2e%2e/private", prefix))
    try:
        canonicalize_url("https://example.com/allowed/%252e%252e/private")
        double_encoded_ok = True
    except ContentError:
        double_encoded_ok = False
    check("双重编码目录穿越拒绝", not double_encoded_ok)

    # DNS只解析一次，连接固定到已校验IP；后续DNS变化不影响实际目标。
    public_ip = "93.184.216.34"
    connections: list[str] = []

    class FakeSock:
        def getpeername(self):
            return public_ip, 80

    class FakeResponse:
        status = 200
        def getheader(self, name, default=""):
            return "text/html; charset=utf-8" if name.lower() == "content-type" else default
        def read(self, _limit):
            return b"<title>safe</title><p>public content</p>"

    class FakeConnection:
        def __init__(self, host, ip, port, timeout):
            self.ip = ip
            connections.append(ip)
            self.sock = None
        def connect(self):
            self.sock = FakeSock()
        def request(self, method, path, headers=None):
            pass
        def getresponse(self):
            return FakeResponse()
        def close(self):
            pass

    dns_result = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (public_ip, 80))]
    with patch("bubblepost_pet.content.socket.getaddrinfo", return_value=dns_result) as dns, \
         patch("bubblepost_pet.content._PinnedHTTPConnection", FakeConnection):
        fetched_page = SafeFetcher().fetch("http://rebind.test/")
    check("实际连接固定公网IP", connections == [public_ip] and dns.call_count == 1)
    check("固定IP连接仍读取原站内容", "safe" in fetched_page.text)

    # B站等服务器可能主动返回压缩HTML，必须按Content-Encoding解码而不是当UTF-8乱码。
    def fetch_encoded(encoding: str, status: int = 200):
        plain = b"<title>compressed</title><p>decoded body</p><p>login to continue</p>"
        if encoding == "gzip":
            payload = gzip.compress(plain)
        elif encoding == "deflate":
            payload = zlib.compress(plain)
        else:
            payload = b"unsupported-binary"

        class EncodedResponse:
            def __init__(self):
                self.status = status
                self.payload = payload
                self.offset = 0
            def getheader(self, name, default=""):
                lowered = name.lower()
                if lowered == "content-type":
                    return "text/html; charset=utf-8"
                if lowered == "content-encoding":
                    return encoding
                return default
            def read(self, limit=-1):
                if self.offset >= len(self.payload):
                    return b""
                end = len(self.payload) if limit is None or limit < 0 else min(len(self.payload), self.offset + limit)
                chunk = self.payload[self.offset:end]
                self.offset = end
                return chunk

        captured: dict[str, str] = {}

        class EncodedConnection(FakeConnection):
            def request(self, method, path, headers=None):
                captured.update(headers or {})
            def getresponse(self):
                return EncodedResponse()

        with patch("bubblepost_pet.content.socket.getaddrinfo", return_value=dns_result), \
             patch("bubblepost_pet.content._PinnedHTTPConnection", EncodedConnection):
            return SafeFetcher().fetch("http://rebind.test/compressed"), captured

    for content_encoding in ("gzip", "deflate"):
        encoded_page, request_headers = fetch_encoded(content_encoding)
        check(f"{content_encoding}网页正确解码", "compressed" in encoded_page.text and "decoded body" in encoded_page.text)
        check("请求只声明可解码的gzip", request_headers.get("Accept-Encoding") == "gzip")
    unsupported_found = False
    try:
        fetch_encoded("br")
    except ContentError as exc:
        unsupported_found = exc.code == "unsupported_encoding"
    check("未支持压缩编码明确报错", unsupported_found)
    compressed_auth = False
    try:
        fetch_encoded("gzip", status=403)
    except ContentError as exc:
        compressed_auth = exc.code == "auth_required"
    check("压缩错误页仍识别登录授权", compressed_auth)

    # 平台业务码与动态壳都通过Fake fetcher覆盖，不访问网络。
    class StaticFetcher:
        def __init__(self, final_url: str, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
            self.final_url = final_url
            self.body = body
            self.content_type = content_type

        def fetch(self, url, headers=None, max_bytes=None, allow_media=False):
            return FetchResult(self.final_url, self.final_url, self.content_type, self.body)

    def bilibili_business_result(code) -> str:
        url = "https://api.bilibili.com/x/player/v2?bvid=BV1EDGE&cid=123"
        payload = json.dumps({"code": code, "message": "fake business response", "data": None}).encode()
        try:
            extract_content(url, fetcher=StaticFetcher(url, payload, "application/json; charset=utf-8"))
        except ContentError as exc:
            return exc.code
        return "no_error"

    check("B站HTTP200业务码-101识别授权", bilibili_business_result(-101) == "auth_required",
          bilibili_business_result(-101))
    other_business_results = {
        code: bilibili_business_result(code) for code in (-404, -400, 62002, 0)
    }
    check("B站其他业务码不误判授权", all(code == "empty_content" for code in other_business_results.values()),
          str(other_business_results))

    def bilibili_http_business_error(auth_enabled):
        payload = json.dumps({"code": -101, "message": "offline"}).encode()

        class BilibiliErrorResponse:
            status = 403

            def getheader(self, name, default=""):
                if name.lower() == "content-type":
                    return "application/json; charset=utf-8"
                return default

            def read(self, limit=-1):
                if limit is None or limit < 0:
                    return payload
                return payload[:limit]

        class BilibiliErrorConnection(FakeConnection):
            def getresponse(self):
                return BilibiliErrorResponse()

        try:
            with patch("bubblepost_pet.content.socket.getaddrinfo", return_value=dns_result), patch(
                "bubblepost_pet.content._PinnedHTTPSConnection", BilibiliErrorConnection,
            ):
                SafeFetcher(auth_business_errors=auth_enabled).fetch("https://api.bilibili.com/x/player/v2")
        except ContentError as exc:
            return exc.code
        return "no_error"

    check("HTTP错误页B站业务码在启用时识别授权", bilibili_http_business_error(True) == "auth_required")
    check("关闭授权时HTTP错误页业务码不阻断公开降级", bilibili_http_business_error(False) == "fetch_failed")

    class BilibiliFetcher:
        def __init__(self, auth_enabled=True, subtitle_mode="business") -> None:
            self.auth_business_errors = auth_enabled
            self.subtitle_mode = subtitle_mode
            initial = {"videoData": {"bvid": "BV1OFF", "cid": 123, "title": "公开标题",
                                     "desc": "公开简介", "owner": {"name": "作者"}}}
            subtitles = [{"subtitle_url": "https://api.bilibili.com/subtitle.test"}] if subtitle_mode else []
            playinfo = {"code": 0, "data": {"subtitle": {"subtitles": subtitles}}}
            self.page = (
                "<html><head><title>公开标题</title></head><body><script>"
                f"window.__INITIAL_STATE__={json.dumps(initial)};"
                f"window.__playinfo__={json.dumps(playinfo)};"
                "</script></body></html>"
            )

        def fetch(self, url, headers=None, max_bytes=None, allow_media=False):
            if "subtitle.test" in url:
                if self.subtitle_mode == "http_error":
                    raise ContentError("网站需要本人登录授权", "auth_required")
                if self.subtitle_mode == "rate_limit":
                    raise ContentError("网站请求过于频繁", "rate_limited")
                payload = {"code": -101}
            elif "x/player/v2" in url:
                payload = {"code": -101}
            else:
                return FetchResult(url, url, "text/html; charset=utf-8", self.page.encode())
            return FetchResult(url, url, "application/json; charset=utf-8", json.dumps(payload).encode())

    def bilibili_with_business_error(auth_enabled):
        return extract_content(
            "https://www.bilibili.com/video/BV1OFF",
            fetcher=BilibiliFetcher(auth_enabled=auth_enabled, subtitle_mode=""),
        )

    business_auth = ""
    try:
        bilibili_with_business_error(True)
    except ContentError as exc:
        business_auth = exc.code
    check("启用授权时B站业务码不被metadata吞掉", business_auth == "auth_required", business_auth)
    try:
        fallback = bilibili_with_business_error(False)
        fallback_kind = fallback.content_kind
    except ContentError as exc:
        fallback_kind = exc.code
    check("关闭授权时B站业务码保留metadata降级", fallback_kind == "metadata", fallback_kind)

    subtitle_auth = ""
    try:
        extract_content("https://www.bilibili.com/video/BV1OFF",
                        fetcher=BilibiliFetcher(subtitle_mode="http_error"))
    except ContentError as exc:
        subtitle_auth = exc.code
    check("字幕请求授权错误不被降级吞掉", subtitle_auth == "auth_required", subtitle_auth)
    subtitle_rate = ""
    try:
        extract_content("https://www.bilibili.com/video/BV1OFF",
                        fetcher=BilibiliFetcher(subtitle_mode="rate_limit"))
    except ContentError as exc:
        subtitle_rate = exc.code
    check("字幕请求限流不被降级吞掉", subtitle_rate == "rate_limited", subtitle_rate)
    try:
        subtitle_fallback = extract_content(
            "https://www.bilibili.com/video/BV1OFF",
            fetcher=BilibiliFetcher(auth_enabled=False, subtitle_mode="business"),
        )
        subtitle_fallback_kind = subtitle_fallback.content_kind
    except ContentError as exc:
        subtitle_fallback_kind = exc.code
    check("关闭授权时字幕业务码仍可metadata降级", subtitle_fallback_kind == "metadata", subtitle_fallback_kind)

    class MediaRateFetcher:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def fetch(self, *args, **kwargs):
            raise ContentError("媒体请求受到限流", "rate_limited")

    original_asr = cfg.content_asr_enabled
    cfg.content_asr_enabled = True
    media_error = ""
    metadata_with_media = ExtractedContent(
        user_url, "web", "媒体标题", "", "标题与简介", "metadata", [], "https://example.com/audio",
    )
    try:
        with patch("bubblepost_pet.content_service.SafeFetcher", MediaRateFetcher), patch(
            "bubblepost_pet.content_service.extract_content", return_value=metadata_with_media,
        ):
            service._fetch_extracted({"id": int(user_item["id"]), "canonical_url": user_url})
    except ContentError as exc:
        media_error = exc.code
    finally:
        cfg.content_asr_enabled = original_asr
    check("媒体请求结构化错误不被ASR降级吞掉", media_error == "rate_limited", media_error)

    def html_extract_error(page: str) -> str:
        url = "https://example.com/empty-or-dynamic"
        try:
            extract_content(url, fetcher=StaticFetcher(url, page.encode()))
        except ContentError as exc:
            return exc.code
        return "no_error"

    dynamic_shell = (
        "<html><head><title>动态空壳</title></head><body>"
        "<div id=\"app\"></div><script src=\"/assets/app.js\"></script></body></html>"
    )
    check("明确动态空壳识别浏览器渲染", html_extract_error(dynamic_shell) == "browser_required",
          html_extract_error(dynamic_shell))
    plain_empty = "<html><head><title>普通空页面</title></head><body></body></html>"
    check("普通空HTML仍为空内容", html_extract_error(plain_empty) == "empty_content",
          html_extract_error(plain_empty))

    # 管理重试与旧worker代际。
    generation_item, _ = db.enqueue("https://example.com/generation", "private:A")
    old_claim = db.claim_item()
    db.retry(int(generation_item["id"]))
    stale_rejected = False
    try:
        db.mark_ready(int(generation_item["id"]), "旧结果", "旧感想", [], int(old_claim["generation"]))
    except RuntimeError:
        stale_rejected = True
    current_generation = db.get(int(generation_item["id"]))
    check("旧总结不能覆盖新重试", stale_rejected and current_generation["status"] == "queued")

    # 旧通知也不能关闭同一URL的新问题。
    db.delete(int(generation_item["id"]))
    notice_item, _ = db.enqueue(user_url, "private:A", "user", "web", "第一个问题")
    notice = db.claim_notification()
    db.enqueue(user_url, "private:A", "user", "web", "第二个新问题")
    db.finish_notification(int(user_item["id"]), "private:A", True,
                           expected_request_generation=int(notice["request_generation"]))
    binding = store.db.execute(
        "SELECT status notify_status,request_text FROM content_request WHERE item_id=? AND conv='private:A' ORDER BY id DESC",
        (user_item["id"],),
    ).fetchone()
    check("旧通知不能吞掉新问题", binding["notify_status"] == "pending"
          and binding["request_text"] == "第二个新问题")

    # 第三次尝试中崩溃：恢复后必须进入终态，而不是永久卡在不可认领状态。
    crashed, _ = db.enqueue("https://example.com/crashed", "private:A")
    store.db.execute("UPDATE content_item SET status='summarizing',text='x',attempts=3 WHERE id=?", (crashed["id"],))
    store.db.execute("UPDATE content_request SET status='sending',attempts=3 WHERE item_id=?", (crashed["id"],))
    store.db.commit()
    db.recover()
    recovered = db.get(int(crashed["id"]))
    recovered_notice = store.db.execute(
        "SELECT status notify_status FROM content_request WHERE item_id=?", (crashed["id"],)
    ).fetchone()["notify_status"]
    check("第三次抓取崩溃恢复为失败", recovered["status"] == "failed")
    check("第三次通知崩溃恢复为未知且不自动重发", recovered_notice == "unknown")
    check("用户内容仍不被自主收养", not db.is_auto(int(user_item["id"])))

    # OneBot HTTP 200但业务失败时必须重试；非法CLI目标不得发送。
    check("OneBot业务失败识别", _onebot_send_ok({"status": "ok", "retcode": 0})
          and not _onebot_send_ok({"status": "failed", "retcode": 100})
          and not _onebot_send_ok({"status": "ok", "retcode": 100}))
    check("OneBot拒绝非法私聊ID", OneBotAdapter._target_from_conv("private:cli") is None)

    # 汇报失败退避，不能每轮busy空转。
    report_item, _ = db.enqueue("https://example.com/report-backoff", "self", "auto")
    db.create_share_report(int(report_item["id"]), "汇报内容")

    async def fail_report(_text: str, _kind: str = "share", _cap=None, *, target_conv: str):
        return False

    pet.deliver_content_report = fail_report  # type: ignore[method-assign]
    delivered = await service._deliver_reports(pet)
    report = store.db.execute("SELECT * FROM content_report WHERE kind='share' ORDER BY id DESC LIMIT 1").fetchone()
    check("汇报失败不忙等", not delivered)
    check("汇报失败指数退避", report["status"] == "pending" and report["attempts"] == 1
          and float(report["next_retry_at"]) > time.time())
    check("退避期间不再认领", all(int(r["id"]) != int(report["id"]) for r in db.pending_reports()))

    unknown_item = db.enqueue_auto_new("https://example.com/report-unknown", "web")
    db.create_share_report(int(unknown_item["id"]), "可能已送达的内容")

    async def unknown_report(_text: str, _kind: str = "share", _cap=None, *, target_conv: str):
        raise DeliveryUnknown("对端已接收但回包丢失")

    pet.deliver_content_report = unknown_report  # type: ignore[method-assign]
    check("投递未知不当作明确失败", not await service._deliver_reports(pet))
    unknown = store.db.execute("SELECT * FROM content_report WHERE kind='share' ORDER BY id DESC LIMIT 1").fetchone()
    check("投递未知停止自动重发", unknown["status"] == "unknown"
          and all(int(r["id"]) != int(unknown["id"]) for r in db.pending_reports()))
    check("未知结果不会反复调用发送", not await service._deliver_reports(pet)
          and int(store.db.execute("SELECT attempts FROM content_report WHERE id=?", (unknown["id"],)).fetchone()["attempts"]) == 1)
    check("未知汇报允许人工确认重试", db.retry_report(int(unknown["id"])))
    sent_report = db.enqueue_auto_new("https://example.com/report-sent", "web")
    db.create_share_report(int(sent_report["id"]), "已发送汇报")
    sent_report_row = store.db.execute("SELECT id FROM content_report ORDER BY id DESC LIMIT 1").fetchone()
    store.db.execute("UPDATE content_report SET status='sent' WHERE id=?", (sent_report_row["id"],))
    store.db.commit()
    check("已发送汇报禁止人工重发", not db.retry_report(int(sent_report_row["id"])))

    # 以下状态机用例使用独立临时库，避免其他待办任务影响认领断言。
    def isolated_content(name: str):
        local_cfg = Config()
        local_cfg.db_path = os.path.join(os.path.dirname(cfg.db_path), f"{name}.db")
        local_cfg.api_key = ""
        local_cfg.owner_ids = ("10001",)
        local_cfg.quiet_hours = (3.0, 4.0)
        local_store = Store(local_cfg.db_path)
        local_pet = Pet(local_cfg, local_store, EdgeBrain(local_cfg), send)
        local_pet.conv_sender = send_conv
        local_service = local_pet.content
        local_service.save_runtime({"auto_enabled": False})
        return local_pet, local_service, local_store, local_service.db

    _, cleanup_service, cleanup_store, cleanup = isolated_content("cleanup")
    item = cleanup.enqueue_auto_new("https://example.com/pending-notes")
    item_id = item["id"]
    claim = cleanup.claim_item()
    check("抓取认领后跳过旧勾选", cleanup.delete_selected({item_id: item_version(item)}) ==
          (0, {item_id: "正在处理"}))
    fetched = cleanup.save_fetched(item_id, platform="web", title="测试", author="", text="正文",
                                   content_kind="webpage", content_hash="hash", chunks=[ContentChunk(0, "正文")],
                                   expected_generation=claim["generation"])
    check("抓取交接给总结期间跳过删除", fetched["status"] == "summarizing" and not cleanup.delete(item_id))
    cleanup.mark_ready(item_id, "摘要", "感想", [], claim["generation"])
    stale_notes = cleanup.auto_notes_pending()
    cleanup.update_item(item_id, title="改后标题", author="", summary="已纠正", reflection="感想",
                        topics=[], text="正文")
    with patch.object(cleanup, "auto_notes_pending", return_value=stale_notes):
        check("旧摘要笔记批次不能写入修改后的版本", not cleanup_service._save_auto_notes())
    check("删除跳过勾选后修改的记录", cleanup.delete_selected({item_id: item_version(stale_notes[0])}) ==
          (0, {item_id: "自勾选后已更新"}))
    stale_notes = cleanup.auto_notes_pending()
    cleanup.delete(item_id)
    with patch.object(cleanup, "auto_notes_pending", return_value=stale_notes):
        check("删除后旧笔记和分享不会重建", not cleanup_service._save_auto_notes()
              and all(cleanup_store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
                      for table in ("memory", "diary", "content_report")))
    try:
        cleanup.save_fetched(item_id, platform="web", title="迟到抓取", author="", text="正文",
                             content_kind="webpage", content_hash="hash", chunks=[ContentChunk(0, "正文")],
                             expected_generation=claim["generation"])
    except RuntimeError:
        pass
    cleanup.create_share_report(item_id, "迟到分享")
    check("已删来源不能重建分块或单项分享", not cleanup.chunks(item_id) and not cleanup.list_reports())

    userrow, _ = cleanup.enqueue("https://example.com/notify", "private:A")
    user_id = userrow["id"]
    cleanup.mark_ready(user_id, "摘要", "", [], userrow["generation"])
    notification = cleanup.claim_notification()
    check("正在投递的通知跳过删除", not cleanup.delete(user_id))
    cleanup.finish_notification(user_id, "private:A", True,
                                expected_request_generation=notification["request_generation"])
    cleanup.create_share_report(user_id, "单项分享")
    report = cleanup.claim_report(cleanup.list_reports()[0]["id"])
    check("正在投递的分享跳过删除", not cleanup.delete(user_id))
    cleanup.finish_report_unknown(report["id"], "测试")
    check("未知分享结束后可主动清理", cleanup.delete(user_id) and not cleanup.list_reports())

    race, _ = cleanup.enqueue("https://example.com/race", "private:A")
    raced_claim, raced_delete = await asyncio.gather(
        asyncio.to_thread(cleanup.claim_item),
        asyncio.to_thread(cleanup.delete_selected, {race["id"]: item_version(race)}),
    )
    if raced_claim:
        check("并发时认领先拿到任务则跳过删除", raced_delete[0] == 0
              and cleanup.get(race["id"])["status"] == "fetching")
    else:
        check("并发时删除先完成则任务无法认领", raced_delete[0] == 1 and cleanup.get(race["id"]) is None)

    first, _ = cleanup.enqueue("https://example.com/rollback-a", "private:A")
    second, _ = cleanup.enqueue("https://example.com/rollback-b", "private:B")
    with cleanup_store.db:
        cleanup_store.db.execute(
            f"CREATE TEMP TRIGGER fail_delete BEFORE DELETE ON content_item WHEN OLD.id={int(second['id'])} "
            "BEGIN SELECT RAISE(ABORT,'test deletion rollback'); END"
        )
    try:
        cleanup.delete_selected({r["id"]: item_version(r) for r in (first, second)})
    except sqlite3.IntegrityError:
        pass
    check("批次中途异常原条目和绑定一起回滚", cleanup.get(first["id"]) and cleanup.get(second["id"])
          and cleanup_store.db.execute("SELECT COUNT(*) FROM content_binding WHERE item_id IN (?,?)",
                                       (first["id"], second["id"])).fetchone()[0] == 2)

    # HTTP 429进入限流状态，前两次只退避，到期再认领，第三次才通知人工处理。
    rate_pet, rate_service, rate_store, rate_db = isolated_content("rate-limited")
    rate_item, _ = rate_db.enqueue(
        "https://example.com/rate-limited", "private:rate", "user", "web", "看看限流内容",
    )
    rate_claim = rate_db.claim_item()
    rate_states: list[tuple[str, int, bool]] = []
    rate_backoff_blocked = True
    rate_due_claimed = True
    rate_notice_early = True
    with patch.object(
        rate_service, "_fetch_extracted",
        side_effect=ContentError("网站请求过于频繁，已暂停自动重试", "rate_limited"),
    ):
        for expected_attempt in range(1, 4):
            if rate_claim is None:
                rate_due_claimed = False
                break
            rate_service._process_claimed(rate_claim, rate_pet)
            rate_row = rate_db.get(int(rate_item["id"]))
            rate_states.append((
                str(rate_row["status"]), int(rate_row["attempts"]),
                float(rate_row["next_retry_at"]) > time.time(),
            ))
            if expected_attempt < 3:
                rate_backoff_blocked = rate_backoff_blocked and rate_db.claim_item() is None
                rate_notice_early = rate_notice_early and rate_db.claim_notification() is None
                rate_store.db.execute(
                    "UPDATE content_item SET next_retry_at=? WHERE id=?",
                    (time.time() - 1, rate_item["id"]),
                )
                rate_store.db.commit()
                rate_claim = rate_db.claim_item()
                rate_due_claimed = rate_due_claimed and bool(
                    rate_claim is not None
                    and int(rate_claim["id"]) == int(rate_item["id"])
                    and int(rate_claim["attempts"]) == expected_attempt + 1
                )
    check("内容任务429入库为限流并退避", len(rate_states) == 3
          and [row[:2] for row in rate_states] == [("rate_limited", 1), ("rate_limited", 2), ("rate_limited", 3)]
          and all(row[2] for row in rate_states), str(rate_states))
    check("限流退避期间不认领", rate_backoff_blocked)
    check("限流退避到期可认领", rate_due_claimed and len(rate_states) == 3)
    check("限流未达次数不提前通知", rate_notice_early)
    check("限流达到次数停止自动认领", rate_db.claim_item() is None)
    rate_notice = rate_db.claim_notification()
    rate_notice_text = rate_service.render_notification(rate_notice) if rate_notice is not None else ""
    check("限流达到次数后有明确通知", rate_notice is not None
          and rate_notice["status"] == "rate_limited" and int(rate_notice["attempts"]) == 3
          and "限流" in rate_notice_text and "人工重试" in rate_notice_text, rate_notice_text)

    # 动态浏览器阻塞不是授权问题，不能消耗次数或被worker自动重试。
    browser_pet, browser_service, _browser_store, browser_db = isolated_content("browser-required")
    browser_item, _ = browser_db.enqueue(
        "https://example.com/browser-required", "private:browser", "user", "web", "看看动态页",
    )
    browser_claim = browser_db.claim_item()
    with patch.object(
        browser_service, "_fetch_extracted",
        side_effect=ContentError("页面需要动态浏览器渲染", "browser_required"),
    ):
        browser_service._process_claimed(browser_claim, browser_pet)
    browser_row = browser_db.get(int(browser_item["id"]))
    check("浏览器阻塞任务不自动认领", browser_row["status"] == "browser_required"
          and int(browser_row["attempts"]) == 0 and browser_db.claim_item() is None)
    browser_notice = browser_db.claim_notification()
    browser_text = browser_service.render_notification(browser_notice) if browser_notice is not None else ""
    check("浏览器阻塞通知不误称授权问题", browser_notice is not None
          and browser_notice["status"] == "browser_required" and "动态页面" in browser_text
          and "这不是登录授权问题" in browser_text and "需要本人登录授权" not in browser_text
          and "完成授权" not in browser_text, browser_text)

    # 通知投递抛异常只进入unknown；并发新请求的代际不能被旧异常覆盖。
    notify_pet, notify_service, _notify_store, notify_db = isolated_content("notification-unknown")
    notify_url = "https://example.com/notification-unknown"
    notify_conv = "private:notify"
    notify_item, _ = notify_db.enqueue(notify_url, notify_conv, "user", "web")
    notify_claim = notify_db.claim_item()
    notify_db.save_fetched(
        int(notify_item["id"]), platform="web", title="投递未知", author="", text="用于测试通知投递的正文",
        content_kind="webpage", content_hash="notification-hash",
        chunks=[ContentChunk(0, "用于测试通知投递的正文")],
        expected_generation=int(notify_claim["generation"]),
    )
    notify_fetched = notify_db.get(int(notify_item["id"]))
    notify_db.mark_ready(
        int(notify_item["id"]), "通知摘要", "通知感想", [], int(notify_fetched["generation"]),
    )

    def notification_binding():
        return _notify_store.db.execute(
            "SELECT status notify_status,attempts notify_attempts,id request_generation,request_text "
            "FROM content_request WHERE item_id=? AND conv=? ORDER BY id DESC",
            (notify_item["id"], notify_conv),
        ).fetchone()

    initial_request_generation = int(notification_binding()["request_generation"])
    ingress = notify_pet.inbox.maintenance("status")
    check("普通待发阅读通知计入在途", ingress["reading_requests_in_flight"] == 1
          and ingress["reading_requests_to_reconcile"] == 0)
    notify_calls: list[tuple[str, str]] = []

    async def raise_delivery(text: str, conv: str) -> bool:
        notify_calls.append((conv, text))
        raise RuntimeError("投递回包丢失，结果未知")

    notify_pet.deliver_content_result = raise_delivery  # type: ignore[method-assign]
    await notify_service.run_once(notify_pet)
    unknown_binding = notification_binding()
    check("内容通知异常进入未知终态", unknown_binding["notify_status"] == "unknown"
          and int(unknown_binding["notify_attempts"]) == 1
          and int(unknown_binding["request_generation"]) == initial_request_generation)
    await notify_service.run_once(notify_pet)
    unknown_after = notification_binding()
    check("内容通知未知不自动重发", len(notify_calls) == 1
          and unknown_after["notify_status"] == "unknown")
    ingress = notify_pet.inbox.maintenance("status")
    check("未知阅读通知计入待核对", ingress["reading_requests_in_flight"] == 0
          and ingress["reading_requests_to_reconcile"] == 1)
    reconciled = notify_pet.inbox.reconcile_delivery("reading", initial_request_generation, "sent", "原会话已见通知")
    check("确认已送达的阅读通知终结且不重发", reconciled == "sent" and notification_binding()["notify_status"] == "sent"
          and not await notify_service.run_once(notify_pet) and len(notify_calls) == 1
          and notify_pet.inbox.reconcile_delivery("reading", initial_request_generation, "not_sent", "重复结案") is None)

    notify_db.enqueue(notify_url, notify_conv, "user", "web", "第二次请求")
    second_request_generation = int(notification_binding()["request_generation"])
    await notify_service.run_once(notify_pet)
    check("第二条阅读通知独立进入待核对", notification_binding()["notify_status"] == "unknown")
    reconciled = notify_pet.inbox.reconcile_delivery("reading", second_request_generation, "not_sent", "原会话未见通知")
    pending = notification_binding()
    audit = _notify_store.db.execute("SELECT detail FROM event WHERE kind='delivery_reconciled' ORDER BY id").fetchall()
    check("确认未送达的阅读通知清空重试计数并记录审计", reconciled == "pending" and pending["notify_status"] == "pending"
          and int(pending["notify_attempts"]) == 0 and [r["detail"] for r in audit] == [
              f"reading {initial_request_generation} sent 原会话已见通知",
              f"reading {second_request_generation} not_sent 原会话未见通知",
          ])

    async def new_request_then_raise(text: str, conv: str) -> bool:
        notify_calls.append((conv, text))
        notify_db.enqueue(notify_url, notify_conv, "user", "web", "投递期间提交的新请求")
        raise RuntimeError("旧请求投递结果未知")

    notify_pet.deliver_content_result = new_request_then_raise  # type: ignore[method-assign]
    await notify_service.run_once(notify_pet)
    raced_binding = notification_binding()
    expected_raced_generation = second_request_generation + 1
    check("旧未知结果不覆盖新request_generation", raced_binding["notify_status"] == "pending"
          and int(raced_binding["request_generation"]) == expected_raced_generation
          and raced_binding["request_text"] == "投递期间提交的新请求"
          and int(raced_binding["notify_attempts"]) == 0)

    async def succeed_delivery(text: str, conv: str) -> bool:
        notify_calls.append((conv, text))
        return True

    notify_pet.deliver_content_result = succeed_delivery  # type: ignore[method-assign]
    new_notice_delivered = await notify_service.run_once(notify_pet)
    final_binding = notification_binding()
    check("新request_generation通知仍可完成", new_notice_delivered
          and final_binding["notify_status"] == "sent"
          and int(final_binding["request_generation"]) == expected_raced_generation
          and final_binding["request_text"] == "投递期间提交的新请求")

    ok_all = True
    for name, ok, note in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {note}")
        ok_all = ok_all and ok
    print(f"\n{len(CHECKS)} 项检查｜SMOKE: {'PASS' if ok_all else 'FAIL'}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
