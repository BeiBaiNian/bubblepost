"""内容功能边界回归：安全连接、任务代际、长文归并与失败退避。"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bubblepost_pet.adapters import OneBotAdapter, _onebot_send_ok  # noqa: E402
from bubblepost_pet.brain import Brain  # noqa: E402
from bubblepost_pet.config import Config  # noqa: E402
from bubblepost_pet.content import (  # noqa: E402
    ContentChunk, ContentError, SafeFetcher, canonicalize_url, chunk_text, is_allowed_url,
)
from bubblepost_pet.delivery import DeliveryUnknown  # noqa: E402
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
        "SELECT notify_status,request_text FROM content_binding WHERE item_id=? AND conv='private:A'",
        (user_item["id"],),
    ).fetchone()
    check("旧通知不能吞掉新问题", binding["notify_status"] == "pending"
          and binding["request_text"] == "第二个新问题")

    # 第三次尝试中崩溃：恢复后必须进入终态，而不是永久卡在不可认领状态。
    crashed, _ = db.enqueue("https://example.com/crashed", "private:A")
    store.db.execute("UPDATE content_item SET status='summarizing',text='x',attempts=3 WHERE id=?", (crashed["id"],))
    store.db.execute("UPDATE content_binding SET notify_status='sending',notify_attempts=3 WHERE item_id=?", (crashed["id"],))
    store.db.commit()
    db.recover()
    recovered = db.get(int(crashed["id"]))
    recovered_notice = store.db.execute(
        "SELECT notify_status FROM content_binding WHERE item_id=?", (crashed["id"],)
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

    async def fail_report(_text: str, _kind: str = "share", _cap=None):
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

    async def unknown_report(_text: str, _kind: str = "share", _cap=None):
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

    ok_all = True
    for name, ok, note in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {note}")
        ok_all = ok_all and ok
    print(f"\n{len(CHECKS)} 项检查｜SMOKE: {'PASS' if ok_all else 'FAIL'}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
