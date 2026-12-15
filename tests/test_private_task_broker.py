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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import private_task_broker as broker
import private_task_ledger as ledger


class HandoffReplayTests(unittest.TestCase):
    """Exercise the transaction after file verification on every platform."""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        ledger.initialize(self.db)
        self.grant = dict(tenant="fixture", employee="worker", operation="knowledge.review",
                          provider="grok-bot", native_ref="fixture-1", input_sha256="a" * 64,
                          evidence_sha256="b" * 64, expires_at=200)
        self.result = "c" * 64
        self.first = self.close(self.grant, 100, 101)

    def close(self, grant, start, observed):
        with patch.object(broker.time, "time", side_effect=(start, observed)), ledger.transaction(self.db):
            return broker.close_verified(self.db, grant, self.result)

    def test_replay_requires_the_original_evidence_even_with_the_same_result(self):
        with self.assertRaisesRegex(ledger.TaskConflict, "receipt mismatch"):
            self.close({**self.grant, "evidence_sha256": "d" * 64}, 102, 103)
        self.assertEqual(self.close(self.grant, 103, 104), {**self.first, "status": "already_completed"})
        self.assertEqual(self.db.execute("SELECT attempt, state, evidence_sha256 FROM private_task_attempts").fetchall(),
                         [(1, "completed", self.grant["evidence_sha256"])])

    def test_replay_requires_a_matching_completed_attempt(self):
        # An older ledger may have a completion without a native evidence binding.
        self.db.execute("UPDATE private_task_attempts SET evidence_sha256=NULL")
        with self.assertRaisesRegex(ledger.TaskConflict, "receipt mismatch"):
            self.close(self.grant, 102, 103)

    def test_replay_observed_at_expiry_is_rejected_after_waiting_for_ledger(self):
        self.assertEqual(self.close(self.grant, 198, 199)["status"], "already_completed")
        with self.assertRaisesRegex(ledger.TaskConflict, "grant expired"):
            self.close(self.grant, 199, 200)


