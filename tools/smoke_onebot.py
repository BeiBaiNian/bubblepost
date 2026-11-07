"""端到端冒烟测试：模拟 NapCat 把一条 QQ 消息 POST 给我们，验证收 → 想 → 发 的链路。

不连真的 QQ，只把发送接口换成本地记录器。
运行：python tools/smoke_onebot.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bubblepost_pet.adapters import OneBotAdapter  # noqa: E402
from bubblepost_pet.brain import Brain  # noqa: E402
from bubblepost_pet.config import Config  # noqa: E402
from bubblepost_pet.life import Pet  # noqa: E402
from bubblepost_pet.store import Store  # noqa: E402


async def main() -> int:
    cfg = Config()
    cfg.api_key = ""
    cfg.adapter = "onebot"
    cfg.onebot_listen_port = 5799
    cfg.onebot_token = ""
    cfg.db_path = os.path.join(tempfile.mkdtemp(prefix="bubblepost-pet-smoke-"), "smoke.db")
    cfg.onebot_group_reply = False

    store = Store(cfg.db_path)
    pet = Pet(cfg, store, Brain(cfg), None)  # type: ignore[arg-type]
    adapter = OneBotAdapter(cfg)
    pet.send = adapter.send

    sent: list[tuple[str, dict]] = []

    def fake_api(action: str, payload: dict) -> dict:
        sent.append((action, payload))
        return {"status": "ok"}

    adapter._api = fake_api  # type: ignore[assignment]

    task = asyncio.create_task(adapter.run(pet))
    await asyncio.sleep(0.6)

    event_ts = int(time.time()) - 3600
    event = {
        "post_type": "message",
        "message_type": "private",
        "time": event_ts,
        "user_id": 10001,
        "message": [
            {"type": "text", "data": {"text": "在吗，今天吃得怎么样"}},
        ],
        "sender": {"user_id": 10001, "nickname": "主人"},
    }
    body = json.dumps(event, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:5799/", data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        print("HTTP 应答:", resp.read().decode())
    await asyncio.sleep(1.5)

    task.cancel()
    print("调用记录:", sent)
    print("最后目标:", adapter.private_target)
    print(pet.describe())
    row = store.db.execute(
        "SELECT ts FROM history WHERE conv='private:10001' AND role='user' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    time_ok = row is not None and abs(float(row["ts"]) - event_ts) < 0.001
    print("OneBot 原始时间入库:", "PASS" if time_ok else "FAIL")
    ok = any(action == "send_private_msg" for action, _payload in sent) and time_ok
    print("SMOKE:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
