"""在临时库复现旧会话归并、指令重投和猜数字。PG 部分由 smoke_pg_setup 调用。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bubblepost_pet.adapters import OneBotAdapter
from bubblepost_pet.admin import _conv_label
from bubblepost_pet.brain import Brain
from bubblepost_pet.config import Config
from bubblepost_pet.content import ContentChunk
from bubblepost_pet.life import Pet
from bubblepost_pet.session_governance import organize
from bubblepost_pet.store import Store
from smoke_rag_transition import ready

CONV = "private:onebot:700:15"
GROUP = "group:onebot:700:42"


def exercise(store, pg=False):
    cfg = Config(api_key="test-only", family_file="", persona_file="", owner_ids=("15",),
                 go_usage_probe=False, feed_big=20, memory_semantic_sessions=("private:15",))
    brain = Brain(cfg)
    pet = Pet(cfg, store, brain, AsyncMock())
    store.add_memory("chat", "cobalt 旧暗号", conv="private:15")
    store.add_memory("chat", "老群信息", conv="group:42")
    store.add_memory("study", "早年学习", conv="self")
    store.add_memory("diary", "独立日记", conv="journal")
    store.add_memory("chat", "未知归属", conv="legacy")
    store.add_history("user", "上一次的对话", conv="private:15")
    store.add_history("assistant", "骰子比大小，决胜局！", conv=CONV)
    store.add_diary("旧日记", "journal")
    store.set_state({"article_semantic_sessions": "private:15"})
    db = pet.content.db
    item = ready(db, "https://example.invalid/public", "private:15", "GitHub 技术资料",
                 [ContentChunk(0, "cobalt 技术资料")], parent="migration")
    if pg:
        from smoke_pg_memories import Encoder, drain, record_id
        from smoke_pg_articles import FixtureEncoder
        from bubblepost_pet.pg_article_index import PgArticleIndex
        from bubblepost_pet.pg_memory_index import PgMemoryIndex
        index = store.memory_index = PgMemoryIndex(store.db, Encoder())
        pet.content.article_index = PgArticleIndex(store.db, FixtureEncoder())
        old = record_id(store.db, "cobalt 旧暗号")
        assert store.admin_memory(old)["pg_visibility"] == "review"
    pet.bind_onebot("")
    assert store.onebot_route == "onebot:700"
    assert store.history(10, CONV)[0]["content"] == "上一次的对话"
    assert "cobalt 旧暗号" in store.recall("cobalt", conv=CONV)
    assert "cobalt 旧暗号" not in store.recall("cobalt", conv=GROUP)
    assert store.recent_diary(3, "journal:onebot:700") == ["旧日记"]
    with store.admin_memories():
        assert {r["conv"] for r in store.memory_scopes()} == {
            CONV, GROUP, "self:onebot:700", "journal:onebot:700", "legacy"}
    assert pet.content.semantic_sessions() == [CONV]
    assert db.visible_item(item, CONV) and not db.visible_item(item, GROUP)
    assert store.db.execute("SELECT conv FROM content_request WHERE item_id=?", (item,)).fetchone()[0] == CONV
    if pg:
        row = store.admin_memory(old)
        assert row["pg_visibility"] == "bound" and row["pg_version"] == 2
        drain(index)
        assert index.mode(CONV) == "live"
        assert any("旧暗号" in s for _, s in store.recall_timed("azure", conv=CONV))
        assert not store.recall_timed("azure", conv=CONV, before=0)
        assert pet.content.article_index.build_one()
    else:
        pet.content.article_index = Mock(search=Mock(side_effect=AssertionError("游戏误触文章检索")))
    with patch.object(brain, "chat", side_effect=["我猜50！", "75", "62", "猜对啦"]) as model, \
            patch.object(store, "recall_timed", wraps=store.recall_timed) as recall:
        prompt = "我想好一个0到100的数，包含0和100，你猜我这个数，记录用了几次才对，来吧"
        for i, message in enumerate((prompt, "小啦", "大啦", "对啦")):
            answer = asyncio.run(pet.reply(message, conv=CONV))
            assert "原文分块" not in answer
            messages = model.call_args.args[0]
            assert prompt in str(messages[1:]) and "技术资料" not in str(messages)
            if i:
                assert ("50", "75", "62")[i-1] in messages[-2]["content"]
            assert "骰子" not in messages[0]["content"]
        assert recall.call_count == 1
    assert store.history_count(CONV) == 10
    assert store.memory_count(conv=CONV) == 2
    with store.reading_from([item]):
        store.add_history("assistant", "文章中的事实", CONV)
    assert "文章中的事实" in str(store.history(12, CONV, for_model=True))
    assert "文章中的事实" not in str(store.history(12, GROUP, for_model=True))
    with store.atomic():
        store.db.execute("UPDATE content_item SET status='failed' WHERE id=?", (item,))
    assert "文章中的事实" not in str(store.history(12, CONV, for_model=True))
    assert db.delete(item)
    assert "文章中的事实" not in str(store.history(12, CONV))
    if pg:
        store.review_context("memory", old, row["pg_version"], "revoke")
        pet.bind_onebot("700")
        assert store.admin_memory(old)["pg_visibility"] == "review"
    asyncio.run(commands(pet))
    # 老指令清理有确认步骤，预览后新增记录不能被旧提交删除。
    store.add_memory("feed", "喂食记录", conv=CONV)
    query = {"type": "commands"}
    _, proof = organize(store, query, [], "")
    store.add_memory("rest", "休息记录", conv=CONV)
    try:
        organize(store, query, [], "", proof)
    except ValueError:
        pass
    else:
        raise AssertionError("过期清理请求生效")
    entries, proof = organize(store, query, [], "")
    assert len(entries) == 2
    organize(store, query, [], "", proof)
    assert not store.db.execute("SELECT id FROM memory WHERE kind IN ('feed','rest')").fetchall()
    with store.admin_memories():
        mid = store.db.execute("SELECT id FROM memory WHERE conv='legacy'").fetchone()[0]
    _, proof = organize(store, {"conv": "legacy"}, [mid], CONV)
    organize(store, {"conv": "legacy"}, [mid], CONV, proof)
    assert "未知归属" in store.recall("", conv=CONV) and "未知归属" not in store.recall("", conv=GROUP)
    asyncio.run(proactive_and_quotes(pet, pg=pg))


async def proactive_and_quotes(pet, *, pg=False):
    store = pet.store
    pro_conv = "private:onebot:700:10015"
    pet.cfg.quiet_hours = (0.0, 0.0)
    pet.content.delivery_route = lambda: "onebot:700"
    pet.conv_sender = AsyncMock(return_value=True)
    pet.social.save({
        "members": [{"qq": "10015", "role": "爸爸", "dm": True, "proactive": True, "weight": 1, "admin": True}],
        "groups": [],
    })
    if pg and getattr(store, "memory_index", None):
        store.memory_index.sessions = frozenset((*store.memory_index.sessions, pro_conv))
    now = time.time()
    stale_ts = now - 3 * 86400
    recent_ts = now - 600
    with store.atomic():
        store.db.execute(
            "INSERT INTO memory(ts, kind, text, weight, scope, conv) VALUES(?,?,?,?,?,?)",
            (stale_ts, "chat", "cobalt 爸爸今天要回学校答辩", 0.9, "private", pro_conv),
        )
    store.add_memory("say", "我主动说：cobalt 爸爸到学校了吗？是拿东西还是见老师？", 0.8, conv=pro_conv)
    store.add_memory("content_result", "我给对方讲了刚读的内容：cobalt 近期阅读摘要", 0.75, conv=pro_conv)
    store.add_history("user", "azure 答辩已经结束啦，现在从学校回来了，正常上班了", conv=pro_conv, ts=recent_ts)
    store.add_history("assistant", "哇，答辩完啦！[face:14]", conv=pro_conv, ts=recent_ts + 2)
    if pg and getattr(store, "memory_index", None):
        from smoke_pg_memories import drain
        store.memory_index.backfill()
        drain(store.memory_index)
    # 1. say 主动猜测永不进入召回；近聊时间窗内的 content_result 也被 before 去重
    assert not any("拿东西还是见老师" in t for t in store.recall("拿东西 见老师", 10, conv=pro_conv))
    assert not any("拿东西还是见老师" in t for _, t in store.recall_timed("azure", 10, conv=pro_conv))
    assert not any("近期阅读摘要" in t for _, t in store.recall_timed("azure 近期阅读摘要", 10, conv=pro_conv, before=recent_ts))
    assert any("近期阅读摘要" in t for _, t in store.recall_timed("azure 近期阅读摘要", 10, conv=pro_conv, before=time.time() + 10))
    # 2. 主动决策走带时间戳的 recall_timed（PG 下走语义索引），记忆进 system 且末尾锚定当前星期
    with patch.object(pet.brain, "chat", return_value='{"action":"idle","text":"","thought":"先不打扰"}') as decide:
        result = await pet.think_and_act()
        assert result["action"] == "idle"
        decide_msgs = decide.call_args.args[0]
        sys_text = decide_msgs[0]["content"]
        last_user_text = decide_msgs[-1]["content"]
        assert "星期" in sys_text and "当前时间：" in last_user_text and "星期" in last_user_text
        assert "拿东西还是见老师" not in json.dumps(decide_msgs, ensure_ascii=False)
        assert "回学校答辩" in sys_text and "[" in sys_text
        assert "最近的事：" not in last_user_text
        assert any("正常上班了" in m["content"] for m in decide_msgs[1:-1])
    # 3. 独处自言自语与日记也包含当前时间与星期锚点
    assert "星期" in pet._self_system()
    with patch.object(pet.brain, "chat", return_value="今天爸爸答辩结束正常上班啦。") as diary_chat:
        await pet.write_diary(pro_conv, record=False)
        diary_sys = diary_chat.call_args.args[0][0]["content"]
        assert "星期" in diary_sys
    # 4. 引用较早或带 [face:N] 表情后缀的机器人消息时不会丢失引用正文
    old_bot_line = "爸爸，堵车堵到哪啦？答辩要是赶不上就把运气借给你！"
    store.add_history("assistant", old_bot_line + "[face:178]", conv=pro_conv, ts=stale_ts + 10)
    for idx in range(pet.cfg.history_turns * 2 + 2):
        store.add_history("user" if idx % 2 == 0 else "assistant", f"填充对话 {idx}", conv=pro_conv, ts=recent_ts + 10 + idx)
    adapter = OneBotAdapter(pet.cfg)
    adapter.self_id, adapter.pet = "700", pet
    quoted = {"message_type": "private", "sender": {"user_id": 700}, "target_id": 10015, "message": old_bot_line}
    with patch.object(adapter, "_api", return_value={"data": quoted}):
        assert adapter._quoted_content("88", pro_conv)[0] == old_bot_line


async def commands(pet):
    store = pet.store
    store.set_state({"hunger": 10, "energy": 10, "custom_commands": json.dumps([
        {"name": "加布丁", "field": "hunger", "value": 5}, {"name": "转圈"}])})
    adapter = OneBotAdapter(pet.cfg)
    adapter.pet, adapter.self_id = pet, "700"
    adapter.send_to_conv = AsyncMock(return_value=True)
    adapter.verify_route = AsyncMock(return_value=True)
    def counts():
        return [store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("memory", "history", "diary", "event", "message_receipt", "collect")]
    before = counts()
    actions = ["加餐加餐", "吃大白饭", "充充电", "睡一大觉", "显示数值系统", "查额度", "/state",
               "/stats", "/memory", "/quota", "内容状态", "加布丁！", "转圈", "/play", "/diary", "/collect"]
    with patch.object(pet.brain, "chat", return_value="好呀！"), patch.object(pet, "quota_text", return_value="额度"):
        for i, action in enumerate(actions, 100):
            event = dict(message=action, user_id=15, self_id=700, message_id=i)
            accepted, reason = adapter._accept_message(event)
            assert not reason and not accepted.get("_receipt"), action
            assert not await adapter._handle_message(pet, accepted)
            assert await adapter._handle_message(pet, accepted) == "duplicate"
            assert adapter._accept_message(event)[1] == "duplicate"
            assert counts() == before, action
            if action == "加布丁！":
                assert store.state()["hunger"] == 45
    assert adapter.send_to_conv.await_count == len(actions)


class Governance(unittest.TestCase):
    def test_sqlite(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        exercise(store)

    def test_ambiguous_accounts_and_labels(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        store.add_memory("chat", "未知", conv="private:15")
        store.add_history("user", "a", CONV)
        store.add_history("user", "b", "private:onebot:800:15")
        cfg = Config(adapter="onebot")
        Pet(cfg, store, Brain(cfg), AsyncMock())
        self.assertFalse(store.onebot_route)
        self.assertFalse(store.recall("未知", conv=CONV))
        self.assertEqual(_conv_label(CONV, {"15": "爸爸"}), "私聊·爸爸")
        self.assertEqual(_conv_label(GROUP, {}), "群 42")
        self.assertEqual(_conv_label("self:onebot:700", {}), "自己的生活")
        self.assertEqual(_conv_label("journal:onebot:700", {}), "日记")


if __name__ == "__main__":
    unittest.main()
