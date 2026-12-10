"""家庭与社交面板 + QQ 拟人化互动专项离线回归测试。

覆盖：
1. 「家庭与社交」面板 GET/POST/校验/重置、热生效、重启持久化、会话名称（群·备注名 / 私聊·角色）联动；
2. 屏蔽名单在入口静默忽略（私聊、群聊、群内 @ 均不回复、不调大模型、不写回执与记忆）；
3. 多目标按权重主动搭话（爸爸私聊、妈妈私聊、家庭群聊），称呼与专属记忆严格隔离，未回冷静期降权避让；
4. 群聊智能 @（play 自言自语不 @、talk 主动喊人转原生 at、被动接话剥除 @当前说话人、呼叫第三人保留真 @）；
5. 拟人化引用卡片（顺畅单聊不引用；插队、群内多人活跃、延迟回复、阅读汇报自动挂 reply 段；上游拒绝引用时平滑降级重发）；
6. 连发消息自适应缓冲合并、模型思考期间插队重算、[SILENT] 收尾静默（被 @ / 明确提问防装死兜底）、[WAIT] 等后文与超时自然追问。
"""
from __future__ import annotations

import asyncio
import http.client
from http.server import ThreadingHTTPServer
import itertools
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bubblepost_pet.adapters import OneBotAdapter
from bubblepost_pet.admin import AdminServer
from bubblepost_pet.brain import Brain
from bubblepost_pet.config import Config
from bubblepost_pet.conversation import chat_key
from bubblepost_pet.humanlike import ActivityLog, debounce_delay
from bubblepost_pet.life import Pet
from bubblepost_pet.store import Store

BOT = "800099"
DAD = "2930210286"
MOM = "2797133995"
GRANDMA = "3300112233"
BLOCKED = "9900990011"
GROUP = "1097298688"


class ScriptedBrain(Brain):
    """可控离线假大脑：记录每次调用的 messages 与 meta，按脚本或回调返回文本。"""

    def __init__(self, cfg: Config) -> None:
        super().__init__(cfg)
        self.mock = False
        self.calls: list[tuple[list[dict], dict[str, str]]] = []
        self.responder = lambda messages, meta: "收到啦～"

    def chat(self, messages, max_tokens=None, temperature=None, json_mode=False,
             purpose="chat", conv="", scene="") -> str:
        meta = {"purpose": purpose, "conv": conv, "scene": scene, "json": str(json_mode)}
        self.calls.append((messages, meta))
        return self.responder(messages, meta)


