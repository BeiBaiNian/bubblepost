"""记忆隔离 + 统计/额度的冒烟测试（不联网，不需要 API Key）。

运行：python tools/smoke_isolation.py

覆盖：
1. 老库升级：补 scope/conv 列，老 chat 记成 legacy（默认不召回）
2. 三个会话（私聊 A、私聊 B、群 G）互不串记忆、互不串历史
3. 主动消息按「下一句发到哪」记账，不污染别的会话
4. 日记不参与聊天召回
5. 每次模型调用的 usage 都落库，额度按 allowance 累加
6. 官方用量响应的多种结构都能解析
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bubblepost_pet.brain import Brain  # noqa: E402
from bubblepost_pet.config import Config  # noqa: E402
from bubblepost_pet.life import Pet  # noqa: E402
from bubblepost_pet.quota import Quota, parse_remote_usage, parse_zen_usage  # noqa: E402
from bubblepost_pet.report import quota_text, stats_text  # noqa: E402
from bubblepost_pet.store import Store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, note: str = "") -> None:
    CHECKS.append((name, bool(ok), note))


class FakeBrain:
    """假大脑：返回固定台词，并按每次调用吐一条 usage。"""

    def __init__(self) -> None:
        self.usage_hook = None
        self.calls: list[tuple[str, str, str]] = []
        self.allowance = 0.0005

    def chat(self, messages, *, max_tokens=None, temperature=None, json_mode=False,
             purpose="chat", conv="", scene=""):
        self.calls.append((purpose, conv, scene))
        if self.usage_hook:
            self.usage_hook(
                {
                    "model": "glm-5.3-flash",
                    "prompt_tokens": 1000,
                    "completion_tokens": 200,
                    "total_tokens": 1200,
                    "cached_tokens": 0,
                    "reasoning_tokens": 0,
                    "cost": 0.0,
                    "allowance": self.allowance,
                    "billing_source": "go",
                },
                {"purpose": purpose, "conv": conv, "scene": scene},
            )
        if json_mode:
            return json.dumps({"action": "idle", "text": "", "thought": "fake"})
        return "（假鱼吐了个泡泡）"


def test_migration(tmp: str) -> None:
    path = os.path.join(tmp, "old.db")
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE memory(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL,
            weight REAL NOT NULL DEFAULT 1.0
        );
        CREATE TABLE history(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL, role TEXT NOT NULL, text TEXT NOT NULL
        );
        """
    )
    now = time.time()
    con.execute("INSERT INTO memory(ts,kind,text,weight) VALUES(?,?,?,?)",
                (now, "chat", "oldchatmark", 0.9))
    con.execute("INSERT INTO memory(ts,kind,text,weight) VALUES(?,?,?,?)",
                (now, "play", "oldplaymark", 1.0))
    con.execute("INSERT INTO memory(ts,kind,text,weight) VALUES(?,?,?,?)",
                (now, "diary", "olddiarymark", 0.7))
    con.execute("INSERT INTO history(ts,role,text) VALUES(?,?,?)",
                (now, "user", "oldhistmark"))
    con.commit()
    con.close()

    store = Store(path)
    cols = {r["name"] for r in store.db.execute("PRAGMA table_info(memory)")}
    check("老库补列", {"scope", "conv"} <= cols, ",".join(sorted(cols)))
    rows = {r["text"]: r for r in store.recent_memories(10)}
    check("老 chat 标 legacy", rows.get("oldchatmark", {}).get("scope") == "legacy",
          str(rows.get("oldchatmark", {}).get("scope")))
    check("老 play 标 self", rows.get("oldplaymark", {}).get("scope") == "self",
          str(rows.get("oldplaymark", {}).get("scope")))
    check("老 diary 标 journal", rows.get("olddiarymark", {}).get("scope") == "journal",
          str(rows.get("olddiarymark", {}).get("scope")))
    check("老历史不串新会话", store.history(10, "private:new") == [],
          f"{len(store.history(10, 'private:new'))} 条")


