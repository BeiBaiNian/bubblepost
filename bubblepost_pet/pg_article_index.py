"""Index versioned public article passages; the model runs outside PG transactions."""
from __future__ import annotations

import math
import struct
import time
from uuid import uuid4

from .article_encoder import ModelUnavailable
from .conversation import chat_route, shared_scope
from .pg_records import SCHEMA
from .store import _tokens


def _scopes(db, conv):
    scopes = (conv, shared_scope(chat_route(conv)))
    return scopes, [db.keys.tag("conversation", s) for s in scopes]


def _authorized_ids(db, ids, scopes, tags):
    rows = db.query(f"SELECT * FROM {SCHEMA}.content_binding WHERE item_id=ANY(%s::bigint[]) "
                    "AND conv_tag=ANY(%s::bytea[])", (list(ids), tags))
    allowed = set()
    for row in rows:
        binding = db.keys.open("content_binding", row)
        if binding["conv"] in scopes and binding["item_id"] == row["item_id"]:
            allowed.add(row["item_id"])
    return allowed


def visible_articles(db, conv, after=0, item_id=None):
    scopes, tags = _scopes(db, conv)
    restrict = " AND i.id=%s" if item_id is not None else ""
    args = (after, tags, item_id) if item_id is not None else (after, tags)
    with db:
        rows = db.query(f"SELECT i.* FROM {SCHEMA}.content_item i WHERE i.id>%s "
                        "AND i.status='ready' AND i.source_class='anonymous' AND EXISTS "
                        f"(SELECT 1 FROM {SCHEMA}.content_binding b WHERE b.item_id=i.id "
                        f"AND b.conv_tag=ANY(%s::bytea[])){restrict} ORDER BY i.id LIMIT 128", args)
        allowed = _authorized_ids(db, (r["id"] for r in rows), scopes, tags)
        items = [db.keys.open("content_item", r) for r in rows if r["id"] in allowed]
        return [i for i in items if i["source_scope"] == "anonymous" and i["status"] == "ready"]


def visible_chunks(db, conv, item_id, after=-1, *, ends=False):
    scopes, tags = _scopes(db, conv)
    with db:
        if item_id not in _authorized_ids(db, [item_id], scopes, tags):
            return []
        source = (f" FROM {SCHEMA}.content_chunk c JOIN {SCHEMA}.content_item i "
                  "ON i.id=c.item_id AND i.current_revision=c.revision WHERE c.item_id=%s "
                  "AND i.source_class='anonymous' AND i.status='ready'")
        if ends:
            rows = db.query("(SELECT c.*" + source + " ORDER BY c.seq LIMIT 1) UNION ALL "
                            "(SELECT c.*" + source + " ORDER BY c.seq DESC LIMIT 1)", (item_id, item_id))
            rows = {r["seq"]: r for r in rows}.values()
        else:
            rows = db.query("SELECT c.*" + source + " AND c.seq>%s ORDER BY c.seq LIMIT 128", (item_id, after))
        return [db.keys.open("content_chunk", row) for row in rows]


