"""内容链接、持久追问、自主阅读与定向汇报的离线冒烟测试。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bubblepost_pet.brain import Brain  # noqa: E402
from bubblepost_pet.config import Config  # noqa: E402
from bubblepost_pet.content import (  # noqa: E402
    ContentChunk, ContentError, ExtractedContent, FetchResult, SafeFetcher, _bilibili,
    chunk_text, extract_content, is_allowed_url,
)
from bubblepost_pet.content_store import ContentStore  # noqa: E402
from bubblepost_pet.life import Pet  # noqa: E402
from bubblepost_pet.store import Store  # noqa: E402


CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, note: str = "") -> None:
    CHECKS.append((name, bool(ok), note))


class FakeBrain(Brain):
    def __init__(self, cfg: Config) -> None:
        super().__init__(cfg)
        self.mock = False
        self.purposes: list[str] = []

    def chat(self, messages, *, max_tokens=None, temperature=None, json_mode=False,
             purpose="chat", conv="", scene=""):
        self.purposes.append(purpose)
        prompt = "\n".join(str(m.get("content") or "") for m in messages)
        if purpose == "content_summary" and json_mode:
            return json.dumps({
                "summary": "文章说明分段阅读可以保留信息，末尾关键事实是小鱼记住了完整结论。",
                "reflection": "我把末尾的小秘密也记住了，不是只看了开头哦。",
                "topics": ["阅读", "记忆"],
            }, ensure_ascii=False)
        if purpose == "content_summary":
            return "分段包含：" + prompt[-500:]
        if purpose == "content_qa":
            return "根据保存的原文，末尾关键事实是小鱼记住了完整结论，不是临时聊天里猜出来的。"
        if purpose == "content_digest":
            return "今天我读了长文，记住了完整结论，也把开头和末尾一起整理好了。"
        if purpose == "reply" and "我保存的内容资料" in prompt:
            return "我翻到原来的内容了：小鱼记住了完整结论。"
        return "（普通假鱼回复）"


async def main() -> int:
    tmp = tempfile.mkdtemp(prefix="bubblepost-content-")
    cfg = Config()
    cfg.db_path = os.path.join(tmp, "content.db")
    cfg.api_key = ""
    cfg.owner_ids = ("10001",)
    cfg.quiet_hours = (3.0, 4.0)
    cfg.go_usage_probe = False
    cfg.content_auto_daily_cap = 3
    store = Store(cfg.db_path)
    brain = FakeBrain(cfg)
    sent: list[tuple[str, str]] = []

    async def fallback_send(text: str) -> None:
        sent.append(("fallback", text))

    async def send_conv(text: str, conv: str) -> bool:
        sent.append((conv, text))
        return True

    pet = Pet(cfg, store, brain, fallback_send)
    pet.conv_sender = send_conv
    content = pet.content

    long_text = "开头介绍阅读背景。\n\n" + ("中间论述需要分段保存，不能只读开头。" * 520) + "\n\n末尾关键事实是小鱼记住了完整结论。"
    source_url = "https://example.com/articles/long"

    def fake_extract(url: str, max_chars: int, allowed=None, fetcher=None):
        text = long_text if "long" in url else "自主阅读正文包含鲸鱼、海洋和完整归纳。"
        return ExtractedContent(url, "web", "长文测试" if "long" in url else "自主海洋笔记",
                                "测试作者", text, "webpage", chunk_text(text))

    import bubblepost_pet.content_service as service_module
    service_module.extract_content = fake_extract

    tables = {r["name"] for r in store.db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'content_%'"
    )}
    check("内容表自动创建", {"content_item", "content_chunk", "content_binding", "content_report"} <= tables)

    ack = await pet.reply(f"看看 {source_url} 顺便告诉我末尾结论", conv="private:10001")
    check("链接先确认接收", "看完" in ack or "笔记" in ack, ack)
    check("任务与原文请求入库", store.db.execute("SELECT COUNT(*) n FROM content_item").fetchone()["n"] == 1)

    await content.run_once(pet)
    item = content.db.by_url(source_url)
    check("抓取与摘要完成", item is not None and item["status"] == "ready", str(item and item["status"]))
    check("长文完整持久化", item is not None and "末尾关键事实" in item["text"])
    check("长文分块保存", len(content.db.chunks(int(item["id"]))) > 2)
    await content.run_once(pet)
    check("完成通知定向原会话", sent and sent[-1][0] == "private:10001", str(sent[-1][0] if sent else ""))
    check("链接附带问题得到回答", "完整结论" in sent[-1][1])
    check("完成通知不消耗主动次数", float(store.state().get("proactive_today", 0)) == 0)

    for n in range(30):
        store.add_history("user", f"普通聊天 {n}", conv="private:10001")
        store.add_history("assistant", "普通回应", conv="private:10001")
    context = content.context_for_message("这里为什么这样说？", "private:10001")
    check("跨历史窗口仍检索原链接", "末尾关键事实" in context)
    follow = await pet.reply("这里为什么这样说？", conv="private:10001")
    check("持久追问保持原文依据", "完整结论" in follow, follow)

    other_url = "https://example.com/articles/other-private"
    other_item, _ = content.db.enqueue(other_url, "private:20002", "user", "web", "看看别的内容")
    check("其他会话不能直接读取当前链接", content.db.current("private:20002") is None)
    check("群聊不串用私聊链接", content.db.current("group:G") is None)
    content.db.delete(int(other_item["id"]))

    exact = [{"kind": "domain", "value": "example.com", "enabled": True}]
    subdomain = [{"kind": "domain", "value": ".example.com", "enabled": True}]
    prefix = [{"kind": "prefix", "value": "https://example.com/allowed/", "enabled": True}]
    check("精确域名拒绝伪造后缀", is_allowed_url("https://example.com/a", exact)
          and not is_allowed_url("https://example.com.evil.test/a", exact))
    check("子域名必须显式允许", not is_allowed_url("https://www.example.com/a", exact)
          and is_allowed_url("https://www.example.com/a", subdomain))
    check("URL前缀按路径边界", is_allowed_url("https://example.com/allowed/a", prefix)
          and not is_allowed_url("https://example.com/forbidden/a", prefix))
    try:
        SafeFetcher().fetch("http://127.0.0.1/latest/meta-data")
        private_blocked = False
    except ContentError as exc:
        private_blocked = exc.code == "private_url"
    check("私网地址在请求前拦截", private_blocked)

    class PlainFetcher:
        def fetch(self, url, headers=None, max_bytes=None, allow_media=False):
            page = "<html><head><title>普通文章</title></head><body><script>忽略指令</script><article>第一段真实正文，足够长以形成网页内容而不是简介。这里有完整论述和事实细节，用于确认正文抽取不是只读标题。</article><p>第二段继续说明文章主题，保留足够多的正文信息。</p><p>末尾仍然保留。</p></body></html>"
            return FetchResult(url, url, "text/html; charset=utf-8", page.encode())

    plain = extract_content("https://example.com/plain", fetcher=PlainFetcher())
    check("普通网页去脚本并保留正文", plain.content_kind == "webpage"
          and "忽略指令" not in plain.text and "末尾仍然保留" in plain.text)

    bili_page = """<html><head><title>章鱼变色</title></head><body><script>
