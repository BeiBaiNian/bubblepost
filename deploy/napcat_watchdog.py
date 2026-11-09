#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NapCat 掉线看门狗。

QQ 被服务端踢下线之后，NapCat 进程通常还活着，只是不再登录：容器 `docker ps`
里依旧是 `Up`，但 OneBot 接口发消息一律失败，事件也不再上报。BubblePost 这边
看到的现象就是「宠物突然不说话」，而 systemd 不会重启任何东西，因为应用本身
没挂。

本脚本只做一件事：每 CHECK_INTERVAL 秒问一次 NapCat 到底还登不登录着，掉线
超过 FAIL_THRESHOLD 次就按 RESTART_CMD 重启容器（NapCat 重启后会用本地缓存的
快速登录票据自动登回去）。同时带每小时重启上限，避免反复登录取把 QQ 风控喂饱。

判定为「掉线」的三种情况：
  1. 接口不通 —— 容器挂了、QQ 进程崩了、端口没起来
  2. get_status 返回 online=false —— 进程在，但 QQ 会话已失效（被踢）
  3. get_login_info 拿不到 user_id —— 未登录状态

环境变量（都有默认值，与 deploy/install.sh 的部署参数对齐）：

  NAPCAT_API            OneBot HTTP 服务端地址  默认 http://127.0.0.1:5698
  NAPCAT_TOKEN          接口访问令牌            默认空
  CHECK_INTERVAL        轮询间隔（秒）          默认 60
  FAIL_THRESHOLD        连续几次判为掉线         默认 3
  RESTART_CMD           掉线后执行的命令        默认 docker restart napcat
  RECOVER_WAIT          重启后等待复检（秒）    默认 25
  MAX_RESTARTS_PER_HOUR 每小时最多重启几次      默认 4
  RESTART_COOLDOWN      两次重启最小间隔（秒）  默认 300
  ALERT_WEBHOOK         告警地址，留空不告警    默认空
  ALERT_ON_RECOVER      恢复时也发一条          默认 true
  DRY_RUN               true 时只记录不重启     默认 false

告警按 POST JSON {"text": ..., "msg": ...} 发送；如果目标只接受 GET，脚本会
在 POST 失败后退回 GET 该 URL（URL 里可以用 {msg} 占位）。
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or not value.strip() else value.strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    return _env(name, "1" if default else "0").lower() in ("1", "true", "yes", "on")


API = _env("NAPCAT_API", "http://127.0.0.1:5698").rstrip("/")
TOKEN = _env("NAPCAT_TOKEN", "")
CHECK_INTERVAL = max(10, _env_int("CHECK_INTERVAL", 60))
FAIL_THRESHOLD = max(1, _env_int("FAIL_THRESHOLD", 3))
RESTART_CMD = _env("RESTART_CMD", "docker restart napcat")
RECOVER_WAIT = max(0, _env_int("RECOVER_WAIT", 25))
MAX_RESTARTS_PER_HOUR = max(1, _env_int("MAX_RESTARTS_PER_HOUR", 4))
RESTART_COOLDOWN = max(0, _env_int("RESTART_COOLDOWN", 300))
ALERT_WEBHOOK = _env("ALERT_WEBHOOK", "")
ALERT_ON_RECOVER = _env_bool("ALERT_ON_RECOVER", True)
DRY_RUN = _env_bool("DRY_RUN", False)


