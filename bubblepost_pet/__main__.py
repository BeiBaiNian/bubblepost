"""入口：python -m bubblepost_pet [--selftest|--ask 文案|--play|--diary|--state]

后台常驻：python -m bubblepost_pet            （按 .env 里的 ADAPTER 走）
离线自检：python -m bubblepost_pet --selftest  （不需要 API Key）
"""
from __future__ import annotations

import argparse
import asyncio
import faulthandler
import json
import os
import signal
import sqlite3
import shutil
import sys
import tempfile
import time
from pathlib import Path

from . import PROJECT_NAME, __version__
from .adapters import build_adapter
from .brain import OFFLINE_REPLIES, Brain, _format_ts, build_reply_messages, clean_reply
from .config import Config
from .life import Pet
from .legacy_audit import (LegacyReviewRequired, archived_record, archived_records, audit_legacy_db,
                           classify_archived, prepare_legacy_copy)
from .quota import Quota
from .report import memory_text, quota_text, stats_text
from .store import STAGE_NAMES, Store


def _fix_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _enable_stack_dump_signal() -> bool:
    """在 Linux 容器中按 SIGUSR1 输出 Python 线程栈，不包含局部变量。"""
    sig = getattr(signal, "SIGUSR1", None)
    if sig is None:
        return False
    try:
        faulthandler.register(sig, file=sys.stderr, all_threads=True, chain=False)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"[bubblepost-pet] 线程栈信号不可用（{type(exc).__name__}）", flush=True)
        return False
    print("[bubblepost-pet] Python 线程栈诊断已启用（SIGUSR1）", flush=True)
    return True


def _make(cfg: Config, db: str | None = None) -> tuple[Store, Brain, Pet, list[str]]:
    options = dict(isolation=cfg.memory_isolation, legacy_recall=cfg.legacy_memory_recall,
                   history_keep=cfg.history_keep)
    if db is not None or cfg.storage_backend == "sqlite":
        store = Store(db or cfg.db_path, **options)
    elif cfg.storage_backend in ("pg", "postgres", "postgresql"):
        from .pg_store import PgStore
        store = PgStore(cfg.pg_dsn, cfg.pg_keyring_file, ca_file=cfg.pg_ca_file, **options)
    else:
        raise ValueError("未知 BP_STORAGE_BACKEND，请使用 postgres 或 sqlite")
    brain = Brain(cfg)
    outbox: list[str] = []

    async def send(text: str) -> None:
        outbox.append(text)

    pet = Pet(cfg, store, brain, send)
    return store, brain, pet, outbox


