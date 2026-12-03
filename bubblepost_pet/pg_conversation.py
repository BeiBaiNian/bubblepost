"""Encrypted PostgreSQL conversation turns for the storage integration rehearsal."""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import ssl
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import psycopg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from .conversation import chat_route, target_peer


class PrivateStoreError(RuntimeError):
    pass


class TransitKeys:
    """Only the randomly generated data keys are sent to Vault Transit."""

    def __init__(self, endpoint: str, key: str, token_file: Path, ca_file: Path):
        url = urlsplit(endpoint)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.query or url.fragment or url.path not in ("", "/")
                or not re.fullmatch(r"[a-zA-Z0-9_-]+", key)):
            raise PrivateStoreError("密钥服务需要 HTTPS 地址和有效的 Transit 密钥名")
        self.host, self.port = url.hostname, url.port or 443
        self.key, self.token_file = key, token_file
        self.tls = ssl.create_default_context(cafile=str(ca_file))

    def _call(self, action: str, field: str, value: str, expected: str) -> str:
        connection = http.client.HTTPSConnection(self.host, self.port, timeout=8, context=self.tls)
        try:
            token = self.token_file.read_text(encoding="utf-8").strip()
            if not token:
                raise ValueError
            connection.request("POST", f"/v1/transit/{action}/{self.key}", json.dumps({field: value}),
                               {"X-Vault-Token": token, "Content-Type": "application/json"})
            reply = connection.getresponse()
            body = reply.read(32769)
            if reply.status != 200 or len(body) > 32768:
                raise ValueError
            result = json.loads(body)["data"][expected]
            if not isinstance(result, str) or not result:
                raise ValueError
            return result
        except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError):
            raise PrivateStoreError("密钥服务未完成所请求的操作") from None
        finally:
            connection.close()

    def wrap(self, raw: bytes) -> str:
        return self._call("encrypt", "plaintext", base64.b64encode(raw).decode("ascii"), "ciphertext")

    def unwrap(self, wrapped: str) -> bytes:
        text = self._call("decrypt", "ciphertext", wrapped, "plaintext")
        try:
            raw = base64.b64decode(text, validate=True)
            if len(raw) != 32:
                raise ValueError
            return raw
        except ValueError:
            raise PrivateStoreError("密钥服务返回了无效的数据密钥") from None

    def rewrap(self, wrapped: str) -> str:
        return self._call("rewrap", "ciphertext", wrapped, "ciphertext")


def connect_verified(dsn: str, ca_file: Path):
    options = conninfo_to_dict(dsn)
    host = options.get("host", "")
    if not host or host.startswith(("/", "@")) or "," in host:
        raise PrivateStoreError("需要单一可校验的 PostgreSQL 主机名")
    conn = psycopg.connect(dsn, sslrootcert=str(ca_file), sslmode="verify-full", gssencmode="disable",
                           connect_timeout=8, application_name="bubblepost-storage-check", autocommit=True)
    try:
        row = conn.execute("SELECT ssl FROM pg_catalog.pg_stat_ssl WHERE pid=pg_backend_pid()").fetchone()
        if not row or not row[0]:
            raise PrivateStoreError("PostgreSQL 连接未使用 TLS")
        return conn
    except BaseException:
        conn.close()
        raise