class PgArticleIndex:
    def __init__(self, db, encoder, *, min_score=0.47, candidate_limit=1000):
        self.db = db
        self.encoder = encoder
        self.min_score = min_score
        self.candidate_limit = candidate_limit

    def status(self, item_id):
        with self.db:
            rows = self.db.query(f"SELECT status,profile FROM {SCHEMA}.article_index WHERE item_id=%s", (item_id,))
        if not rows:
            return "无待索引的公开原文"
        if rows[0]["status"] == "ready" and rows[0]["profile"] != self.encoder.profile:
            return "等待重建"
        return {"pending": "排队中", "building": "正在索引", "ready": "索引就绪",
                "failed": "失败，等待重试"}[rows[0]["status"]]

    def queue_counts(self):
        with self.db:
            rows = self.db.query(f"SELECT CASE WHEN status='ready' AND profile<>%s THEN 'pending' ELSE status END "
                                 f"AS state,count(*) AS n FROM {SCHEMA}.article_index a WHERE EXISTS "
                                 f"(SELECT 1 FROM {SCHEMA}.content_binding b WHERE b.item_id=a.item_id) GROUP BY 1",
                                 (self.encoder.profile,))
        return {row["state"]: row["n"] for row in rows}

    def _claim(self):
        now = time.time()
        with self.db:
            rows = self.db.query(f"SELECT a.item_id,a.revision FROM {SCHEMA}.article_index a "
                                 f"WHERE EXISTS (SELECT 1 FROM {SCHEMA}.content_binding b WHERE b.item_id=a.item_id) "
                                 "AND (a.status='pending' OR (a.status='ready' AND a.profile<>%s) "
                                 "OR (a.status IN ('failed','building') AND a.retry_at<=%s)) "
                                 "ORDER BY a.retry_at,a.item_id LIMIT 1 FOR UPDATE SKIP LOCKED",
                                 (self.encoder.profile, now))
            if not rows:
                return None
            item_id, revision = rows[0]["item_id"], rows[0]["revision"]
            lease = str(uuid4())
            self.db.query(f"UPDATE {SCHEMA}.article_index SET status='building',lease=%s,profile=%s,retry_at=%s "
                          "WHERE item_id=%s", (lease, self.encoder.profile, now + 300, item_id))
            self.db.query(f"DELETE FROM {SCHEMA}.article_vector WHERE item_id=%s", (item_id,))
            record, = self.db.query(f"SELECT * FROM {SCHEMA}.content_item WHERE id=%s", (item_id,))
            item = self.db.keys.open("content_item", record)
            if item["source_scope"] != "anonymous" or item["status"] != "ready":
                raise ValueError("索引来源状态不一致")
            if item["content_kind"] == "metadata":
                self.db.query(f"DELETE FROM {SCHEMA}.article_index WHERE item_id=%s", (item_id,))
                return item_id, revision, None
            return item_id, revision, lease

    def _write_batch(self, item_id, revision, lease, spans):
        vectors = self.encoder.encode([s[3] for s in spans])
        with self.db:
            active = self.db.query(f"UPDATE {SCHEMA}.article_index SET retry_at=%s WHERE item_id=%s "
                                   "AND revision=%s AND lease=%s RETURNING item_id",
                                   (time.time() + 300, item_id, revision, lease))
            if not active:
                return False
            for (seq, start, end, _), vector in zip(spans, vectors):
                meta = dict(item_id=item_id, revision=revision, profile=self.encoder.profile,
                            seq=seq, start_char=start, end_char=end)
                self.db._write_envelope("article_vector", {"vector": vector.tobytes()}, meta, None)
        return True

    def build_one(self):
        job = self._claim()
        if not job:
            return False
        item_id, revision, lease = job
        if lease is None:
            return True
        after = -1
        spans = []
        try:
            while True:
                with self.db:
                    rows = self.db.query(f"SELECT c.* FROM {SCHEMA}.content_chunk c "
                                         f"JOIN {SCHEMA}.article_index a USING (item_id,revision) "
                                         "WHERE c.item_id=%s AND c.revision=%s AND a.lease=%s AND c.seq>%s "
                                         "ORDER BY c.seq LIMIT 32", (item_id, revision, lease, after))
                if not rows:
                    break
                for record in rows:
                    chunk = self.db.keys.open("content_chunk", record)
                    after = chunk["seq"]
                    for start, end, text in self.encoder.passages(chunk["text"]):
                        spans.append((after, start, end, text))
                        if len(spans) == 16:
                            if not self._write_batch(item_id, revision, lease, spans):
                                return True
                            spans.clear()
            if spans and not self._write_batch(item_id, revision, lease, spans):
                return True
            with self.db:
                self.db.query(f"UPDATE {SCHEMA}.article_index SET status='ready',lease=NULL,retry_at=0 "
                              "WHERE item_id=%s AND lease=%s", (item_id, lease))
        except Exception as error:
            with self.db:
                self.db.query(f"UPDATE {SCHEMA}.article_index SET status='failed',lease=NULL,retry_at=%s "
                              "WHERE item_id=%s AND lease=%s", (time.time() + 60, item_id, lease))
            if not isinstance(error, ModelUnavailable):
                raise RuntimeError("文章索引处理失败") from error
        return True

    def search(self, question, conv, item_id=None, *, implicit=False):
        if not conv:
            return None
        scopes, tags = _scopes(self.db, conv)
        restrict = " AND v.item_id=%s" if item_id is not None else ""
        args = [self.encoder.profile, tags]
        if item_id is not None:
            args.append(item_id)
        source = (f" FROM {SCHEMA}.article_vector v JOIN {SCHEMA}.article_index a USING (item_id,revision,profile) "
                  f"JOIN {SCHEMA}.content_item i ON i.id=v.item_id AND i.current_revision=v.revision "
                  "WHERE a.status='ready' AND i.status='ready' AND i.source_class='anonymous' "
                  f"AND a.profile=%s AND EXISTS (SELECT 1 FROM {SCHEMA}.content_binding b "
                  f"WHERE b.item_id=v.item_id AND b.conv_tag=ANY(%s::bytea[])){restrict}")
        limit = (*args, self.candidate_limit + 1)
        with self.db:
            size, = self.db.query("SELECT count(*) AS candidates FROM (SELECT 1" + source + " LIMIT %s) visible", limit)
            if not 0 < size["candidates"] <= self.candidate_limit:
                return None
            rows = self.db.query("SELECT v.*" + source + " ORDER BY v.item_id,v.seq,v.start_char LIMIT %s",
                                 limit, binary=True)
            if not rows or len(rows) > self.candidate_limit:
                return None
            allowed = _authorized_ids(self.db, {r["item_id"] for r in rows}, scopes, tags)
        try:
            query, = self.encoder.encode([question], query=True)
        except ModelUnavailable:
            return None
        rows = [row for row in rows if row["item_id"] in allowed]
        payloads = [self.db.keys.open("article_vector", row)["vector"] for row in rows]
        np = getattr(self.encoder, "np", None)
        if np is None:
            vectors = (struct.unpack(f"<{self.encoder.dimension}f", value) for value in payloads)
            values = [sum(a * b for a, b in zip(vector, query)) for vector in vectors]
        else:
            vectors = np.frombuffer(b"".join(payloads), dtype="<f4").reshape(len(rows), self.encoder.dimension)
            values = np.einsum("ij,j->i", vectors, query, dtype=np.float64)
        scores = [(score, row) for score, row in zip(values, rows) if math.isfinite(score)]
        if not scores:
            return None
        scores.sort(key=lambda pair: pair[0], reverse=True)
        score, best = scores[0]
        if score < self.min_score:
            return None
        runner_up = next((s for s, r in scores if r["item_id"] != best["item_id"]), None)
        if runner_up is not None and score - runner_up < 0.04:
            return None
        hits = [row for s, row in scores if row["item_id"] == best["item_id"] and s >= score - 0.10][:3]
        result = self._excerpts(best, hits, scopes, tags)
        if result and implicit and runner_up is None and score < 0.65:
            # 只有一篇可见文章时无法用排名区分相关性，中等相似度还需要正文词组佐证。
            item, chunks = result
            terms = set(_tokens(question)) & set(_tokens(item["title"] + " " + " ".join(c["text"] for c in chunks)))
            terms -= {"什么", "怎么", "如何", "哪个", "多少", "可以", "应该", "一下", "是不是", "为什么"}
            if sum(len(w) >= 2 for w in terms) < 2:
                return None
        return result

    def _excerpts(self, best, hits, scopes, tags):
        item_id, revision = best["item_id"], best["revision"]
        with self.db:
            if item_id not in _authorized_ids(self.db, [item_id], scopes, tags):
                return None
            records = self.db.query(f"SELECT i.* FROM {SCHEMA}.content_item i JOIN {SCHEMA}.article_index a "
                                    "ON a.item_id=i.id AND a.revision=i.current_revision WHERE i.id=%s "
                                    "AND a.revision=%s AND a.status='ready' AND a.profile=%s AND i.status='ready' "
                                    "AND i.source_class='anonymous'", (item_id, revision, self.encoder.profile))
            if not records:
                return None
            item = self.db.keys.open("content_item", records[0])
            if item["source_scope"] != "anonymous" or item["status"] != "ready" or item["content_kind"] == "metadata":
                return None
            chunks = self.db.query(f"SELECT * FROM {SCHEMA}.content_chunk WHERE item_id=%s AND revision=%s "
                                   "AND seq=ANY(%s::integer[]) ORDER BY seq",
                                   (item_id, revision, [r["seq"] for r in hits]))
            evidence = []
            for record in chunks:
                chunk = self.db.keys.open("content_chunk", record)
                body = chunk["text"]
                intervals = []
                for r in sorted((r for r in hits if r["seq"] == chunk["seq"]), key=lambda r: r["start_char"]):
                    if not 0 <= r["start_char"] < r["end_char"] <= len(body):
                        return None
                    start, end = max(0, r["start_char"] - 32), min(len(body), r["end_char"] + 32)
                    if intervals and start <= intervals[-1][1]:
                        intervals[-1][1] = max(end, intervals[-1][1])
                    else:
                        intervals.append([start, end])
                evidence.extend(dict(chunk, text=body[a:b], start_char=a, end_char=b) for a, b in intervals)
            return (item, evidence) if evidence else None