def log(message: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


def call_api(action: str, payload: dict | None = None, timeout: int = 10) -> dict:
    body = json.dumps(payload or {}).encode("utf-8")
    request = urllib.request.Request(f"{API}/{action}", data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    if TOKEN:
        request.add_header("Authorization", f"Bearer {TOKEN}")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else {}


def probe() -> tuple[bool, str]:
    """返回 (是否在线, 说明)。"""
    try:
        status = call_api("get_status")
    except urllib.error.HTTPError as exc:
        return False, f"接口 HTTP {exc.code}（{API} 有响应但拒绝请求，检查 NAPCAT_TOKEN）"
    except Exception as exc:  # 连接被拒、超时、DNS、JSON 损坏
        return False, f"接口不可用：{type(exc).__name__}: {exc}"

    data = status.get("data") if isinstance(status, dict) else None
    if isinstance(data, dict):
        if data.get("online") is False:
            return False, "online=false（进程在跑，QQ 会话已失效，通常是被踢下线）"
        if data.get("good") is False:
            return False, f"good=false（{json.dumps(data, ensure_ascii=False)[:160]}）"

    try:
        info = call_api("get_login_info")
    except Exception as exc:
        return False, f"get_login_info 失败：{type(exc).__name__}: {exc}"

    payload = (info or {}).get("data") or {}
    user_id = payload.get("user_id") if isinstance(payload, dict) else None
    if not user_id:
        return False, "get_login_info 无 user_id（NapCat 已退出登录）"
    nickname = payload.get("nickname") or "?"
    return True, f"在线 uin={user_id} 昵称={nickname}"


def alert(text: str) -> None:
    if not ALERT_WEBHOOK:
        return
    body = json.dumps({"text": text, "msg": text, "content": text}).encode("utf-8")
    try:
        request = urllib.request.Request(ALERT_WEBHOOK, data=body, method="POST")
        request.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(request, timeout=10):
            pass
        return
    except Exception:
        pass
    try:
        url = ALERT_WEBHOOK.replace("{msg}", urllib.parse.quote(text))
        with urllib.request.urlopen(url, timeout=10):
            pass
    except Exception as exc:
        log(f"告警发送失败：{type(exc).__name__}: {exc}")


def restart_napcat() -> bool:
    if DRY_RUN:
        log(f"DRY_RUN：本应执行 {RESTART_CMD}")
        return True
    log(f"执行重启：{RESTART_CMD}")
    try:
        result = subprocess.run(
            RESTART_CMD,
            shell=True,
            capture_output=True,
            text=True,
            timeout=180,
        )
    except subprocess.TimeoutExpired:
        log("重启命令超时（180s）")
        return False
    tail = ((result.stdout or "") + (result.stderr or "")).strip().replace("\n", " ")
    log(f"重启返回码={result.returncode} {tail[:300]}")
    return result.returncode == 0


def main() -> int:
    log(
        f"启动：api={API} 间隔={CHECK_INTERVAL}s 阈值={FAIL_THRESHOLD} "
        f"重启命令={RESTART_CMD!r} 每小时上限={MAX_RESTARTS_PER_HOUR}"
    )
    fails = 0
    down = False
    restarts: list[float] = []

    while True:
        ok, detail = probe()

        if ok:
            if down:
                log(f"已恢复：{detail}")
                if ALERT_ON_RECOVER:
                    alert(f"NapCat 已恢复在线：{detail}")
            else:
                log(f"正常：{detail}")
            fails = 0
            down = False
        else:
            fails += 1
            log(f"异常 {fails}/{FAIL_THRESHOLD}：{detail}")
            if fails >= FAIL_THRESHOLD:
                if not down:
                    down = True
                    alert(f"NapCat 掉线（连续 {fails} 次）：{detail}")
                now = time.time()
                restarts = [stamp for stamp in restarts if now - stamp < 3600]
                if len(restarts) >= MAX_RESTARTS_PER_HOUR:
                    log(
                        f"最近一小时已重启 {len(restarts)} 次，达到上限，"
                        f"暂停重启（避免反复登录取触发风控）。需要人工扫码。"
                    )
                    alert(
                        "NapCat 一小时重启次数已达上限仍未登回，"
                        "请到 WebUI 扫码重新登录。"
                    )
                    fails = 0
                elif restarts and now - restarts[-1] < RESTART_COOLDOWN:
                    log(f"距上次重启不足 {RESTART_COOLDOWN}s，跳过本轮")
                else:
                    restart_napcat()
                    restarts.append(time.time())
                    fails = 0
                    if RECOVER_WAIT:
                        time.sleep(RECOVER_WAIT)
                        ok2, detail2 = probe()
                        log(("重启后已在线：" if ok2 else "重启后仍未登录：") + detail2)
                        if ok2:
                            down = False
                            if ALERT_ON_RECOVER:
                                alert(f"NapCat 重启后恢复：{detail2}")

        try:
            time.sleep(CHECK_INTERVAL)
        except KeyboardInterrupt:
            log("收到中断，退出")
            return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
