"""群聊冒烟测试：验证 @ 检测、群内回复、私聊回复互不干扰。

运行：python tools/smoke_group.py
"""
from __future__ import annotations

import asyncio
import http.client
import json
import itertools
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bubblepost_pet.adapters import OneBotAdapter  # noqa: E402
from bubblepost_pet.brain import Brain  # noqa: E402
from bubblepost_pet.config import Config  # noqa: E402
from bubblepost_pet.life import Pet  # noqa: E402
from bubblepost_pet.store import Store  # noqa: E402

PORT = 5797
BOT = "10003"
OWNER = "10001"
GROUP = "111222333"
MESSAGE_IDS = itertools.count(1)


def post(event: dict) -> int:
    body = json.dumps({"message_id": next(MESSAGE_IDS), **event}, ensure_ascii=False).encode()
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
    c.request("POST", "/", body=iter([body[:30], body[30:]]),
              headers={"Content-Type": "application/json"}, encode_chunked=True)
    r = c.getresponse()
    r.read()
    return r.status


async def main() -> int:
    cfg = Config()
    cfg.api_key = ""
    cfg.adapter = "onebot"
    cfg.onebot_listen_port = PORT
    cfg.owner_ids = (OWNER,)
    cfg.group_require_at = True
    cfg.db_path = os.path.join(tempfile.mkdtemp(prefix="bubblepost-pet-group-"), "t.db")

    store = Store(cfg.db_path)
    pet = Pet(cfg, store, Brain(cfg), None)  # type: ignore[arg-type]
    adapter = OneBotAdapter(cfg)
    pet.send = adapter.send

    sent: list[tuple[str, dict]] = []
    def fake_api(action: str, payload: dict) -> dict:
        if action == "get_login_info":
            return {"status": "ok", "data": {"user_id": BOT}}
        if action.startswith("send_"):
            sent.append((action, payload))
        return {"status": "ok"}

    adapter._api = fake_api  # type: ignore[assignment]
    adapter.self_id = BOT
    adapter.nickname = "测试昵称"

    task = asyncio.create_task(adapter.run(pet))
    await asyncio.sleep(0.6)
    base = {"post_type": "message", "self_id": BOT, "user_id": OWNER,
            "sender": {"user_id": OWNER}}

    # 1. 群里没 @ 我 -> 应该不回
    post({**base, "message_type": "group", "group_id": GROUP,
          "message": [{"type": "text", "data": {"text": "随便聊聊"}}]})
    await asyncio.sleep(1.0)
    print("① 群里未 @  -> 发送次数:", len(sent), "(期望 0)")

    # 2. 群里 @ 我 -> 应该群回复
    post({**base, "message_type": "group", "group_id": GROUP,
          "message": [{"type": "at", "data": {"qq": BOT}},
                      {"type": "text", "data": {"text": " 在吗"}}]})
    await asyncio.sleep(1.5)
    print("② 群里 @ 我  -> 动作:", sent[-1][0] if sent else None,
          "group_id:", (sent[-1][1].get("group_id") if sent else None))
    group_ok = bool(sent) and sent[-1][0] == "send_group_msg"

    # 3. 私聊 -> 应该私聊回复
    n = len(sent)
    post({**base, "message_type": "private",
          "message": [{"type": "text", "data": {"text": "私聊一下"}}]})
    await asyncio.sleep(1.5)
    print("③ 私聊      -> 动作:", sent[-1][0] if len(sent) > n else None,
          "user_id:", (sent[-1][1].get("user_id") if len(sent) > n else None))
    private_ok = len(sent) > n and sent[-1][0] == "send_private_msg"

    # 4. 群里 @ 被 NapCat 转成纯文本 -> 也要认
    n = len(sent)
    post({**base, "message_type": "group", "group_id": GROUP,
          "message": [{"type": "text", "data": {"text": f"@{adapter.nickname} 介绍一下自己"}}]})
    await asyncio.sleep(1.5)
    text_at_ok = len(sent) > n and sent[-1][0] == "send_group_msg"
    print("④ 文本@昵称  -> 动作:", sent[-1][0] if len(sent) > n else None)

    # 5. 群里 @ 它查统计 -> 应该回一条群消息
    n = len(sent)
    post({**base, "message_type": "group", "group_id": GROUP,
          "message": [{"type": "at", "data": {"qq": BOT}},
                      {"type": "text", "data": {"text": " /stats"}}]})
    await asyncio.sleep(1.5)
    stats_ok = len(sent) > n and sent[-1][0] == "send_group_msg"
    print("⑤ 群里 /stats -> 动作:", sent[-1][0] if len(sent) > n else None)

    # 6. 私聊查额度 -> 应该走私聊
    n = len(sent)
    post({**base, "message_type": "private",
          "message": [{"type": "text", "data": {"text": "/quota"}}]})
    await asyncio.sleep(1.5)
    quota_ok = len(sent) > n and sent[-1][0] == "send_private_msg"
    print("⑥ 私聊 /quota -> 动作:", sent[-1][0] if len(sent) > n else None)

    task.cancel()
    ok = group_ok and private_ok and text_at_ok and stats_ok and quota_ok
    print("SMOKE:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
