"""Versioned, encrypted PG retrieval for ordinary chat memories."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import heapq
import json
import math
import re
import struct
import threading
import time
import unicodedata
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.keywrap import InvalidUnwrap

from .article_encoder import ModelUnavailable
from .brain import _format_ts, memory_context
from .conversation import chat_route, target_peer
from .pg_records import SCHEMA
from .pg_store import memory_scope_filter


_NAMES = re.compile(r'《([^》\n]{2,80})》|“([^”\n]{2,80})”|"([^"\n]{2,80})"')
_IDENTIFIERS = re.compile(r"https?://[^\s<>《》“”。，！？]+|[a-zA-Z0-9]+(?:[-_.][a-zA-Z0-9]+)*")
_READY = (f" FROM {SCHEMA}.indexable_memory m JOIN {SCHEMA}.memory_index i "
          "ON i.memory_id=m.id AND i.source_version=m.row_version "
          f"JOIN {SCHEMA}.memory_vector v USING(memory_id,source_version,profile) "
          "WHERE i.status='ready' AND i.profile=%s")


def _normalize(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _names(text):
    return [next(name for name in match.groups() if name) for match in _NAMES.finditer(text)]


def _exact_pattern(query):
    terms = [re.escape(_normalize(name)) for name in _names(query)]
    for word in _IDENTIFIERS.findall(unicodedata.normalize("NFKC", query)):
        if word.startswith(("http://", "https://")) or any(c.isdigit() for c in word) or (
                len(word) >= 2 and (word.isupper() or "-" in word or "_" in word)):
            terms.append(r"(?<![a-z0-9_.-])" + re.escape(word.casefold()) + r"(?![a-z0-9_.-])")
    return re.compile("|".join(terms)) if terms else None


@dataclass
class Payload:
    vectors: bytes
    spans: list
    match_text: str
    names: list
    size: int

    @classmethod
    def unpack(cls, row, dimension):
        vectors, spans, text = row["vectors"], row["spans"], row["match_text"]
        if len(vectors) != len(spans) * dimension * 4:
            raise ValueError("记忆向量维度与索引版本不匹配")
        names = _names(text)
        size = len(vectors) + 4 * (len(text) + sum(map(len, names))) + 160 * len(spans) + 512
        return cls(vectors, spans, text, names, size)


class InvalidMemoryVector(ValueError):
    pass


class PgMemoryIndex:
    def __init__(self, db, encoder, *, sessions=(), shadow=(), token_budget=512, min_score=0.48,
                 cache_bytes=64 * 1024 * 1024):
        self.db, self.encoder = db, encoder
        self.profile = encoder.profile + "/chat-memory-v1"
        self.sessions, self.shadow = frozenset(sessions), frozenset(shadow)
        self.token_budget, self.min_score = token_budget, min_score
        self.cache_bytes = cache_bytes
        self._cache = OrderedDict()
        self._cache_size = 0
        self._lock = threading.Lock()

    def mode(self, conv):
        if target_peer(conv, chat_route(conv)) is None:
            return ""
        if conv in self.sessions:
            return "live"
        return "shadow" if conv in self.shadow else ""

    def backfill(self, *, rebuild=False):
        with self.db:
            self.db.query(f"INSERT INTO {SCHEMA}.memory_index(memory_id,source_version) "
                          f"SELECT id,row_version FROM {SCHEMA}.indexable_memory ON CONFLICT(memory_id) DO NOTHING")
            repair = ("" if rebuild else f"WHERE status='ready' AND NOT EXISTS (SELECT 1 FROM {SCHEMA}.memory_vector v "
                      "WHERE v.memory_id=i.memory_id AND v.source_version=i.source_version AND v.profile=i.profile)")
            self.db.query(f"UPDATE {SCHEMA}.memory_index i SET status='pending',profile='',lease=NULL,retry_at=0 " + repair)

    def queue_counts(self):
        with self.db:
            rows = self.db.query(f"SELECT CASE WHEN status='ready' AND profile<>%s THEN 'pending' ELSE status END "
                                 f"AS state,count(*) AS n FROM {SCHEMA}.memory_index GROUP BY 1", (self.profile,))
        return {row["state"]: row["n"] for row in rows}

    def _claim(self, lease, size):
        now = time.time()
        with self.db:
            return self.db.query(
                f"WITH picked AS (SELECT memory_id FROM {SCHEMA}.memory_index "
                "WHERE status='pending' OR (status='ready' AND profile<>%s) "
                "OR (status IN ('failed','building') AND retry_at<=%s) "
                "ORDER BY retry_at,memory_id LIMIT %s FOR UPDATE SKIP LOCKED), "
                f"claimed AS (UPDATE {SCHEMA}.memory_index i SET status='building',profile=%s,lease=%s,retry_at=%s "
                "FROM picked p WHERE i.memory_id=p.memory_id RETURNING i.memory_id,i.source_version) "
                f"SELECT m.* FROM {SCHEMA}.indexable_memory m JOIN claimed c "
                "ON c.memory_id=m.id AND c.source_version=m.row_version ORDER BY m.id",
                (self.profile, now, size, self.profile, lease, now + 300), binary=True)

    def build_batch(self, size=16):
        lease = str(uuid4())
        rows = self._claim(lease, size)
        if not rows:
            return False
        try:
            payloads, inputs = {}, []
            for row in rows:
                text = self.db.keys.open("memory", row)["text"]
                payload = {"match_text": _normalize(text), "spans": [], "vectors": bytearray()}
                payloads[row["id"]] = payload
                for start, end, passage in self.encoder.passages(text):
                    payload["spans"].append((start, end))
                    inputs.append((payload, passage))
            for offset in range(0, len(inputs), 16):
                batch = inputs[offset:offset + 16]
                vectors = self.encoder.encode([text for _, text in batch])
                for (payload, _), vector in zip(batch, vectors):
                    payload["vectors"].extend(vector.tobytes())
            with self.db:
                for row in rows:
                    mid, version = row["id"], row["row_version"]
                    active = self.db.query(
                        f"UPDATE {SCHEMA}.memory_index SET status='ready',lease=NULL,retry_at=0 "
                        "WHERE memory_id=%s AND source_version=%s AND profile=%s AND lease=%s RETURNING memory_id",
                        (mid, version, self.profile, lease))
                    if active:
                        payload = payloads[mid]
                        payload["vectors"] = bytes(payload["vectors"])
                        self.db.query(f"DELETE FROM {SCHEMA}.memory_vector WHERE memory_id=%s", (mid,))
                        self.db._write_envelope("memory_vector", payload, dict(
                            memory_id=mid, source_version=version, profile=self.profile), None)
        except Exception:
            with self.db:
                self.db.query(f"UPDATE {SCHEMA}.memory_index SET status='failed',lease=NULL,retry_at=%s "
                              "WHERE lease=%s", (time.time() + 60, lease))
            raise
        return True

    async def worker(self):
        while True:
            try:
                busy = await asyncio.to_thread(self.build_batch)
            except Exception as exc:
                print(f"[memory-index] {type(exc).__name__}，稍后重试", flush=True)
                await asyncio.sleep(30)
            else:
                await asyncio.sleep(0.05 if busy else 5)

    def _remember(self, key, payload):
        with self._lock:
            if key not in self._cache and payload.size <= self.cache_bytes:
                while self._cache_size + payload.size > self.cache_bytes:
                    _, old = self._cache.popitem(last=False)
                    self._cache_size -= old.size
                self._cache[key] = payload
                self._cache_size += payload.size

    def _payloads(self, batch, where, args, counts):
        found, missing = {}, []
        with self._lock:
            for row in batch:
                key = (row["id"], row["row_version"], row["vector_id"])
                if key in self._cache:
                    found[row["id"]] = self._cache[key]
                    self._cache.move_to_end(key)
                else:
                    missing.append(row["id"])
        if missing:
            with self.db:
                rows = self.db.query("SELECT v.*" + _READY + f" AND ({where}) AND m.id=ANY(%s::bigint[])",
                                     (self.profile, *args, missing), binary=True)
            expected = {row["id"]: (row["id"], row["row_version"], row["vector_id"]) for row in batch}
            for row in rows:
                key = (row["memory_id"], row["source_version"], row["object_id"])
                if key != expected[row["memory_id"]]:
                    continue
                try:
                    value = Payload.unpack(self.db.keys.open("memory_vector", row), self.encoder.dimension)
                except (InvalidTag, InvalidUnwrap, ValueError, KeyError, TypeError) as error:
                    with self.db:
                        self.db.query(f"UPDATE {SCHEMA}.memory_index i SET status='pending',retry_at=0 "
                                      "WHERE memory_id=%s AND source_version=%s AND status='ready' AND profile=%s "
                                      f"AND EXISTS (SELECT 1 FROM {SCHEMA}.memory_vector v WHERE v.memory_id=i.memory_id "
                                      "AND v.object_id=%s)", (row["memory_id"], row["source_version"],
                                                               self.profile, row["object_id"]))
                    raise InvalidMemoryVector("记忆向量校验失败，已登记重建") from error
                self._remember(key, value)
                found[row["memory_id"]] = value
                counts["decrypted_vectors"] += 1
        return found

    def _window_scores(self, payloads, query_vector):
        packed = b"".join(p.vectors for p in payloads)
        np = getattr(self.encoder, "np", None)
        if np is not None:
            matrix = np.frombuffer(packed, dtype="<f4").reshape(-1, self.encoder.dimension)
            return np.einsum("ij,j->i", matrix, query_vector).tolist()
        return [sum(a * b for a, b in zip(values, query_vector))
                for values in struct.iter_unpack(f"<{self.encoder.dimension}f", packed)]

    def search(self, query, limit, conv, *, counts=None, exact=True, before=None):
        """None signals technical fallback. An empty list is a valid semantic result."""
        if limit <= 0 or self.token_budget <= 0 or not query.strip() or target_peer(conv, chat_route(conv)) is None:
            return []
        if counts is None:
            counts = {}
        counts.update(candidates=0, pending=0, decrypted_vectors=0)
        where, args = memory_scope_filter(self.db.keys, conv, before=before)
        with self.db:
            rows = self.db.query(
                f"SELECT m.id,m.object_id,m.row_version,m.ts,m.weight,v.object_id AS vector_id "
                f"FROM {SCHEMA}.indexable_memory m LEFT JOIN {SCHEMA}.memory_index i "
                "ON i.memory_id=m.id AND i.source_version=m.row_version AND i.status='ready' AND i.profile=%s "
                f"LEFT JOIN {SCHEMA}.memory_vector v USING(memory_id,source_version,profile) WHERE ({where})",
                (self.profile, *args), binary=True)
        counts["candidates"] = len(rows)
        if not rows:
            return []
        pending = [row for row in rows if row["vector_id"] is None]
        counts["pending"] = len(pending)
        if len(pending) == len(rows):
            counts["fallback_reason"] = "index_pending"
            return None
        query_vector, = self.encoder.encode([query], query=True)
        pattern = _exact_pattern(query) if exact else None
        normalized = _normalize(query)
        ranked = []
        now = time.time()
        ready = [row for row in rows if row["vector_id"] is not None]
        for offset in range(0, len(ready), 256):
            batch = ready[offset:offset + 256]
            found = self._payloads(batch, where, args, counts)
            batch = [row for row in batch if row["id"] in found]
            scores = self._window_scores([found[row["id"]] for row in batch], query_vector)
            pos = 0
            for row in batch:
                value = found[row["id"]]
                spans = value.spans
                segment = scores[pos:pos + len(spans)]
                pos += len(spans)
                if not segment:
                    continue
                best = max(range(len(segment)), key=segment.__getitem__)
                score = segment[best]
                matched = exact and (bool(pattern and pattern.search(value.match_text)) or
                                     any(name in normalized for name in value.names))
                if math.isfinite(score) and (matched or score >= self.min_score):
                    age = max(0.0, now - row["ts"]) / 86400
                    recency = 1.0 / (1.0 + age * 0.35)
                    priority = row["weight"] * recency
                    blended = score + 0.10 * recency * min(1.5, max(0.0, float(row["weight"])))
                    rank = (bool(matched), round(blended, 2) if exact else blended, priority, score, row["id"])
                    ranked.append((rank, row, spans[best]))
        # Newly committed or edited rows can still supply an exact identifier before encoding.
        if pending and exact:
            recent = heapq.nlargest(400, pending, key=lambda r: (r["ts"], r["id"]))
            for row, text in self._current_texts(recent, where, args):
                source = _normalize(text)
                if (pattern and pattern.search(source)) or any(name in normalized for name in _names(source)):
                    ranked.append(((True, 0.0, row["weight"], 0.0, row["id"]), row, (0, len(text))))
        ranked.sort(key=lambda hit: hit[0], reverse=True)
        return self._select(ranked, limit, where, args, normalized, pattern)

    def _current_texts(self, candidates, where, args):
        original = {row["id"]: row for row in candidates}
        with self.db:
            records = self.db.query(f"SELECT m.* FROM {SCHEMA}.indexable_memory m WHERE ({where}) "
                                    "AND m.id=ANY(%s::bigint[])", (*args, list(original)), binary=True)
        for record in records:
            row = original[record["id"]]
            if (record["object_id"], record["row_version"]) == (row["object_id"], row["row_version"]):
                yield row, self.db.keys.open("memory", record)["text"]

    def _select(self, ranked, limit, where, args, query, pattern):
        if not ranked:
            return []
        selected = []
        # Score the full authorized set, but only fetch source plaintext for top hits and a few alternates.
        shortlist = ranked[:max(16, limit * 3)]
        texts = {r["id"]: t for r, t in self._current_texts([r for _, r, _ in shortlist], where, args)}
        selected_rows = []
        for rank, row, (start, end) in shortlist:
            text = texts.get(row["id"])
            if not text:
                continue
            if self.tokens(selected + [(row["ts"], text)]) > self.token_budget:
                if rank[0]:
                    for a, b, span in self.encoder.passages(text):
                        norm = _normalize(span)
                        if (pattern and pattern.search(norm)) or any(name in query for name in _names(norm)):
                            start, end = a, b
                            break
                text = text[start:end]
                if self.tokens(selected + [(row["ts"], text)]) > self.token_budget:
                    continue
            selected.append((row["ts"], text))
            selected_rows.append(row)
            if len(selected) == limit:
                break
        if not selected:
            return []
        # Tokenizing long memories can overlap a panel edit or revoke in a different process.
        with self.db:
            rows = self.db.query(f"SELECT m.id,m.object_id,m.row_version FROM {SCHEMA}.indexable_memory m "
                                 f"WHERE ({where}) AND m.id=ANY(%s::bigint[])",
                                 (*args, [r["id"] for r in selected_rows]), binary=True)
        valid = {(r["id"], r["object_id"], r["row_version"]) for r in rows}
        return sorted((hit for r, hit in zip(selected_rows, selected)
                       if (r["id"], r["object_id"], r["row_version"]) in valid), key=lambda hit: hit[0])

    def tokens(self, hits):
        lines = [f"[{_format_ts(ts)}] {text}" for ts, text in sorted(hits, key=lambda hit: hit[0])]
        return self.encoder.token_count(memory_context(lines))

    def recall(self, query, limit, conv, keyword, *, before=None):
        start = time.monotonic()
        counts = {}
        try:
            hits = self.search(query, limit, conv, counts=counts, before=before)
        except ModelUnavailable:
            counts["fallback_reason"] = "model_unavailable"
            hits = None
        except InvalidMemoryVector:
            counts["fallback_reason"] = "invalid_vector"
            hits = None
        if self.mode(conv) == "shadow":
            counts["semantic_ms"] = round((time.monotonic() - start) * 1000)
            start = time.monotonic()
            baseline = keyword(query, limit, conv, before=before)
            counts.update(fallback=hits is None, keyword_ms=round((time.monotonic() - start) * 1000),
                          keyword_hits=len(baseline), semantic_hits=len(hits or []),
                          common_hits=len(set(baseline).intersection(hits or [])))
            if hits is not None:
                try:
                    counts.update(keyword_bge_tokens=self.tokens(baseline), semantic_bge_tokens=self.tokens(hits))
                except ModelUnavailable:
                    pass
            print("[memory-shadow]", json.dumps(counts, sort_keys=True), flush=True)
            return baseline
        return keyword(query, limit, conv, before=before) if hits is None else hits