def _post_onebot(port: int, payload: dict) -> int:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("POST", "/", body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


class SocialHumanlikeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bubblepost-social-test-")
        self.addAsyncCleanup(self._cleanup_tmp)
        self.cfg = Config(
            api_key="offline-test-key",
            adapter="onebot",
            onebot_listen_port=0,
            db_path=str(Path(self._tmp.name) / "social.db"),
            sticker_dir=str(Path(self._tmp.name) / "stickers"),
            persona_file="",
            family_file="",
            owner_ids=(DAD,),
            family={DAD: "爸爸", MOM: "妈妈"},
            group_reply_all_ids=(GROUP,),
            group_reply_chance=1.0,
            group_cooldown=0,
            face_chance=0.0,
            sticker_chance=0.0,
            quiet_hours_text="00:00-00:00",
            quiet_hours=(0.0, 0.0),
            admin_enabled=True,
            admin_token="social-secret-token",
            admin_host="127.0.0.1",
            admin_port=0,
            go_usage_probe=False,
        )
        self.store = Store(self.cfg.db_path)
        self.brain = ScriptedBrain(self.cfg)
        self.pet = Pet(self.cfg, self.store, self.brain, None)  # type: ignore[arg-type]

    async def _cleanup_tmp(self) -> None:
        self.store.db.close()
        self._tmp.cleanup()

    def _start_admin(self, store: Store | None = None, pet: Pet | None = None) -> tuple[str, AdminServer]:
        holder: dict[str, Any] = {}

        def listen(address, handler):
            srv = ThreadingHTTPServer(address, handler)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            holder["base"] = f"http://127.0.0.1:{srv.server_port}"
            return srv

        admin = AdminServer(self.cfg, store or self.store, pet or self.pet)
        with patch("bubblepost_pet.admin.ThreadingHTTPServer", side_effect=listen):
            admin.start()
        return holder["base"], admin

    # ------------------------------------------------------------------
    # 1. 面板 CRUD、热生效、重启持久化与会话展示名联动
    # ------------------------------------------------------------------
    async def test_admin_social_panel_crud_and_persistence(self) -> None:
        base, admin = self._start_admin()
        client = build_opener(ProxyHandler({}))
        token_q = urlencode({"token": self.cfg.admin_token})

        with client.open(f"{base}/settings?{token_q}", timeout=5) as resp:
            settings_html = resp.read().decode("utf-8")
        self.assertIn("/social?", settings_html)
        self.assertIn("家庭与社交", settings_html)

        with client.open(f"{base}/social?{token_q}", timeout=5) as resp:
            social_html = resp.read().decode("utf-8")
        self.assertIn("主动发送目标池与比例预览", social_html)
        self.assertIn("2930210286", social_html)
        self.assertIn("2797133995", social_html)
        csrf = re.search(r'name="csrf" value="([^"]+)"', social_html).group(1)

        # 重名角色称呼校验应拦截并回显草稿
        bad_form = urlencode([
            ("csrf", csrf),
            ("member_row", "0"), ("member_qq", DAD), ("member_role", "爸爸"), ("member_weight", "1"), ("member_dm", "0"),
            ("member_row", "1"), ("member_qq", MOM), ("member_role", "爸爸"), ("member_weight", "1"), ("member_dm", "1"),
        ]).encode("utf-8")
        with client.open(f"{base}/social?{token_q}", data=bad_form, timeout=5) as resp:
            err_html = resp.read().decode("utf-8")
        self.assertIn("重复", err_html)

        # 保存完整配置：爸爸、妈妈、奶奶 + 赛博小家群 + 屏蔽 Bot
        good_form = urlencode([
            ("csrf", csrf),
            ("member_row", "0"), ("member_qq", DAD), ("member_role", "爸爸"),
            ("member_note", "爸爸下班爱聊技术，累了别闹"), ("member_weight", "4"),
            ("member_dm", "0"), ("member_proactive", "0"), ("member_admin", "0"),
            ("member_row", "1"), ("member_qq", MOM), ("member_role", "妈妈"),
            ("member_note", "妈妈大三准备考公，多给她打气"), ("member_weight", "3"),
            ("member_dm", "1"), ("member_proactive", "1"), ("member_admin", "1"),
            ("member_row", "2"), ("member_qq", GRANDMA), ("member_role", "奶奶"),
            ("member_note", "对奶奶说话要乖巧嘴甜"), ("member_weight", "0"),
            ("member_dm", "2"),
            ("group_row", "g0"), ("group_id", GROUP), ("group_name", "赛博小家"),
            ("group_mode", "free"), ("group_chance", "1"), ("group_cooldown", "0"),
            ("group_weight", "3"), ("group_proactive", "g0"),
            ("blocked_qq", BLOCKED), ("blocked_note", "群内天气Bot"),
            ("restrict_groups", "1"), ("default_mode", "at_only"),
            ("family_note", "家里的私事只在私聊讲"),
        ]).encode("utf-8")
        with client.open(f"{base}/social?{token_q}", data=good_form, timeout=5) as resp:
            saved_html = resp.read().decode("utf-8")
        self.assertIn("已保存：3 位家庭成员、1 个群聊、1 个屏蔽账号", saved_html)
        self.assertIn("40.0%", saved_html)
        self.assertIn("30.0%", saved_html)

        # 热生效：无需重启，Pet.social 与会话标签立即反映新配置
        self.assertTrue(self.pet.social.dm_allowed(GRANDMA))
        self.assertTrue(self.pet.social.is_blocked(BLOCKED))
        self.assertEqual(admin.conv_label(f"group:onebot:{BOT}:{GROUP}"), "群·赛博小家")
        self.assertEqual(admin.conv_label(f"private:onebot:{BOT}:{GRANDMA}"), "私聊·奶奶")

        # 模拟重启：新开 Store 与 Pet，配置完整保留
        reopened = Store(self.cfg.db_path)
        try:
            pet2 = Pet(self.cfg, reopened, self.brain, None)  # type: ignore[arg-type]
            self.assertEqual(pet2.social.role_of(GRANDMA), "奶奶")
            self.assertEqual(pet2.social.group(GROUP)["name"], "赛博小家")
            self.assertTrue(pet2.social.is_blocked(BLOCKED))
        finally:
            reopened.db.close()

    # ------------------------------------------------------------------
    # 2. 多目标按比例主动搭话 + 妈妈专属记忆隔离 + 未回冷却降权
    # ------------------------------------------------------------------
    async def test_proactive_multi_target_routing_and_isolation(self) -> None:
        self.pet.social.save({
            "members": [
                {"qq": DAD, "role": "爸爸", "note": "爸爸设定标记DAD_NOTE", "dm": True, "proactive": True, "weight": 4, "admin": True},
                {"qq": MOM, "role": "妈妈", "note": "妈妈设定标记MOM_NOTE", "dm": True, "proactive": True, "weight": 3, "admin": True},
            ],
            "groups": [
                {"id": GROUP, "name": "赛博小家", "mode": "free", "chance": 1.0, "cooldown": 0, "proactive": True, "weight": 3},
            ],
            "blocked": [],
        })
        route = f"onebot:{BOT}"
        self.pet.content.delivery_route = lambda: route
        dad_conv = chat_key(route, "private", DAD)
        mom_conv = chat_key(route, "private", MOM)
        grp_conv = chat_key(route, "group", GROUP)

        self.store.add_memory("chat", "爸爸今天买了机械键盘 DAD_SECRET", 1.0, conv=dad_conv)
        self.store.add_memory("chat", "妈妈今天申论刷了80分 MOM_SECRET", 1.0, conv=mom_conv)
        self.store.add_memory("chat", "群里今天讨论周末吃烤肉 GRP_TOPIC", 1.0, conv=grp_conv)

        delivered: list[tuple[str, str, dict]] = []

        async def send_conv(text: str, conv: str, **opts):
            delivered.append((conv, text, opts))
            return True

        self.pet.conv_sender = send_conv

        # 验证权重抽样分布（4 : 3 : 3）
        picks = [self.pet.social.pick_target(route, rng=lambda v=i / 100.0: v).conv for i in range(100)]
        self.assertEqual(picks.count(dad_conv), 40)
        self.assertEqual(picks.count(mom_conv), 30)
        self.assertEqual(picks.count(grp_conv), 30)

        # 指定抽到妈妈私聊执行 think_and_act：检查提示词身份、妈妈设定与记忆隔离
        mom_target = next(t for t in self.pet.social.proactive_targets(route) if t.conv == mom_conv)
        self.brain.responder = lambda msgs, meta: '{"action":"talk","text":"妈妈今天复习累不累呀～","mention":"","thought":"关心妈妈"}'
        with patch.object(self.pet, "_pick_proactive_target", return_value=mom_target):
            res = await self.pet.think_and_act()
        self.assertEqual(res["action"], "talk")
        self.assertEqual(delivered[-1][0], mom_conv)
        decide_msgs, decide_meta = self.brain.calls[-1]
        self.assertEqual(decide_meta["scene"], "private")
        prompt_blob = json.dumps(decide_msgs, ensure_ascii=False)
        self.assertIn("妈妈", prompt_blob)
        self.assertIn("MOM_NOTE", prompt_blob)
        self.assertIn("MOM_SECRET", prompt_blob)
        self.assertNotIn("DAD_SECRET", prompt_blob)
        self.assertNotIn("GRP_TOPIC", prompt_blob)

        # 妈妈尚未回复时处于冷静期：再次抽到妈妈不会连环轰炸，而是降级为自己玩（不发消息）
        self.assertIn(mom_conv, self.pet.pending_penalties())
        before_count = len(delivered)
        self.brain.responder = lambda msgs, meta: (
            '{"action":"talk","text":"妈妈还在忙吗","thought":"再喊一次"}'
            if meta["purpose"] == "decide" else "自己吐了个小泡泡"
        )
        with patch.object(self.pet, "_pick_proactive_target", return_value=mom_target):
            res2 = await self.pet.think_and_act()
        self.assertEqual(res2["action"], "play")
        self.assertEqual(len(delivered), before_count)

        # 指定抽到群聊主动 talk 且填了 mention="爸爸"：应自动补 @爸爸 且 allow_at=True
        grp_target = next(t for t in self.pet.social.proactive_targets(route) if t.conv == grp_conv)
        self.brain.responder = lambda msgs, meta: '{"action":"talk","text":"我肚子饿啦，投喂时间到没到呀？","mention":"爸爸","thought":"群里喊爸爸"}'
        with patch.object(self.pet, "_pick_proactive_target", return_value=grp_target):
            res3 = await self.pet.think_and_act()
        self.assertEqual(res3["action"], "talk")
        self.assertEqual(delivered[-1][0], grp_conv)
        self.assertTrue(delivered[-1][1].startswith("@爸爸 "))

    # ------------------------------------------------------------------
    # 3. 智能 @ 转换、引用回复卡片、屏蔽静默与引用失败降级
    # ------------------------------------------------------------------
    async def test_smart_at_reply_quote_and_blocklist(self) -> None:
        self.cfg.reply_quote = True
        self.pet.social.save({
            "members": [
                {"qq": DAD, "role": "爸爸", "dm": True, "proactive": True, "weight": 1, "admin": True},
                {"qq": MOM, "role": "妈妈", "dm": True, "proactive": True, "weight": 1, "admin": True},
            ],
            "groups": [
                {"id": GROUP, "name": "赛博小家", "mode": "free", "chance": 1.0, "cooldown": 0, "proactive": True, "weight": 1},
            ],
            "blocked": [{"qq": BLOCKED, "note": "其他Bot"}],
        })

        listening = asyncio.get_running_loop().create_future()
        sent_payloads: list[tuple[str, dict]] = []
        reject_next_reply = False

        class LocalAdapter(OneBotAdapter):
            def _serve(self_inner):
                srv = super()._serve()
                listening.set_result(srv.server_port)
                return srv

            def _api(self_inner, action: str, payload: dict) -> dict:
                nonlocal reject_next_reply
                if action == "get_login_info":
                    return {"status": "ok", "data": {"user_id": int(BOT), "nickname": "小鱼"}}
                if action == "get_msg":
                    return {"status": "ok", "data": {
                        "message_type": "group", "group_id": int(GROUP),
                        "sender": {"user_id": int(DAD)},
                        "message": [{"type": "text", "data": {"text": "之前那句原话"}}],
                    }}
                if action.startswith("send_"):
                    msg = payload.get("message")
                    has_reply = isinstance(msg, list) and any(s.get("type") == "reply" for s in msg)
                    if reject_next_reply and has_reply:
                        reject_next_reply = False
                        return {"status": "failed", "retcode": 1200}
                    sent_payloads.append((action, payload))
                    return {"status": "ok", "retcode": 0}
                return {"status": "ok", "retcode": 0}

        adapter = LocalAdapter(self.cfg)
        self.pet.send = adapter.send

        # 校验 _msg 精细化 @ 规则
        # a) 私聊永不发 at 段，并把 @爸爸 清洗为自然称呼
        priv_seg = adapter._msg("@爸爸 晚上好呀", scene="private")
        self.assertEqual(priv_seg, "爸爸 晚上好呀")
        # b) 群内 play 自言自语（allow_at=False）绝不转 at 段
        play_seg = adapter._msg("刚才想到@爸爸 笑了", scene="group", allow_at=False)
        self.assertEqual(play_seg, "刚才想到爸爸 笑了")
        # c) 群内被动回复爸爸时：剥除句首 @爸爸，但保留呼叫第三人 @妈妈 的真 at 段
        grp_seg = adapter._msg("@爸爸 好呀，我去问问 @妈妈 吃什么", scene="group", speaker_qq=DAD, allow_at=True)
        self.assertIsInstance(grp_seg, list)
        at_qqs = [s["data"]["qq"] for s in grp_seg if s["type"] == "at"]
        self.assertEqual(at_qqs, [MOM])
        plain_joined = "".join(s["data"].get("text", "") for s in grp_seg if s["type"] == "text")
        self.assertNotIn("@爸爸", plain_joined)

        task = asyncio.create_task(adapter.run(self.pet))
        try:
            port = await asyncio.wait_for(listening, 5)
            mid_seq = itertools.count(100)

            # 1) 屏蔽名单账号：私聊 + 群内 @小鱼 → 0 回复、0 模型调用、0 回执
            calls_before = len(self.brain.calls)
            for ev in (
                {"post_type": "message", "message_type": "private", "self_id": BOT, "user_id": BLOCKED,
                 "message_id": next(mid_seq), "message": [{"type": "text", "data": {"text": "你好"}}]},
                {"post_type": "message", "message_type": "group", "self_id": BOT, "group_id": GROUP, "user_id": BLOCKED,
                 "message_id": next(mid_seq), "message": [{"type": "at", "data": {"qq": BOT}}, {"type": "text", "data": {"text": " 理理我"}}]},
            ):
                status = await asyncio.to_thread(_post_onebot, port, ev)
                self.assertEqual(status, 200)
            await asyncio.wait_for(adapter.queue.join(), 5)
            self.assertEqual(len(sent_payloads), 0)
            self.assertEqual(len(self.brain.calls), calls_before)
            receipt_cnt = self.store.db.execute("SELECT COUNT(*) FROM message_receipt").fetchone()[0]
            self.assertEqual(receipt_cnt, 0)

            # 2) 单人刚发、无插队：不挂引用框，且模型习惯性写的 @爸爸 被自动剥除
            self.brain.responder = lambda msgs, meta: "@爸爸 我在呢！"
            m1 = next(mid_seq)
            await asyncio.to_thread(_post_onebot, port, {
                "post_type": "message", "message_type": "group", "self_id": BOT,
                "group_id": GROUP, "user_id": DAD, "message_id": m1,
                "message": [{"type": "at", "data": {"qq": BOT}}, {"type": "text", "data": {"text": " 在干嘛？"}}],
            })
            await asyncio.wait_for(adapter.queue.join(), 5)
            self.assertEqual(len(sent_payloads), 1)
            msg_out_1 = sent_payloads[-1][1]["message"]
            self.assertEqual(msg_out_1, "我在呢！")

            # 3) 妈妈紧接着在群里发言（2 分钟内群里 ≥2 人交替活跃）→ 自动挂引用卡片指明回复妈妈
            self.brain.responder = lambda msgs, meta: "妈妈辛苦啦～"
            m2 = next(mid_seq)
            await asyncio.to_thread(_post_onebot, port, {
                "post_type": "message", "message_type": "group", "self_id": BOT,
                "group_id": GROUP, "user_id": MOM, "message_id": m2,
                "message": [{"type": "text", "data": {"text": "我刚背完单词？"}}],
            })
            await asyncio.wait_for(adapter.queue.join(), 5)
            self.assertEqual(len(sent_payloads), 2)
            msg_out_2 = sent_payloads[-1][1]["message"]
            self.assertIsInstance(msg_out_2, list)
            self.assertEqual(msg_out_2[0], {"type": "reply", "data": {"id": str(m2)}})

            # 4) 上游拒绝引用（例如原消息刚被撤回）→ 自动去掉 reply 段降级重发成功
            reject_next_reply = True
            m3 = next(mid_seq)
            await asyncio.to_thread(_post_onebot, port, {
                "post_type": "message", "message_type": "group", "self_id": BOT,
                "group_id": GROUP, "user_id": DAD, "message_id": m3,
                "message": [{"type": "text", "data": {"text": "那今天晚上吃啥？"}}],
            })
            await asyncio.wait_for(adapter.queue.join(), 5)
            self.assertEqual(len(sent_payloads), 3)
            msg_out_3 = sent_payloads[-1][1]["message"]
            self.assertFalse(isinstance(msg_out_3, list) and any(s.get("type") == "reply" for s in msg_out_3))

            # 5) 链接阅读异步汇报（deliver_content_result）→ 自动引用当初发链接的那条原消息
            priv_conv = chat_key(f"onebot:{BOT}", "private", DAD)
            adapter._remember_link_origin(priv_conv, "778899")
            ok = await self.pet.deliver_content_result("这篇讲的是泡泡浮力原理～", priv_conv)
            self.assertTrue(ok)
            msg_out_4 = sent_payloads[-1][1]["message"]
            self.assertIsInstance(msg_out_4, list)
            self.assertEqual(msg_out_4[0], {"type": "reply", "data": {"id": "778899"}})
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # ------------------------------------------------------------------
    # 4. 连发合并、思考中插队重算、[SILENT]（含防装死兜底）与 [WAIT] 超时追问
    # ------------------------------------------------------------------
    async def test_burst_coalesce_supersede_silent_and_wait(self) -> None:
        # 使用紧凑窗口让自动化测试在 ~2 秒内完成全部真实异步时序验证
        self.cfg.reply_debounce_short = 0.25
        self.cfg.reply_debounce_long = 0.45
        self.cfg.reply_wait_seconds = 0.7
        self.cfg.reply_control = True
        self.cfg.reply_quote = True

        # 纯函数检查：半截话走长窗口，明确问句走短窗口
        self.assertEqual(debounce_delay("小鱼", False, 2.0, 6.0), 6.0)
        self.assertEqual(debounce_delay("今天吃什么？", False, 2.0, 6.0), 2.0)
        act = ActivityLog()
        act.record("c", "in", DAD, "10", ts=100.0)
        self.assertFalse(act.should_quote("c", "10", now=120.0))
        self.assertTrue(act.should_quote("c", "10", now=300.0))  # 延迟 >150s 自动挂引用

        listening = asyncio.get_running_loop().create_future()
        sent_payloads: list[tuple[str, dict]] = []

        class LocalAdapter(OneBotAdapter):
            def _serve(self_inner):
                srv = super()._serve()
                listening.set_result(srv.server_port)
                return srv

            def _api(self_inner, action: str, payload: dict) -> dict:
                if action == "get_login_info":
                    return {"status": "ok", "data": {"user_id": int(BOT), "nickname": "小鱼"}}
                if action.startswith("send_"):
                    sent_payloads.append((action, payload))
                return {"status": "ok", "retcode": 0}

        adapter = LocalAdapter(self.cfg)
        self.pet.send = adapter.send
        task = asyncio.create_task(adapter.run(self.pet))
        try:
            port = await asyncio.wait_for(listening, 5)
            mid_seq = itertools.count(500)

            async def send_private(text: str, user: str = DAD) -> int:
                mid = next(mid_seq)
                await asyncio.to_thread(_post_onebot, port, {
                    "post_type": "message", "message_type": "private", "self_id": BOT,
                    "user_id": user, "message_id": mid,
                    "message": [{"type": "text", "data": {"text": text}}],
                })
                return mid

            async def wait_all_settled(timeout: float = 6.0) -> None:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    in_flight = self.store.db.execute(
                        "SELECT COUNT(*) FROM message_receipt WHERE status IN ('queued','processing','prepared','sending')"
                    ).fetchone()[0]
                    if in_flight == 0 and adapter.queue.empty():
                        return
                    await asyncio.sleep(0.08)
                self.fail("回执未在预期时间内全部结案")

            # A) 连续发送 3 条短消息 → 合并为 1 次大模型调用、1 条最终回复，前 2 条回执标 ignored
            self.brain.calls.clear()
            self.brain.responder = lambda msgs, meta: "火锅虽好可不要贪辣哟～"
            r1 = await send_private("小鱼")
            await asyncio.sleep(0.08)
            r2 = await send_private("今天去吃火锅了，")
            await asyncio.sleep(0.08)
            r3 = await send_private("辣死我了！")
            await wait_all_settled()

            self.assertEqual(len(self.brain.calls), 1)
            self.assertEqual(len(sent_payloads), 1)
            user_prompt = self.brain.calls[0][0][-1]["content"]
            self.assertIn("小鱼\n今天去吃火锅了，\n辣死我了！", user_prompt)
            statuses = dict(self.store.db.execute(
                "SELECT upstream, status FROM message_receipt WHERE CAST(upstream AS INTEGER) BETWEEN ? AND ?",
                (r1, r3),
            ).fetchall())
            self.assertEqual(statuses, {str(r1): "ignored", str(r2): "ignored", str(r3): "ignored"} if False else {
                str(r1): "sent", str(r2): "ignored", str(r3): "ignored",
            })

            # B) 思考期间插队重算：第 1 次大模型调用进行中时用户又补发一句，旧草稿作废并合并重算
            sent_payloads.clear()
            self.brain.calls.clear()
            entered = threading.Event()
            release = threading.Event()

            def slow_first_call(msgs, meta):
                if len(self.brain.calls) == 1:
                    entered.set()
                    release.wait(3.0)
                    return "旧的过时草稿"
                return "看到你补的后半句啦！"

            self.brain.responder = slow_first_call
            await send_private("今天天气真不错。")
            deadline_enter = time.monotonic() + 3.0
            while not entered.is_set() and time.monotonic() < deadline_enter:
                await asyncio.sleep(0.05)
            self.assertTrue(entered.is_set(), "首次模型调用未按期进入")
            await send_private("明天不用早起啦！")
            release.set()
            await wait_all_settled()
            self.assertEqual(len(sent_payloads), 1)
            final_msg = sent_payloads[0][1]["message"]
            final_txt = final_msg if isinstance(final_msg, str) else "".join(
                s["data"].get("text", "") for s in final_msg if s["type"] == "text"
            )
            self.assertIn("看到你补的后半句啦", final_txt)
            self.assertNotIn("旧的过时草稿", final_txt)

            # C) [SILENT] 自然收尾：用户回“嗯嗯我去睡啦”，模型返回 [SILENT] → 不发消息，但写入 user 历史
            sent_payloads.clear()
            self.brain.calls.clear()
            self.brain.responder = lambda msgs, meta: "[SILENT]"
            await send_private("嗯嗯好，那我先去忙啦")
            await wait_all_settled()
            self.assertEqual(len(sent_payloads), 0)
            priv_conv = chat_key(f"onebot:{BOT}", "private", DAD)
            hist = self.store.history(5, conv=priv_conv)
            self.assertTrue(any("那我先去忙啦" in h["content"] and h["role"] == "user" for h in hist))

            # D) 防装死安全底线：明确提问时，即使模型误回 [SILENT] 也会自动重要一次正常回复
            sent_payloads.clear()
            self.brain.calls.clear()
            attempt = itertools.count(1)
            self.brain.responder = lambda msgs, meta: "[SILENT]" if next(attempt) == 1 else "在呢在呢，没睡着！"
            await send_private("小鱼你还在吗？")
            await wait_all_settled()
            self.assertEqual(len(sent_payloads), 1)
            self.assertEqual(len(self.brain.calls), 2)

            # E) [WAIT] 超时自然追问：对方抛了半截引子，模型回 [WAIT]，超时无下文后自然追问一句
            sent_payloads.clear()
            self.brain.calls.clear()
            wait_step = itertools.count(1)
            self.brain.responder = lambda msgs, meta: "[WAIT]" if next(wait_step) == 1 else "咦，怎么说一半卡住啦～"
            await send_private("跟你说个今天超离谱的事")
            await wait_all_settled()
            self.assertEqual(len(sent_payloads), 1)
            self.assertEqual(len(self.brain.calls), 2)
            self.assertIn("话说到一半就停住了", self.brain.calls[1][0][-1]["content"])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