# --------------------------------------------------------------------------
async def selftest() -> int:
    tmpdir = tempfile.mkdtemp(prefix="bubblepost-pet-")
    cfg = Config()
    cfg.api_key = ""
    cfg.db_path = os.path.join(tmpdir, "selftest.db")
    cfg.quiet_hours = (3.0, 4.0)
    cfg.model = "glm-5.3-flash"
    cfg.go_usage_probe = False
    cfg.go_monthly_limit = 0.0
    cfg.memory_isolation = True
    cfg.legacy_memory_recall = False
    store, brain, pet, outbox = _make(cfg, cfg.db_path)
    async def deliver_fixture(text: str, conv: str) -> bool:
        outbox.append(text)
        return True
    pet.conv_sender = deliver_fixture
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, note: str = "") -> None:
        checks.append((name, ok, note))

    # 1. 状态衰减
    store.set_state({"last_tick": time.time() - 7200, "hunger": 80})
    pet.stick()
    st = store.state()
    check("tick 衰减", float(st["hunger"]) < 80, f"hunger={float(st['hunger']):.1f}")

    # 2. 对话
    disconnected = await pet.reply("听得到吗", conv="private:offline")
    check("未配 Key 时提示小脑袋未接通", disconnected in OFFLINE_REPLIES)
    check("连接提示不进历史和记忆", not store.history_count("private:offline")
          and not store.recall("", 4, conv="private:offline"))

    # 后面的检查需要一次成功的模型回复，用本地响应验证入库和隔离。
    def fixture_response(payload, target):
        assert payload["model"] == target.model
        content = '{"action":"idle","text":"","thought":"歇一会儿"}' if "response_format" in payload else "我在数泡泡呢。"
        return {"choices": [{"message": {"content": content}}]}

    brain._post = fixture_response
    brain.mock = False
    reply = await pet.reply("在吗，今天过得怎么样", conv="private:1")
    check("回复非空", bool(reply.strip()), reply[:40])

    # 3. 群聊 / 私聊记忆隔离
    await pet.reply("私聊暗号 alphamark", scene="private", conv="private:1")
    await pet.reply("群聊暗号 betamark", scene="group", conv="group:2")
    private_hits = store.recall("alphamark", 10, conv="private:1")
    group_hits = store.recall("betamark", 10, conv="group:2")
    leak_to_group = store.recall("alphamark", 10, conv="group:2")
    leak_to_private = store.recall("betamark", 10, conv="private:1")
    check("私聊能召回自己的话", any("alphamark" in m for m in private_hits))
    check("群里能召回群里的话", any("betamark" in m for m in group_hits))
    check("私聊内容不漏到群里", not any("alphamark" in m for m in leak_to_group))
    check("群内容不漏到私聊", not any("betamark" in m for m in leak_to_private))

    hist_group = " ".join(h["content"] for h in store.history(20, "group:2"))
    hist_private = " ".join(h["content"] for h in store.history(20, "private:1"))
    check("历史不串台", "alphamark" not in hist_group and "betamark" not in hist_private)

    # 3.1 历史与记忆保留时间，完成声明排在旧计划之后
    old_ts = time.time() - 86400
    done_ts = time.time() - 3600
    store.add_history("user", "明天记得写周报", conv="private:time", ts=old_ts)
    store.add_history("user", "周报已经完成了", conv="private:time", ts=done_ts)
    timed_history = store.history(2, "private:time")
    check("历史保留原始时间", len(timed_history) == 2
          and abs(float(timed_history[0]["ts"]) - old_ts) < 0.001
          and abs(float(timed_history[1]["ts"]) - done_ts) < 0.001)
    store.db.executemany(
        "INSERT INTO memory(ts, kind, text, weight, scope, conv) VALUES(?,?,?,?,?,?)",
        [
            (old_ts, "chat", "周报待办：明天写周报", 0.9, "private", "private:time"),
            (done_ts, "chat", "周报状态：已经完成", 0.9, "private", "private:time"),
        ],
    )
    store.db.commit()
    timed_memories = store.recall_timed("周报", 6, conv="private:time")
    check("记忆按时间先后进入提示词", len(timed_memories) == 2
          and "待办" in timed_memories[0][1] and "完成" in timed_memories[1][1])
    memory_prompts = [f"[{_format_ts(ts)}] {text}" for ts, text in timed_memories]
    timed_messages = build_reply_messages(
        cfg, store.state(), memory_prompts, timed_history,
        "我今天还要写周报吗", "private", message_ts=done_ts + 3600,
    )
    system_prompt = timed_messages[0]["content"]
    history_prompt = "\n".join(str(m["content"]) for m in timed_messages[1:])
    check("提示词含完整日期与时区", "星期" in system_prompt
          and "时间与事项状态规则" in system_prompt
          and _format_ts(old_ts) in history_prompt
          and _format_ts(done_ts + 3600) in history_prompt)
    check("最新明确状态优先规则", "已经明确完成或取消的事项不得继续当成待办" in system_prompt)

    store.add_memory("chat", "legacymark 老数据", 1.0, conv="legacy")
    legacy_hits = store.recall("legacymark", 10, conv="private:1")
    check("老记忆默认不召回", not any("legacymark" in m for m in legacy_hits))

    # 4. 自己玩
    xp0 = float(store.state()["xp"])
    line = await pet.play(announce=True, conv="private:1")
    check("自己玩产出", bool(line.strip()), line[:40])
    check("自己玩涨经验", float(store.state()["xp"]) > xp0)
    check("主动消息入队", len(outbox) >= 1, f"{len(outbox)} 条")

    # 5. 日记
    diary = await pet.write_diary(conv="private:1")
    check("日记产出", bool(diary.strip()), diary[:40])

    # 6. 决策
    d = await pet.think_and_act()
    check("决策动作合法", d["action"] in ("talk", "play", "diary", "sleep", "idle"), d["action"])

    # 7. 升级
    store.set_state({"xp": 1300.0})
    pet._apply(xp=0)
    check("阶段升级", int(store.state()["stage"]) == 4,
          STAGE_NAMES[int(store.state()["stage"])])

    # 8. 静默时段
    cfg2 = Config()
    cfg2.quiet_hours = (0.0, 24.0)
    pet.cfg = cfg2
    check("静默时段识别", pet.in_quiet_hours())
    pet.cfg = cfg

    # 9. usage 解析 + 入库
    fake = {
        "model": "glm-5.3-flash",
        "choices": [{"message": {"content": "ok"}}],
        "usage": {
            "prompt_tokens": 1200, "completion_tokens": 300, "total_tokens": 9500,
            "cost": 0.0,
            "opencode": {
                "billing_source": "go", "allowance": 0.00412,
                "tokens": {"input": 1200, "output": 300, "reasoning": 0, "cache_read": 8000},
            },
        },
    }
    u = Brain.extract_usage(fake, cfg.model)
    check("usage 解析", abs(u.get("allowance", 0) - 0.00412) < 1e-9
          and u.get("cached_tokens") == 8000 and u.get("billing_source") == "go",
          f"allowance={u.get('allowance')} cached={u.get('cached_tokens')}")
    brain._emit_usage(u, {"purpose": "reply", "conv": "private:1", "scene": "private"})
    summ = store.usage_summary(0)
    check("token 入库", summ["calls"] >= 1 and abs(summ["allowance"] - 0.00412) < 1e-9,
          f"calls={summ['calls']} allowance={summ['allowance']:.5f}")

    # 10. 额度窗口
    q = Quota(cfg, store)
    rep = q.report(allow_remote=False)
    w = rep["windows"]
    check("额度上限", abs(w["5h"]["limit"] - 12) < 0.01
          and abs(w["week"]["limit"] - 30) < 0.01
          and abs(w["month"]["limit"] - 60) < 0.01,
          f"5h=${w['5h']['limit']:.2f} week=${w['week']['limit']:.2f} month=${w['month']['limit']:.2f}")
    check("额度已用", w["5h"]["used"] > 0 and w["5h"]["remaining"] < w["5h"]["limit"],
          f"used=${w['5h']['used']:.5f} remaining=${w['5h']['remaining']:.5f}")

    # 11. 统计渲染
    text = stats_text(store, cfg)
    check("统计渲染", "今天" in text and "tokens" in text and "额度" in text,
          f"{len(text)} 字符")

    # 12. 快捷指令：喂食 + 查数值
    store.set_state({"hunger": 50.0})
    r = pet.try_quick_command("加餐加餐", conv="private:1")
    check("加餐 +10", r is not None and abs(float(store.state()["hunger"]) - 60) < 0.01
          and "+10" in r, f"hunger={float(store.state()['hunger']):.0f}")
    store.set_state({"hunger": 50.0})
    r = pet.try_quick_command("吃饭吃饭", conv="private:1")
    check("吃饭 +10", r is not None and abs(float(store.state()["hunger"]) - 60) < 0.01,
          f"hunger={float(store.state()['hunger']):.0f}")
    r = pet.try_quick_command("吃大白饭", conv="private:1")
    check("大白饭 +100", r is not None and abs(float(store.state()["hunger"]) - 100) < 0.01
          and "+100" in r, f"hunger={float(store.state()['hunger']):.0f}")
    store.set_state({"hunger": 99.0})
    pet.try_quick_command("吃大白饭", conv="private:1")
    check("喂食封顶 100", float(store.state()["hunger"]) <= 100.0,
          f"hunger={float(store.state()['hunger']):.0f}")
    r = pet.try_quick_command("显示饥饿度", conv="private:1")
    check("查饥饿", r is not None and "饥饿" in r and "100" in r, (r or "")[:28])
    r = pet.try_quick_command("显示数值系统", conv="private:1")
    check("查全量数值", r is not None and all(
        k in r for k in ("亲密", "心情", "经验", "精力", "饥饿")), (r or "")[:28])
    check("普通聊天不拦截",
          pet.try_quick_command("今天吃什么好呢", conv="private:1") is None)

    # 13. 精力指令 + 速率配置
    store.set_state({"energy": 40.0})
    r = pet.try_quick_command("充充电", conv="private:1")
    check("充电 +10", r is not None and abs(float(store.state()["energy"]) - 50) < 0.01
          and "+10" in r, f"energy={float(store.state()['energy']):.0f}")
    store.set_state({"energy": 20.0})
    r = pet.try_quick_command("睡一大觉", conv="private:1")
    check("睡一大觉 +70", r is not None and abs(float(store.state()["energy"]) - 90) < 0.01
          and "+70" in r, f"energy={float(store.state()['energy']):.0f}")
    store.set_state({"energy": 95.0})
    pet.try_quick_command("睡一大觉", conv="private:1")
    check("精力封顶 100", float(store.state()["energy"]) <= 100.0,
          f"energy={float(store.state()['energy']):.0f}")
    qh_bak = pet.cfg.quiet_hours
    pet.cfg.quiet_hours = (0.0, 0.0)  # 恒醒，测醒着时的消耗速率
    store.set_state({"last_tick": time.time() - 7200, "energy": 80.0})
    pet.stick()
    e = float(store.state()["energy"])
    check("精力按配置消耗", abs(e - (80 - cfg.energy_drain_per_min * 120)) < 0.6,
          f"energy={e:.1f}（{cfg.energy_drain_per_min}/min）")
    pet.cfg.quiet_hours = qh_bak

    # 14. 图片/视频消息解析（OneBot 段 / CQ 码）
    from .adapters import OneBotAdapter
    ob = OneBotAdapter(cfg)
    ob.self_id = "999888"
    t, at, imgs, vids, rid = ob._parse([
        {"type": "image", "data": {"url": "http://x/1.jpg"}},
        {"type": "text", "data": {"text": " 看这个 "}},
    ])
    check("图片段解析", imgs == ["http://x/1.jpg"] and "看这个" in t,
          f"{len(imgs)} 张 {t!r}")
    t2, _, imgs2, _, rid2 = ob._parse("[CQ:image,file=a.jpg,url=http://x/2.jpg]好看吗")
    check("CQ码图片解析", imgs2 == ["http://x/2.jpg"] and "好看吗" in t2
          and "CQ:image" not in t2, f"{len(imgs2)} 张 {t2!r}")
    t3, _, imgs3, vids3, _ = ob._parse([{"type": "text", "data": {"text": "没图"}}])
    check("无图消息", imgs3 == [] and vids3 == [] and t3 == "没图")
    t4, _, _, vids4, _ = ob._parse([{"type": "video", "data": {"url": "http://x/v.mp4"}}])
    check("视频段解析", vids4 == ["http://x/v.mp4"] and t4 == "")
    # 回复/引用消息：图在引用段里，_parse 要给出 reply_id，顶层图仍为空
    t5, _, imgs5, _, rid5 = ob._parse([
        {"type": "reply", "data": {"id": "778899"}},
        {"type": "text", "data": {"text": "评价一下这个穿搭"}},
    ])
    check("引用段识别", rid5 == "778899" and imgs5 == [] and "评价" in t5,
          f"reply_id={rid5!r} 图x{len(imgs5)}")
    t6, _, imgs6, _, rid6 = ob._parse("[CQ:reply,id=778899]好看吗")
    check("CQ码引用识别", rid6 == "778899" and "CQ:reply" not in t6 and "好看吗" in t6,
          f"reply_id={rid6!r} {t6!r}")
    r = await pet.reply("看这个", conv="private:1", image_urls=["http://127.0.0.1:1/none.jpg"])
    check("坏图不崩", bool(r.strip()), r[:24])

    # 15. 链接阅读 / 窄格式额度
    from .life import _extract_urls
    urls = _extract_urls("看这个 https://b23.tv/abc 好耶 https://x.com/y")
    check("链接提取", urls == ["https://b23.tv/abc", "https://x.com/y"], str(urls))
    qt = quota_text(pet.quota.report(allow_remote=False))
    check("额度窄格式", "5小时：" in qt and "本周" in qt and "剩" in qt and "🐟" in qt,
          f"{len(qt)} 字符")

    # 15. 微笑过滤 / 表情包收藏 / 管理面板
    check("微笑表情过滤", "[face:0]" not in clean_reply("哼[face:0]你好[face:14]"))

    cfg.sticker_dir = os.path.join(tmpdir, "stickers")
    name = pet._next_sticker_name("爸爸")
    check("收藏命名", name == "01-收藏的爸爸.png", name)
    os.makedirs(cfg.sticker_dir, exist_ok=True)
    with open(os.path.join(cfg.sticker_dir, name), "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
    check("收藏入册", any("01-收藏的爸爸" in p for p in pet.sticker_files()))
    check("命名序号递增", pet._next_sticker_name("妈妈") == "02-收藏的妈妈.png")

    import socket as _socket
    import urllib.error as _uerr
    import urllib.request as _url
    s = _socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    cfg.admin_enabled = True
    cfg.admin_host = "127.0.0.1"
    cfg.admin_port = port
    cfg.admin_token = "t123"
    from .admin import AdminServer, _process_memory
    process_memory = _process_memory()
    check("进程内存可读取", process_memory["rss_bytes"] > 0
          and process_memory["total_bytes"] > 0 and process_memory["percent"] > 0,
          f"rss={process_memory['rss_bytes'] / 1024 / 1024:.1f}MiB "
          f"pct={process_memory['percent']:.3f}%")
    AdminServer(cfg, store, pet).start()
    time.sleep(0.3)
    try:
        _url.urlopen(f"http://127.0.0.1:{port}/", timeout=5)
        ok403 = False
    except _uerr.HTTPError as e:
        ok403 = e.code == 403
    check("面板鉴权 403", ok403)
    with _url.urlopen(f"http://127.0.0.1:{port}/?token=t123", timeout=5) as resp:
        body = resp.read().decode("utf-8")
    check("面板首页 200", "记忆分布" in body, f"{len(body)} 字节")
    check("Android 面板应用标记", '<meta name="application-name" content="BubblePost">' in body)
    with _url.urlopen(f"http://127.0.0.1:{port}/settings?token=t123", timeout=5) as resp:
        settings_body = resp.read().decode("utf-8")
    check("移动设置中心", 'id="android-connection-card"' in settings_body
          and "管理功能" in settings_body and "/quota?" in settings_body and "/content?" in settings_body)
    with _url.urlopen(f"http://127.0.0.1:{port}/content?token=t123", timeout=5) as resp:
        content_body = resp.read().decode("utf-8")
    check("内容管理页", "自主阅读设置" in content_body and "允许来源" in content_body
          and "内容记录" in content_body and "汇报记录" in content_body)
    req = _url.Request(f"http://127.0.0.1:{port}/content/source/add?token=t123",
                       data=b"kind=domain&value=example.com", method="POST")
    with _url.urlopen(req, timeout=5) as resp:
        resp.read()
    check("面板添加内容白名单", any(s.get("value") == "example.com" for s in pet.content.sources()))
    req = _url.Request(
        f"http://127.0.0.1:{port}/content/runtime?token=t123",
        data=b"auto_enabled=1&interval=60&auto_cap=5&share_cap=3&report_time=21%3A30", method="POST",
    )
    with _url.urlopen(req, timeout=5) as resp:
        resp.read()
    runtime = pet.content.runtime()
    check("面板保存自主阅读配置", runtime["auto_enabled"] and runtime["interval"] == 60
          and runtime["auto_cap"] == 5 and runtime["share_cap"] == 3 and runtime["report_time"] == "21:30")
    content_item, _ = pet.content.db.enqueue("https://example.com/a", "private:1")
    req = _url.Request(f"http://127.0.0.1:{port}/content/item/retry?token=t123",
                       data=f"id={content_item['id']}".encode(), method="POST")
    with _url.urlopen(req, timeout=5) as resp:
        retry_page = resp.read().decode("utf-8")
    check("面板重试内容任务", content_item["id"] > 0)
    import re
    selection = re.search(rf'name="selected" value="({content_item["id"]}:[0-9a-f]{{64}})"', retry_page)
    if selection:
        selected = ("selected=" + selection[1]).encode()
        req = _url.Request(f"http://127.0.0.1:{port}/content/item/delete-preview?token=t123", data=selected)
        with _url.urlopen(req, timeout=5) as resp:
            preview = resp.read().decode("utf-8")
        check("面板删除前核对勾选项", "确认删除 1 条内容" in preview and pet.content.db.get(content_item["id"]) is not None)
        req = _url.Request(f"http://127.0.0.1:{port}/content/item/delete?token=t123", data=selected)
        with _url.urlopen(req, timeout=5) as resp:
            resp.read()
    check("面板删除内容任务", pet.content.db.get(int(content_item["id"])) is None)
    pet.content.save_runtime({"auto_enabled": False})
    with _url.urlopen(f"http://127.0.0.1:{port}/memory?token=t123", timeout=5) as resp:
        memory_body = resp.read().decode("utf-8")
    check("移动记忆卡片", 'class="memory-table"' in memory_body
          and "/memory/detail?id=" in memory_body and "查看详情" in memory_body)
    memory_id = store.db.execute("SELECT id FROM memory ORDER BY id DESC LIMIT 1").fetchone()["id"]
    with _url.urlopen(f"http://127.0.0.1:{port}/memory/detail?id={memory_id}&token=t123", timeout=5) as resp:
        detail_body = resp.read().decode("utf-8")
    check("记忆详情页", f"记忆详情 #{memory_id}" in detail_body
          and "memory-detail-text" in detail_body and "编辑记忆" in detail_body)
    check("面板展示内存占比", f"{PROJECT_NAME}进程" in body and "内存占比" in body
          and "MiB" in body)
    # 首页只能读本地数据，慢速远端查询属于独立的额度卡片请求。
    from unittest.mock import patch
    demo_usage = {"usage": {key: {"percent": 25} for key in ("rolling", "weekly", "monthly")}}
    with (patch.object(cfg, "api_key", "test"), patch.object(cfg, "go_usage_url", "https://example.invalid"),
          patch.object(pet.quota, "_http_get", return_value=demo_usage) as remote):
        with _url.urlopen(f"http://127.0.0.1:{port}/?token=t123", timeout=5) as resp:
            overview = resp.read().decode()
        check("概览首屏只读本地", remote.call_count == 0 and "data-quota-url" in overview
              and "数据源 本地累计" in overview)
        with _url.urlopen(f"http://127.0.0.1:{port}/quota/summary?token=t123", timeout=5) as resp:
            summary = resp.read().decode()
        check("额度卡片独立更新", remote.call_count == 1 and "官方接口" in summary and "25.0%" in summary)
    # 面板额度页（本地数据源，api_key 为空时自动回退本地）
    with _url.urlopen(f"http://127.0.0.1:{port}/quota?token=t123", timeout=8) as resp:
        qbody = resp.read().decode("utf-8")
    check("面板额度页 200", "OpenCode Go 额度" in qbody and "5小时" in qbody
          and "强制刷新官方数据" in qbody, f"{len(qbody)} 字节")
    with _url.urlopen(f"http://127.0.0.1:{port}/quota?refresh=1&token=t123", timeout=15) as resp:
        qr = resp.read().decode("utf-8")
    check("额度页强制刷新不崩", "剩" in qr and "已用" in qr, f"{len(qr)} 字节")
    qc = pet.try_quick_command("显示额度", conv="private:1")
    check("中文指令查额度", qc is not None and "5小时" in qc and "剩" in qc,
          (qc or "")[:40])
    qc2 = pet.try_quick_command("额度还剩多少", conv="private:1")
    check("中文指令额度口语化", qc2 is not None and "剩" in qc2, (qc2 or "")[:40])
    qc3 = pet.try_quick_command("今天心情如何", conv="private:1")
    check("聊天不误触额度指令", qc3 is None)
    req = _url.Request(f"http://127.0.0.1:{port}/tuning?token=t123",
                       data=b"feed_big=33&rest_big=55", method="POST")
    with _url.urlopen(req, timeout=5) as resp:
        resp.read()
    check("面板调参落库", abs(float(store.state().get("tune_feed_big", 0)) - 33) < 0.01
          and abs(float(store.state().get("tune_rest_big", 0)) - 55) < 0.01)
    store.set_state({"hunger": 50.0})
    r = pet.try_quick_command("吃大白饭", conv="private:1")
    check("指令用面板值", r is not None
          and abs(float(store.state()["hunger"]) - 83) < 0.01 and "+33" in r,
          f"hunger={float(store.state()['hunger']):.0f}")
    store.db.execute("DELETE FROM state WHERE key LIKE 'tune_%'")
    store.db.commit()
    store.set_state({"hunger": 50.0})
    r = pet.try_quick_command("吃大白饭", conv="private:1")
    check("恢复默认后回到 +100", r is not None
          and abs(float(store.state()["hunger"]) - 100) < 0.01 and "+100" in r)

    # 自定义指令：面板配置 → 聊天真正生效；旧格式自动迁移
    import json as _json
    from .life import parse_custom_commands
    legacy = parse_custom_commands([["揉揉肚子", "互动", "亲密度 +5"]])
    check("旧自定义指令迁移", legacy[0]["field"] == "" and legacy[0]["desc"] == "亲密度 +5")
    store.set_state({"hunger": 50.0})
    store.set_state({"custom_commands": _json.dumps([
        {"name": "吃麻辣香锅", "cat": "喂食", "field": "hunger", "value": 20},
        {"name": "跳个舞", "cat": "互动", "field": "", "value": None},
    ], ensure_ascii=False)})
    r = pet.try_quick_command("吃麻辣香锅", conv="private:1")
    check("自定义数值指令生效", r is not None and "饥饿 +20" in r
          and abs(float(store.state()["hunger"]) - 70) < 0.01, (r or "")[:40])
    before_action = (store.memory_count(), store.history_count(), store.db.execute("SELECT COUNT(*) FROM event").fetchone()[0])
    action_reply = await pet.reply("跳个舞", conv="private:1")
    check("纯动作独立回复，不写入记忆、历史或事件", bool(action_reply) and before_action ==
          (store.memory_count(), store.history_count(), store.db.execute("SELECT COUNT(*) FROM event").fetchone()[0]))
    check("自定义指令不误伤相似聊天",
          pet.try_quick_command("我想吃麻辣香锅面", conv="private:1") is None)
    store.set_state({"custom_commands": "[]"})
    # 时间戳只用于理解记忆，不得出现在回复里（提示词约束 + clean_reply 兜底）
    check("回复剥掉时间戳", clean_reply("[2026-11-06T14:18:14+08:00] 我饿了") == "我饿了")
    check("回复时间戳多行剥除",
          clean_reply("[2026-11-06T14:18:14+08:00] 第一句\n[2026-11-06T14:19:00+08:00] 第二句")
          == "第一句\n第二句")
    # 概览数值系统不再展示 Tokens / 额度小格
    check("概览清理 Tokens 与额度格", ">Tokens</div>" not in body and ">额度</div>" not in body)

    # 表情包管理页：增 / 查 / 改 / 删
    import base64 as _b64
    import urllib.parse as _up
    with _url.urlopen(f"http://127.0.0.1:{port}/stickers?token=t123", timeout=5) as resp:
        sbody = resp.read().decode("utf-8")
    check("面板表情包页 200", "表情包库" in sbody and "01-收藏的爸爸.png" in sbody)
    png_b64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
               "AAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
    data = _up.urlencode({"name": "测试鱼", "desc": "开心的鱼",
                          "image_data": "data:image/png;base64," + png_b64}).encode()
    req = _url.Request(f"http://127.0.0.1:{port}/sticker/add?token=t123", data=data, method="POST")
    with _url.urlopen(req, timeout=5) as resp:
        resp.read()
    check("表情包上传", os.path.isfile(os.path.join(cfg.sticker_dir, "测试鱼.png"))
          and any(n == "测试鱼.png" and d == "开心的鱼" for n, d in pet.sticker_catalog()))
    with _url.urlopen(f"http://127.0.0.1:{port}/sticker/img?name=%E6%B5%8B%E8%AF%95%E9%B1%BC.png&token=t123",
                      timeout=5) as resp:
        img = resp.read()
        image_url, etag = resp.url, resp.headers["ETag"]
    try:
        _url.urlopen(_url.Request(image_url, headers={"If-None-Match": etag}), timeout=5)
        cached = False
    except _uerr.HTTPError as err:
        cached = err.code == 304 and not err.read()
    check("表情图片重复访问 304", cached)
    check("表情包图片路由", img == _b64.b64decode(png_b64))
    data = _up.urlencode({"old": "测试鱼.png", "name": "开心鱼", "desc": "超开心"}).encode()
    req = _url.Request(f"http://127.0.0.1:{port}/sticker/save?token=t123", data=data, method="POST")
    with _url.urlopen(req, timeout=5) as resp:
        resp.read()
    check("表情包改名与描述",
          os.path.isfile(os.path.join(cfg.sticker_dir, "开心鱼.png"))
          and not os.path.exists(os.path.join(cfg.sticker_dir, "测试鱼.png"))
          and any(n == "开心鱼.png" and d == "超开心" for n, d in pet.sticker_catalog()))
    data = _up.urlencode({"name": "开心鱼.png"}).encode()
    req = _url.Request(f"http://127.0.0.1:{port}/sticker/delete?token=t123", data=data, method="POST")
    with _url.urlopen(req, timeout=5) as resp:
        resp.read()
    check("表情包删除", not os.path.exists(os.path.join(cfg.sticker_dir, "开心鱼.png"))
          and all(n != "开心鱼.png" for n, _d in pet.sticker_catalog()))

    print("=" * 56, flush=True)
    ok_all = True
    for name, ok, note in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {note}", flush=True)
        ok_all = ok_all and ok
    print("=" * 56, flush=True)
    print(pet.describe(), flush=True)
    print(f"\n数据文件：{cfg.db_path}", flush=True)
    print("自检通过，可以填 API Key 正式养了。" if ok_all else "有检查项失败，看上面。", flush=True)
    return 0 if ok_all else 1


def _seed_stickers(directory: str) -> None:
    """首次运行时复制内置表情（若随附），否则建立空库。已有库（包括用户清空的库）按原样使用。"""
    target = Path(directory)
    if target != Path("data/stickers") or target.exists():
        return
    seed = Path(__file__).resolve().parents[1] / "assets" / "stickers"
    if not seed.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staged = Path(tmp) / "stickers"
        shutil.copytree(seed, staged)
        try:
            staged.rename(target)
        except OSError:
            if not target.is_dir():
                raise


async def main_async(args: argparse.Namespace) -> int:
    cfg = Config.from_env()
    rebuild_memories = getattr(args, "rebuild_memory_index", False)
    memory_jobs = getattr(args, "index_memories", False) or rebuild_memories
    if memory_jobs or getattr(args, "index_articles", False):
        from contextlib import closing
        from .article_encoder import ArticleEncoder, ModelUnavailable
        from .pg_article_index import PgArticleIndex
        from .pg_records import RecordKeys
        from .pg_store import PgConnection
        if cfg.storage_backend not in ("postgres", "postgresql", "pg") or not cfg.article_model_dir:
            print("请先配置 PG 后端和 BP_ARTICLE_MODEL_DIR", file=sys.stderr)
            return 1
        encoder = ArticleEncoder(cfg.article_model_dir)
        try:
            encoder.load()
        except ModelUnavailable as error:
            print(str(error), file=sys.stderr)
            return 1
        with closing(PgConnection(cfg.pg_dsn, RecordKeys(cfg.pg_keyring_file), ca_file=cfg.pg_ca_file)) as db:
            required = ({"indexable_memory", "memory_index", "memory_vector"} if memory_jobs
                        else {"article_index", "article_vector"})
            if not required <= db.columns.keys():
                print("请先应用 deploy/01_init.sql 升级 PG 表结构", file=sys.stderr)
                return 1
            if memory_jobs:
                from .pg_memory_index import PgMemoryIndex
                index = PgMemoryIndex(db, encoder)
                index.backfill(rebuild=rebuild_memories)
                build = index.build_batch
            else:
                index = PgArticleIndex(db, encoder)
                build = index.build_one
            try:
                while build():
                    pass
            except ModelUnavailable as error:
                print(str(error), file=sys.stderr)
                return 1
            counts = index.queue_counts()
        if memory_jobs:
            print("长期记忆索引", json.dumps(counts, sort_keys=True))
            return int(any(count for status, count in counts.items() if status != "ready"))
        if not counts:
            print("当前没有已绑定且可建索引的公开文章。")
            return 0
        print("有会话绑定的文章索引", json.dumps(counts, sort_keys=True))
        return int(any(count for status, count in counts.items() if status != "ready"))
    _seed_stickers(cfg.sticker_dir)
    if args.adapter:
        cfg.adapter = args.adapter
    store, brain, pet, outbox = _make(cfg)

    if getattr(args, "legacy_list", None) is not None:
        print(json.dumps(archived_records(store, args.legacy_list), ensure_ascii=False))
        return 0
    if getattr(args, "legacy_classify", None) is not None:
        if not (args.source_article or args.no_article):
            raise ValueError("请用 --source-article 指定来源，或用 --no-article 确认与文章无关")
        print(json.dumps(classify_archived(store, args.legacy_classify, args.source_article or [])))
        return 0
    if getattr(args, "legacy_show", None) is not None or getattr(args, "legacy_release", None) is not None:
        release = args.legacy_release is not None
        record = archived_record(store, args.legacy_release if release else args.legacy_show,
                                 release=release, route=args.legacy_account or "")
        print(json.dumps(record, ensure_ascii=False))
        return 0
    if getattr(args, "ingress", ""):
        print(json.dumps(pet.inbox.maintenance(args.ingress), ensure_ascii=False))
        return 0
    if getattr(args, "receipts_after", None) is not None:
        print(json.dumps(pet.inbox.receipts(args.receipts_after), ensure_ascii=False))
        return 0
    if getattr(args, "reading_receipts_after", None) is not None:
        print(json.dumps(pet.inbox.reading_receipts(args.reading_receipts_after), ensure_ascii=False))
        return 0
    if getattr(args, "reconcile_delivery", None):
        kind, receipt, outcome = args.reconcile_delivery
        try:
            status = pet.inbox.reconcile_delivery(kind, int(receipt), outcome, args.reason)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if status is None:
            print("未找到处于 unknown 状态的指定回执", file=sys.stderr)
            return 1
        print(json.dumps({"kind": kind, "id": int(receipt), "status": status}))
        return 0
    if getattr(args, "retry_failed_message", None) is not None:
        return 0 if pet.inbox.retry_failed(args.retry_failed_message) else 1

    if args.state:
        print(pet.describe())
        return 0
    if args.stats:
        print(stats_text(store, cfg))
        return 0
    if args.quota:
        print(quota_text(pet.quota.report(refresh_remote=args.refresh)))
        return 0
    if args.memory:
        print(memory_text(store))
        return 0
    if args.prune:
        removed = store.prune(cfg.stats_retention_days)
        print(f"已清理超过 {cfg.stats_retention_days} 天的数据：{removed}")
        return 0
    if args.ask:
        if pet.is_command(args.ask):
            print(await pet.command_reply(args.ask, "private:cli"))
            return 0
        from uuid import uuid4
        request_id = uuid4().hex
        pet.content.delivery_route = lambda: "cli"

        async def send_cli(text, conv):
            if conv != "private:cli":
                return False
            outbox.append(text)
            return True

        pet.conv_sender = send_cli
        print(await pet.reply(args.ask, conv="private:cli", request_id=request_id))
        # 单次 CLI 没有常驻 worker，链接任务在这里同步驱动到完成并打印通知。
        for _step in range(12):
            if not pet.content.db.has_user_work("private:cli", request_id):
                break
            before = len(outbox)
            busy = await pet.content.run_once(pet, request_id)
            for notice in outbox[before:]:
                print(notice)
            if not busy:
                break
        return 0
    if args.play:
        print(await pet.play(announce=False, conv="private:cli"))
        print(pet.describe())
        return 0
    if args.diary:
        print(await pet.write_diary(conv="private:cli"))
        return 0

    if getattr(args, "panel_only", False):
        from .admin import AdminServer
        panel = AdminServer(cfg, store, pet)
        server = panel.start()
        if server is None:
            store.db.close()
            return 1
        print(f"[admin] 存储：{store.storage_label}", flush=True)
        try:
            await asyncio.Event().wait()
        finally:
            server.shutdown()
            server.server_close()
            panel.qq_channel.close()
            store.db.close()
        return 0

    adapter = build_adapter(cfg)
    if adapter.name == "onebot":
        adapter.pet = pet
    pet.content.delivery_route = adapter.delivery_route
    pet.send = adapter.send
    pet.image_sender = getattr(adapter, "send_image", None)
    pet.conv_sender = getattr(adapter, "send_to_conv", None)
    pet.image_conv_sender = getattr(adapter, "send_image_to_conv", None)
    if hasattr(adapter, "peek_target_conv"):
        pet.conv_provider = adapter.peek_target_conv  # type: ignore[assignment]
    if adapter.name == "onebot" and (args.say or args.sticker or args.think):
        if not await asyncio.to_thread(adapter._fetch_self):
            print("无法确认在线的 QQ 账号，请检查 OneBot 登录状态。")
            return 1
        pet.owner_provider = adapter.owner_conv
        pet.route_verifier = adapter.verify_route

    qq_channel = None
    if cfg.adapter == "onebot":
        from .qq_channel import QQChannel
        qq_channel = QQChannel(cfg, store=store)
        if cfg.napcat_managed and not qq_channel.configured:
            print("[qq] NAPCAT_MANAGED=true，但未配置 WebUI token；QQ 面板将显示未配置", flush=True)

    if cfg.admin_enabled:
        from .admin import AdminServer

        AdminServer(cfg, store, pet, qq_channel=qq_channel).start()

    if args.say:
        conv = ""
        if hasattr(adapter, "peek_target_conv"):
            conv = adapter.peek_target_conv()  # type: ignore[attr-defined]
        if adapter.name in ("onebot", "qq") and not conv:
            print("没有可主动搭话的 QQ 会话，请检查「家庭与社交」中的主动名单及冷却状态。", flush=True)
            return 1
        ok = await pet._say(args.say, conv=conv or "private:cli")
        print("已以宠物身份发出" if ok else "当前没有可投递的目标或通道确认失败。")
        return 0 if ok else 1
    if args.sticker:
        conv = ""
        if hasattr(adapter, "peek_target_conv"):
            conv = adapter.peek_target_conv()  # type: ignore[attr-defined]
        if adapter.name in ("onebot", "qq") and not conv:
            print("没有可主动搭话的 QQ 会话，请检查「家庭与社交」中的主动名单及冷却状态。", flush=True)
            return 1
        ok = await pet.maybe_sticker(force=True, conv=conv or "private:cli")
        print("已发送表情包" if ok else "未能从图库向当前会话发送表情。")
        return 0 if ok else 1
    if args.think:
        print(await pet.think_and_act())
        return 0
    if args.stickers:
        cat = pet.sticker_catalog()
        for name, desc in cat:
            print(f"{name}\t{desc}")
        print(f"共 {len(cat)} 张")
        return 0
    if args.persona is not None:
        return _persona(args.persona)

    if brain.mock:
        print("[模型] 尚未配置 API Key。要聊天，请在 .env 填写 OPENCODE_API_KEY 或 DEEPSEEK_API_KEY 后重启。", flush=True)
    persona_path = cfg.persona_file
    persona_name = os.path.basename(persona_path) if os.path.exists(persona_path) else "内置人设"
    print(
        f"[bubblepost-pet] {cfg.pet_name} 启动｜版本={__version__}｜人格={persona_name}｜"
        f"家人={'/'.join(pet.social.family_map().values()) or '未配置'}｜"
        f"表情包={len(pet.sticker_catalog())} 张｜模型={cfg.model}",
        flush=True,
    )
    print(f"[bubblepost-pet] 适配器={cfg.adapter}｜自主间隔={cfg.autonomy_min_minutes}~{cfg.autonomy_max_minutes} 分钟", flush=True)
    print(
        f"[bubblepost-pet] 记忆隔离={'开' if cfg.memory_isolation else '关'}"
        f"（每会话留 {cfg.history_keep} 条历史）｜额度保护="
        f"{'开' if cfg.quota_guard else '关'}",
        flush=True,
    )
    try:
        quota_line = pet.quota.short_line()
    except Exception as e:  # 统计/数据库出错不应阻止启动
        quota_line = f"暂不可用（{type(e).__name__}）"
        print(f"[bubblepost-pet] 额度统计异常: {e}", flush=True)
    print(f"[bubblepost-pet] 额度：{quota_line}", flush=True)

    _enable_stack_dump_signal()

    tasks = [
        asyncio.create_task(pet.loop_ticks()),
        asyncio.create_task(pet.loop_autonomy()),
        asyncio.create_task(pet.loop_content()),
        asyncio.create_task(adapter.run(pet)),
    ]
    if getattr(store, "memory_index", None):
        tasks.append(asyncio.create_task(store.memory_index.worker()))
    if qq_channel is not None and qq_channel.configured:
        tasks.append(asyncio.create_task(qq_channel.run()))
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    failed = False
    for t in done:
        if t.exception():
            failed = True
            print(f"[退出] {t.exception()}", flush=True)
    if qq_channel is not None:
        qq_channel.close()
    return 1 if failed else 0


def _persona(name: str) -> int:
    import glob
    import shutil

    src_dir = "data/personas"
    target = "data/persona.md"
    files = sorted(glob.glob(os.path.join(src_dir, "*.md")))
    if not files:
        print(f"没有模板目录 {src_dir}")
        return 1
    if not name:
        print("可选人格：")
        for p in files:
            print("  " + os.path.splitext(os.path.basename(p))[0])
        print(f"\n用法：python3 -m bubblepost_pet --persona 01-嘴硬猫系")
        if os.path.exists(target):
            print(f"当前生效：{target}（{os.path.getsize(target)} 字节）")
        else:
            print("当前生效：内置人设（没有 persona.md）")
        return 0

    hit = [p for p in files if os.path.basename(p).startswith(name)]
    if len(hit) != 1:
        print(f"没找到唯一匹配：「{name}」，用 --persona 看列表")
        return 1
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    if os.path.exists(target):
        shutil.copy2(target, target + ".bak")
        print(f"已备份旧人格到 {target}.bak")
    shutil.copyfile(hit[0], target)
    print(f"已切换为「{os.path.splitext(os.path.basename(hit[0]))[0]}」")
    print("生效：systemctl restart bubblepost-pet")
    return 0


def main() -> int:
    _fix_console()
    p = argparse.ArgumentParser("python -m bubblepost_pet", description="电子宠物鱼")
    p.add_argument("--version", action="version", version=__version__, help="显示当前版本")
    p.add_argument("--selftest", action="store_true", help="离线自检，不需要 API Key")
    p.add_argument("--check-pg", action="store_true", help="用临时表验证 PostgreSQL TLS、Transit 加密和会话隔离")
    p.add_argument("--adapter", choices=["console", "telegram", "onebot"], help="覆盖 ADAPTER")
    p.add_argument("--panel-only", action="store_true", help="仅运行现有管理面板，使用配置的业务数据库")
    indexes = p.add_mutually_exclusive_group()
    indexes.add_argument("--index-articles", action="store_true", help="处理当前 PG 的文章索引队列并退出")
    indexes.add_argument("--index-memories", action="store_true", help="回填当前 PG 的长期记忆索引并退出")
    indexes.add_argument("--rebuild-memory-index", action="store_true", help="重新编码当前 PG 的全部可索引记忆")
    p.add_argument("--ask", type=str, help="对宠物说一句，打印回复")
    legacy = p.add_mutually_exclusive_group()
    legacy.add_argument("--audit-legacy-db", type=Path, metavar="SQLite路径", help="只读清点指定旧库的阅读来源与派生资料")
    legacy.add_argument("--export-deletions", type=Path, nargs=2, metavar=("源库", "新清单"), help="导出文章删除的随机编号")
    legacy.add_argument("--restore-reading-copy", type=Path, nargs=3, metavar=("备份", "最新清单", "新副本"),
                        help="从同一份库的备份重放文章删除，成功后发布独立新副本")
    legacy.add_argument("--prepare-legacy-copy", type=Path, nargs=2, metavar=("源库", "新副本"), help="在独立新副本隔离旧上下文")
    legacy.add_argument("--legacy-list", type=int, metavar="起始序号", help="列出副本中待核对及已恢复的旧记录")
    legacy.add_argument("--legacy-classify", type=int, metavar="序号", help="确认待复核存档的文章来源")
    source = p.add_mutually_exclusive_group()
    source.add_argument("--source-article", type=int, action="append", help="关联的文章编号，可重复指定")
    source.add_argument("--no-article", action="store_true", help="确认这条存档与文章无关")
    legacy.add_argument("--legacy-show", type=int, metavar="序号", help="在管理终端查看一条旧记录的完整原文及原归属")
    legacy.add_argument("--legacy-release", type=int, metavar="序号", help="将已核对的旧记录恢复到原会话和范围")
    p.add_argument("--legacy-account", metavar="通道:机器人账号", help="恢复无账号归属的旧记录时指定已核实的账号")
    p.add_argument("--ingress", choices=("pause", "status", "resume"),
                   help="停收、查看受理序号与在途数量，或恢复接收 OneBot 消息")
    p.add_argument("--receipts-after", type=int, help="按受理序号列出后续最多 200 条回执")
    p.add_argument("--reading-receipts-after", type=int, help="按阅读请求序号列出后续最多 200 条投递状态")
    p.add_argument("--reconcile-delivery", nargs=3, metavar=("message|reading", "序号", "sent|not_sent"),
                   help="人工结案一条 unknown 回执，需同时提供 --reason")
    p.add_argument("--reason", help="人工结案的核对说明")
    p.add_argument("--retry-failed-message", type=int, help="重新发送明确失败的已保存回复")
    p.add_argument("--play", action="store_true", help="让它自己玩一局")
    p.add_argument("--diary", action="store_true", help="让它写一篇日记")
    p.add_argument("--state", action="store_true", help="打印当前状态")
    p.add_argument("--stats", action="store_true", help="打印今天/5小时/7天/本月用量与 token")
    p.add_argument("--quota", action="store_true", help="查当前渠道的 Go 额度或 DeepSeek 余额和花费")
    p.add_argument("--refresh", action="store_true", help="配合 --quota 强制刷新官方数据")
    p.add_argument("--memory", action="store_true", help="看记忆分布（群/私聊隔离是否生效）")
    p.add_argument("--prune", action="store_true", help="清理超过 STATS_RETENTION_DAYS 的统计")
    p.add_argument("--say", type=str, help="以宠物身份主动发一条消息（测主动推送）")
    p.add_argument("--sticker", action="store_true", help="立刻发一张表情包")
    p.add_argument("--think", action="store_true", help="跑一次自主决策")
    p.add_argument("--stickers", action="store_true", help="列出表情包清单")
    p.add_argument("--persona", nargs="?", const="", default=None,
                   help="不带值=列出人格模板；带名字=切换人格")
    args = p.parse_args()
    if args.reconcile_delivery and not (args.reason or "").strip():
        p.error("--reconcile-delivery 需要 --reason 填写核对说明")
    if args.reason is not None and not args.reconcile_delivery:
        p.error("--reason 需与 --reconcile-delivery 一同使用")
    if args.check_pg:
        try:
            from .pg_conversation import PrivateStoreError, check_configured_services
        except ImportError:
            p.exit(1, "请先安装 requirements/pg.txt 中的可选依赖。\n")
        try:
            print(json.dumps(check_configured_services(), ensure_ascii=False))
        except PrivateStoreError as exc:
            p.exit(1, f"PG 验证失败：{exc}\n")
        return 0
    try:
        if args.export_deletions or args.restore_reading_copy:
            from .restore_readings import export_erasures, restore_copy
            result = export_erasures(*args.export_deletions) if args.export_deletions else restore_copy(*args.restore_reading_copy)
            print(json.dumps(result))
            return 0
        if args.audit_legacy_db:
            print(json.dumps(audit_legacy_db(args.audit_legacy_db), ensure_ascii=False))
            return 0
        if args.prepare_legacy_copy:
            print(json.dumps(prepare_legacy_copy(*args.prepare_legacy_copy), ensure_ascii=False))
            return 0
        if args.selftest:
            return asyncio.run(selftest())
        return asyncio.run(main_async(args))
    except LegacyReviewRequired as exc:
        p.exit(2, f"{exc}\n")
    except (OSError, ValueError, sqlite3.Error) as exc:
        if any(flag is not None for flag in (args.audit_legacy_db, args.prepare_legacy_copy, args.legacy_list,
                                             args.legacy_show, args.legacy_release, args.legacy_classify,
                                             args.export_deletions, args.restore_reading_copy)):
            p.exit(1, f"旧库操作失败：{exc}\n")
        raise


if __name__ == "__main__":
    raise SystemExit(main())