async def test_isolation(cfg: Config, tmp: str) -> None:
    store = Store(os.path.join(tmp, "iso.db"))
    brain = FakeBrain()
    sent: list[str] = []

    async def send(text: str) -> None:
        sent.append(text)

    pet = Pet(cfg, store, brain, send)  # type: ignore[arg-type]
    async def send_to_conv(text: str, conv: str) -> bool:
        await send(text)
        return True
    pet.conv_sender = send_to_conv
    pet.conv_provider = lambda: "private:A"

    await pet.reply("私聊A暗号 alphamark", scene="private", conv="private:A")
    await pet.reply("私聊B暗号 gammamark", scene="private", conv="private:B")
    await pet.reply("群聊暗号 betamark", scene="group", conv="group:G")

    def hits(mark: str, conv: str) -> bool:
        return any(mark in m for m in store.recall(mark, 12, conv=conv))

    check("A 能召回 A", hits("alphamark", "private:A"))
    check("A 不召回 B", not hits("gammamark", "private:A"))
    check("A 不召回群", not hits("betamark", "private:A"))
    check("群不召回 A", not hits("alphamark", "group:G"))
    check("群不召回 B", not hits("gammamark", "group:G"))
    check("B 不召回群", not hits("betamark", "private:B"))

    hist_a = " ".join(h["content"] for h in store.history(20, "private:A"))
    hist_b = " ".join(h["content"] for h in store.history(20, "private:B"))
    hist_g = " ".join(h["content"] for h in store.history(20, "group:G"))
    check("A 历史独立", "gammamark" not in hist_a and "betamark" not in hist_a)
    check("群历史独立", "alphamark" not in hist_g and "gammamark" not in hist_g)
    check("B 历史独立", "alphamark" not in hist_b and "betamark" not in hist_b)

    # 主动消息跟着「下一句的目标」走
    pet.conv_provider = lambda: "group:G"
    await pet._say("主动冒个泡 saymark", kind="talk", conv="group:G")
    hist_g2 = " ".join(h["content"] for h in store.history(20, "group:G"))
    hist_a2 = " ".join(h["content"] for h in store.history(20, "private:A"))
    check("主动消息进群历史", "saymark" in hist_g2)
    check("主动消息不进私聊", "saymark" not in hist_a2)
    say_scopes = [
        r["scope"] for r in store.recent_memories(20) if "saymark" in str(r["text"])
    ]
    check("主动消息记忆归属群", say_scopes == ["group"], str(say_scopes))

    # 日记只进日记本
    await pet.write_diary(conv="private:A")
    diary_leak = store.recall("日记", 12, conv="group:G")
    check("日记不进聊天召回", not any("日记" in m and "假鱼" in m for m in diary_leak))

    # usage：每次 chat 一条
    calls = len(brain.calls)
    summ = store.usage_summary(0)
    check("调用次数与 usage 对齐", summ["calls"] == calls, f"{summ['calls']}/{calls}")
    check("allowance 累加", abs(summ["allowance"] - calls * brain.allowance) < 1e-9,
          f"{summ['allowance']:.5f}")
    check("token 累加", summ["total_tokens"] == calls * 1200, str(summ["total_tokens"]))

    # 额度窗口
    q = Quota(cfg, store)
    rep = q.report(allow_remote=False)
    w = q.report(allow_remote=False)["windows"]
    used_5h = calls * brain.allowance
    check("5h 上限 $12", abs(w["5h"]["limit"] - 12) < 0.01, f"${w['5h']['limit']:.2f}")
    check("周上限 $30", abs(w["week"]["limit"] - 30) < 0.01, f"${w['week']['limit']:.2f}")
    check("月上限 $60", abs(w["month"]["limit"] - 60) < 0.01, f"${w['month']['limit']:.2f}")
    check("5h 已用吻合", abs(w["5h"]["used"] - used_5h) < 1e-9,
          f"${w['5h']['used']:.5f}")
    check("剩余=上限-已用",
          abs(w["5h"]["remaining"] - (12 - used_5h)) < 1e-9,
          f"${w['5h']['remaining']:.5f}")
    check("额度文本", "5小时" in quota_text(rep) and "本周" in quota_text(rep))
    check("统计文本", "今天" in stats_text(store, cfg) and "5小时" in stats_text(store, cfg))

    # 记录一下三个会话的用量分布
    by_conv = {r["conv"]: r["calls"] for r in store.usage_by_conv(0)}
    check("用量按会话分开", all(c in by_conv for c in ("private:A", "private:B", "group:G")),
          str(by_conv))


def test_remote_parse() -> None:
    shapes = [
        {"windows": {"5h": {"used": 1.5, "limit": 12}, "weekly": {"used": 4, "limit": 30}}},
        {"data": [{"window": "5-hour", "used": "$2.50", "limit": "$12.00"},
                  {"period": "month", "usage": 10, "max": 60}]},
        {"go": {"five_hour": {"used": 0.5, "remaining": 11.5, "limit": 12}}},
    ]
    parsed = [parse_remote_usage(s) for s in shapes]
    check("远程结构 1", parsed[0]["5h"]["used"] == 1.5 and parsed[0]["week"]["limit"] == 30)
    check("远程结构 2", parsed[1]["5h"]["used"] == 2.5 and parsed[1]["month"]["used"] == 10)
    check("远程结构 3", parsed[2]["5h"]["used"] == 0.5)


def test_zen_parse() -> None:
    """官方 /zen/go/v1/usage 响应：percent 制 + resetsAt + 限流状态。"""
    payload = {
        "usage": {
            "rolling": {"status": "ok", "percent": 25.0, "resetsAt": "2030-01-01T00:00:00Z"},
            "weekly": {"status": "rate-limited", "percent": 100.0, "resetsAt": "2030-01-08T00:00:00Z"},
            "monthly": {"status": "ok", "percent": 10.0, "resetsAt": "2030-02-01T00:00:00Z"},
        }
    }
    caps = {"5h": 12.0, "week": 30.0, "month": 60.0, "30d": 60.0}
    z = parse_zen_usage(payload, caps)
    check("官方结构 5h 换算", z.get("5h") and abs(z["5h"]["used"] - 3.0) < 1e-9
          and abs(z["5h"]["limit"] - 12.0) < 1e-9, str(z.get("5h")))
    check("官方结构 周限流", bool(z.get("week") and z["week"].get("limited"))
          and abs(z["week"]["percent"] - 100.0) < 1e-9)
    check("官方结构 月剩余", z.get("month") and abs(60.0 - z["month"]["used"] - 54.0) < 1e-9)
    check("官方结构 重置时间", z.get("5h") and z["5h"].get("reset_at") is not None)
    check("官方结构 非 Go 订阅", parse_zen_usage({"error": "forbidden"}, caps) == {})
    # 30d 官方不提供，解析结果里不该有
    check("官方结构 无 30d", "30d" not in z)


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="bubblepost-pet-iso-")
    cfg = Config()
    cfg.api_key = ""
    cfg.model = "glm-5.3-flash"
    cfg.go_usage_probe = False
    cfg.memory_isolation = True
    cfg.legacy_memory_recall = False

    test_migration(tmp)
    asyncio.run(test_isolation(cfg, tmp))
    test_remote_parse()
    test_zen_parse()

    ok_all = True
    for name, ok, note in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {note}")
        ok_all = ok_all and ok
    print(f"\n{len(CHECKS)} 项检查｜SMOKE: {'PASS' if ok_all else 'FAIL'}")
    print(f"临时库：{tmp}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
