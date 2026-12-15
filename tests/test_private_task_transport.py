import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import private_task_broker as broker
import private_task_ledger as ledger
import private_task_transport as transport


@unittest.skipUnless(os.name == "posix", "checks Linux OpenSSL and owner-only files")
class TransportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        umask = os.umask(0o077)
        self.addCleanup(os.umask, umask)
        self.root = Path(folder.name)
        self.db = self.root / "worker.sqlite3"
        self.caller_grant = self.root / "caller.json"
        self.handoff_grant = self.root / "handoff.json"
        self.evidence = self.root / "evidence.json"
        self.key = self.root / "fixture-key.pem"
        self.now = int(time.time())
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE task_results (id TEXT PRIMARY KEY, status TEXT)")
            db.execute("INSERT INTO task_results VALUES ('public-fixture', 'passed')")
            db.commit()
            ledger.initialize(db)
        subprocess.run(["/usr/bin/openssl", "genpkey", "-algorithm", "ED25519", "-out", self.key], check=True)
        public = subprocess.check_output(["/usr/bin/openssl", "pkey", "-in", self.key, "-pubout", "-outform", "DER"])
        scope = dict(tenant="test-tenant", employee="test-employee", operation="knowledge.review", provider="grok-bot")
        self.caller = dict(**scope, version=1, issuer="test-private-bridge", audience="commandos:isolated:receipt",
                           key_id=hashlib.sha256(public).hexdigest(), public_key=self.encoded(public),
                           expires_at=self.now + 180)
        self.caller_grant.write_text(json.dumps(self.caller))
        handoff = dict(**scope, native_ref="synthetic-native-17", input_sha256="a" * 64)
        self.evidence.write_text(json.dumps(dict(**handoff, result_sha256="b" * 64)))
        evidence_sha = hashlib.sha256(self.evidence.read_bytes()).hexdigest()
        self.handoff_grant.write_text(json.dumps(dict(**handoff, evidence_sha256=evidence_sha, expires_at=self.now + 180)))
        self.payload = dict(**handoff, version=1, issuer=self.caller["issuer"], audience=self.caller["audience"],
                            key_id=self.caller["key_id"], evidence_sha256=evidence_sha,
                            issued_at=self.now, expires_at=self.now + 90)

    def encoded(self, value):
        return base64.b64encode(value).decode("ascii")

    def request(self, **edits):
        data = dict({"nonce": uuid4().hex, **self.payload}, **edits)
        # Use the published encoding directly rather than the verifier helper.
        content = b"CommandOS private task receipt v1\n" + json.dumps(
            data, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        ).encode("ascii")
        path = self.root / "signed-message"
        path.write_bytes(content)
        signature = subprocess.check_output(["/usr/bin/openssl", "pkeyutl", "-sign", "-rawin",
                                             "-inkey", self.key, "-in", path])
        return json.dumps(dict(data, signature=self.encoded(signature))).encode()

    def accept(self, raw):
        return transport.accept(self.db, self.caller_grant, self.handoff_grant, self.evidence, raw)

    def counts(self):
        with closing(sqlite3.connect(self.db)) as db:
            return tuple(db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                         for table in ("private_tasks", "private_task_replay_guards"))

    def test_cli_exact_replay_rejected_fresh_signature_idempotent(self):
        command = [sys.executable, "-B", transport.__file__, "--database", self.db,
                   "--caller-grant", self.caller_grant, "--grant", self.handoff_grant,
                   "--evidence", self.evidence]
        raw = self.request()
        first = json.loads(subprocess.check_output(command, input=raw))
        rejected = subprocess.run(command, input=raw, capture_output=True)
        self.assertEqual(rejected.returncode, 1)
        self.assertEqual(json.loads(rejected.stdout), {"status": "rejected"})
        self.assertEqual(rejected.stderr, b"")
        second = json.loads(subprocess.check_output(command, input=self.request()))
        self.assertEqual(first, {**second, "status": "completed"})
        self.assertEqual(second["status"], "already_completed")
        self.assertEqual(second["attempt"], 1)
        self.assertEqual(self.counts(), (1, 2))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT * FROM task_results").fetchall(), [("public-fixture", "passed")])
            fingerprints = {row[0] for row in db.execute("SELECT nonce_sha256 FROM private_task_replay_guards")}
        nonce = json.loads(raw)["nonce"]
        self.assertIn(hashlib.sha256((self.caller["key_id"] + "/" + nonce).encode("ascii")).hexdigest(), fingerprints)
        self.assertNotIn(nonce, fingerprints)

    def test_signed_cross_scope_and_unpinned_input_are_refused(self):
        for key in ("audience", "issuer", "tenant", "employee", "operation", "provider", "native_ref",
                    "key_id", "input_sha256", "evidence_sha256"):
            with self.subTest(key=key):
                with self.assertRaises(ledger.TaskConflict):
                    self.accept(self.request(**{key: "foreign-scope"}))
        self.assertEqual(self.counts(), (0, 0))

    def test_forgery_does_not_consume_valid_nonce(self):
        raw = self.request()
        mutated = json.loads(raw)
        original = base64.b64decode(mutated["signature"])
        mutated["signature"] = self.encoded(bytes([original[0] ^ 1]) + original[1:])
        with self.assertRaisesRegex(ledger.TaskConflict, "verification failed"):
            self.accept(json.dumps(mutated).encode())
        self.assertEqual(self.counts(), (0, 0))
        self.assertEqual(self.accept(raw)["status"], "completed")

    def test_stale_future_and_grant_expiry_windows_are_refused(self):
        for edits in (
            {"issued_at": self.now - 301, "expires_at": self.now + 1},
            {"issued_at": self.now - 60, "expires_at": self.now},
            {"issued_at": self.now + 60},
            {"expires_at": self.now + 181},
        ):
            with self.subTest(edits=edits):
                with self.assertRaisesRegex(ledger.TaskConflict, "outside the owner grant window"):
                    self.accept(self.request(**edits))
        self.assertEqual(self.counts(), (0, 0))

    def test_close_failure_rolls_back_nonce(self):
        raw = self.request()
        with patch.object(broker, "close_verified", side_effect=ledger.TaskConflict("Fixture rollback")):
            with self.assertRaisesRegex(ledger.TaskConflict, "Fixture rollback"):
                self.accept(raw)
        self.assertEqual(self.counts(), (0, 0))
        self.assertEqual(self.accept(raw)["status"], "completed")
        self.assertEqual(self.counts(), (1, 1))

    def test_replay_from_concurrent_connections_completes_once(self):
        raw = self.request()

        def call(_):
            try:
                return self.accept(raw)["status"]
            except ledger.TaskConflict as exc:
                self.assertEqual(str(exc), "Signed request was already used")
                return "replayed"

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = sorted(pool.map(call, range(8)))
        self.assertEqual(outcomes, ["completed"] + ["replayed"] * 7)
        self.assertEqual(self.counts(), (1, 1))

    def test_owner_mode_and_byte_pins_enforced(self):
        self.caller_grant.chmod(0o644)
        with self.assertRaisesRegex(ledger.TaskConflict, "Owner-only"):
            self.accept(self.request())
        self.caller_grant.chmod(0o600)
        self.evidence.write_bytes(self.evidence.read_bytes() + b"\n")
        with self.assertRaisesRegex(ledger.TaskConflict, "differs from the owner grant"):
            self.accept(self.request())
        self.assertEqual(self.counts(), (0, 0))