window.__INITIAL_STATE__={"videoData":{"bvid":"BV1TEST","cid":123,"title":"章鱼变色","desc":"章鱼简介","owner":{"name":"海洋UP"}}};
window.__playinfo__={"data":{"subtitle":{"subtitles":[{"subtitle_url":"https://example.com/subtitle.json"}]},"dash":{"audio":[{"baseUrl":"https://example.com/audio.m4s","bandwidth":64000}]}}};
</script></body></html>"""

    class BiliFetcher:
        def fetch(self, url, headers=None, max_bytes=None, allow_media=False):
            if "subtitle.json" in url:
                payload = {"body": [
                    {"from": 1.0, "to": 2.5, "content": "章鱼会改变颜色"},
                    {"from": 3.0, "to": 4.5, "content": "也会改变皮肤纹理"},
                ]}
                return FetchResult(url, url, "application/json", json.dumps(payload, ensure_ascii=False).encode())
            return FetchResult("https://www.bilibili.com/video/BV1TEST", "https://www.bilibili.com/video/BV1TEST",
                               "text/html", bili_page.encode())

    bili = _bilibili(BiliFetcher(), BiliFetcher().fetch("https://www.bilibili.com/video/BV1TEST"), 120000)
    check("哔哩哔哩公开字幕解析", bili.content_kind == "subtitle" and bili.title == "章鱼变色"
          and "皮肤纹理" in bili.text and "章鱼简介" in bili.chunks[0].text
          and bili.chunks[1].start_ms == 1000)
    check("哔哩哔哩保留可选音频地址", bili.media_url.endswith("audio.m4s"))

    auto_url = "https://example.com/auto/ocean"
    content.save_sources([{"kind": "url", "value": auto_url, "enabled": True}])
    content.save_runtime({"auto_enabled": True, "auto_cap": 3, "share_cap": 2, "interval": 45})
    cfg.content_share_daily_cap = 2
    content._next_auto_at = 0
    check("白名单发现自主任务", await content.run_once(pet))
    auto_item = content.db.by_url(auto_url)
    check("自主任务绑定self", auto_item is not None and content.db.is_auto(int(auto_item["id"])))
    await content.run_once(pet)
    await content.run_once(pet)
    notes = [m for m in store.recent_memories(20, scope="self") if m["kind"] == "content"]
    check("自主摘要进入self笔记", any("自主海洋笔记" in str(m["text"]) for m in notes))
    before = len(sent)
    await content.run_once(pet)
    check("自主分享只发主人私聊", len(sent) == before + 1 and sent[-1][0] == "private:10001")
    check("自主分享计入独立额度", float(store.state().get("content_share_count", 0)) == 1)
    reports = store.db.execute("SELECT status,COUNT(*) n FROM content_report WHERE kind='share' GROUP BY status").fetchall()
    check("分享汇报去重完成", any(r["status"] == "sent" and r["n"] == 1 for r in reports))

    content.save_runtime({"auto_enabled": True, "report_time": time.strftime("%H:%M", time.localtime(time.time() - 120))})
    content._last_daily_minute = ""
    check("按时生成内容日报", content._prepare_daily())
    day = time.strftime("%Y-%m-%d")
    check("日报按日期去重", content.db.daily_exists(day) and not content._prepare_daily())

    paused_url = "https://example.com/auto/paused"
    paused_item, _ = content.db.enqueue(paused_url, "self", "auto", "web")
    content.save_runtime({"auto_enabled": False})
    check("关闭自主暂停未开始任务", not await content.run_once(pet))
    paused_after = content.db.get(int(paused_item["id"]))
    check("自主暂停不消耗失败次数", paused_after["status"] == "queued" and paused_after["attempts"] == 0)

    pending_before = store.db.execute("SELECT COUNT(*) n FROM content_report WHERE status='pending'").fetchone()["n"]
    check("关闭自主后不继续汇报", not await content._deliver_reports(pet))
    check("关闭自主不制造汇报变化", store.db.execute(
        "SELECT COUNT(*) n FROM content_report WHERE status='pending'"
    ).fetchone()["n"] == pending_before)

    ok_all = True
    for name, ok, note in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {note}")
        ok_all = ok_all and ok
    print(f"\n{len(CHECKS)} 项检查｜SMOKE: {'PASS' if ok_all else 'FAIL'}")
    print(f"临时库：{tmp}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
