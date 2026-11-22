"""QQ 通道状态聚合、请求代数与恢复策略离线测试。"""
from __future__ import annotations

import json
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bubblepost_pet.config import Config  # noqa: E402
from bubblepost_pet.qq_channel import QQChannel, QQOperationError  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []
QR = "https://qrcode.example.invalid/login?ticket=not-for-diagnostics"


def check(name: str, ok: bool, note: str = "") -> None:
    CHECKS.append((name, bool(ok), note))


class FakeClient:
    def __init__(self) -> None:
        self.status = {
            "isLogin": False, "isOffline": False, "loginPhase": "waiting_qrcode",
            "qrLoginAccepted": False, "coreReady": False, "qrcodeurl": QR, "loginError": "",
        }
        self.refresh_calls = 0
        self.quick_calls: list[str] = []
        self.auto_calls: list[str] = []
        self.restart_calls = 0
        self.fail_quick = False
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block_status = False

    def check_login_status(self):
        if self.block_status:
            self.entered.set()
            self.release.wait(2)
        return dict(self.status)

    def get_qrcode(self):
        return QR

    def refresh_qrcode(self):
        self.refresh_calls += 1
        return {"qrcode": QR, "restarting": False}

    def quick_login_list(self):
        return [{"uin": "12345678", "nickName": "历史鱼", "isQuickLogin": True}]

    def auto_login_account(self):
        return self.auto_calls[-1] if self.auto_calls else "12345678"

    def set_auto_login_account(self, uin):
        self.auto_calls.append(str(uin))

    def quick_login(self, uin):
        self.quick_calls.append(str(uin))
        if self.fail_quick:
            from bubblepost_pet.napcat_client import NapCatAPIError
            raise NapCatAPIError("快速登录会话已失效")

    def login_info(self):
        return {"uin": "12345678", "nick": "在线鱼", "online": True, "avatarUrl": "https://qlogo.example/avatar"}

    def restart(self):
        self.restart_calls += 1


def config() -> Config:
    cfg = Config()
    cfg.napcat_managed = True
    cfg.napcat_webui_token = "server-secret"
    cfg.napcat_reconnect_grace_seconds = 10
    cfg.napcat_restart_cooldown_seconds = 30
    cfg.napcat_max_restarts_per_hour = 2
    return cfg


