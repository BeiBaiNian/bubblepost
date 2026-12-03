"""Real temporary TLS PostgreSQL and a separate loopback Transit API fixture."""
from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.x509.oid import NameOID
from psycopg.conninfo import make_conninfo

from bubblepost_pet.pg_conversation import ConversationTurns, PrivateStoreError, TransitKeys, connect_verified


def certificate(root):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=1)).add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"),
                           x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False).sign(key, hashes.SHA256()))
    (root / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private = root / "key.pem"
    private.touch(mode=0o600)
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))


def transit_fixture(root):
    versions = [AESGCM.generate_key(256)]
    token = (root / "token").read_text()

    def wrap(raw):
        nonce = os.urandom(12)
        data = nonce + AESGCM(versions[-1]).encrypt(nonce, raw, None)
        return "vault:v%d:%s" % (len(versions), base64.b64encode(data).decode())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            action = self.path.split("/")[-2]
            if self.headers.get("X-Vault-Token") != token or not self.path.endswith("/fixture"):
                self.send_error(403)
                return
            fields = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if action == "rotate-test-key":
                versions.append(AESGCM.generate_key(256))
                result = {}
            elif action == "encrypt":
                result = {"ciphertext": wrap(base64.b64decode(fields["plaintext"]))}
            else:
                _, version, text = fields["ciphertext"].split(":")
                data = base64.b64decode(text)
                raw = AESGCM(versions[int(version[1:]) - 1]).decrypt(data[:12], data[12:], None)
                result = {"plaintext": base64.b64encode(raw).decode()} if action == "decrypt" else {"ciphertext": wrap(raw)}
            body = json.dumps({"data": result}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(root / "cert.pem"), str(root / "key.pem"))
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        print(server.server_port, flush=True)
        server.serve_forever()


