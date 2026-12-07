"""通过真实回环 HTTP 回调验证 OneBot 的收发、排队、过滤和脱敏日志。

不连真的 QQ，只把发送接口换成本地记录器。
运行：python tools/smoke_onebot.py
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout, suppress
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bubblepost_pet.adapters import OneBotAdapter  # noqa: E402
from bubblepost_pet.brain import Brain  # noqa: E402
from bubblepost_pet.config import Config  # noqa: E402
from bubblepost_pet.life import Pet  # noqa: E402
from bubblepost_pet.qq_channel import QQChannel  # noqa: E402
from bubblepost_pet.store import Store  # noqa: E402


TOKEN = "only-a-smoke-token"
OWNER = "800000000001"
PRIVATE_TEXT = "smoke-private-body"


def post(port: int, payload: dict | bytes, token: str | None = TOKEN,
         signature_token: str | None = TOKEN) -> str:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if signature_token is not None:
        digest = hmac.new(signature_token.encode(), body, hashlib.sha1).hexdigest()
        headers["X-Signature"] = "sha1=" + digest
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("POST", "/?smoke-private-query", body=body, headers=headers)
        resp = conn.getresponse()
        assert resp.status == 200 and resp.read() == b'{"status":"ok"}'
        trace = resp.getheader("X-BubblePost-Trace", "")
        assert re.fullmatch(r"[0-9a-f]{16}", trace), "回调缺少 trace"
        return trace
    finally:
        conn.close()


async def check(temp: str, logs: io.StringIO) -> None:
    cfg = Config(api_key="", adapter="onebot", onebot_listen_port=0, onebot_token=TOKEN,
                 db_path=os.path.join(temp, "smoke.db"), owner_ids=(OWNER,),
                 sticker_dir=os.path.join(temp, "stickers"), persona_file="", family_file="")
    store = Store(cfg.db_path)
    pet = Pet(cfg, store, Brain(cfg), None)  # type: ignore[arg-type]
    listening = asyncio.get_running_loop().create_future()
    sent = []
    outcomes: list[dict | Exception] = []

    class LocalAdapter(OneBotAdapter):
        def _serve(self):
            server = super()._serve()
            listening.set_result(server.server_port)
            return server

        def _api(self, action: str, payload: dict) -> dict:
            if action == "get_login_info":
                return {"data": {"user_id": 800000000002, "nickname": "smoke-private-nick"}}
            if action == "get_msg":
                raise HTTPError("http://localhost/smoke-private-url", 403, "smoke-private-detail", {}, None)
            assert action == "send_private_msg" and str(payload["user_id"]) == OWNER
            sent.append(action)
            result = outcomes.pop(0) if outcomes else {"status": "ok", "retcode": 0}
            if isinstance(result, Exception):
                raise result
            return result

    adapter = LocalAdapter(cfg)
    pet.send = adapter.send
    task = asyncio.create_task(adapter.run(pet))
    event_ts = int(time.time()) - 3600
    event = {"post_type": "message", "message_type": "private", "time": event_ts,
             "message_id": 1234, "user_id": OWNER,
             "message": [{"type": "text", "data": {"text": PRIVATE_TEXT}}]}
    lifecycle = {"post_type": "meta_event", "meta_event_type": "lifecycle", "sub_type": "connect"}

    def log_for(trace: str) -> str:
        return "\n".join(line for line in logs.getvalue().splitlines() if f"trace={trace} " in line)

    try:
        port = await asyncio.wait_for(listening, 5)

        async def deliver(payload: dict | bytes, token: str | None = TOKEN,
                          signature_token: str | None = TOKEN) -> str:
            trace = await asyncio.to_thread(post, port, payload, token, signature_token)
            await asyncio.wait_for(adapter.queue.join(), 5)
            return log_for(trace)

        for payload, token, signature_token, reason in (
            (event, None, None, "auth_missing"),
            (event, "smoke-wrong-token", None, "auth_mismatch"),
            (event, None, "smoke-wrong-signature-token", "auth_mismatch"),
            (b"", TOKEN, TOKEN, "empty_body"), (b"{", TOKEN, TOKEN, "invalid_json"),
            (b"[]", TOKEN, TOKEN, "not_object"), ({}, TOKEN, TOKEN, "missing_post_type"),
        ):
            lines = await deliver(payload, token, signature_token)
            assert f"stage=rejected reason={reason}" in lines and "stage=queued" not in lines, reason

        signature_only = await deliver(lifecycle, None, TOKEN)
        assert "stage=auth_valid method=signature" in signature_only
        assert "stage=queued" in signature_only and "reason=non_message" in signature_only
        bearer_only = await deliver(lifecycle, TOKEN, None)
        assert "stage=auth_valid method=bearer" in bearer_only
        assert "stage=queued" in bearer_only and "reason=non_message" in bearer_only

        heartbeat = await deliver({**lifecycle, "meta_event_type": "heartbeat"})
        assert "stage=heartbeat" in heartbeat
        unknown = await deliver({"post_type": "smoke-private-kind", "message_type": PRIVATE_TEXT})
        assert "post_type=other" in unknown and "reason=non_message" in unknown

        # 故意占住事件循环直到 HTTP 返回。此时只可能观察到 HTTP 线程的阶段。
        probe = post(port, lifecycle)
        assert "stage=accepted" in log_for(probe) and "stage=queued" not in log_for(probe)
        await asyncio.sleep(0)
        await asyncio.wait_for(adapter.queue.join(), 5)
        assert "stage=dequeued post_type=meta_event" in log_for(probe)
        assert "stage=skipped reason=non_message" in log_for(probe)

        # 消费者正在等待上一条回复时，第二个回调仍能入队。
        started = asyncio.Event()
        resume = asyncio.Event()
        original_reply = pet.reply

        async def slow_reply(*args, **kwargs):
            started.set()
            await resume.wait()
            return await original_reply(*args, **kwargs)

        with (patch.object(pet, "reply", slow_reply),
              patch.object(pet.brain, "mock", False),
              patch.object(pet.brain, "chat", return_value="收到啦。")):
            first = await asyncio.to_thread(post, port, event)
            await asyncio.wait_for(started.wait(), 5)
            waiting = await asyncio.to_thread(post, port, lifecycle)
            assert first != waiting and "stage=queued" in log_for(waiting)
            for _ in range(50):
                if "reason=non_message" in log_for(waiting):
                    break
                await asyncio.sleep(0.01)
            assert "reason=non_message" in log_for(waiting), "慢聊天阻塞独立通道事件"
            resume.set()
            await asyncio.wait_for(adapter.queue.join(), 5)
        assert "stage=skipped reason=non_message" in log_for(waiting)
        assert "stage=send_result action=send_private_msg outcome=ok" in log_for(first)
        row = store.db.execute("SELECT ts FROM history WHERE conv=? AND role='user' ORDER BY id DESC LIMIT 1",
                               ("private:onebot:800000000002:" + OWNER,)).fetchone()
        assert row and abs(float(row["ts"]) - event_ts) < 0.001, "原始消息时间未保留"

        assert "reason=duplicate" in await deliver(event)
        assert "reason=owner_not_allowed" in await deliver({**event, "message_id": 2, "user_id": "800000000003"})
        assert "reason=require_at" in await deliver({**event, "message_id": 3, "group_id": "800000000004"})
        assert len(sent) == 1

        outcomes.extend([{"status": "failed", "retcode": 1200}, TimeoutError("smoke-private-error")])
        assert "outcome=failed retcode=1200" in await deliver({**event, "message_id": 4, "message": "/state"})
        lines = await deliver({**event, "message_id": 5, "message": "/state"})
        assert "outcome=unknown error=TimeoutError" in lines and "stage=handler_error" in lines
        lines = await deliver({**event, "message_id": 6, "message": "[CQ:reply,id=smoke-private-id]/state"})
        assert "stage=quote_lookup" in lines and "stage=quote_error error=HTTPError http_status=403" in lines
        assert "outcome=ok" in lines
        assert len(sent) == 4 and not task.done(), "发送次数或消费任务状态异常"

        # 和生产入口一样，让看门狗与接收器共用事件循环，只替换同步的 NapCat 查询。
        cfg.napcat_watchdog_seconds = 1
        channel = QQChannel(cfg, client=object())
        loop = asyncio.get_running_loop()
        poll_times: list[float] = []
        second_poll = asyncio.Event()

        def poll():
            poll_times.append(time.monotonic())
            if len(poll_times) == 2:
                cfg.napcat_watchdog_seconds = 60
                loop.call_soon_threadsafe(second_poll.set)

        with patch.object(channel, "poll", poll):
            watchdog = asyncio.create_task(channel.run())
            # 事件循环本身若被阻塞，asyncio 的测试超时也不会运行。
            rescue = threading.Timer(8, channel.close)
            rescue.start()
            try:
                await asyncio.wait_for(second_poll.wait(), 5)
                assert poll_times[1] - poll_times[0] >= 0.9, "看门狗跳过了轮询间隔"
                lines = await deliver({**event, "message_id": 7, "message": "/state"}, None, TOKEN)
                for stage in ("accepted", "queued", "dequeued", "send_result"):
                    assert f"stage={stage} " in lines, stage
                assert "outcome=ok" in lines and len(sent) == 5 and not watchdog.done()
                await asyncio.to_thread(channel.close)
                await asyncio.wait_for(watchdog, 2)
                await asyncio.wait_for(channel.run(), 2)
                assert len(poll_times) == 2, "关闭后仍触发了轮询"
            finally:
                rescue.cancel()
                channel.close()
                watchdog.cancel()
                await asyncio.gather(watchdog, return_exceptions=True)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        store.db.close()


async def main() -> int:
    # 即使只有一个工作线程，空闲的看门狗也应给 OneBot 的发送请求留出它。
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
    logs = io.StringIO()
    with tempfile.TemporaryDirectory(prefix="bubblepost-onebot-") as temp, redirect_stdout(logs):
        await check(temp, logs)
    output = logs.getvalue()
    assert "stage=consumer_ready" in output and "stage=consumer_stopped" in output
    assert "signature_present=1" in output
    for private in (TOKEN, OWNER, PRIVATE_TEXT, "smoke-wrong-token", "smoke-wrong-signature-token",
                    "smoke-private-", "800000000002", "800000000003", "800000000004"):
        assert private not in output, "日志含测试私有字段"
    assert "sha1=" not in output, "日志含 HMAC 签名"
    print("SMOKE: PASS（Bearer/HMAC 鉴权、入队与消费、看门狗等待期间收发、跨线程关闭、过滤、发送结果、日志脱敏）")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
