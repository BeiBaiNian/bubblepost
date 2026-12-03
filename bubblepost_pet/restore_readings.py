"""Replay article erasures on a private SQLite copy before it can be opened by the app."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from . import article_dependencies as dependencies


def _readonly(path):
    return sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)


def _identity(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='content_erasure'").fetchone():
        raise ValueError("这个备份早于文章删除记录，需要先核对旧库")
    row = db.execute("SELECT value FROM state WHERE key='content_database_identity'").fetchone()
    if not row or not re.fullmatch(r"[0-9a-f]{32}", row[0]):
        raise ValueError("无法核对这份库的身份")
    return row[0]


def export_erasures(source: Path, output: Path):
    with closing(_readonly(source)) as db:
        db.execute("BEGIN")
        identity = _identity(db)
        keys = dict(db.execute("SELECT article_key,url_tag FROM content_erasure ORDER BY article_key"))
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        path = Path(tmp) / "deletions.json"
        path.touch(mode=0o600)
        with path.open("w", encoding="utf-8") as file:
            json.dump({"version": 1, "database": identity, "erased": keys}, file)
            file.flush()
            os.fsync(file.fileno())
        os.link(path, output)
    return {"erased": len(keys)}


def restore_copy(snapshot: Path, journal: Path, destination: Path):
    manifest = json.loads(journal.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("version") != 1 or not isinstance(manifest.get("erased"), dict):
        raise ValueError("删除清单格式无效")
    keys = manifest["erased"]
    if any(not re.fullmatch(r"[0-9a-f]{32}", k) or not isinstance(v, str) or
           (v and not re.fullmatch(r"[0-9a-f]{64}", v)) for k, v in keys.items()):
        raise ValueError("删除清单包含无效的文章编号或来源标记")
    if destination.exists():
        raise FileExistsError("恢复目标已存在，请指定新的副本")
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        path = Path(tmp) / "restored.db"
        path.touch(mode=0o600)
        with closing(_readonly(snapshot)) as source, closing(sqlite3.connect(path)) as copy:
            source.backup(copy)
            if _identity(copy) != manifest.get("database"):
                raise ValueError("删除清单与备份属于不同数据库")
            copy.execute("PRAGMA secure_delete=ON")
            copy.execute("PRAGMA journal_mode=DELETE")
            with copy:
                copy.execute("BEGIN IMMEDIATE")
                known = dict(copy.execute("SELECT article_key,url_tag FROM content_erasure"))
                if any(keys.get(k) != v for k, v in known.items()):
                    raise ValueError("清单缺少备份中已经登记的删除")
                removed = 0
                for key, tag in keys.items():
                    row = copy.execute("SELECT id,canonical_url FROM content_item WHERE erasure_key=?", (key,)).fetchone()
                    if row:
                        if tag and dependencies.url_tag(copy, row[1]) != tag:
                            raise ValueError("清单中的来源标记与备份不符")
                        if dependencies.pending_review(copy, row[0]):
                            raise ValueError("该备份仍有未确认来源的旧存档，无法核对删除范围")
                        dependencies.erase(copy, row[0])
                        removed += 1
                    copy.execute("INSERT OR IGNORE INTO content_erasure(article_key,erased_at,url_tag) "
                                 "VALUES(?,CAST(strftime('%s','now') AS REAL),?)", (key, tag))
            copy.execute("VACUUM")
            if copy.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("恢复副本未通过 SQLite 完整性检查")
        os.link(path, destination)
    return {"replayed": len(keys), "removed_from_snapshot": removed}
