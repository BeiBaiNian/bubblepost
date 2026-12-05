"""Application-side encryption and equality indexes for the bubblepost_v1 schema."""
from __future__ import annotations

import base64
from datetime import date
import hmac
import json
import math
import os
from pathlib import Path
import struct
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.keywrap import aes_key_unwrap, aes_key_wrap


FORMAT = "bp-pg-rows-v1"
SCHEMA = "bubblepost_v1"
ENVELOPE = {"object_id", "row_version", "key_id", "wrapped_dek", "nonce", "ciphertext"}
FLOATS = set(("ts weight cost allowance expires_at released_at created_at updated_at last_referenced_at "
              "requested_at last_reported_at received_at last_authorized_at last_verified_at fetched_at "
              "summarized_at next_retry_at next_try_at next_notify_at sent_at erased_at").split())
BOOLEANS = {"ok", "is_current", "notes_saved", "reviewed", "paused"}
CONTEXT = {"memory", "history", "diary"}
IDS = set(("memory history diary collect usage event content_item content_chunk content_report "
           "content_request message_receipt content_auth_account legacy_context_archive").split())
# Parent rows precede children so that one business transaction can write related objects.
KEYS = {
    "state": ("key",), "quota_cache": ("key",), "memory": ("id",), "history": ("id",),
    "diary": ("id",), "collect": ("id",), "usage": ("id",), "event": ("id",),
    "qq_login_credential": ("id",), "memory_compression_draft": ("id",),
    "content_item": ("id",), "content_chunk": ("id",), "content_binding": ("item_id", "conv"),
    "content_report": ("id",), "content_request": ("id",), "message_receipt": ("id",),
    "ingress_control": ("id",), "content_auth_account": ("id",), "content_auth_session": ("id",),
    "legacy_context_archive": ("id",), "content_erasure": ("article_key",),
    "content_dependency": ("item_id", "target", "record_id"),
}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def authenticated_data(table, object_id, revision, columns):
    values = {}
    for name, value in columns.items():
        if value is None:
            values[name] = None
        elif name.endswith("_tag"):
            values[name] = {"hex": bytes(value).hex()}
        elif name in FLOATS:
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("PG 数值必须是有限数")
            values[name] = {"f64be": struct.pack(">d", number).hex()}
        elif isinstance(value, (UUID, date)):
            values[name] = str(value)
        else:
            values[name] = value
    return canonical([FORMAT, table, "ciphertext", str(object_id), revision, values])


def packed(row):
    return canonical({k: {"$binary": base64.b64encode(v).decode("ascii")} if isinstance(v, bytes) else v
                      for k, v in row.items()})


class RecordKeys:
    def __init__(self, path):
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if data["format"] != "bubblepost-local-keyring/v1":
            raise ValueError("PG 密钥文件格式不匹配")
        self.id = str(UUID(data["key_id"]))
        self.wrapping = base64.b64decode(data["wrapping_key_base64"], validate=True)
        self.index = base64.b64decode(data["index_key_base64"], validate=True)
        if len(self.wrapping) != 32 or len(self.index) != 32 or self.wrapping == self.index:
            raise ValueError("PG 密钥长度或用途不匹配")

    def tag(self, purpose, value):
        return hmac.digest(self.index, b"bubblepost.pg.tag.v1\0" + purpose.encode("ascii") +
                           b"\0" + str(value).encode("utf-8"), "sha256")

    def open(self, table, record):
        if str(record["key_id"]) != self.id:
            raise ValueError("PG 记录与密钥编号不匹配")
        columns = {k: v for k, v in record.items() if k not in ENVELOPE}
        aad = authenticated_data(table, record["object_id"], record["row_version"], columns)
        dek = aes_key_unwrap(self.wrapping, bytes(record["wrapped_dek"]))
        row = json.loads(AESGCM(dek).decrypt(bytes(record["nonce"]), bytes(record["ciphertext"]), aad))
        return {k: base64.b64decode(v["$binary"], validate=True) if isinstance(v, dict) and
                set(v) == {"$binary"} else v for k, v in row.items()}

    def seal(self, table, row, columns, previous=None):
        object_id = str(previous["object_id"]) if previous else str(uuid4())
        revision = previous["row_version"] + 1 if previous else 1
        aad = authenticated_data(table, object_id, revision, columns)
        dek, nonce = AESGCM.generate_key(bit_length=256), os.urandom(12)
        return dict(columns, object_id=object_id, row_version=revision, key_id=self.id,
                    wrapped_dek=aes_key_wrap(self.wrapping, dek), nonce=nonce,
                    ciphertext=AESGCM(dek).encrypt(nonce, packed(row), aad))


def visibility(conv):
    from .conversation import chat_route, target_peer
    head = conv.partition(":")[0]
    if head in ("self", "journal") and (conv == head or chat_route(conv)):
        return head
    if conv == "private:cli" or target_peer(conv, chat_route(conv)) is not None:
        return "bound"
    return "review"


def tag_field(table, column):
    name = column.removesuffix("_tag")
    aliases = {"url": "canonical_url", "source": "source_scope", "parent": "parent_id",
               "target": "target_conv", "credential": "credential_id"}
    field = aliases.get(name, name)
    if name in {"conv", "target"}:
        return field, "conversation"
    if name in {"route", "account", "scene"}:
        return field, name
    return field, table + "." + name


def projection(keys, table, row, columns, previous=None, **overrides):
    scope = None
    if table in CONTEXT:
        scope = ("review" if previous and previous["visibility"] == "review"
                 else visibility(str(row.get("conv") or "legacy")))
    result = {}
    for col in columns:
        if col in overrides:
            val = overrides[col]
        elif col == "visibility":
            val = scope
        elif col == "source_class":
            val = row["source_scope"].partition(":")[0]
        elif col == "erasure_key":
            val = str(UUID(row[col]))
        elif col.endswith("_tag"):
            field, purpose = tag_field(table, col)
            raw = row.get(field, "")
            if col == "conv_tag" and (scope == "review" or (table in {"usage","event"} and
                                      visibility(str(raw)) == "review")):
                val = None
            elif col in {"credential_tag", "target_tag"} and not raw:
                val = None
            else:
                val = keys.tag(purpose, raw)
        elif col in BOOLEANS:
            val = bool(row[col])
        elif col in FLOATS:
            val = float(row[col]) if row[col] is not None else None
        else:
            val = row[col]
        result[col] = val
    return result
