"""NI-7 离线契约、凭据故障与登录并发回归。仅用临时目录和模拟 NapCat。"""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import sqlite3
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.parse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bubblepost_pet.config import Config
from bubblepost_pet.napcat_client import (NapCatClient, NapCatAPIError, NapCatUnavailable,
                                        NapCatUnsupported, PasswordLoginResult)
from bubblepost_pet.qq_channel import QQChannel, QQOperationError
from bubblepost_pet.qq_credentials import QQCredentials, CredentialError
from bubblepost_pet.qq_security import secure_request, request_origin, password_request_allowed
from bubblepost_pet.store import Store

UIN = "12345678"
PASSWORD = "offline-example-password"
DIGEST = hashlib.md5(PASSWORD.encode(), usedforsecurity=False).hexdigest()
CAPTCHA = PasswordLoginResult("captcha", {"url": "https://ssl.captcha.qq.com/template/wireless_mqq_captcha.html?aid=2081081773&sid=challenge-only-secret"})
DEVICE = PasswordLoginResult("device", {"url": "https://accounts.qq.com/safe/verify?sig=device-secret&uin-token=uin-secret"})


class Clock:
    def __init__(self): self.now = time.time()
    def __call__(self): return self.now
    def advance(self, seconds): self.now += seconds


class Client:
    def __init__(self):
        self.online = False
        self.uin = UIN
        self.result = PasswordLoginResult("accepted")
        self.login_on_accept = True
        self.calls = []
        self.accounts = []
        self.quick_error = None
        self.password_error = None
        self.gate = None
        self.entered = threading.Event()
        self.device_status = 0
        self.qrcode = ""
    def check_login_status(self):
        return {"isLogin": self.online, "loginPhase": "online" if self.online else "waiting_qrcode", "qrcodeurl": self.qrcode}
    def get_qrcode(self):
        self.calls.append(("get_qrcode",))
        self.qrcode = "https://ssl.ptlogin2.qq.com/test-ordinary-login"
        return self.qrcode
    def login_info(self): return {"uin": self.uin}
    def quick_login_list(self): return self.accounts
    def auto_login_account(self): return ""
    def password_login(self, uin, digest):
        self.calls.append(("password", uin, digest))
        self.entered.set()
        if self.gate: self.gate.wait(5)
        if self.password_error: raise self.password_error
        if self.result.state == "accepted" and self.login_on_accept: self.online = True
        return self.result
    def quick_login(self, uin):
        self.calls.append(("quick", uin))
        if self.quick_error: raise self.quick_error
        self.online = True
    def captcha_login(self, uin, digest, ticket, randstr, sid):
        self.calls.append(("captcha", uin, digest, ticket, randstr, sid))
        if self.result.state == "accepted": self.online = True
        return self.result
    def new_device_qrcode(self, uin, jump):
        return {"str_url": "https://accounts.qq.com/verify?fixture=" + "x" * 400, "bytes_token": "device-poll-secret"}
    def poll_new_device_qrcode(self, uin, token):
        self.calls.append(("device_poll", token))
        return {"uint32_guarantee_status": self.device_status, "str_nt_succ_token": "confirmed-device-token"}
    def new_device_login(self, uin, digest, token):
        self.calls.append(("device_login", uin, digest, token))
        self.online = True
        return PasswordLoginResult("accepted")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bubblepost-ni7-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.clock = Clock()
        self.db_path = self.root / "app.db"
        store = Store(str(self.db_path))
        store.db.execute("INSERT INTO memory(ts,kind,text) VALUES(?,?,?)", (1, "test", "existing memory"))
        store.db.commit()
        store.db.close()
        self.credentials = QQCredentials(self.db_path, clock=self.clock)
        self.cfg = Config(db_path=str(self.db_path), napcat_managed=True,
                          qq_password_enabled=True, qq_password_contract="napcat-ni7-v1",
                          qq_password_image="sha256:" + "a" * 64)
        self.client = Client()
        self.channel = QQChannel(self.cfg, client=self.client, onebot_probe=lambda: False)
        self.login = self.channel.password
        self.login.clock = self.clock
        self.login.credentials = self.credentials
        self.addCleanup(self.channel.close)

    def wait(self):
        end = time.monotonic() + 8
        while self.login.inflight and time.monotonic() < end: time.sleep(.01)
        self.assertFalse(self.login.inflight, "模拟网络任务未结束")
        self.channel.poll(allow_recovery=False, force_accounts=True)
        return self.login.status()["task"]

    def start(self, **kwargs):
        self.login.start(uin=UIN, password=PASSWORD, **kwargs)
        return self.wait()

    def seed(self):
        status = self.credentials.status(initialize=True)
        self.credentials.save(UIN, "b" * 32, expected_revision=status["revision"])

    @contextlib.contextmanager
    def database(self, *, readonly=False):
        with contextlib.closing(sqlite3.connect(self.db_path.as_uri() + ("?mode=ro" if readonly else "?mode=rw"), uri=True)) as db:
            with db:
                yield db

    def envelope(self):
        with self.database(readonly=True) as db:
            return db.execute("SELECT envelope FROM qq_login_credential WHERE id=1").fetchone()[0]

    def legacy(self):
        self.seed()
        with self.database() as db:
            state, envelope = db.execute("SELECT state,envelope FROM qq_login_credential WHERE id=1").fetchone()
            self.credentials._atomic(self.credentials.account_path, envelope)
            self.credentials._atomic(self.credentials.state_path, state.encode())
            db.execute("DELETE FROM qq_login_credential")

    def session(self):
        link = self.login.verification_link()
        entry = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)["entry"][0]
        session = self.login.redeem(entry)
        nonce = self.login.verification_state(session)["nonce"]
        return entry, session, nonce


