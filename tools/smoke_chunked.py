"""冒烟测试：用 chunked 编码模拟 NapCat 的 HTTP 上报，验证能收到事件且不 RST。

运行：python tools/smoke_chunked.py
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import json
import os
import sys
import tempfile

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
    cfg.onebot_listen_port = 5798
    cfg.onebot_token = "smoke-chunked-token"
    cfg.db_path = os.path.join(tempfile.mkdtemp(prefix="bubblepost-pet-chunk-"), "t.db")

    store = Store(cfg.db_path)
    pet = Pet(cfg, store, Brain(cfg), None)  # type: ignore[arg-type]
    adapter = OneBotAdapter(cfg)
    pet.send = adapter.send

    sent: list[tuple[str, dict]] = []
    adapter._api = lambda a, p: ({"data": {"user_id": 10003}} if a == "get_login_info" else
                                 sent.append((a, p)) or {"status": "ok"})  # type: ignore[assignment]

    task = asyncio.create_task(adapter.run(pet))
    await asyncio.sleep(0.6)

    event = {
        "self_id": 10003, "message_id": 1,
        "post_type": "message",
        "message_type": "private",
        "user_id": 10001,
        "message": [{"type": "text", "data": {"text": "chunked 测试"}}],
        "sender": {"user_id": 10001},
    }
    payload = json.dumps(event, ensure_ascii=False).encode("utf-8")
    signature = hmac.new(cfg.onebot_token.encode(), payload, hashlib.sha1).hexdigest()

    # 关键：不设 Content-Length，让 http.client 走 chunked
    conn = http.client.HTTPConnection("127.0.0.1", 5798, timeout=5)
    conn.request(
        "POST", "/",
        body=iter([payload[:20], payload[20:]]),
        headers={"Content-Type": "application/json", "x-self-id": "10003",
                 "X-Signature": "sha1=" + signature},
        encode_chunked=True,
    )
    resp = conn.getresponse()
    body = resp.read()
    print("状态码:", resp.status)
    print("响应体:", body)

    await asyncio.sleep(1.2)
    task.cancel()
    print("发送记录:", sent)
    ok = resp.status == 200 and bool(sent)
    print("SMOKE:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