def main() -> int:
    now = [1000.0]
    fake = FakeClient()
    channel = QQChannel(config(), client=fake, onebot_probe=lambda: True, clock=lambda: now[0])
    state = channel.poll()
    check("等待扫码状态聚合", state["phase"] == "waiting_qrcode" and state["qrcode"] == QR)
    check("历史账号脱敏", state["quick_accounts"][0]["uin"] == "12****78"
          and "12345678" not in json.dumps(state["quick_accounts"]))
    diagnostic_text = json.dumps(channel.diagnostics(), ensure_ascii=False)
    check("诊断不含二维码和密钥", QR not in diagnostic_text and "server-secret" not in diagnostic_text
          and "qrcode" not in channel.diagnostics())

    fake.status.update({"loginPhase": "reconnecting", "qrcodeurl": ""})
    channel.poll(allow_recovery=False)
    before = fake.refresh_calls
    try:
        channel.start_qrcode(refresh=True)
        rejected = False
    except QQOperationError as exc:
        rejected = exc.code == "reconnecting"
    check("重连时禁止重复刷新", rejected and fake.refresh_calls == before)

    # 阻塞一次旧轮询，在期间取消；旧结果不得覆盖取消后的新代数。
    fake.status.update({"loginPhase": "waiting_qrcode", "qrcodeurl": QR})
    fake.block_status = True
    generation = channel.status()["request_generation"]
    worker = threading.Thread(target=lambda: channel.poll(allow_recovery=False))
    worker.start()
    fake.entered.wait(1)
    cancelled = channel.cancel()
    fake.release.set()
    worker.join(timeout=2)
    check("取消递增请求代数", cancelled["request_generation"] == generation + 1)
    check("旧轮询不覆盖新操作", channel.status()["phase"] == "cancelled" and "qrcode" not in channel.status())

    fake.block_status = False
    channel.poll(allow_recovery=False)
    shown = channel.start_qrcode(refresh=True)
    check("手动刷新展示二维码", shown["phase"] == "waiting_qrcode" and shown["qrcode"] == QR)
    account_id = shown["quick_accounts"][0]["id"]
    quick = channel.quick_login(account_id)
    check(" opaque 账号 ID 快速登录".replace(" ", ""), fake.quick_calls[-1] == "12345678"
          and quick["phase"] == "quick_login" and fake.auto_calls[-1] == "12345678")

    fake.status.update({"isLogin": True, "coreReady": True, "loginPhase": "ready", "qrcodeurl": ""})
    online = channel.poll(force_accounts=True)
    check("上线状态与账号信息", online["phase"] == "online" and online["account"]["uin"] == "12****78"
          and online["account"]["nickname"] == "在线鱼" and online["onebot"]["ok"])
    check("上线清除二维码", "qrcode" not in online)

    fake.status.update({"isLogin": False, "isOffline": True, "coreReady": False, "loginPhase": "offline"})
    channel.poll(allow_recovery=False)
    now[0] += 11
    recovering = channel.poll()
    check("掉线宽限后自动重启", fake.restart_calls == 1 and recovering["recovery"]["pending_quick_login"])
    channel.poll()
    check("重启冷却内不重复重启", fake.restart_calls == 1)

    fake.fail_quick = True
    quick_before = len(fake.quick_calls)
    fake.status["loginPhase"] = "reconnecting"
    now[0] += 21
    waiting = channel.poll()
    check("重连期间不触发快速登录", len(fake.quick_calls) == quick_before
          and waiting["recovery"]["pending_quick_login"])
    fake.status["loginPhase"] = "offline"
    fallback = channel.poll()
    check("快速登录失败转单次扫码", len(fake.quick_calls) >= 2 and fallback["phase"] == "waiting_qrcode"
          and fallback["qrcode"] == QR and not fallback["recovery"]["pending_quick_login"])

    # 没有历史会话时，自动建码也有独立频率上限。
    fake2 = FakeClient()
    fake2.status.update({"isOffline": True, "loginPhase": "offline", "qrcodeurl": ""})
    fake2.auto_login_account = lambda: ""  # type: ignore[method-assign]
    cfg2 = config(); cfg2.napcat_auto_login_uin = ""; cfg2.napcat_reconnect_grace_seconds = 0
    channel2 = QQChannel(cfg2, client=fake2, onebot_probe=lambda: True, clock=lambda: now[0])
    channel2.poll()
    channel2.poll()
    check("无会话自动建码限频", fake2.refresh_calls == 1)

    # 重启后的真实上游通常先回到 waiting_qrcode，不能在本地一直显示 restarting。
    recovered = FakeClient()
    resumed = QQChannel(config(), client=recovered, onebot_probe=lambda: True, clock=lambda: now[0])
    resumed.poll()
    resumed.restart()
    now[0] += 21
    resumed.poll()
    resumed.poll()
    check("重启后回到扫码页只尝试一次历史会话", recovered.quick_calls == ["12345678"])

    scanned = FakeClient()
    manual = QQChannel(config(), client=scanned, onebot_probe=lambda: True, clock=lambda: now[0])
    manual.poll()
    manual.restart()
    scanned.status["loginPhase"] = "qrcode_scanned"
    now[0] += 22
    confirming = manual.poll()
    check("手机确认优先于排队的历史登录", confirming["phase"] == "qrcode_scanned" and not confirming["can_refresh"]
          and not confirming["recovery"]["pending_quick_login"] and not scanned.quick_calls)
    try:
        manual.start_qrcode(refresh=True)
        rejected = False
    except QQOperationError as exc:
        rejected = exc.code == "login_in_progress"
    check("手机确认期间不刷新正在确认的二维码", rejected and not scanned.refresh_calls)

    for error, phase in (("二维码已过期，请刷新", "qrcode_expired"), ("需要短信安全验证", "verification_required"),
                         ("操作过于频繁", "login_limited")):
        locked = FakeClient()
        locked.status.update(isOffline=True, loginPhase="offline", loginError=error + " private-marker")
        channel3 = QQChannel(config(), client=locked, clock=lambda: now[0])
        state = channel3.poll()
        locked.status["loginError"] = ""
        now[0] += 600
        waiting = channel3.poll()
        check(phase + " 保留人工提示并暂停自动操作", state["phase"] == waiting["phase"] == phase
              and "private-marker" not in json.dumps(state, ensure_ascii=False) and "qrcode" not in waiting
              and not locked.restart_calls and not locked.quick_calls and not locked.refresh_calls)
        locked.status.update(isOffline=False, loginPhase="waiting_qrcode")
        check(phase + " 可由本人重新获取二维码", channel3.start_qrcode(refresh=True).get("qrcode") == QR)

    from bubblepost_pet.napcat_client import NapCatUnavailable
    def lost_response(_uin):
        raise NapCatUnavailable("请求超时")
    uncertain = FakeClient()
    uncertain.quick_login = lost_response
    stalled = QQChannel(config(), client=uncertain, clock=lambda: now[0])
    stalled.poll()
    stalled.restart()
    now[0] += 21
    for _ in range(3):
        result = stalled.poll()
    check("快速登录响应丢失后只查询状态", result["phase"] == "quick_uncertain" and uncertain.refresh_calls == 0
          and uncertain.restart_calls == 1)

    starts = []
    dead = QQChannel(config(), client=FakeClient(), process_probe=lambda: False,
                     process_starter=lambda: starts.append(1), clock=lambda: now[0])
    dead.poll(); dead.poll()
    check("进程死亡拉起限频", len(starts) == 1 and dead.status()["process"] == "unreachable")

    class StartingClient(FakeClient):
        def check_login_status(self):
            from bubblepost_pet.napcat_client import NapCatUnavailable
            raise NapCatUnavailable("NapCat 服务不可达")

    alive_starts = []
    starting = QQChannel(config(), client=StartingClient(), process_probe=lambda: True,
                         process_starter=lambda: alive_starts.append(1), clock=lambda: now[0])
    starting.poll()
    check("进程存活但 API 未就绪不重复拉起", not alive_starts)

    ok_all = True
    for name, ok, note in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {note}")
        ok_all = ok_all and ok
    print(f"\n{len(CHECKS)} 项检查｜SMOKE: {'PASS' if ok_all else 'FAIL'}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
