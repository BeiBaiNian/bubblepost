"""内容库持久化：原文分块、会话权限、任务通知与汇报去重。

表结构由 :mod:`store` 统一创建。本模块只负责内容相关操作，避免继续扩大 Store。
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from .store import Store, _tokens

CONTENT_PAGE_SIZE = 30


def item_version(row: Any) -> str:
    values = [row["id"], row["generation"], row["status"], row["updated_at"]]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


class ContentStore:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.db = store.db
        self._lock = store._lock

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
                "UPDATE content_binding SET notify_status='unknown',last_error='进程重启时投递结果未知，未自动重发' "
                "WHERE notify_status='sending'"
            )
            self.db.execute(
                "UPDATE content_report SET status='unknown',next_retry_at=0,"
                "last_error='进程重启时投递结果未知，未自动重发' WHERE status='sending'"
            )

    def enqueue(self, canonical_url: str, conv: str, origin: str = "user",
                platform: str = "web", request_text: str = "") -> tuple[dict[str, Any], bool]:
        now = time.time()
        origin = "auto" if origin == "auto" else "user"
        conv = conv or ("self" if origin == "auto" else "private:default")
        with self._lock, self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO content_item(canonical_url,platform,created_at,updated_at) "
                "VALUES(?,?,?,?)",
                (canonical_url, platform or "web", now, now),
            )
            row = self.db.execute(
                "SELECT * FROM content_item WHERE canonical_url=?", (canonical_url,)
            ).fetchone()
            assert row is not None
            item_id = int(row["id"])
            created = int(row["created_at"]) == int(now) and not row["fetched_at"]
            if origin == "user":
                # A new request can add or replace a binding that deletion would remove.
                self.db.execute("UPDATE content_item SET updated_at=? WHERE id=?", (now, item_id))
                self.db.execute("UPDATE content_binding SET is_current=0 WHERE conv=?", (conv,))
                self.db.execute(
                    "INSERT INTO content_binding(item_id,conv,origin,request_text,requested_at,last_referenced_at,"
                    "notify_status,is_current) VALUES(?,?,?,?,?,?,'pending',1) "
                    "ON CONFLICT(item_id,conv) DO UPDATE SET origin='user',request_text=excluded.request_text,"
                    "requested_at=excluded.requested_at,last_referenced_at=excluded.last_referenced_at,"
                    "request_generation=request_generation+1,notify_status='pending',notify_attempts=0,"
                    "next_notify_at=0,last_error='',is_current=1",
                    (item_id, conv, origin, request_text[:1000], now, now),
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
                    "last_referenced_at,notify_status,is_current) VALUES(?,'self','auto',?,?,'none',0)",
                    (item_id, now, now),
                )
            fresh = self.db.execute("SELECT * FROM content_item WHERE id=?", (item_id,)).fetchone()
        return dict(fresh), created

    def enqueue_auto_new(self, canonical_url: str, platform: str = "web") -> dict[str, Any] | None:
        """只在同一事务新建内容时绑定auto，绝不收养并发提交的用户内容。"""
        now = time.time()
        with self._lock, self.db:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO content_item(canonical_url,platform,created_at,updated_at) VALUES(?,?,?,?)",
                (canonical_url, platform or "web", now, now),
            )
            if cur.rowcount != 1:
                return None
            item_id = int(cur.lastrowid)
            self.db.execute(
                "INSERT INTO content_binding(item_id,conv,origin,requested_at,last_referenced_at,"
                "notify_status,is_current) VALUES(?,'self','auto',?,?,'none',0)",
                (item_id, now, now),
            )
            row = self.db.execute("SELECT * FROM content_item WHERE id=?", (item_id,)).fetchone()
            return dict(row)

    def get(self, item_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM content_item WHERE id=?", (item_id,)).fetchone()
        return self._row(row)

    def by_url(self, canonical_url: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM content_item WHERE canonical_url=?", (canonical_url,)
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
                if row["status"] in ("fetching", "summarizing"):
                    skipped[item_id] = "正在处理"
                    continue
                period = f"item:{item_id}"
                sending = self.db.execute(
                    "SELECT 1 FROM content_binding WHERE item_id=? AND notify_status='sending' "
                    "UNION ALL SELECT 1 FROM content_report WHERE kind='share' AND period=? AND status='sending' LIMIT 1",
                    (item_id, period),
                ).fetchone()
                if sending:
                    skipped[item_id] = "正在投递"
                    continue
                if item_version(row) != version:
                    skipped[item_id] = "自勾选后已更新"
                    continue
                self.db.execute("DELETE FROM content_chunk WHERE item_id=?", (item_id,))
                self.db.execute("DELETE FROM content_binding WHERE item_id=?", (item_id,))
                self.db.execute("DELETE FROM content_report WHERE kind='share' AND period=?", (period,))
                self.db.execute("DELETE FROM content_item WHERE id=?", (item_id,))
        return len(selected) - len(skipped), skipped

    def retry(self, item_id: int) -> bool:
        now = time.time()
        with self._lock, self.db:
            cur = self.db.execute(
                        "UPDATE content_item SET status=CASE WHEN text<>'' THEN 'fetched' ELSE 'queued' END,"
                        "generation=generation+1,attempts=0,next_retry_at=0,last_error='',updated_at=? WHERE id=?",
                (now, item_id),
            )
            self.db.execute(
                "UPDATE content_binding SET request_generation=request_generation+1,notify_status='pending',"
                "notify_attempts=0,next_notify_at=0,last_error='' WHERE item_id=? AND origin='user'", (item_id,)
            )
            return cur.rowcount > 0

    def claim_item(self) -> dict[str, Any] | None:
        now = time.time()
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT * FROM content_item WHERE next_retry_at<=? AND attempts<3 AND "
                "(status IN ('queued','fetched','failed','rate_limited')) "
                "ORDER BY id LIMIT 1",
                (now,),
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
                "SELECT id FROM content_item WHERE platform=? AND status IN "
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
                self.db.execute(
                    "UPDATE content_binding SET request_generation=request_generation+1,"
                    "notify_status='pending',notify_attempts=0,next_notify_at=0,last_error='' "
                    "WHERE item_id=? AND origin='user'",
                    (item_id,),
                )
                resumed.append(item_id)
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

    def search_chunks(self, item_id: int, query: str, limit: int = 3) -> list[dict[str, Any]]:
        q = set(_tokens(query))
        scored: list[tuple[float, dict[str, Any]]] = []
        for chunk in self.chunks(item_id):
            tokens = set(_tokens(chunk["text"]))
            overlap = len(q & tokens)
            if overlap or not q:
                scored.append((float(overlap), chunk))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        selected = scored[:max(1, limit)]
        selected.sort(key=lambda pair: pair[1]["seq"])
        return [row for _score, row in selected]

    def current(self, conv: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT i.*,b.conv binding_conv,b.origin binding_origin FROM content_binding b "
                "JOIN content_item i ON i.id=b.item_id WHERE b.conv=? AND b.is_current=1 "
                "AND i.status='ready' ORDER BY b.last_referenced_at DESC LIMIT 1",
                (conv,),
            ).fetchone()
        return self._row(row)

    def touch(self, item_id: int, conv: str, make_current: bool = True) -> None:
        now = time.time()
        with self._lock, self.db:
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
            "WHERE i.status='ready' AND (b.conv=? OR b.conv='self')"
        )
        params: list[Any] = [conv]
        if auto_only:
            sql += " AND b.origin='auto'"
        sql += " ORDER BY COALESCE(i.summarized_at,b.requested_at) DESC LIMIT ?"
        params.append(max(1, min(50, limit)))
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def claim_notification(self) -> dict[str, Any] | None:
        now = time.time()
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT i.*,b.conv binding_conv,b.notify_attempts,b.requested_at binding_ts,b.request_text,b.request_generation "
                "FROM content_binding b JOIN content_item i ON i.id=b.item_id "
                "WHERE b.origin='user' AND b.notify_status='pending' AND b.next_notify_at<=? "
                "AND b.notify_attempts<3 AND (i.status IN "
                "('ready','auth_required','manual_verification_required','browser_required') "
                "OR (i.status IN ('failed','rate_limited') AND i.attempts>=3)) "
                "ORDER BY b.requested_at LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                return None
            self.db.execute(
                "UPDATE content_binding SET notify_status='sending',notify_attempts=notify_attempts+1 "
                "WHERE item_id=? AND conv=?",
                (row["id"], row["binding_conv"]),
            )
        return dict(row)

    def finish_notification(self, item_id: int, conv: str, ok: bool, error: str = "",
                            expected_request_generation: int = 0) -> None:
        now = time.time()
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT notify_attempts FROM content_binding WHERE item_id=? AND conv=? "
                "AND notify_status='sending' AND request_generation=?",
                (item_id, conv, expected_request_generation),
            ).fetchone()
            if row is None:
                return  # 用户已提交新请求，旧发送结果不能关闭新通知。
            attempts = int(row["notify_attempts"])
            if ok:
                self.db.execute(
                    "UPDATE content_binding SET notify_status='sent',last_error='',last_referenced_at=? "
                    "WHERE item_id=? AND conv=? AND notify_status='sending' AND request_generation=?",
                    (now, item_id, conv, expected_request_generation),
                )
            else:
                status = "failed" if attempts >= 3 else "pending"
                self.db.execute(
                    "UPDATE content_binding SET notify_status=?,last_error=?,next_notify_at=? "
                    "WHERE item_id=? AND conv=? AND notify_status='sending' AND request_generation=?",
                    (status, error[:500], now + min(300, 20 * max(1, attempts)),
                     item_id, conv, expected_request_generation),
                )

    def finish_notification_unknown(self, item_id: int, conv: str, error: str,
                                    expected_request_generation: int) -> None:
        with self._lock, self.db:
            self.db.execute(
                "UPDATE content_binding SET notify_status='unknown',last_error=? "
                "WHERE item_id=? AND conv=? AND notify_status='sending' AND request_generation=?",
                (error[:500], item_id, conv, expected_request_generation),
            )

    def auto_notes_pending(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT i.*,b.conv binding_conv FROM content_binding b JOIN content_item i ON i.id=b.item_id "
                "WHERE b.origin='auto' AND b.conv='self' AND b.notes_saved=0 AND i.status='ready' "
                "ORDER BY i.summarized_at LIMIT 5"
            ).fetchall()
        return [dict(r) for r in rows]

    def save_auto_notes(self, item: dict[str, Any], note: str, share: str) -> bool:
        item_id = int(item["id"])
        now = time.time()
        with self._lock, self.db:
            claimed = self.db.execute(
                "UPDATE content_binding SET notes_saved=1,last_reported_at=? WHERE item_id=? "
                "AND conv='self' AND origin='auto' AND notes_saved=0 AND EXISTS "
                "(SELECT 1 FROM content_item WHERE id=? AND status='ready' AND generation=? AND updated_at=?)",
                (now, item_id, item_id, item["generation"], item["updated_at"]),
            )
            if not claimed.rowcount:
                return False
            self.db.execute(
                "INSERT INTO memory(ts,kind,text,weight,scope,conv) VALUES(?,'content',?,1.15,'self','self')",
                (now, note[:2000]),
            )
            diary = f"{time.strftime('%m-%d %H:%M', time.localtime(now))} [阅读] {note}"
            self.db.execute("INSERT INTO diary(ts,text) VALUES(?,?)", (now, diary[:4000]))
            self._insert_share(item_id, share)
            return True

    def _insert_share(self, item_id: int, text: str) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO content_report(kind,period,conv,item_ids_json,text,created_at) "
            "SELECT 'share',?,'self',?,?,? FROM content_item WHERE id=?",
            (f"item:{item_id}", json.dumps([item_id]), text, time.time(), item_id),
        )

    def create_share_report(self, item_id: int, text: str) -> None:
        with self._lock, self.db:
            self._insert_share(item_id, text)
            self.db.execute(
                "UPDATE content_binding SET last_reported_at=? WHERE item_id=? AND conv='self' AND origin='auto'",
                (time.time(), item_id),
            )

    def create_daily_report(self, day: str, item_ids: list[int], text: str) -> None:
        with self._lock, self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO content_report(kind,period,conv,item_ids_json,text,created_at) "
                "VALUES('daily',?,'self',?,?,?)",
                (f"day:{day}", json.dumps(item_ids), text, time.time()),
            )

    def daily_exists(self, day: str) -> bool:
        with self._lock:
            row = self.db.execute(
                "SELECT 1 FROM content_report WHERE kind='daily' AND period=? AND conv='self'",
                (f"day:{day}",),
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
        sql = "SELECT * FROM content_report WHERE status='pending' AND attempts<5 AND next_retry_at<=?"
        params: list[Any] = [time.time()]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        sql += " ORDER BY created_at LIMIT 5"
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def claim_report(self, report_id: int) -> dict[str, Any] | None:
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT * FROM content_report WHERE id=? AND status='pending'", (report_id,)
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
                "SELECT 1 FROM content_binding WHERE item_id=? AND origin='auto' AND conv='self' LIMIT 1",
                (item_id,),
            ).fetchone()
            return row is not None

    def has_user_binding(self, item_id: int) -> bool:
        with self._lock:
            row = self.db.execute(
                "SELECT 1 FROM content_binding WHERE item_id=? AND origin='user' LIMIT 1", (item_id,)
            ).fetchone()
            return row is not None

    def has_user_work(self, conv: str) -> bool:
        with self._lock:
            row = self.db.execute(
                "SELECT 1 FROM content_binding b JOIN content_item i ON i.id=b.item_id "
                "WHERE b.conv=? AND b.origin='user' AND ("
                "i.status IN ('queued','fetching','fetched','summarizing','rate_limited') OR "
                "(b.notify_status IN ('pending','sending') AND i.status IN "
                "('ready','failed','auth_required','manual_verification_required','browser_required'))) LIMIT 1",
                (conv,),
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

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self.db.execute("SELECT status,COUNT(*) n FROM content_item GROUP BY status").fetchall()
            result = {str(r["status"]): int(r["n"]) for r in rows}
            result["total"] = sum(result.values())
            return result

    def auto_count_since(self, day_start: float) -> int:
        with self._lock:
            row = self.db.execute(
                "SELECT COUNT(*) n FROM content_binding WHERE origin='auto' AND conv='self' AND requested_at>=?",
                (day_start,),
            ).fetchone()
            return int(row["n"])

    def auto_items_for_day(self, day_start: float, day_end: float) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT i.* FROM content_binding b JOIN content_item i ON i.id=b.item_id "
                "WHERE b.origin='auto' AND b.conv='self' AND i.status='ready' "
                "AND b.requested_at>=? AND b.requested_at<? ORDER BY i.summarized_at",
                (day_start, day_end),
            ).fetchall()
        return [dict(r) for r in rows]
