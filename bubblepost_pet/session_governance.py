"""一次性将能确定归属的旧会话合到实例的 OneBot 账号。"""
from __future__ import annotations

import hashlib
import json
import secrets

from . import article_dependencies as dependencies
from .conversation import account_route, chat_route, onebot_key, target_peer
from .memory_filter import memory_where

_MARKER = "onebot_context_v1"


def _routes(db, account):
    candidates = {"onebot:" + account} if account else set()
    for table in ("memory", "history", "diary", "content_binding"):
        for row in db.execute(f"SELECT DISTINCT conv FROM {table}"):
            candidates.add(chat_route(row[0]))
    for row in db.execute("SELECT DISTINCT account FROM message_receipt"):
        candidates.add("onebot:" + row[0])
    for row in db.execute("SELECT key FROM quota_cache WHERE key LIKE 'onebot_target:%'"):
        candidates.add("onebot:" + row[0].partition(":")[2])
    return {r for r in candidates if r.startswith("onebot:") and account_route(r)}


def _merge_bindings(db, route):
    # 不自动授权登录摘录，不修改请求的投递路由。
    rows = db.execute("SELECT b.item_id,b.conv FROM content_binding b JOIN content_item i ON i.id=b.item_id "
                      "WHERE i.source_scope='anonymous'").fetchall()
    affected = set()
    for item, old in rows:
        new = onebot_key(old, route)
        if old == new:
            continue
        affected.add(new)
        db.execute(
            "INSERT INTO content_binding(item_id,conv,origin,request_text,request_generation,requested_at,"
            "last_referenced_at,notify_status,notify_attempts,next_notify_at,last_error,is_current,"
            "last_reported_at,notes_saved) SELECT item_id,?,origin,request_text,request_generation,requested_at,"
            "last_referenced_at,notify_status,notify_attempts,next_notify_at,last_error,is_current,"
            "last_reported_at,notes_saved FROM content_binding WHERE conv=? AND item_id=? "
            "ON CONFLICT(item_id,conv) DO UPDATE SET requested_at=max(requested_at,excluded.requested_at),"
            "last_referenced_at=max(last_referenced_at,excluded.last_referenced_at),"
            "is_current=max(is_current,excluded.is_current),notes_saved=max(notes_saved,excluded.notes_saved),"
            "last_reported_at=max(last_reported_at,excluded.last_reported_at)", (new, old, item))
        db.execute("UPDATE content_request SET conv=? WHERE item_id=? AND conv=?", (new, item, old))
        db.execute("DELETE FROM content_binding WHERE item_id=? AND conv=?", (item, old))
    for conv in affected:
        db.execute("UPDATE content_binding SET is_current=0 WHERE conv=? AND is_current=1 AND item_id NOT IN "
                   "(SELECT item_id FROM content_binding WHERE conv=? AND is_current=1 "
                   "ORDER BY max(last_referenced_at,requested_at) DESC,item_id DESC LIMIT 1)", (conv, conv))


def bind_onebot(store, account=""):
    """已人工撤销、存在账号冲突或来源未知的记录原样保留。"""
    if account and not account_route("onebot:" + account):
        return ""
    with store.admin_memories(), store.atomic():
        route = store.state_value(_MARKER)
        if route:
            return route if not account or route == "onebot:" + account else ""
        routes = _routes(store.db, account)
        if len(routes) != 1:
            return ""
        route, = routes
        store.bind_old_context(route)
        _merge_bindings(store.db, route)
        sessions = store.state_value("article_semantic_sessions").split()
        updates = {_MARKER: route}
        if sessions:
            updates["article_semantic_sessions"] = "\n".join(dict.fromkeys(onebot_key(c, route) for c in sessions))
        store.set_state(updates)
    return route


def organize(store, filters, ids, destination, confirmation=""):
    """核对本次选中的未知来源，或清理筛选出的历史指令。两次提交之间数据变化则取消。"""
    route = store.onebot_route
    assigning = filters.get("conv") == "legacy" and filters.get("type") != "commands"
    if assigning:
        if not 1 <= len(ids) <= 100 or not target_peer(destination, route):
            raise ValueError("请勾选老数据并选择当前机器人的一个私聊或群聊")
    elif filters.get("type") != "commands":
        raise ValueError("请先筛选旧指令记忆或归属不明的老数据")
    where, args = memory_where(filters)
    if assigning:
        where += " AND id IN (" + ",".join("?" for _ in ids) + ")"
        args.extend(ids)
    with store.admin_memories(), store.atomic():
        rows = [dict(r) for r in store.db.execute("SELECT * FROM memory" + where + " ORDER BY id", args)]
        if not rows or (assigning and len(rows) != len(ids)):
            raise ValueError("记录不存在或已发生变化，请重新选择")
        if assigning and (any(r["kind"] == "diary" or r["scope"] != "legacy" for r in rows)
                          or dependencies.source_ids(store.db, "memory", ids)):
            raise ValueError("包含日记、阅读资料或已有归属，请单独核对")
        signature = hashlib.sha256(json.dumps([rows, destination], sort_keys=True).encode()).hexdigest()
        if not confirmation:
            return rows, signature
        if not secrets.compare_digest(signature.encode(), confirmation.encode()):
            raise ValueError("记录或归属已发生变化，请重新核对")
        if assigning:
            for row in rows:
                if hasattr(store, "review_context"):
                    current = store.admin_memory(row["id"])
                    store.review_context("memory", row["id"], current["pg_version"], "release", destination)
                else:
                    store.db.execute("UPDATE memory SET conv=?,scope=? WHERE id=?",
                                     (destination, destination.partition(":")[0], row["id"]))
        else:
            store.admin_delete_memories([row["id"] for row in rows])
        return rows, signature