class StorageTests(Base):
    def test_encrypted_database_roundtrip_preserves_business_data(self):
        self.seed()
        self.assertEqual(self.credentials.read()["password_md5"], "b" * 32)
        for path in self.root.rglob("*"):
            if path.is_file():
                raw = path.read_bytes()
                self.assertNotIn(UIN.encode(), raw)
                self.assertNotIn(("b" * 32).encode(), raw)
        self.assertFalse(self.credentials.account_path.exists())
        with self.database(readonly=True) as db:
            self.assertEqual(db.execute("SELECT text FROM memory").fetchall(), [("existing memory",)])
            self.assertEqual(db.execute("SELECT count(*) FROM qq_login_credential").fetchone()[0], 1)
        if os.name != "nt":
            self.assertEqual(self.credentials.key_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.credentials.directory.stat().st_mode & 0o777, 0o700)

    def test_missing_key_does_not_regenerate(self):
        self.seed()
        encrypted = self.envelope()
        self.credentials.key_path.unlink()
        self.assertFalse(self.credentials.status()["available"])
        with self.assertRaises(CredentialError): self.credentials.read()
        self.assertFalse(self.credentials.key_path.exists())
        self.assertEqual(encrypted, self.envelope())

    def test_wrong_key_and_corrupt_ciphertext_preserved(self):
        self.seed()
        self.credentials.key_path.write_bytes(b"x" * 32)
        self.assertFalse(self.credentials.status()["available"])
        self.assertEqual(self.credentials.key_path.read_bytes(), b"x" * 32)
        with self.database() as db:
            db.execute("UPDATE qq_login_credential SET envelope=? WHERE id=1", (b"corrupt",))
        self.assertFalse(self.credentials.status()["available"])
        self.assertEqual(self.envelope(), b"corrupt")

    def test_configured_key_opens_existing_credential_after_move(self):
        self.seed()
        moved = self.root / "private" / "qq.key"
        moved.parent.mkdir()
        self.credentials.key_path.rename(moved)
        self.cfg.qq_login_key_file = str(moved)
        channel = QQChannel(self.cfg, client=self.client, onebot_probe=lambda: False)
        self.addCleanup(channel.close)
        cred = channel.password.credentials
        self.assertEqual(cred.read()["password_md5"], "b" * 32)
        self.assertFalse(self.credentials.key_path.exists())
        envelope = self.envelope()
        moved.unlink()
        self.assertFalse(cred.status()["available"])
        self.assertFalse(moved.exists())
        self.assertEqual(envelope, self.envelope())

    def test_first_save_creates_key_only_at_configured_path(self):
        key = self.root / "separate" / "qq.key"
        cred = QQCredentials(self.db_path, key_file=key)
        revision = cred.status(initialize=True)["revision"]
        cred.save(UIN, DIGEST, expected_revision=revision)
        self.assertEqual(len(key.read_bytes()), 32)
        self.assertFalse(self.credentials.key_path.exists())
        self.assertEqual(cred.read()["password_md5"], DIGEST)

    def test_write_failure_retains_old_value(self):
        self.seed()
        revision = self.credentials.status()["revision"]
        with patch.object(self.credentials, "_write_envelope", side_effect=sqlite3.OperationalError("readonly")):
            with self.assertRaises(CredentialError): self.credentials.save(UIN, DIGEST, expected_revision=revision)
        self.assertEqual(self.credentials.read()["password_md5"], "b" * 32)
        self.assertEqual(self.credentials.status()["revision"], revision)

    def test_missing_database_is_not_created(self):
        missing = self.root / "missing.db"
        credentials = QQCredentials(missing)
        self.assertFalse(credentials.status(initialize=True)["available"])
        self.assertFalse(missing.exists())

    def test_status_only_reads_without_initializing(self):
        self.assertTrue(self.credentials.status()["available"])
        self.assertFalse(self.credentials.directory.exists())
        with self.database(readonly=True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM qq_login_credential").fetchone()[0], 0)

    def test_legacy_migration_once_and_forget_does_not_resurrect(self):
        self.legacy()
        before = self.credentials.account_path.read_bytes()
        self.assertTrue(self.credentials.status()["saved"])
        self.assertEqual(self.credentials.read()["password_md5"], "b" * 32)
        self.assertEqual(self.envelope(), before)
        self.assertEqual(self.credentials.account_path.read_bytes(), before)
        revision = self.credentials.status()["revision"]
        self.credentials.save(UIN, DIGEST, expected_revision=revision)
        restarted = QQCredentials(self.db_path)
        self.assertEqual(restarted.read()["password_md5"], DIGEST)
        restarted.forget()
        self.assertFalse(self.credentials.account_path.exists())
        self.assertFalse(self.credentials.state_path.exists())
        self.assertFalse(QQCredentials(self.db_path).status()["saved"])

    def test_corrupt_legacy_migration_keeps_original_and_database_empty(self):
        self.legacy()
        self.credentials.account_path.write_bytes(b"corrupt")
        with self.assertRaises(CredentialError): self.credentials.read()
        self.assertEqual(self.credentials.account_path.read_bytes(), b"corrupt")
        with self.database(readonly=True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM qq_login_credential").fetchone()[0], 0)

    def test_store_upgrade_preserves_existing_memory(self):
        with self.database() as db:
            db.execute("DROP TABLE qq_login_credential")
        self.assertFalse(self.credentials.status()["available"])
        store = Store(str(self.db_path))
        store.db.close()
        self.seed()
        with self.database(readonly=True) as db:
            self.assertEqual(db.execute("SELECT text FROM memory").fetchall(), [("existing memory",)])

    def test_saved_login_after_restart_needs_no_input(self):
        self.assertEqual(self.start()["save_result"], "saved")
        self.client.online = False
        self.clock.advance(31)
        restarted = QQChannel(self.cfg, client=self.client, onebot_probe=lambda: False)
        self.addCleanup(restarted.close)
        self.channel = restarted
        self.login = restarted.password
        self.login.clock = self.clock
        self.login.credentials.clock = self.clock
        self.login.start(saved=True)
        self.assertEqual(self.wait()["stage"], "complete")
        self.assertEqual(self.client.calls[-1], ("password", UIN, DIGEST))

    def test_forget_invalidates_revision_and_keeps_key(self):
        self.seed()
        revision = self.credentials.status()["revision"]
        self.credentials.forget()
        self.assertTrue(self.credentials.key_path.exists())
        with self.assertRaises(CredentialError): self.credentials.save(UIN, DIGEST, expected_revision=revision)
        self.assertFalse(self.credentials.status()["saved"])

    def test_missing_dependency_fails_closed(self):
        with patch("bubblepost_pet.qq_credentials._aes", side_effect=CredentialError("缺少依赖")):
            self.assertFalse(self.credentials.status(initialize=True)["available"])
        self.assertFalse(self.credentials.key_path.exists())


class LoginTests(Base):
    def test_only_confirmed_target_saves_and_onebot_separate(self):
        task = self.start()
        self.assertEqual(task["save_result"], "saved")
        self.assertEqual(self.credentials.read()["password_md5"], DIGEST)
        self.assertFalse(self.channel.status()["onebot"]["ok"])
        raw = json.dumps(self.channel.diagnostics())
        for secret in (UIN, PASSWORD, DIGEST): self.assertNotIn(secret, raw)

    def test_save_can_be_disabled(self):
        task = self.start(save=False)
        self.assertEqual(task["stage"], "complete")
        self.assertFalse(self.credentials.status()["saved"])

    def test_online_session_cannot_validate_new_password(self):
        self.client.online = True
        task = self.start()
        self.assertEqual(task["stage"], "failed")
        self.assertEqual(self.client.calls, [])
        self.assertFalse(self.credentials.status()["saved"])

    def test_wrong_account_not_saved(self):
        self.client.uin = "87654321"
        self.assertEqual(self.start()["stage"], "failed")
        self.assertFalse(self.credentials.status()["saved"])

    def test_accepted_is_not_online(self):
        self.client.login_on_accept = False
        self.assertEqual(self.start()["stage"], "waiting")
        self.assertFalse(self.credentials.status()["saved"])

    def test_failed_new_password_keeps_old(self):
        self.seed()
        self.client.result = PasswordLoginResult("rejected")
        self.assertEqual(self.start()["stage"], "failed")
        self.assertEqual(self.credentials.read()["password_md5"], "b" * 32)

    def test_replacing_saved_account_requires_confirmation_before_request(self):
        self.seed()
        self.client.uin = "87654321"
        with self.assertRaises(QQOperationError) as raised:
            self.login.start(uin=self.client.uin, password=PASSWORD)
        self.assertEqual(raised.exception.code, "account_change_confirmation")
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.credentials.read()["uin"], UIN)
        self.login.start(uin=self.client.uin, password=PASSWORD, confirm_replace=True)
        self.assertEqual(self.wait()["save_result"], "saved")
        self.assertEqual(self.credentials.read()["uin"], self.client.uin)

    def test_save_failure_online_is_reported(self):
        self.seed()
        with patch.object(self.credentials, "save", side_effect=CredentialError("模拟磁盘只读")):
            task = self.start()
        self.assertEqual(task["stage"], "complete")
        self.assertEqual(task["save_result"], "failed")
        self.assertEqual(self.credentials.read()["password_md5"], "b" * 32)

    def test_concurrent_cancelled_and_late_response(self):
        self.client.gate = threading.Event()
        self.login.start(uin=UIN, password=PASSWORD)
        self.assertTrue(self.client.entered.wait(3))
        with self.assertRaises(QQOperationError): self.login.start(uin=UIN, password=PASSWORD)
        with self.assertRaises(QQOperationError): self.channel.quick_login(UIN)
        self.channel.cancel()
        with self.assertRaises(QQOperationError): self.login.start(uin=UIN, password=PASSWORD)
        self.client.gate.set()
        self.assertEqual(self.wait()["stage"], "cancelled")
        self.assertFalse(self.credentials.status()["saved"])
        self.assertEqual(len(self.client.calls), 1)
        self.assertNotIn("md5", self.login.task)

    def test_forget_and_late_response(self):
        self.seed()
        self.client.gate = threading.Event()
        self.login.start(uin=UIN, password=PASSWORD)
        self.assertTrue(self.client.entered.wait(3))
        self.login.forget()
        self.client.gate.set()
        self.wait()
        self.assertFalse(self.credentials.status()["saved"])

    def test_new_revision_prevents_old_save(self):
        self.client.gate = threading.Event()
        self.login.start(uin=UIN, password=PASSWORD)
        self.assertTrue(self.client.entered.wait(3))
        self.seed()
        self.client.gate.set()
        self.assertEqual(self.wait()["save_result"], "failed")
        self.assertEqual(self.credentials.read()["password_md5"], "b" * 32)

    def test_expiry_discards_late_success(self):
        self.client.gate = threading.Event()
        self.login.start(uin=UIN, password=PASSWORD)
        self.assertTrue(self.client.entered.wait(3))
        self.clock.advance(601)
        self.client.gate.set()
        self.assertEqual(self.wait()["stage"], "expired")
        self.assertFalse(self.credentials.status()["saved"])

    def test_timeout_not_replayed_or_saved_on_unproven_online(self):
        self.client.password_error = NapCatUnavailable("模拟超时")
        self.assertEqual(self.start()["stage"], "uncertain")
        self.client.online = True
        self.channel.poll()
        self.assertEqual(len(self.client.calls), 1)
        self.assertFalse(self.credentials.status()["saved"])
        self.assertEqual(self.login.status()["task"]["save_result"], "not_verified")

    def test_saved_quick_success_never_submits_password(self):
        self.seed()
        self.client.accounts = [{"uin": UIN, "isQuickLogin": True}]
        self.login.start(saved=True)
        self.assertEqual(self.wait()["stage"], "complete")
        self.assertEqual([x[0] for x in self.client.calls], ["quick"])

    def test_saved_quick_explicit_failure_falls_back_once(self):
        self.seed()
        self.client.accounts = [{"uin": UIN}]
        self.client.quick_error = NapCatAPIError("历史会话已失效")
        self.login.start(saved=True)
        self.assertEqual(self.wait()["stage"], "complete")
        self.assertEqual([x[0] for x in self.client.calls], ["quick", "password"])

    def test_saved_quick_timeout_no_password_fallback(self):
        self.seed()
        self.client.accounts = [{"uin": UIN}]
        self.client.quick_error = NapCatUnavailable("超时")
        self.login.start(saved=True)
        self.assertEqual(self.wait()["stage"], "uncertain")
        self.assertEqual([x[0] for x in self.client.calls], ["quick"])

    def test_saved_quick_security_check_stops_before_password(self):
        self.seed()
        self.client.accounts = [{"uin": UIN}]
        self.client.quick_error = NapCatAPIError("登录受限，请先完成手机短信验证")
        self.login.start(saved=True)
        self.assertEqual(self.wait()["stage"], "failed")
        self.assertEqual(self.channel.status()["phase"], "login_limited")
        self.assertEqual([call[0] for call in self.client.calls], ["quick"])
        self.assertTrue(self.credentials.status()["saved"])

    def test_phone_only_verification_has_instructions_and_no_panel_challenge(self):
        self.client.result = PasswordLoginResult("verification_required")
        task = self.start()
        self.assertEqual(task["verification_issue"], "verification_required")
        self.assertIn("手机 QQ", task["message"])
        self.assertNotIn("challenge_id", task)
        with self.assertRaises(QQOperationError): self.login.verification_link()
        self.assertNotIn("qrcode", self.channel.status())

    def test_cooldown_survives_restart_and_watchdog_never_uses_password(self):
        self.client.result = PasswordLoginResult("rejected")
        for _ in range(3):
            self.start()
            self.clock.advance(31)
        restarted = QQCredentials(self.db_path, clock=self.clock)
        with self.assertRaises(CredentialError): restarted.reserve_attempt()
        for _ in range(3): self.channel.poll()
        self.assertEqual(len(self.client.calls), 3)
        self.assertGreater(restarted.status()["cooldown_until"], self.clock())


class VerificationTests(Base):
    def test_captcha_callback_once_and_secrets_not_in_status(self):
        self.client.result = CAPTCHA
        self.assertEqual(self.start()["stage"], "captcha")
        entry, session, nonce = self.session()
        with self.assertRaises(QQOperationError): self.login.redeem(entry)
        raw = json.dumps(self.channel.diagnostics())
        for value in (entry, session, nonce, "challenge-only-secret", DIGEST): self.assertNotIn(value, raw)
        self.client.result = PasswordLoginResult("accepted")
        self.login.verify(session, nonce, {"ticket": ["real-human-ticket"], "randstr": ["human-rand"]})
        with self.assertRaises(QQOperationError): self.login.verify(session, nonce, {"ticket": ["real-human-ticket"]})
        self.channel.poll(force_accounts=True)
        self.assertEqual(self.credentials.read()["password_md5"], DIGEST)

    def test_fake_ticket_wrong_nonce_and_expired_link(self):
        self.client.result = CAPTCHA
        self.start()
        entry, session, nonce = self.session()
        with self.assertRaises(QQOperationError): self.login.verify(session, "wrong", {})
        with self.assertRaises(QQOperationError): self.login.verify(session, nonce, {"ticket": ["terror_fake"], "randstr": ["x"]})
        self.clock.advance(301)
        with self.assertRaises(QQOperationError): self.login.verification_state(session)
        self.assertEqual([x[0] for x in self.client.calls], ["password"])

    def test_repeated_challenge_revokes_old_session(self):
        self.client.result = CAPTCHA
        first = self.start()
        _, session, nonce = self.session()
        self.client.result = DEVICE
        response = self.login.verify(session, nonce, {"ticket": ["human-ticket"], "randstr": ["human-rand"]})
        with self.assertRaises(QQOperationError): self.login.verification_state(session)
        current = self.login.status()["task"]
        self.assertEqual((current["id"], current["stage"]), (first["id"], "device"))
        self.assertNotEqual(current["challenge_id"], first["challenge_id"])
        with self.assertRaises(QQOperationError): self.login.verification_link(first["challenge_id"])
        entry = urllib.parse.parse_qs(urllib.parse.urlsplit(response["next_url"]).query)["entry"][0]
        new_session = self.login.redeem(entry)
        self.assertEqual(self.login.verification_state(new_session)["stage"], "device")
        with self.assertRaises(QQOperationError): self.login.redeem(entry)
        self.assertEqual([c[0] for c in self.client.calls], ["password", "captcha"])

    def test_device_qr_with_poll_token_in_url(self):
        self.client.result = DEVICE
        self.start()
        _, session, nonce = self.session()
        qr = "https://accounts.qq.com/verify?str_url=qr%2Bdata%3D"
        with patch.object(self.client, "new_device_qrcode", return_value={"str_url": qr}):
            self.login.verify(session, nonce, {})
        self.assertEqual(self.login.verification_state(session)["qrcode"], qr)
        self.clock.advance(3)
        self.login.verify(session, nonce, {})
        self.assertEqual(self.client.calls[-1], ("device_poll", "cXIrZGF0YT0="))
        self.assertFalse(self.client.online)

    def test_device_qr_read_failure_allows_manual_retry(self):
        self.client.result = DEVICE
        self.start()
        _, session, nonce = self.session()
        with patch.object(self.client, "new_device_qrcode", side_effect=NapCatUnavailable("offline fixture")):
            with self.assertRaises(QQOperationError) as error: self.login.verify(session, nonce, {})
        self.assertEqual(error.exception.code, "device_qr_unavailable")
        self.assertFalse(self.login.verification_state(session)["qrcode"])
        self.clock.advance(3)
        self.login.verify(session, nonce, {})
        self.assertTrue(self.login.verification_state(session)["qrcode"])
        self.assertEqual([c[0] for c in self.client.calls], ["password"])

    def test_invalid_device_qr_is_hidden_and_can_be_read_again(self):
        self.client.result = DEVICE
        self.start()
        _, session, nonce = self.session()
        with patch.object(self.client, "new_device_qrcode", return_value={"str_url": "https://example.invalid/?str_url=private"}):
            with self.assertRaises(QQOperationError) as error: self.login.verify(session, nonce, {})
        self.assertEqual(error.exception.code, "device_qr_unavailable")
        self.assertNotIn("example.invalid", str(error.exception))
        self.assertFalse(self.login.verification_state(session)["qrcode"])
        self.assertNotIn("private", json.dumps(self.channel.diagnostics()))
        self.clock.advance(3)
        self.login.verify(session, nonce, {})
        self.assertTrue(self.login.verification_state(session)["qrcode"])
        self.assertEqual([c[0] for c in self.client.calls], ["password"])

    def test_unusable_challenge_preserves_type_and_saved_credentials(self):
        self.seed()
        original = self.envelope()
        self.client.qrcode = "https://ssl.ptlogin2.qq.com/unrelated-login-qr"
        for kind, url in (("captcha", "https://fixture.invalid/?sid=private"),
                          ("captcha", "https://ssl.captcha.qq.com/?aid=12345"),
                          ("device", "https://accounts.qq.com:invalid/?sig=private"),
                          ("device", "http://accounts.qq.com/?sig=private"), ("device", "")):
            with self.subTest(kind=kind, url=url):
                self.client.result = PasswordLoginResult(kind, {"url": url})
                self.login.start(saved=True)
                task = self.wait()
                self.assertEqual((task["stage"], task["verification_issue"], task["using_saved"]), ("failed", kind, True))
                self.assertNotIn("challenge_id", task)
                with self.assertRaises(QQOperationError): self.login.verification_link()
                state = self.channel.status()
                self.assertEqual((state["phase"], state["status_label"]), ("password_failed", task["label"]))
                self.assertNotIn("qrcode", state)
                self.assertFalse(state["onebot"]["ok"])
                self.assertNotIn("private", json.dumps(self.channel.diagnostics()))
                self.assertEqual(self.envelope(), original)
                self.clock.advance(31)

    def test_cancelled_callback_and_untrusted_url(self):
        self.client.result = CAPTCHA
        self.start()
        _, session, nonce = self.session()
        self.channel.cancel()
        with self.assertRaises(QQOperationError): self.login.verify(session, nonce, {})
        self.clock.advance(31)
        self.client.result = PasswordLoginResult("captcha", {"url": "https://evil.invalid/?aid=12345&sid=x"})
        self.assertEqual(self.start()["stage"], "failed")

    def test_device_requires_confirmed_status_and_success_token(self):
        self.client.result = DEVICE
        self.start()
        _, session, nonce = self.session()
        self.login.verify(session, nonce, {})
        self.assertNotIn("device-poll-secret", json.dumps(self.login.verification_state(session)))
        self.clock.advance(3)
        self.client.device_status = 3
        self.login.verify(session, nonce, {})
        self.assertFalse(any(c[0] == "device_login" for c in self.client.calls))
        self.clock.advance(3)
        self.client.device_status = 1
        self.login.verify(session, nonce, {})
        self.channel.poll(force_accounts=True)
        self.assertEqual(self.credentials.read()["password_md5"], DIGEST)
        self.assertEqual(self.client.calls[-1][-1], "confirmed-device-token")


class ContractTests(unittest.TestCase):
    @patch("bubblepost_pet.config.load_dotenv", lambda: None)
    def test_default_enabled_with_optional_contract_and_explicit_disable(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(Config.from_env().qq_password_enabled)
        with patch.dict(os.environ, {"QQ_PASSWORD_ENABLED": "false"}, clear=True):
            self.assertFalse(Config.from_env().qq_password_enabled)
        channel = QQChannel(Config(), client=Client())
        self.addCleanup(channel.close)
        self.assertEqual(channel.password.availability(), "")

    def test_empty_success_challenges_rejection_and_unknown_failure(self):
        client = NapCatClient("http://127.0.0.1:6099", "test-token")
        with patch.object(client, "_authenticate", return_value="credential"):
            for data, expected in ((None, "accepted"), ({}, "accepted"),
                   ({"needCaptcha": True, "proofWaterUrl": "https://ssl.captcha.qq.com/x"}, "captcha"),
                   ({"needNewDevice": True, "jumpUrl": "https://accounts.qq.com/x"}, "device"),
                   ({"needCaptcha": True}, "captcha"), ({"needNewDevice": True, "jumpUrl": None}, "device")):
                with patch.object(client, "_call_authenticated", return_value={"code": 0, "data": data}):
                    self.assertEqual(client.password_login(UIN, DIGEST).state, expected)
            for message, expected in (("密码错误", "rejected"), ("echo " + DIGEST, "failed"),
                                      ("设备锁，需要短信验证", "verification_required"), ("登录过于频繁", "login_limited")):
                with patch.object(client, "_call_authenticated", return_value={"code": 1, "message": message}):
                    result = client.password_login(UIN, DIGEST)
                    self.assertEqual(result.state, expected)
                    self.assertNotIn(DIGEST, repr(result))

    def test_unsupported_and_timeout_once(self):
        client = NapCatClient("http://127.0.0.1:6099", "test-token")
        with patch.object(client, "_request", side_effect=NapCatUnsupported("404")):
            self.assertEqual(client.password_login(UIN, DIGEST).state, "unsupported")
        with patch.object(client, "_authenticate", return_value="credential"), patch.object(client, "_call_authenticated", side_effect=NapCatUnavailable("timeout")) as call:
            with self.assertRaises(NapCatUnavailable): client.password_login(UIN, DIGEST)
            self.assertEqual(call.call_count, 1)

    def test_http_allowed_and_trusted_proxy_cannot_be_spoofed(self):
        cfg = Config()
        http = {"Host": "192.0.2.1:5800", "X-Forwarded-Proto": "https"}
        self.assertTrue(password_request_allowed(cfg, http, "192.0.2.2"))
        self.assertFalse(secure_request(cfg, http, "192.0.2.2"))
        cfg.admin_public_origin = "http://192.0.2.1:5800"
        self.assertTrue(password_request_allowed(cfg, http, "192.0.2.2"))
        self.assertFalse(password_request_allowed(cfg, {"Host": "other.example"}, "192.0.2.2"))
        headers = {"Host": "panel.example", "X-Forwarded-Proto": "https"}
        cfg.admin_public_origin = "https://panel.example"
        self.assertFalse(password_request_allowed(cfg, headers, "127.0.0.1"))
        cfg.admin_trusted_proxies = "127.0.0.1"
        self.assertTrue(secure_request(cfg, headers, "127.0.0.1"))
        self.assertTrue(password_request_allowed(cfg, headers, "127.0.0.1"))
        self.assertFalse(password_request_allowed(cfg, headers, "192.0.2.1"))
        headers["Host"] = "evil.invalid"
        self.assertFalse(password_request_allowed(cfg, headers, "127.0.0.1"))


class HTTPTests(Base):
    def setUp(self):
        super().setUp()
        from http.server import ThreadingHTTPServer
        from bubblepost_pet.admin import AdminServer
        self.cfg.admin_enabled = True
        self.cfg.admin_host = "127.0.0.1"
        self.cfg.admin_port = 0
        self.cfg.admin_token = "offline-admin-token"
        servers = []
        def create(*args):
            server = ThreadingHTTPServer(*args)
            servers.append(server)
            return server
        self.admin = AdminServer(self.cfg, None, None, qq_channel=self.channel)
        with patch("bubblepost_pet.admin.ThreadingHTTPServer", side_effect=create): self.admin.start()
        self.server = servers[0]
        self.port = self.server.server_address[1]
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, path, values=None, *, headers=None, auth=True):
        if auth:
            path += ("&" if "?" in path else "?") + "token=" + self.cfg.admin_token
        body = urllib.parse.urlencode(values) if values is not None else None
        request_headers = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}",
                           "X-QQ-CSRF": self.admin.qq_csrf, "Content-Type": "application/x-www-form-urlencoded"}
        request_headers.update(headers or {})
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("POST" if values is not None else "GET", path, body=body, headers=request_headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode()
        finally:
            connection.close()

    def proxy(self):
        self.cfg.admin_public_origin = "https://panel.example"
        self.cfg.admin_trusted_proxies = "127.0.0.1"
        return {"Host": "panel.example", "Origin": "https://panel.example", "X-Forwarded-Proto": "https"}

    def test_admin_csrf_origin_preserved_and_http_password_allowed(self):
        code, _, _ = self.request("/qq/action", {}, auth=False)
        self.assertEqual(code, 403)
        code, _, _ = self.request("/qq/action", {}, headers={"X-QQ-CSRF": ""})
        self.assertEqual(code, 403)
        code, _, _ = self.request("/qq/action", {}, headers={"Origin": "https://evil.invalid"})
        self.assertEqual(code, 403)
        code, _, page = self.request("/qq")
        self.assertEqual(code, 200)
        self.assertIn('id="qq-password-fields" disabled', page)
        headers = {"Host": "192.0.2.1:5800", "Origin": "http://192.0.2.1:5800"}
        code, _, raw = self.request("/qq/status", headers=headers)
        self.assertEqual(code, 200)
        status = json.loads(raw)["password_login"]
        self.assertTrue(status["available"])
        self.assertTrue(status["connection_allowed"])
        self.assertFalse(status["secure_transport"])
        code, _, body = self.request("/qq/action", {"action": "password_login", "account": UIN, "password": PASSWORD})
        self.assertEqual(code, 200)
        self.assertNotIn(PASSWORD, body)
        self.assertEqual(self.wait()["save_result"], "saved")
        self.client.online = False
        self.clock.advance(31)
        code, _, body = self.request("/qq/action", {"action": "saved_login"}, headers=headers)
        self.assertEqual(code, 200)
        self.assertEqual(self.wait()["stage"], "complete")
        self.assertNotIn(DIGEST, body)

    def test_https_login_form_and_disabled_feature_forget(self):
        headers = self.proxy()
        code, _, _ = self.request("/qq/action", {"action": "password_login", "account": UIN, "password": PASSWORD}, headers=headers)
        self.assertEqual(code, 200)
        self.wait()
        self.assertTrue(self.credentials.status()["saved"])
        self.cfg.qq_password_enabled = False
        code, _, _ = self.request("/qq/action", {"action": "forget_password"}, headers=headers)
        self.assertEqual(code, 400)
        code, _, _ = self.request("/qq/action", {"action": "forget_password", "confirm": "1"}, headers=headers)
        self.assertEqual(code, 200)
        self.assertFalse(self.credentials.status()["saved"])
        self.assertTrue(self.client.online)

    def test_scoped_verification_https_cookie_and_replay(self):
        self.verification_roundtrip(self.proxy(), secure=True)

    def test_scoped_verification_public_http_cookie_and_replay(self):
        self.verification_roundtrip({"Host": "192.0.2.1:5800", "Origin": "http://192.0.2.1:5800"}, secure=False)

    @unittest.skipUnless("--browser" in sys.argv, "加 --browser 运行离线 Chromium 界面测试")
    def test_saved_login_blocked_dialog_and_explicit_qr_fallback(self):
        from playwright.sync_api import expect, sync_playwright

        self.seed()
        original = self.envelope()
        self.client.result = PasswordLoginResult("device", {"url": "https://unverified.invalid/?sig=private"})
        base = f"http://127.0.0.1:{self.port}"
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            panel = browser.new_page(viewport={"width": 390, "height": 844})
            external = []
            def local_only(route):
                if route.request.url.startswith(base + "/"):
                    route.continue_()
                else:
                    external.append(route.request.url)
                    route.abort()
            panel.route("**/*", local_only)
            panel.goto(base + "/qq?token=" + self.cfg.admin_token)
            expect(panel.locator("#qq-status-chip")).to_have_text("未登录")
            panel.locator("#qq-saved-login").click()
            dialog = panel.get_by_role("dialog", name="新设备验证暂不可用")
            expect(dialog).to_be_visible()
            expect(dialog).to_contain_text("验证地址未通过安全校验")
            expect(panel.locator("#qq-status-chip")).to_have_text("新设备验证暂不可用")
            expect(panel.locator("#qq-password-saved")).to_contain_text("已保存登录凭据")
            expect(panel.locator("#qq-password-progress")).not_to_contain_text("请求保存")
            expect(panel.locator("#qq-login-card")).to_be_hidden()
            self.assertNotIn("entry_hash", self.login.task)
            dialog.get_by_role("button", name="关闭").click()
            with panel.expect_response(lambda res: "/qq/status?" in res.url):
                panel.evaluate("window.dispatchEvent(new Event('focus'))")
            expect(dialog).to_be_hidden()
            panel.get_by_role("button", name="查看验证提示").click()
            expect(dialog).to_be_visible()
            self.assertEqual([c[0] for c in self.client.calls], ["password"])
            dialog.get_by_role("button", name="改用扫码登录").click()
            qr_card = panel.get_by_role("region", name="手机 QQ 扫码登录")
            expect(qr_card).to_be_visible()
            expect(qr_card).to_be_focused()
            expect(qr_card.locator("canvas")).to_be_in_viewport()
            expect(panel.locator("#qq-status-chip")).to_have_text("等待扫描登录二维码")
            expect(panel.locator("#qq-verification")).to_be_hidden()
            expect(dialog).to_be_hidden()
            self.assertEqual([c[0] for c in self.client.calls], ["password", "get_qrcode"])
            self.assertEqual(self.envelope(), original)
            self.assertFalse(external)

    @unittest.skipUnless("--browser" in sys.argv, "加 --browser 运行离线 Chromium 界面测试")
    def test_browser_prompts_and_continues_to_device_confirmation(self):
        self.browser_verification(android=False)

    @unittest.skipUnless("--browser" in sys.argv, "加 --browser 运行离线 Chromium 界面测试")
    def test_saved_login_device_dialog_reads_and_retries_qr(self):
        from playwright.sync_api import expect, sync_playwright

        self.seed()
        self.client.result = DEVICE
        base = f"http://127.0.0.1:{self.port}"
        qr = self.client.new_device_qrcode(UIN, "")
        with (patch.object(self.client, "new_device_qrcode", side_effect=[NapCatUnavailable("offline"), qr]) as read_qr,
              sync_playwright() as pw, pw.chromium.launch() as browser):
            context = browser.new_context(service_workers="block")
            context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
            panel = context.new_page()
            panel.goto(base + "/qq?token=" + self.cfg.admin_token)
            panel.locator("#qq-saved-login").click()
            dialog = panel.get_by_role("dialog", name="QQ 需要确认新设备")
            expect(dialog).to_be_visible()
            expect(panel.locator("#qq-status-chip")).to_contain_text("新设备")
            expect(panel.locator("#qq-login-card")).to_be_hidden()
            with context.expect_page() as opened:
                dialog.get_by_role("button", name="查看设备二维码").click()
            verify = opened.value
            expect(verify.locator("#verify-retry")).to_be_visible()
            expect(verify.locator("#verify-qr")).to_be_hidden()
            self.clock.advance(3)
            verify.locator("#verify-retry").click()
            expect(verify.locator("#verify-qr")).to_be_visible()
            expect(verify.locator("#verify-retry")).to_be_hidden()
            self.assertEqual(read_qr.call_count, 2)
            self.assertFalse(self.client.online)
            self.assertEqual([c[0] for c in self.client.calls].count("password"), 1)

    @unittest.skipUnless("--browser" in sys.argv, "加 --browser 运行离线移动端交接测试")
    def test_android_handoff_to_independent_browser_and_return(self):
        self.seed()
        self.browser_verification(android=True)

    def browser_verification(self, *, android):
        from playwright.sync_api import expect, sync_playwright

        self.client.result = CAPTCHA
        base = f"http://127.0.0.1:{self.port}"
        mock_sdk = """window.TencentCaptcha = class {
          constructor(aid, callback) { this.callback = callback; }
          show() {
            const button = document.createElement('button');
            button.id = 'fixture-captcha'; button.textContent = '离线验证';
            button.onclick = () => this.callback({ret: 0, ticket: 'fixture-ticket', randstr: 'fixture-rand'});
            document.body.appendChild(button);
          }
        };"""
        def offline_route(route):
            if route.request.url.startswith(base + "/"):
                route.continue_()
            elif route.request.url == "https://turing.captcha.qcloud.com/TCaptcha.js":
                route.fulfill(content_type="text/javascript", body=mock_sdk)
            else:
                route.abort()

        with sync_playwright() as pw, pw.chromium.launch() as browser:
            viewport = {"width": 390, "height": 844} if android else {"width": 1280, "height": 800}
            context = browser.new_context(service_workers="block", viewport=viewport)
            context.route("**/*", offline_route)
            if android:
                context.add_init_script("window.BubblePostAndroid = {}")
                # WebView 交给系统浏览器后仍位于原面板。204 模拟原生层拦下主框架导航。
                context.route("**/qq/verify?entry=*", lambda route: route.fulfill(status=204))
            panel = context.new_page()
            panel.goto(base + "/qq?token=" + self.cfg.admin_token)
            if android:
                panel.locator("#qq-saved-login").click()
            else:
                panel.locator("#qq-password-uin").fill(UIN)
                panel.locator("#qq-password").fill(PASSWORD)
                panel.locator("#qq-password-submit").click()
            dialog = panel.get_by_role("dialog", name="QQ 需要滑块验证")
            expect(dialog).to_be_visible()
            expect(dialog.get_by_role("button", name="打开滑块验证")).to_be_visible()
            expect(panel.locator("#qq-status-chip")).to_have_text("请完成滑块验证")
            dialog.get_by_text("稍后处理").click()
            with panel.expect_response(lambda res: "/qq/status?" in res.url):
                panel.evaluate("window.dispatchEvent(new Event('focus'))")
            expect(dialog).to_be_hidden()
            self.assertNotIn("entry_hash", self.login.task)

            if android:
                with panel.expect_request(lambda req: req.is_navigation_request() and "/qq/verify?entry=" in req.url) as navigation:
                    panel.get_by_text("继续人工验证", exact=True).click()
                url = navigation.value.url
                self.assertRegex(url.removeprefix(base), r"^/qq/verify\?entry=[A-Za-z0-9_-]{43}$")
                external = browser.new_context(service_workers="block", viewport=viewport)
                external.route("**/*", offline_route)
                verify = external.new_page()
                verify.goto(url)
            else:
                with context.expect_page() as opened:
                    panel.get_by_text("继续人工验证", exact=True).click()
                verify = opened.value
            verify.bring_to_front()
            expect(verify.locator("#fixture-captcha")).to_be_visible()
            self.assertIsNone(verify.evaluate("window.opener"))
            self.assertEqual(verify.evaluate("document.referrer"), "")
            self.assertEqual(verify.url, base + "/qq/verify")
            self.client.result = DEVICE
            verify.locator("#fixture-captcha").click()
            expect(verify.locator("#verify-qr")).to_be_visible()
            if android:
                with verify.expect_download() as saved_qr:
                    verify.locator("#verify-save").click()
                self.assertEqual(saved_qr.value.path().read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
            self.client.device_status = 3
            self.clock.advance(3)
            expect(verify.locator("#verify-message")).to_contain_text("已扫码")
            self.assertFalse(self.client.online)
            self.client.device_status = 1
            self.clock.advance(3)
            expect(verify.locator("#verify-message")).to_contain_text("设备确认已提交")
            panel.bring_to_front()
            panel.evaluate("window.dispatchEvent(new Event('focus'))")
            expect(panel.locator("#qq-password-progress")).to_contain_text("QQ 已登录" if android else "本次凭据已保存")
            self.assertEqual([c[0] for c in self.client.calls].count("password"), 1)

    def verification_roundtrip(self, headers, *, secure):
        self.client.result = CAPTCHA
        task = self.start()
        code, _, raw = self.request("/qq/action", {"action": "verification_link", "challenge_id": task["challenge_id"]}, headers=headers)
        self.assertEqual(code, 200)
        link = json.loads(raw)["url"]
        self.assertNotIn(self.cfg.admin_token, link)
        code, response_headers, _ = self.request(link, headers=headers, auth=False)
        self.assertEqual(code, 303)
        self.assertEqual(response_headers["Location"], "/qq/verify")
        self.assertEqual(response_headers["Cache-Control"], "no-store")
        cookie = response_headers["Set-Cookie"]
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/qq/verify"): self.assertIn(flag, cookie)
        if secure:
            self.assertIn("; Secure", cookie)
            self.assertTrue(cookie.startswith("__Secure-bp_qq_verify="))
        else:
            self.assertNotIn("Secure", cookie)
            self.assertTrue(cookie.startswith("bp_qq_verify="))
        code, _, _ = self.request(link, headers=headers, auth=False)
        self.assertEqual(code, 403)
        code, _, _ = self.request("/qq/verify/state", headers=headers, auth=False)
        self.assertEqual(code, 403)
        headers["Cookie"] = cookie.split(";", 1)[0]
        code, _, raw = self.request("/qq/verify/state", headers=headers, auth=False)
        self.assertEqual(code, 200)
        self.assertNotIn(DIGEST, raw)
        nonce = json.loads(raw)["nonce"]
        code, _, _ = self.request("/qq/verify", headers=headers, auth=True)
        self.assertEqual(code, 403)
        original_origin = headers["Origin"]
        headers["Origin"] = "https://evil.invalid"
        code, _, _ = self.request("/qq/verify/submit", {}, headers=headers, auth=False)
        self.assertEqual(code, 403)
        headers.update(Origin=original_origin, **{"X-QQ-Nonce": nonce})
        self.client.result = PasswordLoginResult("accepted")
        code, _, _ = self.request("/qq/verify/submit", {"ticket": "human-ticket", "randstr": "human-rand"}, headers=headers, auth=False)
        self.assertEqual(code, 200)
        self.channel.poll(force_accounts=True)
        self.assertTrue(self.credentials.status()["saved"])


if __name__ == "__main__":
    if "--browser" in sys.argv: sys.argv.remove("--browser")
    unittest.main(verbosity=2)
