"""内容原文、分块与汇报投递记录的管理页面回归测试。"""
from __future__ import annotations

import hashlib
import html
import os
import re
import socket
import sys
import tempfile
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bubblepost_pet.admin import AdminServer  # noqa: E402
from bubblepost_pet.brain import Brain  # noqa: E402
from bubblepost_pet.config import Config  # noqa: E402
from bubblepost_pet.content import ContentChunk  # noqa: E402
from bubblepost_pet.life import Pet  # noqa: E402
from bubblepost_pet.store import Store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, note: str = "") -> None:
    CHECKS.append((name, bool(ok), note))


def main() -> int:
    cfg = Config()
    cfg.db_path = os.path.join(tempfile.mkdtemp(prefix="bubblepost-content-admin-"), "admin.db")
    cfg.api_key = ""
    cfg.go_usage_probe = False
    cfg.admin_enabled = True
    cfg.admin_host = "127.0.0.1"
    cfg.admin_token = "content-admin-test"
    sock = socket.socket(); sock.bind(("127.0.0.1", 0)); cfg.admin_port = sock.getsockname()[1]; sock.close()
    store = Store(cfg.db_path)

    async def send(_text: str) -> None:
        return None

    pet = Pet(cfg, store, Brain(cfg), send)
    db = pet.content.db
    item, _ = db.enqueue("https://example.com/editable", "private:A", "user", "web", "原始问题")
    claimed = db.claim_item()
    original_text = "原始正文第一段。\n\n原始正文第二段，包含旧结论。"
    db.save_fetched(
        int(item["id"]), platform="web", title="原始标题", author="原始作者", text=original_text,
        content_kind="subtitle", content_hash=hashlib.sha256(original_text.encode()).hexdigest(),
        chunks=[ContentChunk(0, "原始正文第一段。", 1000, 3000), ContentChunk(1, "原始正文第二段，包含旧结论。", 3000, 8000)],
        expected_generation=int(claimed["generation"]),
    )
    db.mark_ready(int(item["id"]), "原始摘要", "原始感想", ["原始主题"], int(claimed["generation"]))
    db.create_share_report(int(item["id"]), "原始汇报文案")
    report_id = int(store.db.execute("SELECT id FROM content_report ORDER BY id DESC LIMIT 1").fetchone()["id"])
    AdminServer(cfg, store, pet).start()
    time.sleep(0.2)
    base = f"http://127.0.0.1:{cfg.admin_port}"
    token = urllib.parse.urlencode({"token": cfg.admin_token})

    def get(path: str) -> str:
        with urllib.request.urlopen(base + path, timeout=5) as resp:
            return resp.read().decode("utf-8")

    def post(path: str, values: dict) -> str:
        req = urllib.request.Request(
            base + path, data=urllib.parse.urlencode(values, doseq=True).encode("utf-8"), method="POST"
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.read().decode("utf-8")

    item_id = int(item["id"])
    page = get(f"/content?{token}")
    preview_csrf = re.search(r'action="/content/preview[^"]*"[^>]*>\s*'
                             r'<input type="hidden" name="csrf" value="([^"]+)"', page)[1]
    def preview(conv, csrf):
        values = urllib.parse.urlencode({"conv": conv, "question": "原始标题第一段", "csrf": csrf})
        req = urllib.request.Request(f"{base}/content/preview?{token}", data=values.encode(), headers={"Origin": base})
        with urllib.request.urlopen(req, timeout=5) as response:
            check("预览使用 no-store", response.headers.get("Cache-Control") == "no-store")
            return response.read().decode()

    visible = preview("private:A", preview_csrf)
    check("预览显示本会话分块与出处", "原始正文第一段" in visible and "原文分块 1" in visible)
    check("另一会话的预览没有原文", "原始正文第一段" not in preview("group:B", preview_csrf))
    try:
        preview("private:A", "invalid")
    except urllib.error.HTTPError as exc:
        check("预览拒绝无效表单凭据", exc.code == 403)
    else:
        check("预览拒绝无效表单凭据", False)
    check("列表具有内容查看编辑入口", f"/content/item/view?id={item_id}" in page
          and f"/content/item/edit?id={item_id}" in page)
    check("列表具有汇报查看编辑入口", f"/content/report/view?id={report_id}" in page
          and f"/content/report/edit?id={report_id}" in page)
    check("链接按钮继承完整基础类", "class='btn btn-outline btn-sm' href='/content/item/edit" in page)
    check("删除按钮使用独立危险态", "btn-danger-ghost" in page)
    check("列表说明汇报不是阅读资料", "不是 Agent 的阅读资料" in page)

    page = get(f"/content/item/view?id={item_id}&{token}")
    check("详情展示完整原文", "原始正文第二段，包含旧结论" in page)
    check("详情展示分块与时间", "分块 2" in page and "0:03–0:08" in page)
    check("详情展示摘要与感想", "原始摘要" in page and "原始感想" in page)
    check("详情页使用分组操作工具条", "content-detail-toolbar" in page
          and "class=\"btn btn-outline btn-sm\" href=\"/content?" in page)
    page = get(f"/content/item/edit?id={item_id}&{token}")
    check("编辑页包含全部内容字段", all(x in page for x in ("name=\"title\"", "name=\"summary\"", "name=\"reflection\"", "name=\"text\"")))

    new_text = "修正后的正文第一段。\n\n修正后的正文第二段，包含新的结论。"
    values = {
        "id": str(item_id), "title": "<script>alert(1)</script>", "author": "修正作者",
        "summary": "修正摘要", "reflection": "修正感想", "topics": "修正, 阅读", "text": new_text,
    }
    page = post(f"/content/item/save?{token}", values)
    updated = db.get(item_id)
    check("编辑保存标题摘要感想", updated["author"] == "修正作者" and updated["summary"] == "修正摘要"
          and updated["reflection"] == "修正感想")
    check("编辑保存转义防XSS", "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page)
    check("正文修改重新计算指纹", updated["content_hash"] == hashlib.sha256(new_text.encode()).hexdigest())
    chunks = db.chunks(item_id)
    check("正文修改重新分块并清零时间", len(chunks) == 1 and chunks[0]["start_ms"] == 0 and chunks[0]["end_ms"] == 0)
    context = pet.content.context_for_message("这个内容的新结论是什么？", "private:A")
    check("后续追问使用修正正文", "新的结论" in context and "旧结论" not in context)

    # 只改摘要时不得重建分块或丢失既有字幕时间。
    store.db.execute("UPDATE content_chunk SET start_ms=1234,end_ms=5678 WHERE item_id=?", (item_id,))
    store.db.commit()
    values.update({"title": "修正后标题", "summary": "只修改摘要", "text": new_text})
    post(f"/content/item/save?{token}", values)
    chunk = db.chunks(item_id)[0]
    check("只改摘要保留原分块时间", int(chunk["start_ms"]) == 1234 and int(chunk["end_ms"]) == 5678)
    check("只改摘要正文保持", db.get(item_id)["text"] == new_text)

    page = get(f"/content/report/view?id={report_id}&{token}")
    check("汇报详情包含文案与关联内容", "原始汇报文案" in page and f"/content/item/view?id={item_id}" in page)
    check("汇报详情解释非阅读资料", "不是 Agent 的阅读资料" in page)
    report_marker = "投递副本专用标记-不进入阅读"
    page = post(f"/content/report/save?{token}", {"id": str(report_id), "text": report_marker})
    report = db.get_report(report_id)
    check("汇报文案编辑保存", report["text"] == report_marker and "投递状态未改变" in page)
    check("汇报编辑不改变投递状态", report["status"] == "pending" and int(report["attempts"]) == 0)
    context = pet.content.context_for_message("这条内容讲了什么？", "private:A")
    check("Agent不读取汇报文案", report_marker not in context and "新的结论" in context)

    # sending 表示可能已对端送达，禁止并发编辑和删除。
    store.db.execute("UPDATE content_report SET status='sending' WHERE id=?", (report_id,))
    store.db.commit()
    page = post(f"/content/report/save?{token}", {"id": str(report_id), "text": "并发覆盖"})
    check("投递中禁止编辑", "正在投递" in page and db.get_report(report_id)["text"] == report_marker)
    post(f"/content/report/delete?{token}", {"id": str(report_id)})
    check("投递中禁止删除", db.get_report(report_id) is not None)
    store.db.execute("UPDATE content_report SET status='pending' WHERE id=?", (report_id,))
    store.db.commit()
    post(f"/content/report/delete?{token}", {"id": str(report_id)})
    check("删除汇报不影响原内容", db.get_report(report_id) is None and db.get(item_id) is not None)

    def selections(page):
        return re.findall(r'type="checkbox" form="content-selection" name="selected" value="([^"]+)"', page)

    single = selections(get(f"/content?{token}"))[0]
    refused = post(f"/content/item/delete?{token}", {"id": str(item_id)})
    check("单删必须带勾选时的版本", db.get(item_id) is not None and "请先勾选" in refused)
    post(f"/content/item/delete?{token}", {"selected": single})
    check("删除内容清理正文与绑定", db.get(item_id) is None and db.chunks(item_id) == []
          and store.db.execute("SELECT 1 FROM content_binding WHERE item_id=?", (item_id,)).fetchone() is None)
    check("删除后不再进入追问上下文", "新的结论" not in pet.content.context_for_message("这条内容讲了什么？", "private:A"))

    start = time.mktime(time.strptime("2024-02-29", "%Y-%m-%d"))
    next_day = time.mktime(time.strptime("2024-03-01", "%Y-%m-%d"))
    early = []
    for n, stamp in enumerate([start, start + 123, next_day - 0.1, next_day, start - 0.1]):
        row, _ = db.enqueue(f"https://example.com/dated/{n}", "group:A")
        early.append(row["id"])
        db.enqueue(row["canonical_url"], "private:B")
        with store.db:
            store.db.execute("UPDATE content_item SET created_at=?,status='ready',title=? WHERE id=?",
                             (stamp, f"闰日测试-{n}", row["id"]))
    for n in range(86):
        db.enqueue(f"https://example.com/later/{n}", "group:C")
    query = f"from=2024-02-29&to=2024-02-29&status=ready&{token}"
    day_page = get(f"/content?{query}")
    day_selected = selections(day_page)
    check("穿过80条更新记录找到闰日含小数秒的三条旧内容",
          [int(value.split(":")[0]) for value in day_selected] == list(reversed(early[:3]))
          and "收录 2024-02-29" in day_page and "共 3 条" in day_page)
    check("单端日期筛选", len(selections(get(f"/content?to=2024-02-28&{token}"))) == 1
          and len(selections(get(f"/content?from=2024-03-01&status=ready&{token}"))) == 1)
    detail = html.unescape(get(f"/content/item/view?id={early[0]}&{query}"))
    check("详情返回保留日期和状态", re.search(r'href="/content\?[^"]*from=2024-02-29[^"]*status=ready[^"]*#content-records"', detail))
    check("空区间区别于空库", "没有匹配记录" in get(f"/content?to=2020-01-01&{token}"))
    confirm_page = post(f"/content/item/delete-preview?{query}", {"selected": day_selected[:2]})
    check("仅预览两条且取消保留内容", "确认删除 2 条内容" in confirm_page and "所有会话绑定" in confirm_page
          and "闰日测试-2" in confirm_page and "闰日测试-1" in confirm_page and "闰日测试-0" not in confirm_page
          and len(selections(get(f"/content?{query}"))) == 3)
    for bad in ("from=2024-02-30", "from=2024-03-01&to=2024-02-29"):
        bad_page = get(f"/content?{bad}&{token}")
        post(f"/content/item/delete?{bad}&{token}", {"selected": day_selected[:2]})
        check("日期错误关闭批删并拒绝提交 " + bad, not selections(bad_page)
              and "disabled>删除勾选内容" in bad_page and db.get(early[1]) is not None)
    oversized = [f"{i}:" + "0" * 64 for i in range(1, 32)]
    check("超量整单拒绝", "一次最多删除" in post(f"/content/item/delete?{token}", {"selected": oversized}))
    db.create_share_report(early[1], "单项分享")
    db.create_daily_report("2024-02-29", early[:3], "日报原稿")
    receipt = post(f"/content/item/delete?{query}", {"selected": day_selected[:2] + day_selected[:1]})
    check("仅删除勾选的两条并去重", "已删除 2 条，跳过 0 条" in receipt and len(selections(receipt)) == 1
          and db.get(early[0]) and db.get(early[3]) and db.get(early[4]))
    check("清理多个绑定和单项分享", not store.db.execute(
        "SELECT 1 FROM content_binding WHERE item_id IN (?,?)", early[1:3]).fetchone()
        and not store.db.execute("SELECT 1 FROM content_report WHERE kind='share'").fetchone())
    check("含已删文章的日报原稿一并清除", not db.list_reports())
    duplicate = post(f"/content/item/delete?{query}", {"selected": day_selected[:2]})
    check("重复提交显示实际零删除", "已删除 0 条，跳过 2 条" in duplicate)
    # 86 new items + 3 survivors = 89. Remove all 29 remaining on the last page.
    tail = selections(get(f"/content?page=3&{token}"))
    tail_receipt = post(f"/content/item/delete?page=3&{token}", {"selected": tail})
    check("末页删空回到有效页", len(tail) == 29 and "第 2 / 2 页" in tail_receipt)

    ok_all = True
    for name, ok, note in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {note}")
        ok_all = ok_all and ok
    print(f"\n{len(CHECKS)} 项检查｜SMOKE: {'PASS' if ok_all else 'FAIL'}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
