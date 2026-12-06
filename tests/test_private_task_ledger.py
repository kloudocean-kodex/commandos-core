from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Barrier
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import private_task_ledger as ledger


class LedgerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "worker.sqlite3"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE task_results (id TEXT PRIMARY KEY, status TEXT)")
        self.db.execute("INSERT INTO task_results VALUES('public-fixture', 'passed')")
        self.db.commit()
        ledger.initialize(self.db)

    def submit(self, key="request", **updates):
        args = dict(tenant="tenant-example", employee="worker-example", operation="knowledge.review",
                    idempotency_key=key, input_sha256="a" * 64, deadline=1000, now=100)
        return ledger.submit(self.db, **dict(args, **updates))

    def claim(self, **updates):
        args = dict(tenant="tenant-example", employee="worker-example", operation="knowledge.review",
                    now=100, lease_seconds=10)
        return ledger.claim(self.db, **dict(args, **updates))

    def test_additive_schema_preserves_public_receipt_and_scopes_idempotency(self):
        ledger.initialize(self.db)
        self.assertEqual(self.db.execute("SELECT * FROM task_results").fetchall(), [("public-fixture", "passed")])
        task_id = self.submit()
        self.assertEqual(self.submit(now=101), task_id)
        another_tenant = self.submit(tenant="different-tenant")
        self.assertNotEqual(another_tenant, task_id)
        for change in ({"employee":"other"}, {"operation":"different.operation"}, {"input_sha256":"b" * 64},
                       {"deadline":999}, {"max_attempts":2}):
            with self.assertRaisesRegex(ledger.TaskConflict, "different task input"):
                self.submit(**change)

    def test_claim_is_atomic_across_separate_connections(self):
        task_id = self.submit()
        threads = 12
        barrier = Barrier(threads)

        def run(_):
            with closing(sqlite3.connect(self.path)) as db:
                barrier.wait(timeout=10)
                return ledger.claim(db, tenant="tenant-example", employee="worker-example",
                                    operation="knowledge.review", now=100)

        with ThreadPoolExecutor(max_workers=threads) as pool:
            claims = [lease for lease in pool.map(run, range(threads)) if lease]
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0].task_id, task_id)
        self.assertEqual(claims[0].attempt, 1)

    def test_lease_scopes_heartbeat_and_idempotent_receipts(self):
        self.submit()
        self.assertIsNone(self.claim(employee="wrong"))
        self.assertIsNone(self.claim(tenant="other"))
        self.assertIsNone(self.claim(operation="different.operation"))
        lease = self.claim()
        for change in ({"tenant":"other"}, {"employee":"wrong"}, {"operation":"other"},
                       {"input_sha256":"b"*64}, {"token":"forged"}, {"attempt":2}):
            misbound = replace(lease, **change)
            with self.assertRaises(ledger.TaskConflict):
                ledger.heartbeat(self.db, misbound, 102)
            with self.assertRaises(ledger.TaskConflict):
                ledger.complete(self.db, misbound, "b"*64, 102)
        self.assertEqual(ledger.heartbeat(self.db, lease, 105, 10), 115)
        self.assertEqual(ledger.complete(self.db, lease, "b"*64, 112), "completed")
        self.assertEqual(ledger.complete(self.db, lease, "b"*64, 999), "already_completed")
        with self.assertRaisesRegex(ledger.TaskConflict, "conflicts"):
            ledger.complete(self.db, lease, "c"*64, 999)
        self.assertIsNone(self.claim(now=115))

    def test_interrupted_lease_retries_and_fences_late_worker(self):
        task_id = self.submit(max_attempts=2)
        old = self.claim()
        self.db.close()
        with closing(sqlite3.connect(self.path)) as restarted:
            self.db = restarted
            self.assertIsNone(self.claim(now=110))
            self.assertIsNone(self.claim(now=139))
            fresh = self.claim(now=140)
            self.assertEqual(fresh.task_id, task_id)
            self.assertNotEqual(fresh.token, old.token)
            self.assertEqual(fresh.attempt, 2)
            with self.assertRaises(ledger.TaskConflict):
                ledger.complete(restarted, old, "c"*64, 141)
            self.assertEqual(ledger.fail(restarted, fresh, 141, retry=True), "failed")
            self.assertIsNone(self.claim(now=999))
            scope = dict(tenant=old.tenant, employee=old.employee, operation=old.operation, task_id=task_id)
            self.assertEqual(ledger.attempt_history(restarted, **scope),
                             [(1, 100, 110, "expired", None, None), (2, 140, 141, "failed", None, None)])
            self.assertEqual(ledger.attempt_history(restarted, **{**scope, "tenant": "outside"}), [])

    def test_additive_history_does_not_create_observations_for_pre_upgrade_lease(self):
        task_id = self.submit()
        lease = self.claim()
        self.db.execute("DROP TABLE private_task_attempts")
        ledger.initialize(self.db)
        self.assertEqual(ledger.complete(self.db, lease, "e"*64, 101), "completed")
        self.assertEqual(ledger.attempt_history(self.db, tenant=lease.tenant, employee=lease.employee,
                                                operation=lease.operation, task_id=task_id), [])

    def test_dependency_stays_within_tenant_and_gates_claim(self):
        prerequisite = self.submit("pre", employee="prerequisite-owner")
        with self.assertRaisesRegex(ledger.TaskConflict, "in this tenant"):
            self.submit("child", tenant="outside", dependencies=(prerequisite,))
        child = self.submit("child", dependencies=(prerequisite,))
        self.assertEqual(self.submit("child", dependencies=(prerequisite, prerequisite)), child)
        with self.assertRaisesRegex(ledger.TaskConflict, "different task input"):
            self.submit("child")
        self.assertIsNone(self.claim())
        previous = self.claim(employee="prerequisite-owner")
        ledger.complete(self.db, previous, "e"*64, 102)
        self.assertEqual(self.claim(now=103).task_id, child)

    def test_terminal_dependency_blocks_child_and_deadline_clamps_heartbeat(self):
        prerequisite = self.submit("pre", employee="prerequisite-owner", deadline=103)
        child = self.submit("child", dependencies=(prerequisite,))
        first = self.claim(employee="prerequisite-owner")
        self.assertEqual(first.expires_at, 103)
        self.assertEqual(ledger.heartbeat(self.db, first, 102, 45), 103)
        self.assertEqual(ledger.fail(self.db, first, 102, retry=True), "failed")
        self.assertIsNone(self.claim(now=103))
        self.assertEqual(self.db.execute("SELECT status FROM private_tasks WHERE task_id=?", (child,)).fetchone(),
                         ("blocked",))

    def test_recoverable_failure_waits_until_retry_time(self):
        self.submit()
        lease = self.claim()
        self.assertEqual(ledger.fail(self.db, lease, 101, retry=True), "queued")
        self.assertIsNone(self.claim(now=130))
        self.assertEqual(self.claim(now=131).attempt, 2)

    def test_every_api_rejects_invalid_clock_and_lease_actions_reject_stale_clock(self):
        self.submit()
        lease = self.claim()
        for now in (-1, 101.5, True, "101", ledger.MAX_UTC_SECOND + 1):
            with self.subTest(now=now):
                for run in (
                    lambda: self.submit("bad-time", now=now),
                    lambda: self.claim(now=now),
                    lambda: ledger.heartbeat(self.db, lease, now),
                    lambda: ledger.complete(self.db, lease, "e"*64, now),
                    lambda: ledger.fail(self.db, lease, now, retry=True),
                ):
                    with self.assertRaisesRegex(ValueError, "bounded nonnegative"):
                        run()
        for run in (lambda: ledger.heartbeat(self.db, lease, 99),
                    lambda: ledger.complete(self.db, lease, "e"*64, 99),
                    lambda: ledger.fail(self.db, lease, 99, retry=True)):
            with self.assertRaises(ledger.TaskConflict):
                run()
        self.assertEqual(ledger.complete(self.db, lease, "e"*64, 102), "completed")
        with self.assertRaises(ledger.TaskConflict):
            ledger.complete(self.db, lease, "e"*64, 101)
        self.assertEqual(ledger.complete(self.db, lease, "e"*64, 103), "already_completed")

    def test_maximum_utc_second_keeps_backoff_arithmetic_integral(self):
        now = ledger.MAX_UTC_SECOND - 1
        task_id = self.submit(now=now, deadline=ledger.MAX_UTC_SECOND)
        lease = self.claim(now=now, lease_seconds=ledger.LEASE_SECONDS)
        self.assertEqual(lease.expires_at, ledger.MAX_UTC_SECOND)
        self.assertEqual(ledger.heartbeat(self.db, lease, now, ledger.LEASE_SECONDS), ledger.MAX_UTC_SECOND)
        self.assertEqual(ledger.fail(self.db, lease, now, retry=True), "failed")
        self.assertEqual(
            self.db.execute("SELECT available_at, typeof(available_at) FROM private_tasks WHERE task_id=?",
                            (task_id,)).fetchone(),
            (now + 30, "integer"),
        )
