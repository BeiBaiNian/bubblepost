"""QQ 登录凭据：现有 SQLite 数据库中的 AES-GCM 密文，主密钥独立保存。"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time


class CredentialError(RuntimeError):
    """只包含固定文案，不包含秘密或底层异常。"""


def _aes():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return AESGCM
    except (ImportError, OSError):
        raise CredentialError("缺少 cryptography，密码功能不可用") from None


def _private(path: Path, *, directory: bool = False) -> None:
    if os.name != "nt":
        os.chmod(path, 0o700 if directory else 0o600)
        return
    # 新目录先移除继承和额外 ACL；密文写入前限制临时文件访问。
    result = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"],
                            capture_output=True, text=True, check=True)
    match = re.search(r"S-1-[0-9-]+", result.stdout)
    if not match:
        raise CredentialError("无法确定当前用户的文件访问权限")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for args in (["/reset"], ["/inheritance:r", "/grant:r",
                 "*" + match[0] + (":(OI)(CI)F" if directory else ":F")]):
        subprocess.run(["icacls", str(path), *args], capture_output=True,
                       check=True, creationflags=flags)


class QQCredentials:
    def __init__(self, db_path: Path, *, key_file: str | Path | None = None, clock=time.time, store=None):
        self.store = store
        self.db_path = Path(db_path).absolute()
        self.root = self.db_path.parent
        self.directory = self.root / "qq-login"
        self.key_path = Path(key_file).absolute() if key_file else self.root / "qq-login-master.key"
        self.account_path = self.directory / "account.enc"
        self.state_path = self.directory / "state.json"
        self._mutex = threading.RLock()
        self.clock = clock

    def _connect(self, *, readonly=False):
        if self.store is not None:
            return self.store.db
        # 凭据模块绝不创建业务库或猜测数据源；建表由 Store 的正常迁移完成。
        if not self.db_path.is_file() or self.db_path.is_symlink():
            raise CredentialError("业务数据库不存在或路径是链接，请先核验数据绑定")
        db = sqlite3.connect(self.db_path.as_uri() + ("?mode=ro" if readonly else "?mode=rw"),
                             uri=True, timeout=5)
        try:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_login_credential'").fetchone():
                raise CredentialError("数据库尚未完成 QQ 凭据表升级，请重启更新后的应用")
            return contextlib.closing(db)
        except Exception:
            db.close()
            raise

    def _check(self, path: Path, *, directory=False):
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise CredentialError("QQ 凭据路径不能是链接")
        mode = path.stat().st_mode
        if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
            raise CredentialError("QQ 凭据路径类型错误")
        if os.name != "nt" and (mode & 0o077 or path.stat().st_uid != os.geteuid()):
            raise CredentialError("QQ 凭据权限不正确：目录需 0700，文件需 0600 且属于运行用户")

    @contextlib.contextmanager
    def locked(self, *, create=True):
        with self._mutex:
            try:
                if not self.root.is_dir():
                    raise CredentialError("运行数据目录不存在，请先核验数据绑定")
                if not self.directory.exists() and create:
                    self.directory.mkdir(mode=0o700)
                    _private(self.directory, directory=True)
                self._check(self.directory, directory=True)
                lock_path = self.directory / ".lock"
                if not lock_path.exists():
                    fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    os.close(fd)
                    _private(lock_path)
                self._check(lock_path)
                with lock_path.open("r+b") as lock:
                    if os.name == "nt":
                        import msvcrt
                        if lock.seek(0, 2) == 0:
                            lock.write(b"0"); lock.flush()
                        lock.seek(0)
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        with self._connect() as db:
                            with db:
                                db.execute("BEGIN IMMEDIATE")
                                self._db = db
                                try:
                                    yield
                                finally:
                                    self._db = None
                    finally:
                        if os.name == "nt":
                            lock.seek(0)
                            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            except CredentialError:
                raise
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
                raise CredentialError("QQ 凭据数据库或密钥无法访问、写入或正在被其他进程使用") from None

    def _atomic(self, path: Path, data: bytes):
        if path.exists():
            self._check(path)
        fd, name = tempfile.mkstemp(prefix=".qq-tmp-", dir=path.parent)
        temporary = Path(name)
        try:
            os.close(fd)
            _private(temporary)
            with temporary.open("wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _state(self):
        row = self._db.execute("SELECT state FROM qq_login_credential WHERE id=1").fetchone()
        if row:
            return self._decode_state(row[0])
        # 兼容上一版独立文件。只有密钥、状态和密文都校验通过才一次性导入；
        # 原件留在原处，已建立数据库行后绝不再次导入，清除凭据时一并删除。
        envelope = None
        if self.state_path.exists():
            self._check(self.state_path)
            state = self._decode_state(self.state_path.read_bytes())
            if self.account_path.exists():
                self._check(self.account_path)
                envelope = self.account_path.read_bytes()
                self._decrypt(state, envelope)
            elif state["ever_saved"] or self.key_path.exists():
                self._key(state)
        else:
            if self.account_path.exists() or self.key_path.exists() or self.key_path.is_symlink():
                raise CredentialError("QQ 凭据状态缺失，请核验密钥与密文，未自动初始化")
            state = {"version": 1, "revision": secrets.token_hex(16), "ever_saved": False,
                     "last_attempt": 0, "rejections": {}, "cooldown_until": 0}
        self._db.execute("INSERT INTO qq_login_credential(id,state,envelope) VALUES(1,?,?)",
                         (json.dumps(state), envelope))
        return state

    @staticmethod
    def _decode_state(raw):
        try:
            state = json.loads(raw)
            if not (state["version"] == 1 and re.fullmatch(r"[0-9a-f]{32}", state["revision"])
                    and isinstance(state["ever_saved"], bool) and isinstance(state["rejections"], dict)
                    and all(isinstance(state[k], (int, float)) and 0 <= state[k] < 1e12
                            for k in ("last_attempt", "cooldown_until"))):
                raise ValueError()
            return state
        except (KeyError, TypeError, ValueError):
            raise CredentialError("QQ 凭据状态损坏，未自动重置") from None

    def _write_state(self, state):
        self._db.execute("UPDATE qq_login_credential SET state=? WHERE id=1", (json.dumps(state),))

    def _envelope(self):
        row = self._db.execute("SELECT envelope FROM qq_login_credential WHERE id=1").fetchone()
        return row[0] if row else None

    def _write_envelope(self, envelope):
        self._db.execute("UPDATE qq_login_credential SET envelope=? WHERE id=1", (envelope,))

    def _key(self, state, *, initialize=False):
        if self.key_path.is_symlink():
            raise CredentialError("QQ 主密钥不能是链接")
        if not self.key_path.exists():
            if not initialize or state["ever_saved"] or self._envelope() is not None or self.account_path.exists():
                raise CredentialError("QQ 登录主密钥缺失，未生成替代密钥")
            self.key_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._atomic(self.key_path, secrets.token_bytes(32))
        self._check(self.key_path)
        key = self.key_path.read_bytes()
        if len(key) != 32:
            raise CredentialError("QQ 登录主密钥格式错误")
        return key

    def _read(self, state):
        return self._decrypt(state, self._envelope())

    def _decrypt(self, state, raw):
        aes = _aes()(self._key(state))
        try:
            envelope = json.loads(raw)
            revision = envelope["revision"]
            if envelope["version"] != 1 or not re.fullmatch(r"[0-9a-f]{32}", revision):
                raise ValueError()
            plain = aes.decrypt(base64.b64decode(envelope["nonce"], validate=True),
                                base64.b64decode(envelope["ciphertext"], validate=True),
                                ("bubblepost/qq-login/account/v1/" + revision).encode())
            value = json.loads(plain)
            if not (re.fullmatch(r"[1-9][0-9]{4,11}", value["uin"])
                    and re.fullmatch(r"[0-9a-f]{32}", value["password_md5"])
                    and isinstance(value["saved_at"], (int, float))):
                raise ValueError()
            return value
        except CredentialError:
            raise
        except Exception:
            raise CredentialError("QQ 凭据解密失败：密钥不匹配或密文损坏，原密文已保留") from None

    def read(self):
        with self.locked():
            state = self._state()
            if self._envelope() is None:
                raise CredentialError("尚未保存 QQ 登录凭据")
            return self._read(state)

    def status(self, *, initialize=False):
        saved = False
        try:
            _aes()
            if not initialize:
                # 普通状态轮询只读，不创建凭据目录或进行旧文件迁移。
                with self._connect(readonly=True) as db:
                    row = db.execute("SELECT state,envelope FROM qq_login_credential WHERE id=1").fetchone()
                if row:
                    state = self._decode_state(row[0])
                    saved = row[1] is not None
                    value = self._decrypt(state, row[1]) if saved else {}
                    if state["ever_saved"] or self.key_path.exists() or self.key_path.is_symlink():
                        self._key(state)
                    return self._status(state, value)
                if not self.state_path.exists():
                    if self.key_path.exists() or self.account_path.exists() or self.key_path.is_symlink():
                        raise CredentialError("QQ 凭据状态缺失，请核验密钥与密文，未自动初始化")
                    return {"saved": False, "available": True, "revision": "", "cooldown_until": 0}
                self._check(self.state_path)
                state = self._decode_state(self.state_path.read_bytes())
                saved = self.account_path.exists()
                if saved:
                    self._check(self.account_path)
                value = self._decrypt(state, self.account_path.read_bytes()) if saved else {}
                if state["ever_saved"] or self.key_path.exists():
                    self._key(state)
                return self._status(state, value)
            with self.locked():
                state = self._state()
                saved = self._envelope() is not None
                value = self._read(state) if saved else {}
                if state["ever_saved"] or self.key_path.exists() or self.key_path.is_symlink():
                    self._key(state)
                return self._status(state, value)
        except CredentialError as exc:
            return {"saved": saved, "available": False, "error": str(exc),
                    "revision": "", "cooldown_until": 0}
        except (OSError, sqlite3.Error):
            return {"saved": saved, "available": False, "error": "QQ 凭据数据库或密钥无法读取",
                    "revision": "", "cooldown_until": 0}

    @staticmethod
    def _status(state, value):
        return {"saved": bool(value), "available": True, "revision": state["revision"],
                "uin": value.get("uin", ""), "saved_at": value.get("saved_at", 0),
                "cooldown_until": max(state["cooldown_until"], state["last_attempt"] + 30)}

    def save(self, uin, password_md5, *, expected_revision):
        if not re.fullmatch(r"[1-9][0-9]{4,11}", uin) or not re.fullmatch(r"[0-9a-f]{32}", password_md5):
            raise CredentialError("QQ 凭据格式无效")
        with self.locked():
            aes_class = _aes()
            state = self._state()
            if state["revision"] != expected_revision:
                raise CredentialError("凭据已更新或清除，本次登录未保存")
            # 更新前必须能解密旧值，不能用新密码掩盖密钥损坏。
            if self._envelope() is not None:
                self._read(state)
            key = self._key(state, initialize=True)
            revision = secrets.token_hex(16)
            nonce = secrets.token_bytes(12)
            value = {"uin": uin, "password_md5": password_md5, "saved_at": self.clock()}
            encrypted = aes_class(key).encrypt(nonce, json.dumps(value).encode(),
                         ("bubblepost/qq-login/account/v1/" + revision).encode())
            state.update(revision=revision, ever_saved=True)
            # 代次和密文在同一事务中提交，任何写入失败都保留旧值。
            self._write_state(state)
            self._write_envelope(json.dumps({"version": 1, "revision": revision,
                         "nonce": base64.b64encode(nonce).decode(),
                         "ciphertext": base64.b64encode(encrypted).decode()}).encode())

    def forget(self):
        with self.locked():
            state = self._state()
            state["revision"] = secrets.token_hex(16)
            self._write_state(state)
            self._write_envelope(None)
            self.account_path.unlink(missing_ok=True)
            self.state_path.unlink(missing_ok=True)
            for parent in (self.directory, self.root):
                for path in parent.glob(".qq-tmp-*"):
                    if path.is_file() and not path.is_symlink():
                        path.unlink()

    def reserve_attempt(self):
        with self.locked():
            state = self._state()
            until = max(state["cooldown_until"], state["last_attempt"] + 30)
            if self.clock() < until:
                raise CredentialError(f"密码请求冷却中，请在 {int(until - self.clock()) + 1} 秒后重试")
            state["last_attempt"] = self.clock()
            self._write_state(state)

    def record_result(self, uin, *, rejected):
        with self.locked():
            state = self._state()
            account = hashlib.sha256(uin.encode()).hexdigest()
            count = int(state["rejections"].get(account, 0)) + 1 if rejected else 0
            state["rejections"][account] = count
            # 实例级冷却也防止通过更换账号规避连续拒绝限制。
            total = int(state.get("reject_count", 0)) + 1 if rejected else 0
            state["reject_count"] = total
            if count >= 3 or total >= 3:
                state["cooldown_until"] = self.clock() + 900
            self._write_state(state)
