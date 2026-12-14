"""内容库持久化：原文分块、会话权限、任务通知与汇报去重。

表结构由 :mod:`store` 统一创建。本模块只负责内容相关操作，避免继续扩大 Store。
"""
from __future__ import annotations

import hashlib
import heapq
import json
import time
from typing import Any, Callable
from uuid import uuid4

from . import article_dependencies as dependencies
from .store import Store, _tokens
from .conversation import chat_route, shared_scope

CONTENT_PAGE_SIZE = 30


def item_version(row: Any) -> str:
    values = [row["id"], row["generation"], row["status"], row["updated_at"]]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


class ContentStore:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.db = store.db
        self._lock = store._lock
        self.report_destination: Callable[[], tuple[str, str]] = lambda: ("unverified", "")
        self.shared_conversation: Callable[[], str] = lambda: "self"

    @staticmethod
    def _row(row: Any) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def recover(self) -> None:
        """进程异常退出后，把认领中的工作恢复为可重试状态。"""
        with self._lock, self.db:
            self.db.execute(
                "UPDATE content_item SET status=CASE WHEN attempts>=3 THEN 'failed' "
                "WHEN text<>'' THEN 'fetched' ELSE 'queued' END,generation=generation+1,next_retry_at=0,updated_at=? "
                "WHERE status IN ('fetching','summarizing')",
                (time.time(),),
            )
            self.db.execute(
                "UPDATE content_report SET status='unknown',next_retry_at=0,"
                "last_error='进程重启时投递结果未知，未自动重发' WHERE status='sending'"
            )
            self.db.execute(
                "UPDATE content_request SET status='unknown',last_error='投递时进程退出' WHERE status='sending'"
            )
            self.db.execute(
                "UPDATE content_request SET status='pending',attempts=MAX(0,attempts-1) WHERE status='preparing'"
            )

    def enqueue(self, canonical_url: str, conv: str, origin: str = "user",
                platform: str = "web", request_text: str = "", *, parent_id: str = "",
                route: str = "", source_scope: str = "anonymous") -> tuple[dict[str, Any], bool]:
        now = time.time()
        origin = "auto" if origin == "auto" else "user"
        conv = conv or ("self" if origin == "auto" else "private:default")
        with self.store.atomic():
            if origin == "auto" and dependencies.auto_blocked(self.db, canonical_url):
                raise ValueError("该来源已删除，自主阅读已跳过")
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO content_item(canonical_url,source_scope,platform,created_at,updated_at) "
                "VALUES(?,?,?,?,?)",
                (canonical_url, source_scope, platform or "web", now, now),
            )
            row = self.db.execute(
                "SELECT * FROM content_item WHERE canonical_url=? AND source_scope=?", (canonical_url, source_scope)
            ).fetchone()
            assert row is not None
            item_id = int(row["id"])
            created = inserted.rowcount == 1
            if origin == "user":
                request = self.db.execute(
                    "INSERT OR IGNORE INTO content_request(parent_id,item_id,conv,route,request_text,requested_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (parent_id or uuid4().hex, item_id, conv, route, request_text, now),
                )
                if not request.rowcount:
                    return dict(row), False
                # A new request can add or replace a binding that deletion would remove.
                self.db.execute("UPDATE content_item SET updated_at=? WHERE id=?", (now, item_id))
                self.db.execute("UPDATE content_binding SET is_current=0 WHERE conv=?", (conv,))
                self.db.execute(
                    "INSERT INTO content_binding(item_id,conv,origin,requested_at,last_referenced_at,"
                    "is_current) VALUES(?,?,?,?,?,1) "
                    "ON CONFLICT(item_id,conv) DO UPDATE SET origin='user',"
                    "requested_at=excluded.requested_at,last_referenced_at=excluded.last_referenced_at,"
                    "is_current=1",
                    (item_id, conv, origin, now, now),
                )
                if row["status"] in ("failed", "rate_limited") and int(row["attempts"]) >= 3:
                    self.db.execute(
                        "UPDATE content_item SET status=CASE WHEN text<>'' THEN 'fetched' ELSE 'queued' END,"
                        "generation=generation+1,attempts=0,next_retry_at=0,last_error='',updated_at=? WHERE id=?",
                        (now, item_id),
                    )
            else:
                self.db.execute(
                    "INSERT OR IGNORE INTO content_binding(item_id,conv,origin,requested_at,"
                    "last_referenced_at,notify_status,is_current) VALUES(?,?,'auto',?,?,'none',0)",
                    (item_id, self.shared_conversation(), now, now),
                )
            fresh = self.db.execute("SELECT * FROM content_item WHERE id=?", (item_id,)).fetchone()
        return dict(fresh), created

    def enqueue_auto_new(self, canonical_url: str, platform: str = "web") -> dict[str, Any] | None:
        """只在同一事务新建内容时绑定auto，绝不收养并发提交的用户内容。"""
        now = time.time()
        with self.store.atomic():
            if dependencies.auto_blocked(self.db, canonical_url):
                return None
            cur = self.db.execute(
                "INSERT OR IGNORE INTO content_item(canonical_url,source_scope,platform,created_at,updated_at) "
                "VALUES(?,'anonymous',?,?,?)",
                (canonical_url, platform or "web", now, now),
            )
            if cur.rowcount != 1:
                return None
            item_id = int(cur.lastrowid)
            self.db.execute(
                "INSERT INTO content_binding(item_id,conv,origin,requested_at,last_referenced_at,"
                "notify_status,is_current) VALUES(?,?,'auto',?,?,'none',0)",
                (item_id, self.shared_conversation(), now, now),
            )
            row = self.db.execute("SELECT * FROM content_item WHERE id=?", (item_id,)).fetchone()
            return dict(row)

    def get(self, item_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM content_item WHERE id=?", (item_id,)).fetchone()
        return self._row(row)

    def was_erased(self, canonical_url: str) -> bool:
        with self._lock:
            return dependencies.auto_blocked(self.db, canonical_url)

    def by_url(self, canonical_url: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM content_item WHERE canonical_url=? AND source_scope='anonymous'", (canonical_url,)
            ).fetchone()
        return self._row(row)

    def items_page(self, start: float | None, end: float | None, status: str,
                   page: int) -> tuple[list[dict[str, Any]], int, int]:
        conditions = []
        params: list[Any] = []
        if start is not None:
            conditions.append("created_at>=?")
            params.append(start)
        if end is not None:
            conditions.append("created_at<?")
            params.append(end)
        if status:
            conditions.append("status=?")
            params.append(status)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        with self._lock:
            total = self.db.execute("SELECT COUNT(*) FROM content_item" + where, params).fetchone()[0]
            page = max(1, min(page, (total + CONTENT_PAGE_SIZE - 1) // CONTENT_PAGE_SIZE))
            rows = self.db.execute(
                "SELECT id,title,platform,canonical_url,status,content_kind,summary,last_error,"
                "generation,created_at,updated_at FROM content_item" + where +
                " ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?",
                [*params, CONTENT_PAGE_SIZE, (page - 1) * CONTENT_PAGE_SIZE],
            ).fetchall()
        return [dict(row) for row in rows], total, page

    def update_item(self, item_id: int, *, title: str, author: str, summary: str,
                    reflection: str, topics: list[str], text: str,
                    chunks: list[Any] | None = None) -> bool:
        """人工修正已完成内容；正文变化时由调用方同时提供重新生成的分块。"""
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT status,text FROM content_item WHERE id=?", (item_id,)
            ).fetchone()
            if row is None or row["status"] != "ready":
                raise ValueError("只有已读完且未被删除的内容可以编辑")
            text = text.strip()
            if not text:
                raise ValueError("正文不能为空")
            text_changed = text != str(row["text"] or "")
            if text_changed and not chunks:
                raise ValueError("正文变化后必须重新生成有效分块")
            content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest() if text_changed else None
            assignments = "title=?,author=?,summary=?,reflection=?,topics_json=?,text=?,updated_at=?,generation=generation+1"
            params: list[Any] = [
                title.strip(), author.strip(), summary.strip(), reflection.strip(),
                json.dumps(topics[:6], ensure_ascii=False), text, time.time(),
            ]
            if content_hash is not None:
                assignments += ",content_hash=?"
                params.append(content_hash)
            params.append(item_id)
            self.db.execute(
                f"UPDATE content_item SET {assignments} WHERE id=? AND status='ready'", params
            )
            if text_changed:
                self.db.execute("DELETE FROM content_chunk WHERE item_id=?", (item_id,))
                self.db.executemany(
                    "INSERT INTO content_chunk(item_id,seq,text,start_ms,end_ms) VALUES(?,?,?,?,?)",
                    [
                        (item_id, int(c.seq), c.text, int(c.start_ms), int(c.end_ms))
                        for c in (chunks or [])
                    ],
                )
            return True

    def delete(self, item_id: int) -> bool:
        item = self.get(item_id)
        return bool(item and self.delete_selected({item_id: item_version(item)})[0])

    def delete_selected(self, selected: dict[int, str]) -> tuple[int, dict[int, str]]:
        if not 1 <= len(selected) <= CONTENT_PAGE_SIZE:
            raise ValueError(f"请选择 1 至 {CONTENT_PAGE_SIZE} 条内容")
        skipped: dict[int, str] = {}
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for item_id, version in selected.items():
                row = self.db.execute(
                    "SELECT id,generation,status,updated_at FROM content_item WHERE id=?", (item_id,)
                ).fetchone()
                if row is None:
                    skipped[item_id] = "已删除"
                    continue
                if dependencies.pending_review(self.db, item_id):
                    skipped[item_id] = "请先核对旧存档与文章的关联"
                    continue
                if row["status"] in ("fetching", "summarizing"):
                    skipped[item_id] = "正在处理"
                    continue
                period = f"item:{item_id}"
                sending = self.db.execute(
                    "SELECT 1 FROM content_request WHERE item_id=? AND status='sending' "
                    "UNION ALL SELECT 1 FROM content_report WHERE kind='share' AND period=? AND status='sending' LIMIT 1",
                    (item_id, period),
                ).fetchone()
                if sending or dependencies.sending(self.db, item_id):
                    skipped[item_id] = "正在投递"
                    continue
                if item_version(row) != version:
                    skipped[item_id] = "自勾选后已更新"
                    continue
                dependencies.erase(self.db, item_id)
        return len(selected) - len(skipped), skipped

    def retry(self, item_id: int) -> bool:
        now = time.time()
        with self._lock, self.db:
            cur = self.db.execute(
                "UPDATE content_item SET status=CASE WHEN text<>'' THEN 'fetched' ELSE 'queued' END,"
                "generation=generation+1,attempts=0,next_retry_at=0,last_error='',updated_at=? "
                "WHERE id=? AND source_scope<>'legacy'",
                (now, item_id),
            )
            if not cur.rowcount:
                return False
            self.db.execute(
                "UPDATE content_request SET status='pending',attempts=0,next_notify_at=0,last_error='' "
                "WHERE item_id=? AND status='failed'", (item_id,)
            )
            return cur.rowcount > 0

    def claim_item(self, parent_id: str = "", route: str | None = None) -> dict[str, Any] | None:
        now = time.time()
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT * FROM content_item WHERE source_scope<>'legacy' AND next_retry_at<=? AND attempts<3 AND "
                "(status IN ('queued','fetched','failed','rate_limited')) "
                "AND (source_scope='anonymous' OR ? IS NULL OR EXISTS (SELECT 1 FROM content_request r "
                "WHERE r.item_id=content_item.id AND r.route=?)) "
                "AND (?='' OR EXISTS(SELECT 1 FROM content_request r WHERE r.item_id=content_item.id AND r.parent_id=?)) "
                "ORDER BY id LIMIT 1",
                (now, route, route, parent_id, parent_id),
            ).fetchone()
            if row is None:
                return None
            status = "summarizing" if row["text"] or row["content_kind"] == "metadata" else "fetching"
            self.db.execute(
                "UPDATE content_item SET status=?,generation=generation+1,attempts=attempts+1,updated_at=? WHERE id=?",
                (status, now, row["id"]),
            )
            fresh = self.db.execute("SELECT * FROM content_item WHERE id=?", (row["id"],)).fetchone()
        return dict(fresh)

    def save_fetched(self, item_id: int, *, platform: str, title: str, author: str,
                     text: str, content_kind: str, content_hash: str,
                     chunks: list[Any], expected_generation: int) -> dict[str, Any]:
        now = time.time()
        with self._lock, self.db:
            cur = self.db.execute(
                "UPDATE content_item SET platform=?,title=?,author=?,status='summarizing',text=?,"
                "content_kind=?,content_hash=?,fetched_at=?,updated_at=?,last_error='' "
                "WHERE id=? AND generation=?",
                (platform, title, author, text, content_kind, content_hash, now, now,
                 item_id, expected_generation),
            )
            if cur.rowcount != 1:
                raise RuntimeError("内容任务已被新的重试替代，丢弃旧抓取结果")
            self.db.execute("DELETE FROM content_chunk WHERE item_id=?", (item_id,))
            self.db.executemany(
                "INSERT INTO content_chunk(item_id,seq,text,start_ms,end_ms) VALUES(?,?,?,?,?)",
                [
                    (item_id, int(c.seq), str(c.text), int(getattr(c, "start_ms", 0)),
                     int(getattr(c, "end_ms", 0)))
                    for c in chunks
                ],
            )
            return dict(self.db.execute("SELECT * FROM content_item WHERE id=?", (item_id,)).fetchone())

    def mark_blocked(self, item_id: int, status: str, error: str, expected_generation: int) -> None:
        """需要本人操作或动态浏览器时不消耗失败次数，也不被 worker 自动认领。"""
        if status not in ("auth_required", "manual_verification_required", "browser_required"):
            raise ValueError("无效的内容阻塞状态")
        with self._lock, self.db:
            self.db.execute(
                "UPDATE content_item SET status=?,attempts=MAX(0,attempts-1),next_retry_at=0,"
                "last_error=?,updated_at=? WHERE id=? AND generation=?",
                (status, error[:500], time.time(), item_id, expected_generation),
            )

    def resume_auth_blocked(self, platform: str) -> list[int]:
        """授权成功后恢复该平台所有等待任务，并为用户请求重新排队完成通知。"""
        resumed: list[int] = []
        now = time.time()
        with self._lock, self.db:
            rows = self.db.execute(
                "SELECT id FROM content_item WHERE platform=? AND source_scope='anonymous' AND status IN "
                "('auth_required','manual_verification_required')",
                (platform,),
            ).fetchall()
            for row in rows:
                item_id = int(row["id"])
                self.db.execute(
                    "UPDATE content_item SET status=CASE WHEN text<>'' AND content_kind<>'metadata' "
                    "THEN 'fetched' ELSE 'queued' END,generation=generation+1,attempts=0,"
                    "next_retry_at=0,last_error='',updated_at=? WHERE id=?",
                    (now, item_id),
                )
                resumed.append(item_id)
                self.db.execute(
                    "UPDATE content_request SET status='pending',attempts=0,next_notify_at=0 "
                    "WHERE item_id=? AND status IN ('sent','failed')", (item_id,)
                )
        return resumed

    def mark_rate_limited(self, item_id: int, error: str, expected_generation: int) -> None:
        now = time.time()
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT attempts FROM content_item WHERE id=? AND generation=?",
                (item_id, expected_generation),
            ).fetchone()
            if row is None:
                return
            delay = min(21600, 900 * max(1, int(row["attempts"])))
            self.db.execute(
                "UPDATE content_item SET status='rate_limited',last_error=?,next_retry_at=?,updated_at=? "
                "WHERE id=? AND generation=?",
                (error[:500], now + delay, now, item_id, expected_generation),
            )

    def mark_failed(self, item_id: int, error: str, expected_generation: int) -> None:
        now = time.time()
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT attempts FROM content_item WHERE id=? AND generation=?",
                (item_id, expected_generation),
            ).fetchone()
            if row is None:
                return
            attempts = int(row["attempts"])
            delay = min(900, 30 * max(1, attempts))
            self.db.execute(
                "UPDATE content_item SET status='failed',last_error=?,next_retry_at=?,updated_at=? "
                "WHERE id=? AND generation=?",
                (error[:500], now + delay, now, item_id, expected_generation),
            )

    def mark_ready(self, item_id: int, summary: str, reflection: str,
                   topics: list[str], expected_generation: int) -> None:
        now = time.time()
        with self._lock, self.db:
            cur = self.db.execute(
                "UPDATE content_item SET status='ready',summary=?,reflection=?,topics_json=?,"
                "summarized_at=?,updated_at=?,last_error='',next_retry_at=0 WHERE id=? AND generation=?",
                (summary, reflection, json.dumps(topics, ensure_ascii=False), now, now,
                 item_id, expected_generation),
            )
            if cur.rowcount != 1:
                raise RuntimeError("内容任务已被新的重试替代，丢弃旧总结结果")

    def chunks(self, item_id: int, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM content_chunk WHERE item_id=? ORDER BY seq LIMIT ?",
                (item_id, max(1, min(2000, limit))),
            ).fetchall()
        return [dict(r) for r in rows]

    def _pg_article_reads(self):
        check = getattr(self.db, "can_read_persisted_articles", None)
        return check is not None and check()

    def search_chunks(self, item_id: int, query: str, limit: int = 3, *, conv: str = "") -> list[dict[str, Any]]:
        q = set(_tokens(query))
        def scores():
            after = -1
            while True:
                if conv and self._pg_article_reads():
                    from .pg_article_index import visible_chunks
                    rows = visible_chunks(self.db, conv, item_id, after)
                else:
                    with self._lock:
                        if conv and not self.visible_item(item_id, conv):
                            return
                        rows = self.db.execute(
                            "SELECT * FROM content_chunk WHERE item_id=? AND seq>? ORDER BY seq LIMIT 128",
                            (item_id, after),
                        ).fetchall()
                if not rows:
                    return
                for row in rows:
                    overlap = len(q.intersection(_tokens(row["text"])))
                    if overlap:
                        yield overlap, dict(row)
                after = rows[-1]["seq"]
        selected = heapq.nlargest(max(1, limit), scores(), key=lambda pair: pair[0])
        selected.sort(key=lambda pair: pair[1]["seq"])
        return [row for _score, row in selected]

    def summary_chunks(self, item_id: int, *, conv: str = "") -> list[dict]:
        if conv and self._pg_article_reads():
            from .pg_article_index import visible_chunks
            return visible_chunks(self.db, conv, item_id, ends=True)
        with self._lock:
            if conv and not self.visible_item(item_id, conv):
                return []
            rows = self.db.execute(
                "SELECT * FROM content_chunk WHERE item_id=? AND seq IN "
                "((SELECT MIN(seq) FROM content_chunk WHERE item_id=?),"
                "(SELECT MAX(seq) FROM content_chunk WHERE item_id=?)) ORDER BY seq", (item_id, item_id, item_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def current(self, conv: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT i.*,b.conv binding_conv,b.origin binding_origin FROM content_binding b "
                "JOIN content_item i ON i.id=b.item_id WHERE b.conv=? AND b.is_current=1 "
                "AND i.source_scope='anonymous' AND i.status='ready' ORDER BY b.last_referenced_at DESC LIMIT 1",
                (conv,),
            ).fetchone()
        return self._row(row)

    def visible_titles(self, conv: str):
        after = 0
        if self._pg_article_reads():
            from .pg_article_index import visible_articles
            while rows := visible_articles(self.db, conv, after):
                for row in rows:
                    yield {k: row[k] for k in ("id", "title", "generation")}
                after = rows[-1]["id"]
            return
        while True:
            with self._lock:
                rows = self.db.execute(
                    "SELECT i.id,i.title,i.generation FROM content_item i WHERE i.id>? AND i.status='ready' "
                    "AND i.source_scope='anonymous' AND EXISTS (SELECT 1 FROM content_binding b "
                    "WHERE b.item_id=i.id AND b.conv IN (?,?)) ORDER BY i.id LIMIT 128",
                    (after, conv, shared_scope(chat_route(conv))),
                ).fetchall()
            if not rows:
                return
            yield from rows
            after = rows[-1]["id"]

    def visible_item(self, item_id: int, conv: str) -> dict[str, Any] | None:
        if self._pg_article_reads():
            from .pg_article_index import visible_articles
            rows = visible_articles(self.db, conv, item_id=item_id)
            return rows[0] if rows else None
        with self._lock:
            row = self.db.execute(
                "SELECT i.* FROM content_item i WHERE i.id=? AND i.status='ready' AND i.source_scope='anonymous' "
                "AND EXISTS (SELECT 1 FROM content_binding b WHERE b.item_id=i.id AND b.conv IN (?,?))",
                (item_id, conv, shared_scope(chat_route(conv))),
            ).fetchone()
        return self._row(row)

    def visible_version(self, item_id: int, conv: str, generation: int) -> bool:
        if self._pg_article_reads():
            item = self.visible_item(item_id, conv)
            return item is not None and item["generation"] == generation
        with self._lock:
            return self.db.execute(
                "SELECT 1 FROM content_item i WHERE i.id=? AND i.generation=? AND i.status='ready' "
                "AND i.source_scope='anonymous' AND EXISTS (SELECT 1 FROM content_binding b "
                "WHERE b.item_id=i.id AND b.conv IN (?,?))",
                (item_id, generation, conv, shared_scope(chat_route(conv))),
            ).fetchone() is not None

    def touch(self, item_id: int, conv: str, make_current: bool = True) -> None:
        now = time.time()
        with self._lock, self.db:
            if not self.db.execute("SELECT 1 FROM content_binding WHERE item_id=? AND conv=?", (item_id, conv)).fetchone():
                return
            if make_current:
                self.db.execute("UPDATE content_binding SET is_current=0 WHERE conv=?", (conv,))
            self.db.execute(
                "UPDATE content_binding SET last_referenced_at=?,is_current=? WHERE item_id=? AND conv=?",
                (now, 1 if make_current else 0, item_id, conv),
            )

    def recent_for_conv(self, conv: str, limit: int = 10,
                        auto_only: bool = False) -> list[dict[str, Any]]:
        sql = (
            "SELECT i.*,b.conv binding_conv,b.origin binding_origin,b.requested_at binding_ts "
            "FROM content_binding b JOIN content_item i ON i.id=b.item_id "
            "WHERE i.status='ready' AND i.source_scope='anonymous' AND b.conv IN (?,?)"
        )
        params: list[Any] = [conv, shared_scope(chat_route(conv))]
        if auto_only:
            sql += " AND b.origin='auto'"
        sql += " ORDER BY COALESCE(i.summarized_at,b.requested_at) DESC LIMIT ?"
        params.append(max(1, min(50, limit)))
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def release_notification(self, request_id: int, delay: int = 5) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE content_request SET status='pending',attempts=MAX(0,attempts-1),next_notify_at=? "
                            "WHERE id=? AND status='preparing'", (time.time() + delay, request_id))

    def claim_notification(self, route: str = "", parent_id: str = "", *, prepare: bool = False) -> dict[str, Any] | None:
        now = time.time()
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT i.*,r.conv binding_conv,r.attempts notify_attempts,r.requested_at binding_ts,"
                "r.request_text,r.id request_generation,r.route,r.parent_id FROM content_request r "
                "JOIN content_binding b ON b.item_id=r.item_id AND b.conv=r.conv JOIN content_item i ON i.id=r.item_id "
                "WHERE i.source_scope<>'legacy' AND r.route=? AND (?='' OR r.parent_id=?) "
                "AND r.status='pending' AND r.next_notify_at<=? AND r.attempts<3 AND (i.status IN "
                "('ready','auth_required','manual_verification_required','browser_required') "
                "OR (i.status IN ('failed','rate_limited') AND i.attempts>=3)) "
                "ORDER BY r.id LIMIT 1",
                (route, parent_id, parent_id, now),
            ).fetchone()
            if row is None:
                return None
            self.db.execute(
                "UPDATE content_request SET status=?,attempts=attempts+1 WHERE id=?",
                ("preparing" if prepare else "sending", row["request_generation"]),
            )
            notice = dict(row)
            # parent_id 指向实际发链接的回执。即使同一会话有多个任务或重启，也能分别引用。
            parent = notice["parent_id"]
            if route.startswith("onebot:") and parent.startswith("onebot:"):
                original = self.db.execute(
                    "SELECT upstream FROM message_receipt WHERE id=? AND account=? AND conv=?",
                    (parent.removeprefix("onebot:"), route.removeprefix("onebot:"), notice["binding_conv"]),
                ).fetchone()
                if original and original[0].isascii() and original[0].isdigit():
                    notice["reply_to"] = original[0]
        return notice

    def begin_notification_delivery(self, notice: dict) -> bool:
        with self.store.atomic():
            changed = self.db.execute(
                "UPDATE content_request SET status='sending' WHERE id=? AND status='preparing' AND route=? "
                "AND item_id=? AND conv=? AND EXISTS (SELECT 1 FROM content_item i JOIN content_binding b "
                "ON i.id=b.item_id WHERE i.id=content_request.item_id AND b.conv=content_request.conv "
                "AND i.generation=? AND i.status=? AND i.source_scope=?)",
                (notice["request_generation"], notice["route"], notice["id"], notice["binding_conv"],
                 notice["generation"], notice["status"], notice["source_scope"]),
            ).rowcount
            if not changed:
                self.release_notification(notice["request_generation"])
            return bool(changed)

    def move_owner_requests(self, item: dict, conv: str, credential: str) -> None:
        """Give owner-only login reads a separate copy, retaining each request ID."""
        scope = f"login:{credential}:{conv}"
        with self.store.atomic():
            pending = self.db.execute(
                "SELECT 1 FROM content_request WHERE item_id=? AND conv=? AND status='pending' "
                "AND route=? LIMIT 1", (item["id"], conv, chat_route(conv)),
            ).fetchone()
            if not pending:
                return
            now = time.time()
            self.db.execute(
                "INSERT OR IGNORE INTO content_item(canonical_url,source_scope,platform,created_at,updated_at) "
                "VALUES(?,?,?,?,?)", (item["canonical_url"], scope, item["platform"], now, now),
            )
            target = self.db.execute(
                "SELECT id FROM content_item WHERE canonical_url=? AND source_scope=?", (item["canonical_url"], scope)
            ).fetchone()[0]
            self.db.execute(
                "INSERT OR IGNORE INTO content_binding(item_id,conv,origin,requested_at,last_referenced_at,is_current) "
                "VALUES(?,?,'user',?,?,0)", (target, conv, now, now),
            )
            self.db.execute(
                "UPDATE content_request SET item_id=? WHERE item_id=? AND conv=? AND status='pending' "
                "AND route=?", (target, item["id"], conv, chat_route(conv)),
            )

    def finish_notification(self, item_id: int, conv: str, ok: bool, error: str = "",
                            expected_request_generation: int = 0) -> None:
        now = time.time()
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT attempts FROM content_request WHERE item_id=? AND conv=? AND status IN ('sending','preparing') AND id=?",
                (item_id, conv, expected_request_generation),
            ).fetchone()
            if row is None:
                return
            attempts = int(row["attempts"])
            if ok:
                self._record_notification_sent(expected_request_generation, item_id, conv, now)
            else:
                status = "failed" if attempts >= 3 else "pending"
                self.db.execute(
                    "UPDATE content_request SET status=?,last_error=?,next_notify_at=? WHERE id=?",
                    (status, error[:500], now + min(300, 20 * max(1, attempts)), expected_request_generation),
                )

    def _record_notification_sent(self, request_id: int, item_id: int, conv: str, now: float) -> None:
        self.db.execute("UPDATE content_request SET status='sent',last_error='' WHERE id=?", (request_id,))
        self.db.execute("UPDATE content_binding SET last_referenced_at=? WHERE item_id=? AND conv=?", (now, item_id, conv))

    def reconcile_unknown_notification(self, request_id: int, outcome: str) -> tuple[str, str] | None:
        with self.store.atomic():
            row = self.db.execute("SELECT item_id,conv FROM content_request WHERE id=? AND status='unknown'",
                                  (request_id,)).fetchone()
            if row is None:
                return None
            if outcome == "sent":
                self._record_notification_sent(request_id, row["item_id"], row["conv"], time.time())
                return "sent", row["conv"]
            self.db.execute("UPDATE content_request SET status='pending',attempts=0,next_notify_at=0,last_error='' "
                            "WHERE id=?", (request_id,))
            return "pending", row["conv"]

    def finish_notification_unknown(self, item_id: int, conv: str, error: str,
                                    expected_request_generation: int) -> None:
        with self._lock, self.db:
            self.db.execute(
                "UPDATE content_request SET status='unknown',last_error=? "
                "WHERE item_id=? AND conv=? AND status='sending' AND id=?",
                (error[:500], item_id, conv, expected_request_generation),
            )

    def auto_notes_pending(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT i.*,b.conv binding_conv FROM content_binding b JOIN content_item i ON i.id=b.item_id "
                "WHERE b.origin='auto' AND b.conv=? AND b.notes_saved=0 AND i.status='ready' AND i.source_scope='anonymous' "
                "ORDER BY i.summarized_at LIMIT 5", (self.shared_conversation(),),
            ).fetchall()
        return [dict(r) for r in rows]

    def save_auto_notes(self, item: dict[str, Any], note: str, share: str) -> bool:
        item_id = int(item["id"])
        now = time.time()
        scope = str(item["binding_conv"])
        destination = self.report_destination()
        route, target = destination
        if scope != shared_scope(route) or (chat_route(target) and chat_route(target) != route):
            return False
        with self._lock, self.db:
            claimed = self.db.execute(
                "UPDATE content_binding SET notes_saved=1,last_reported_at=? WHERE item_id=? "
                "AND conv=? AND origin='auto' AND notes_saved=0 AND EXISTS "
                "(SELECT 1 FROM content_item WHERE id=? AND status='ready' AND generation=? AND updated_at=?)",
                (now, item_id, scope, item_id, item["generation"], item["updated_at"]),
            )
            if not claimed.rowcount:
                return False
            memory = self.db.execute(
                "INSERT INTO memory(ts,kind,text,weight,scope,conv) VALUES(?,'content',?,1.15,'self',?)",
                (now, note[:2000], scope),
            )
            diary = f"{time.strftime('%m-%d %H:%M', time.localtime(now))} [阅读] {note}"
            entry = self.db.execute("INSERT INTO diary(ts,text,conv) VALUES(?,?,?)",
                                    (now, diary[:4000], scope))
            dependencies.link(self.db, "memory", memory.lastrowid, (item_id,))
            dependencies.link(self.db, "diary", entry.lastrowid, (item_id,))
            self._insert_share(item_id, share, scope, destination)
            return True

    def _insert_share(self, item_id: int, text: str, scope: str, destination: tuple[str, str]) -> None:
        route, conv = destination
        if scope != shared_scope(route) or (chat_route(conv) and chat_route(conv) != route):
            return
        row = self.db.execute(
            "INSERT OR IGNORE INTO content_report(kind,period,conv,route,target_conv,item_ids_json,text,created_at) "
            "SELECT 'share',?,?,?,?,?,?,? FROM content_item WHERE id=? AND source_scope='anonymous'",
            (f"item:{item_id}", scope, route, conv, json.dumps([item_id]), text, time.time(), item_id),
        )
        if row.rowcount:
            dependencies.link(self.db, "content_report", row.lastrowid, (item_id,))

    def create_share_report(self, item_id: int, text: str) -> None:
        with self._lock, self.db:
            self._insert_share(item_id, text, self.shared_conversation(), self.report_destination())
            self.db.execute(
                "UPDATE content_binding SET last_reported_at=? WHERE item_id=? AND conv=? AND origin='auto'",
                (time.time(), item_id, self.shared_conversation()),
            )

    def create_daily_report(self, day: str, item_ids: list[int], text: str, *,
                            destination: tuple[str, str] | None = None, versions: dict[int, int] | None = None) -> bool:
        route, conv = destination or self.report_destination()
        scope = shared_scope(route)
        with self.store.atomic():
            if destination and self.report_destination() != destination:
                return False
            if versions is not None and (set(versions) != set(item_ids) or
                                         any(not self.visible_version(i, scope, v) for i, v in versions.items())):
                return False
            if chat_route(conv) and chat_route(conv) != route:
                return False
            if any(not self.db.execute("SELECT 1 FROM content_item WHERE id=?", (i,)).fetchone() for i in item_ids):
                return False
            row = self.db.execute(
                "INSERT OR IGNORE INTO content_report(kind,period,conv,route,target_conv,item_ids_json,text,created_at) "
                "VALUES('daily',?,?,?,?,?,?,?)",
                (f"day:{day}", scope, route, conv, json.dumps(item_ids), text, time.time()),
            )
            if row.rowcount:
                dependencies.link(self.db, "content_report", row.lastrowid, item_ids)
            return bool(row.rowcount)

    def daily_exists(self, day: str) -> bool:
        with self._lock:
            row = self.db.execute(
                "SELECT 1 FROM content_report WHERE kind='daily' AND period=? AND conv=?",
                (f"day:{day}", self.shared_conversation()),
            ).fetchone()
            return row is not None

    def list_reports(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM content_report ORDER BY created_at DESC,id DESC LIMIT ?",
                (max(1, min(100, int(limit))),),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_report(self, report_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM content_report WHERE id=?", (report_id,)
            ).fetchone()
        return self._row(row)

    def update_report(self, report_id: int, text: str) -> bool:
        text = text.strip()
        if not text:
            raise ValueError("汇报文案不能为空")
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT status FROM content_report WHERE id=?", (report_id,)
            ).fetchone()
            if row is None:
                return False
            if row["status"] == "sending":
                raise ValueError("汇报正在投递，不能同时编辑")
            cur = self.db.execute(
                "UPDATE content_report SET text=? WHERE id=? AND status<>'sending'",
                (text, report_id),
            )
            return cur.rowcount == 1

    def delete_report(self, report_id: int) -> bool:
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT status FROM content_report WHERE id=?", (report_id,)
            ).fetchone()
            if row is None:
                return False
            if row["status"] == "sending":
                raise ValueError("汇报正在投递，不能删除；请先等待状态明确")
            cur = self.db.execute(
                "DELETE FROM content_report WHERE id=? AND status<>'sending'", (report_id,)
            )
            return cur.rowcount == 1

    def retry_report(self, report_id: int) -> bool:
        """仅人工确认后重试明确失败或结果未知的汇报，已发送记录不可重发。"""
        with self._lock, self.db:
            cur = self.db.execute(
                "UPDATE content_report SET status='pending',attempts=0,next_retry_at=0,last_error='' "
                "WHERE id=? AND status IN ('failed','unknown')", (report_id,)
            )
            return cur.rowcount == 1

    def pending_reports(self, kind: str = "") -> list[dict[str, Any]]:
        route, conv = self.report_destination()
        sql = ("SELECT * FROM content_report WHERE status='pending' AND attempts<5 AND next_retry_at<=? "
               "AND route=? AND target_conv=? AND target_conv<>''")
        params: list[Any] = [time.time(), route, conv]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        sql += " ORDER BY created_at LIMIT 5"
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def claim_report(self, report_id: int) -> dict[str, Any] | None:
        route, conv = self.report_destination()
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT * FROM content_report WHERE id=? AND status='pending' AND route=? AND target_conv=? "
                "AND target_conv<>''", (report_id, route, conv)
            ).fetchone()
            if row is None:
                return None
            self.db.execute(
                "UPDATE content_report SET status='sending',attempts=attempts+1 WHERE id=?", (report_id,)
            )
        return dict(row)

    def finish_report(self, report_id: int, ok: bool, error: str = "") -> None:
        now = time.time()
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT attempts FROM content_report WHERE id=? AND status='sending'", (report_id,)
            ).fetchone()
            if row is None:
                return
            attempts = int(row["attempts"])
            status = "sent" if ok else ("failed" if attempts >= 5 else "pending")
            self.db.execute(
                "UPDATE content_report SET status=?,next_retry_at=?,sent_at=?,last_error=? "
                "WHERE id=? AND status='sending'",
                (status, 0 if ok else now + min(3600, 30 * (2 ** max(0, attempts - 1))),
                 now if ok else 0, error[:500], report_id),
            )

    def finish_report_unknown(self, report_id: int, error: str) -> None:
        with self._lock, self.db:
            self.db.execute(
                "UPDATE content_report SET status='unknown',next_retry_at=0,last_error=? "
                "WHERE id=? AND status='sending'",
                (error[:500], report_id),
            )

    def primary_conv(self, item_id: int) -> str:
        with self._lock:
            row = self.db.execute(
                "SELECT conv FROM content_binding WHERE item_id=? ORDER BY CASE origin WHEN 'user' THEN 0 ELSE 1 END,"
                "requested_at LIMIT 1", (item_id,)
            ).fetchone()
            return str(row["conv"]) if row else "self"

    def is_auto(self, item_id: int) -> bool:
        with self._lock:
            row = self.db.execute(
                "SELECT 1 FROM content_binding WHERE item_id=? AND origin='auto' LIMIT 1",
                (item_id,),
            ).fetchone()
            return row is not None

    def has_user_binding(self, item_id: int) -> bool:
        with self._lock:
            row = self.db.execute(
                "SELECT 1 FROM content_binding WHERE item_id=? AND origin='user' LIMIT 1", (item_id,)
            ).fetchone()
            return row is not None

    def has_user_work(self, conv: str, parent_id: str = "") -> bool:
        with self._lock:
            row = self.db.execute(
                "SELECT 1 FROM content_request r JOIN content_item i ON i.id=r.item_id "
                "WHERE r.conv=? AND (?='' OR r.parent_id=?) AND i.source_scope<>'legacy' AND ("
                "i.status IN ('queued','fetching','fetched','summarizing','rate_limited') OR "
                "(r.status IN ('pending','preparing','sending') AND i.status IN "
                "('ready','failed','auth_required','manual_verification_required','browser_required'))) LIMIT 1",
                (conv, parent_id, parent_id),
            ).fetchone()
            return row is not None

    def defer(self, item_id: int, delay: int = 300,
              expected_generation: int | None = None) -> None:
        """暂停刚认领但尚未执行的任务，不把主动暂停算成一次失败重试。"""
        sql = (
            "UPDATE content_item SET status=CASE WHEN text<>'' THEN 'fetched' ELSE 'queued' END,"
            "attempts=MAX(0,attempts-1),next_retry_at=?,updated_at=? WHERE id=?"
        )
        params: list[Any] = [time.time() + max(1, delay), time.time(), item_id]
        if expected_generation is not None:
            sql += " AND generation=?"
            params.append(expected_generation)
        with self._lock, self.db:
            self.db.execute(sql, params)

    def counts(self, conv: str | None = None) -> dict[str, int]:
        where, params = "", ()
        if conv is not None:
            where = ("WHERE i.source_scope='anonymous' AND EXISTS (SELECT 1 FROM content_binding b "
                     "WHERE b.item_id=i.id AND b.conv IN (?,?))")
            params = (conv, shared_scope(chat_route(conv)))
        with self._lock:
            rows = self.db.execute(f"SELECT status,COUNT(*) n FROM content_item i {where} GROUP BY status",
                                   params).fetchall()
            result = {str(r["status"]): int(r["n"]) for r in rows}
            result["total"] = sum(result.values())
            return result

    def auto_count_since(self, day_start: float) -> int:
        with self._lock:
            row = self.db.execute(
                "SELECT COUNT(*) n FROM content_binding WHERE origin='auto' AND conv=? AND requested_at>=?",
                (self.shared_conversation(), day_start),
            ).fetchone()
            return int(row["n"])

    def auto_items_for_day(self, day_start: float, day_end: float, scope: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT i.* FROM content_binding b JOIN content_item i ON i.id=b.item_id "
                "WHERE b.origin='auto' AND b.conv=? AND i.status='ready' AND i.source_scope='anonymous' "
                "AND b.requested_at>=? AND b.requested_at<? ORDER BY i.summarized_at",
                (scope or self.shared_conversation(), day_start, day_end),
            ).fetchall()
        return [dict(r) for r in rows]
