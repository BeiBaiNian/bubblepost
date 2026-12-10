"""Durable OneBot acceptance, reply preparation and delivery receipts."""
from __future__ import annotations

import json
import time
from typing import Any

from .store import Store
from . import article_dependencies as dependencies
from .content_store import ContentStore


class InboxBusy(RuntimeError):
    pass


class MessageInbox:
    def __init__(self, store: Store):
        self.store = store
        self.db = store.db
        self.articles = ContentStore(store)

    def accept(self, account: str, conv: str, upstream: str, event: dict, *, reading_urls=()) -> tuple[int, bool]:
        now = time.time()
        with self.store.atomic():
            old = self.db.execute(
                "SELECT id FROM message_receipt WHERE account=? AND conv=? AND upstream=?",
                (account, conv, upstream),
            ).fetchone()
            if old:
                return int(old[0]), False
            if self.db.execute("SELECT paused FROM ingress_control WHERE id=1").fetchone()[0]:
                raise InboxBusy("maintenance")
            count = self.db.execute(
                "SELECT COUNT(*) FROM message_receipt WHERE status IN ('queued','processing','prepared','sending')"
            ).fetchone()[0]
            if count >= 1024:
                raise InboxBusy("queue_full")
            cursor = self.db.execute(
                "INSERT INTO message_receipt(account,conv,upstream,payload,received_at,updated_at) VALUES(?,?,?,?,?,?)",
                (account, conv, upstream, json.dumps(event, ensure_ascii=False), now, now),
            )
            for url in reading_urls:
                articles = self.db.execute(
                    "SELECT i.id FROM content_item i WHERE i.canonical_url=? AND (i.source_scope='anonymous' OR "
                    "EXISTS (SELECT 1 FROM content_binding b WHERE b.item_id=i.id AND b.conv=?))", (url, conv))
                dependencies.link(self.db, "message_receipt", cursor.lastrowid, (r[0] for r in articles))
            return int(cursor.lastrowid), True

    def recover(self, account: str) -> list[dict]:
        with self.store.atomic():
            self.db.execute(
                "UPDATE message_receipt SET status='unknown',updated_at=? WHERE account=? AND status='sending'",
                (time.time(), account),
            )
            self.db.execute(
                "UPDATE message_receipt SET status='queued',work_attempts=MAX(0,work_attempts-1) "
                "WHERE account=? AND status='processing'", (account,)
            )
        return self.pending(account)

    def pending(self, account: str) -> list[dict]:
        with self.store._lock:
            rows = self.db.execute(
                "SELECT id,payload FROM message_receipt WHERE account=? AND status IN ('queued','prepared') "
                "AND next_try_at<=? ORDER BY id", (account, time.time()),
            ).fetchall()
        return [dict(json.loads(r["payload"]), _receipt=r["id"], self_id=account) for r in rows]

    def start(self, receipt: int) -> bool:
        with self.store.atomic():
            return self.db.execute(
                "UPDATE message_receipt AS r SET status='processing',work_attempts=work_attempts+1,updated_at=? "
                "WHERE id=? AND status='queued' AND next_try_at<=? AND NOT EXISTS "
                "(SELECT 1 FROM message_receipt p WHERE p.account=r.account AND p.conv=r.conv AND p.id<r.id "
                "AND p.status IN ('queued','processing','prepared','sending'))",
                (time.time(), receipt, time.time()),
            ).rowcount == 1

    def processing_error(self, receipt: int) -> None:
        with self.store.atomic():
            self.db.execute(
                "UPDATE message_receipt SET status=CASE WHEN work_attempts<3 THEN 'queued' ELSE 'processing_failed' END,"
                "next_try_at=?,updated_at=? WHERE id=? AND status='processing'", (time.time()+5, time.time(), receipt),
            )

    def ignore(self, receipt: int, absorbed=()) -> None:
        with self.store.atomic():
            self.db.execute("UPDATE message_receipt SET status='ignored',payload='{}',updated_at=? "
                            "WHERE id=? AND status='processing'", (time.time(), receipt))
            self._absorb(absorbed)

    def _absorb(self, receipts) -> None:
        """连发合并：被并入同一次回复的前序回执在同一个事务里结案（只动还在排队的）。"""
        for receipt in receipts or ():
            self.db.execute("UPDATE message_receipt SET status='ignored',payload='{}',updated_at=? "
                            "WHERE id=? AND status='queued'", (time.time(), int(receipt)))

    def queued_after(self, account: str, conv: str, after: int) -> list[dict]:
        """同一会话里比 after 更新、还在排队的消息（按到达顺序）。"""
        with self.store._lock:
            rows = self.db.execute(
                "SELECT id,upstream,payload FROM message_receipt WHERE account=? AND conv=? AND id>? "
                "AND status='queued' ORDER BY id", (account, conv, int(after)),
            ).fetchall()
        out = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                payload = {}
            out.append({"id": int(row["id"]), "upstream": row["upstream"],
                        "event": dict(payload, _receipt=row["id"], self_id=account)})
        return out

    def delivery_meta(self, receipt: int) -> dict:
        """发送前取回引用/@ 决策需要的原消息信息（发送成功后 payload 会被清空）。"""
        with self.store._lock:
            row = self.db.execute("SELECT upstream,payload FROM message_receipt WHERE id=?", (receipt,)).fetchone()
        if row is None:
            return {}
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = {}
        return {"upstream": str(row["upstream"] or ""), "event": payload if isinstance(payload, dict) else {}}

    def prepare(self, receipt: int, text: str, sticker: str = "", absorbed=()) -> None:
        with self.store.atomic():
            changed = self.db.execute(
                "UPDATE message_receipt SET status='prepared',reply=?,sticker=?,updated_at=? "
                "WHERE id=? AND status='processing'", (text, sticker, time.time(), receipt),
            ).rowcount
            if changed != 1:
                raise RuntimeError("请求已结束，放弃本次业务变更")
            self._absorb(absorbed)
            self.store.link_reading("message_receipt", receipt)
            sources = dependencies.source_ids(self.db, "message_receipt", [receipt])
            if sources:
                conv = self.db.execute("SELECT conv FROM message_receipt WHERE id=?", (receipt,)).fetchone()[0]
                for item_id in sources:
                    article = self.articles.visible_item(item_id, conv)
                    # A queued link acknowledgement can depend on an unread item for erasure only.
                    generation = article["generation"] if article else -1
                    self.db.execute("UPDATE content_dependency SET evidence_generation=? "
                                    "WHERE target='message_receipt' AND record_id=? AND item_id=?",
                                    (generation, str(receipt), item_id))

    def claim_send(self, receipt: int, account: str) -> dict | None:
        with self.store.atomic():
            row = self.db.execute(
                "SELECT conv,reply,sticker FROM message_receipt WHERE id=? AND status='prepared' AND account=?",
                (receipt, account),
            ).fetchone()
            if row is None:
                return None
            sources = self.db.execute("SELECT item_id,evidence_generation FROM content_dependency "
                                      "WHERE target='message_receipt' AND record_id=?", (str(receipt),))
            # Pre-upgrade prepared messages have no verified version. Never infer one on retry.
            if any(version is None or (version != -1 and not self.articles.visible_version(item, row["conv"], version))
                   for item, version in sources):
                self.db.execute("UPDATE message_receipt SET status='ignored',payload='{}',reply='',sticker='',"
                                "updated_at=? WHERE id=?", (time.time(), receipt))
                return None
            self._transition(receipt, "prepared", "sending")
            return dict(row)

    def finish(self, receipt: int, status: str) -> None:
        with self.store.atomic():
            if not self._transition(receipt, "sending", status) or status != "sent":
                return
            row = self.db.execute("SELECT conv,reply FROM message_receipt WHERE id=?", (receipt,)).fetchone()
            self._record_sent(receipt, row)

    def _record_sent(self, receipt: int, row) -> None:
        self.store.record_event("msg_out", conv=row["conv"], scene=row["conv"].partition(":")[0],
                                chars=len(row["reply"]))
        self.db.execute("UPDATE message_receipt SET payload='{}',reply='',sticker='' WHERE id=?", (receipt,))

    def reconcile_delivery(self, kind: str, receipt: int, outcome: str, reason: str) -> str | None:
        if kind not in ("message", "reading") or outcome not in ("sent", "not_sent"):
            raise ValueError("请指定 message 或 reading，以及 sent 或 not_sent")
        if not 0 < receipt < 2**63:
            raise ValueError("请填写有效的回执序号")
        reason = reason.strip()
        detail = f"{kind} {receipt} {outcome} {reason}"
        if not reason or len(reason) > 150:
            raise ValueError("请填写核对说明（最多 150 字）")
        with self.store.atomic():
            if kind == "reading":
                resolved = self.articles.reconcile_unknown_notification(receipt, outcome)
                if resolved is None:
                    return None
                status, conv = resolved
            else:
                row = self.db.execute("SELECT conv,reply FROM message_receipt WHERE id=? AND status='unknown'",
                                      (receipt,)).fetchone()
                if row is None:
                    return None
                conv = row["conv"]
                if outcome == "sent":
                    status = "sent"
                    self._transition(receipt, "unknown", status)
                    self._record_sent(receipt, row)
                else:
                    # Article erasure can leave an unknown receipt with no reply to retry.
                    status = "prepared" if row["reply"] else "ignored"
                    self.db.execute("UPDATE message_receipt SET status=?,next_try_at=0,updated_at=? WHERE id=?",
                                    (status, time.time(), receipt))
            self.store.record_event("delivery_reconciled", conv=conv, detail=detail)
            return status

    def _transition(self, receipt: int, previous: str, status: str) -> bool:
        with self.store.atomic():
            return self.db.execute(
                "UPDATE message_receipt SET status=?,updated_at=? WHERE id=? AND status=?",
                (status, time.time(), receipt, previous),
            ).rowcount == 1

    def maintenance(self, action: str) -> dict[str, Any]:
        with self.store.atomic():
            if action in ("pause", "resume"):
                self.db.execute("UPDATE ingress_control SET paused=? WHERE id=1", (int(action == "pause"),))
            counts = dict(self.db.execute("SELECT status,count(*) FROM message_receipt GROUP BY status"))
            reading = dict(self.db.execute("SELECT status,count(*) FROM content_request GROUP BY status"))
            paused = bool(self.db.execute("SELECT paused FROM ingress_control WHERE id=1").fetchone()[0])
            last = self.db.execute("SELECT COALESCE(MAX(id),0) FROM message_receipt").fetchone()[0]
            return {"paused": paused, "last_accepted": last, "receipts": counts,
                    "in_flight": sum(counts.get(s, 0) for s in ("queued", "processing", "prepared", "sending")),
                    "reading_requests_in_flight": sum(reading.get(s, 0) for s in ("pending", "preparing", "sending")),
                    "reading_requests_to_reconcile": reading.get("unknown", 0) + reading.get("failed", 0)}

    def receipts(self, after: int) -> list[dict]:
        with self.store._lock:
            rows = self.db.execute(
                "SELECT id,account,conv,upstream,status,received_at,updated_at FROM message_receipt "
                "WHERE id>? ORDER BY id LIMIT 200",
                (after,),
            ).fetchall()
        return [dict(row) for row in rows]

    def reading_receipts(self, after: int) -> list[dict]:
        with self.store._lock:
            rows = self.db.execute(
                "SELECT id,parent_id,item_id,route,conv,status,attempts FROM content_request "
                "WHERE id>? ORDER BY id LIMIT 200", (after,),
            ).fetchall()
        return [dict(row) for row in rows]

    def retry_failed(self, receipt: int) -> bool:
        with self.store.atomic():
            if self._transition(receipt, "failed", "prepared"):
                return True
            return self.db.execute(
                "UPDATE message_receipt SET status='queued',work_attempts=0,next_try_at=0,updated_at=? "
                "WHERE id=? AND status='processing_failed'", (time.time(), receipt),
            ).rowcount == 1