@unittest.skipUnless(os.name == "posix", "checks Linux owner-only filesystem controls")
class BrokerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        mask = os.umask(0o077)
        self.addCleanup(os.umask, mask)
        self.root = Path(temp.name)
        self.worker = self.root / "worker.sqlite3"
        self.grant = self.root / "grant.json"
        self.evidence = self.root / "evidence.json"
        self.now = int(time.time())
        self.identity = dict(tenant="demo-tenant", employee="demo-grok-employee", operation="knowledge.review")
        self.body = dict(**self.identity, provider="grok-bot", native_ref="opaque-native-123",
                         input_sha256="a" * 64, result_sha256="b" * 64)
        with closing(sqlite3.connect(self.worker)) as db:
            db.execute("CREATE TABLE task_results (id TEXT, status TEXT)")
            db.execute("INSERT INTO task_results VALUES ('local-fixture', 'passed')")
            db.commit()
            ledger.initialize(db)
        self.write()

    def write(self, **scope_overrides):
        self.evidence.write_text(json.dumps(self.body), encoding="utf-8")
        fields = {key: self.body[key] for key in broker.SCOPE}
        grant = dict(fields, expires_at=self.now + 120,
                     evidence_sha256=hashlib.sha256(self.evidence.read_bytes()).hexdigest())
        self.grant.write_text(json.dumps(dict(grant, **scope_overrides)), encoding="utf-8")

    def read_tasks(self):
        with closing(sqlite3.connect(self.worker)) as db:
            return db.execute("SELECT task_id, tenant, status, attempts, result_sha256 FROM private_tasks").fetchall()

    def submit(self):
        return broker.submit_verified(self.worker, self.grant, self.evidence)

    def test_cli_normal_entry_replays_one_completed_record(self):
        cmd = [sys.executable, "-B", broker.__file__, "--database", str(self.worker),
               "--grant", str(self.grant), "--evidence", str(self.evidence)]
        first = json.loads(subprocess.check_output(cmd))
        second = json.loads(subprocess.check_output(cmd))
        self.assertEqual(first, {"task_id": second["task_id"], "status": "completed", "attempt": 1})
        self.assertEqual(second, {**first, "status": "already_completed"})
        self.assertEqual(self.read_tasks(), [(first["task_id"], "demo-tenant", "completed", 1, "b" * 64)])
        with closing(sqlite3.connect(self.worker)) as db:
            self.assertEqual(db.execute("SELECT * FROM task_results").fetchall(), [("local-fixture", "passed")])
            history = ledger.attempt_history(db, **self.identity, task_id=first["task_id"])
        self.assertEqual(len(history), 1)
        attempt, claimed_at, reconciled_at, state, provider, evidence_digest = history[0]
        self.assertEqual((attempt, state, provider, evidence_digest),
                         (1, "completed", "grok-bot", hashlib.sha256(self.evidence.read_bytes()).hexdigest()))
        self.assertLessEqual(claimed_at, reconciled_at)

    def test_owner_scope_cannot_be_changed_by_evidence(self):
        for changed in ({"tenant": "foreign"}, {"employee": "other"}, {"operation": "different"},
                        {"native_ref": "different-ref"}, {"input_sha256": "c" * 64}):
            with self.subTest(changed=changed):
                self.write(**changed)
                with self.assertRaisesRegex(ledger.TaskConflict, "outside the owner grant"):
                    self.submit()
        self.assertEqual(self.read_tasks(), [])

    def test_evidence_digest_and_owner_modes_enforced(self):
        self.evidence.write_text(json.dumps({**self.body, "result_sha256": "c" * 64}))
        with self.assertRaisesRegex(ledger.TaskConflict, "differs from the owner grant"):
            self.submit()
        self.write()
        self.grant.chmod(0o644)
        with self.assertRaisesRegex(ledger.TaskConflict, "Owner-only"):
            self.submit()
        self.assertEqual(self.read_tasks(), [])

    def test_same_native_id_cannot_replace_result_or_input_digest(self):
        first = self.submit()
        self.body["result_sha256"] = "c" * 64
        self.write()
        with self.assertRaisesRegex(ledger.TaskConflict, "receipt mismatch"):
            self.submit()
        self.body["input_sha256"] = "d" * 64
        self.write()
        with self.assertRaisesRegex(ledger.TaskConflict, "different task input"):
            self.submit()
        self.assertEqual(self.read_tasks(), [(first["task_id"], "demo-tenant", "completed", 1, "b" * 64)])

    def test_exact_claim_does_not_take_earlier_task_for_same_employee(self):
        with closing(sqlite3.connect(self.worker)) as db:
            earlier = ledger.submit(db, **self.identity, idempotency_key="earlier", input_sha256="e" * 64,
                                    now=self.now - 60, deadline=self.now + 60)
        receipt = self.submit()
        self.assertNotEqual(receipt["task_id"], earlier)
        self.assertIn((earlier, "demo-tenant", "queued", 0, None), self.read_tasks())

    def test_failed_close_rolls_back_submit_and_claim(self):
        with patch.object(ledger, "complete", side_effect=ledger.TaskConflict("Fixture interrupted before close")):
            with self.assertRaisesRegex(ledger.TaskConflict, "Fixture interrupted"):
                self.submit()
        self.assertEqual(self.read_tasks(), [])
        self.assertEqual(self.submit()["attempt"], 1)

    def test_concurrent_reconciliation_produces_one_completion(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.submit(), range(8)))
        self.assertEqual(sum(row["status"] == "completed" for row in results), 1)
        self.assertEqual(sum(row["status"] == "already_completed" for row in results), 7)
        self.assertEqual(len({row["task_id"] for row in results}), 1)
        self.assertTrue(all(row["attempt"] == 1 for row in results))

    def test_concurrent_replay_uses_observation_time_for_completed_receipt(self):
        grant = {key: self.body[key] for key in broker.SCOPE}
        grant.update(expires_at=self.now + 120,
                     evidence_sha256=hashlib.sha256(self.evidence.read_bytes()).hexdigest())
        result_digest = self.body["result_sha256"]
        attempt = (1, self.now, self.now + 1, "completed", grant["provider"], grant["evidence_sha256"])
        with patch.object(ledger, "submit", return_value="completed-task"), \
             patch.object(ledger, "completed_receipt",
                          return_value=(result_digest, 1, self.now + 1)), \
             patch.object(ledger, "attempt_history", return_value=[attempt]), \
             patch.object(broker.time, "time", side_effect=(self.now, self.now + 1)):
            result = broker.close_verified(None, grant, result_digest)
        self.assertEqual(result, {"task_id": "completed-task", "status": "already_completed", "attempt": 1})

    def test_expired_grant_cannot_create_task_or_database(self):
        self.write(expires_at=self.now - 1)
        with self.assertRaisesRegex(ledger.TaskConflict, "grant expired"):
            self.submit()
        self.write()
        missing = self.root / "missing.sqlite"
        with self.assertRaises(FileNotFoundError):
            broker.submit_verified(missing, self.grant, self.evidence)
        self.assertFalse(missing.exists())
        self.assertEqual(self.read_tasks(), [])