def rehearsal(root: Path, transit_url: str, bin_dir: Path):
    cluster, ca = root / "cluster", root / "cert.pem"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    password = secrets.token_urlsafe()
    pwfile = root / "pg-password"
    pwfile.write_text(password)
    env = dict(os.environ, PGHOST="127.0.0.1", PGPORT=str(port), PGUSER="bp_fixture",
               PGPASSWORD=password, PGSSLMODE="verify-full", PGSSLROOTCERT=str(ca), PGDATABASE="postgres")

    def pg(tool, *args):
        cmd = [str(bin_dir / tool), *map(str, args)]
        # A Windows server started by pg_ctl can inherit the write end of a pipe.
        # A regular file lets the launcher exit while the test server keeps running.
        with tempfile.TemporaryFile(dir=root) as output:
            result = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, stdout=output,
                                    stderr=subprocess.STDOUT, timeout=65)
            if result.returncode:
                output.seek(0)
                detail = output.read().decode("utf-8", "replace")[-700:].replace(password, "[redacted]")
                raise RuntimeError(tool + ": " + detail)

    pg("initdb", "-D", cluster, "-U", "bp_fixture", "-A", "scram-sha-256", "--pwfile", pwfile,
       "--no-locale", "--encoding=UTF8")
    shutil.copyfile(ca, cluster / "server.crt")
    shutil.copyfile(root / "key.pem", cluster / "server.key")
    (cluster / "server.key").chmod(0o600)
    with (cluster / "postgresql.conf").open("a", encoding="ascii") as config:
        config.write(f"\nlisten_addresses='127.0.0.1'\nport={port}\nssl=on\nunix_socket_directories=''\n")
    pg("pg_ctl", "-D", cluster, "-l", root / "pg.log", "-w", "-t", "30", "start")
    try:
        dsn = make_conninfo(host="127.0.0.1", port=port, dbname="postgres", user="bp_fixture", password=password)
        dsn_file = root / "dsn"
        dsn_file.write_text(dsn)
        index_file = root / "lookup"
        index_file.write_bytes(os.urandom(32))
        keyfile = root / "token"
        keys = TransitKeys(transit_url, "fixture", keyfile, ca)
        env.update(BP_PG_DSN_FILE=str(dsn_file), BP_PG_CA_FILE=str(ca), BP_INDEX_KEY_FILE=str(index_file),
                   BP_TRANSIT_URL=transit_url, BP_TRANSIT_KEY="fixture", BP_TRANSIT_CA_FILE=str(ca),
                   BP_TRANSIT_TOKEN_FILE=str(keyfile))
        cli = subprocess.run([sys.executable, "-B", "-m", "bubblepost_pet", "--check-pg"], env=env,
                             capture_output=True, timeout=30)
        assert cli.returncode == 0 and json.loads(cli.stdout)["cross_account_isolation"], cli.stderr
        accounts = ["private:onebot:701:15", "private:onebot:702:15", "group:onebot:701:42"]
        ids, marker = [], "BP_FIXTURE_" + uuid4().hex
        with connect_verified(dsn, ca) as source:
            turns = ConversationTurns(source, keys, index_file.read_bytes(), temporary=False)
            turns.install()
            for i, conv in enumerate(accounts):
                record = turns.append(conv, "1", marker + str(i), "reply" + marker, "memory" + marker)
                ids.append(record)
                assert turns.append(conv, "1", marker + str(i), "reply" + marker, "memory" + marker) == record
                assert turns.read(accounts[(i+1) % len(accounts)], record) is None
            source.execute("CREATE DATABASE bp_restore")
        dump = root / "archive.dump"
        pg("pg_dump", "-Fc", "-f", dump, "-n", "bubblepost_private", "postgres")
        pg("pg_dump", "-f", root / "plain.sql", "-n", "bubblepost_private", "postgres")
        with connect_verified(dsn, ca) as source:
            source.execute("DELETE FROM bubblepost_private.conversation_turn_v1 WHERE id=%s", (ids[0],))
            assert ConversationTurns(source, keys, index_file.read_bytes(), temporary=False).read(accounts[0], ids[0]) is None
        pg("pg_restore", "-d", "bp_restore", "--no-owner", "--exit-on-error", dump)
        worker = http.client.HTTPSConnection("127.0.0.1", urlsplit(transit_url).port,
                                             context=ssl.create_default_context(cafile=str(ca)))
        worker.request("POST", "/v1/transit/rotate-test-key/fixture", "{}", {"X-Vault-Token": keyfile.read_text()})
        response = worker.getresponse()
        assert response.status == 200
        response.read()
        worker.close()
        with connect_verified(make_conninfo(dsn, dbname="bp_restore"), ca) as restored:
            turns = ConversationTurns(restored, keys, index_file.read_bytes(), temporary=False)
            turns.install()
            for i, (conv, record) in enumerate(zip(accounts, ids)):
                assert turns.read(conv, record)["question"] == marker + str(i)
                assert turns.rewrap(conv, record) and turns.read(conv, record)["event"] == "1"
            wrong = TransitKeys(transit_url, "missing-key", keyfile, ca)
            try:
                ConversationTurns(restored, wrong, index_file.read_bytes(), temporary=False).read(accounts[0], ids[0])
            except PrivateStoreError:
                pass
            else:
                raise AssertionError("wrong Transit key accepted")
            restored.execute("UPDATE bubblepost_private.conversation_turn_v1 SET payload=set_byte(payload,0,"
                             "get_byte(payload,0) # 1) WHERE id=%s", (ids[0],))
            try:
                turns.read(accounts[0], ids[0])
            except PrivateStoreError:
                pass
            else:
                raise AssertionError("altered ciphertext accepted")
            restored.execute("CHECKPOINT")
        for path in [dump, root/"plain.sql", root/"pg.log", *[p for p in (cluster/"pg_wal").iterdir() if p.is_file()]]:
            sample = path.read_bytes()
            for private in [marker, *accounts]:
                assert private.encode() not in sample and private.encode().hex().encode() not in sample, path.name
        print("PASS: TLS PostgreSQL, synthetic Transit HTTPS, duplicate events, three conversation scopes, "
              "dump/restore, key rotation, tamper rejection and plaintext checks", flush=True)
    finally:
        pg("pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--fixture-transit":
        transit_fixture(Path(sys.argv[2]))
    else:
        bindir = os.environ.get("PG_BIN") or subprocess.check_output(["pg_config", "--bindir"], text=True).strip()
        with tempfile.TemporaryDirectory(prefix="bp-pg-recovery-") as tmp:
            root = Path(tmp)
            certificate(root)
            (root / "token").write_text(secrets.token_urlsafe())
            with subprocess.Popen([sys.executable, "-B", __file__, "--fixture-transit", tmp],
                                  stdout=subprocess.PIPE, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as service:
                try:
                    port = int(service.stdout.readline())
                    rehearsal(root, f"https://127.0.0.1:{port}", Path(bindir))
                finally:
                    service.terminate()
                    service.wait(timeout=10)