class ConversationTurns:
    """One atomic event, history pair, derived memory and prepared reply per row."""

    def __init__(self, conn, keys: TransitKeys, index_key: bytes, *, temporary: bool):
        if len(index_key) != 32 or not conn.autocommit:
            raise PrivateStoreError("会话存储需要独立索引密钥和短事务连接")
        self.conn, self.keys, self.index_key = conn, keys, index_key
        self.temporary = temporary
        self.table = sql.Identifier("pg_temp" if temporary else "bubblepost_private", "conversation_turn_v1")

    def install(self) -> None:
        if not self.temporary:
            self.conn.execute("CREATE SCHEMA IF NOT EXISTS bubblepost_private")
        prefix = sql.SQL("TEMPORARY ") if self.temporary else sql.SQL("")
        self.conn.execute(sql.SQL("""
            CREATE {}TABLE IF NOT EXISTS {} (
                id uuid PRIMARY KEY, conversation bytea NOT NULL, upstream bytea NOT NULL,
                version integer NOT NULL CHECK(version=1), nonce bytea NOT NULL,
                wrapped_key text NOT NULL, payload bytea NOT NULL, UNIQUE(conversation,upstream)
            )""").format(prefix, self.table))

    def _tag(self, purpose: bytes, data: bytes) -> bytes:
        return hmac.digest(self.index_key, purpose + b"\0" + data, hashlib.sha256)

    def _scope(self, conv: str) -> bytes:
        if target_peer(conv, chat_route(conv)) is None:
            raise PrivateStoreError("读取需要已核实的机器人和会话")
        return self._tag(b"conversation", conv.encode())

    @staticmethod
    def _aad(record_id: UUID, scope: bytes, upstream: bytes) -> bytes:
        return b"bubblepost/conversation_turn/payload/v1\0" + record_id.bytes + scope + upstream

    def append(self, conv: str, event: str, question: str, reply: str, memory: str) -> UUID:
        if not event:
            raise PrivateStoreError("受理消息必须有稳定的上游编号")
        scope = self._scope(conv)
        upstream = self._tag(b"upstream", scope + event.encode())
        value = {"conversation": conv, "event": event, "question": question, "reply": reply, "memory": memory}
        record_id, data_key, nonce = uuid4(), AESGCM.generate_key(256), os.urandom(12)
        ciphertext = AESGCM(data_key).encrypt(nonce, json.dumps(value, ensure_ascii=False).encode(),
                                              self._aad(record_id, scope, upstream))
        wrapped = self.keys.wrap(data_key)
        inserted = self.conn.execute(sql.SQL(
            "INSERT INTO {}(id,conversation,upstream,version,nonce,wrapped_key,payload) VALUES(%s,%s,%s,1,%s,%s,%s) "
            "ON CONFLICT(conversation,upstream) DO NOTHING RETURNING id").format(self.table),
            (record_id, scope, upstream, nonce, wrapped, ciphertext)).fetchone()
        if inserted:
            return inserted[0]
        existing = self.conn.execute(sql.SQL("SELECT id FROM {} WHERE conversation=%s AND upstream=%s").format(self.table),
                                     (scope, upstream)).fetchone()
        if existing and self.read(conv, existing[0]) == value:
            return existing[0]
        raise PrivateStoreError("同一上游编号已有不同内容，已保留原记录")

    def read(self, conv: str, record_id: UUID) -> dict | None:
        scope = self._scope(conv)
        row = self.conn.execute(sql.SQL(
            "SELECT upstream,nonce,wrapped_key,payload FROM {} WHERE id=%s AND conversation=%s AND version=1"
        ).format(self.table), (record_id, scope)).fetchone()
        if row is None:
            return None
        upstream, nonce, wrapped, payload = row
        try:
            plain = AESGCM(self.keys.unwrap(wrapped)).decrypt(bytes(nonce), bytes(payload),
                                                              self._aad(record_id, scope, bytes(upstream)))
            value = json.loads(plain)
            if value["conversation"] != conv or self._tag(b"upstream", scope + value["event"].encode()) != bytes(upstream):
                raise ValueError
            return value
        except (InvalidTag, KeyError, ValueError, TypeError):
            raise PrivateStoreError("记录身份或密文校验失败") from None

    def rewrap(self, conv: str, record_id: UUID) -> bool:
        scope = self._scope(conv)
        row = self.conn.execute(sql.SQL("SELECT wrapped_key FROM {} WHERE id=%s AND conversation=%s").format(self.table),
                                (record_id, scope)).fetchone()
        if not row:
            return False
        new = self.keys.rewrap(row[0])
        return self.conn.execute(sql.SQL(
            "UPDATE {} SET wrapped_key=%s WHERE id=%s AND conversation=%s AND wrapped_key=%s").format(self.table),
            (new, record_id, scope, row[0])).rowcount == 1


def check_configured_services() -> dict:
    from .config import load_dotenv

    load_dotenv()
    try:
        keys = TransitKeys(os.environ["BP_TRANSIT_URL"], os.environ["BP_TRANSIT_KEY"],
                           Path(os.environ["BP_TRANSIT_TOKEN_FILE"]), Path(os.environ["BP_TRANSIT_CA_FILE"]))
        lookup = Path(os.environ["BP_INDEX_KEY_FILE"]).read_bytes()
        dsn = Path(os.environ["BP_PG_DSN_FILE"]).read_text(encoding="utf-8").strip()
        with connect_verified(dsn, Path(os.environ["BP_PG_CA_FILE"])) as conn:
            turns = ConversationTurns(conn, keys, lookup, temporary=True)
            turns.install()
            a, b = "private:onebot:10:20", "private:onebot:11:20"
            record_id = turns.append(a, "1", "fixture question", "fixture reply", "fixture memory")
            if turns.read(a, record_id)["reply"] != "fixture reply" or turns.read(b, record_id) is not None:
                raise PrivateStoreError("会话读取验证失败")
        return {"verified_tls": True, "transit_roundtrip": True, "cross_account_isolation": True}
    except (OSError, KeyError, ValueError, psycopg.Error):
        raise PrivateStoreError("请核对测试数据库、证书和密钥服务配置") from None
