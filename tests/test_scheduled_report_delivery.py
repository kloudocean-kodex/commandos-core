from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import adapter_email
import private_task_ledger as ledger
import scheduled_report_delivery as delivery
from nexus_heartbeat import write_output


NOW = int(datetime(2026, 12, 7, 0, 30, tzinfo=timezone.utc).timestamp())
OWNER = "owner@example.test"
DAY = "2026-12-07"


class DeliveryOutboxTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="commandos-delivery-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.database = self.root / "ledger.sqlite"
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)
        ledger.initialize(self.db)
        delivery.initialize(self.db)
        self.receipt = self.create_report("a" * 40)
        self.requests = []

    def create_report(self, revision, *, key=None, employee="nexus-adapter", **changes):
        scope = dict(tenant="nexus", employee=employee, operation="adapter_ai")
        payload = {
            "status": "ok", "provider": "nexus-local", "queue_analysis": "EMPTY", "queue_depth": 0,
            "report_date_ist": DAY, "revision": revision, "generated_at": "2026-12-07T00:30:00Z",
            "observed_successful_slots": 74, "inventory_sha256": "2" * 64, "billing_sha256": None,
            "heartbeat_sha256": "3" * 64, **changes,
        }
        task = ledger.submit(self.db, **scope, idempotency_key=key or f"l1-report:{DAY}:{revision}",
                             input_sha256="1" * 64, now=NOW, deadline=NOW + 60, max_attempts=1)
        lease = ledger.claim(self.db, **scope, now=NOW, task_id=task, lease_seconds=15)
        report_id = ledger.open_execution(self.db, lease, NOW)
        result, digest = write_output(self.root / "outputs", report_id, payload)
        ledger.close_execution(self.db, lease, report_id, NOW + 1, status="succeeded",
                               result=result, result_sha256=digest)
        return report_id, (self.root / result).read_bytes()

    def bound(self, report=None, recipient=OWNER, owner=OWNER):
        report_id, raw = self.receipt if report is None else report
        return dict(report_id=report_id, report_bytes=raw, recipient=recipient, owner_recipient=owner)

    def dispatch(self, *, send=None, connection=None, **args):
        return delivery.dispatch(self.db if connection is None else connection,
                                 **self.bound(**args), send=send or self.accept, clock=lambda: NOW + 2)

    def accept(self, mail):
        self.requests.append(mail)
        return {"status": "ok", "sent": True, "delivery_state": "accepted_by_server",
                "provider": "zoho", "to": mail.recipient, "message_id": "simulated-acceptance-1"}

    def readback(self, body, *, message_id="simulated-inbox-1", connection=None, now=NOW + 10):
        return delivery.reconcile_inbox(self.db if connection is None else connection,
                                        day=DAY, recipient=OWNER, owner_recipient=OWNER, body=body,
                                        message_id=message_id, now=now)

    def test_stable_intent_acceptance_and_readback_survive_reopen(self):
        intent = delivery.prepare(self.db, **self.bound(), now=NOW + 1)
        self.assertEqual(intent.state, "ready")
        self.assertEqual(intent, delivery.prepare(self.db, **self.bound(), now=NOW + 2))
        accepted = self.dispatch()
        self.assertEqual((accepted.state, accepted.provider_message_id, accepted.acceptance_at),
                         ("accepted", "simulated-acceptance-1", NOW + 2))
        self.assertIn(f"Report execution ID: {accepted.report_id}", self.requests[0].body)
        self.assertIn(f"Report SHA-256: {accepted.report_sha256}", self.requests[0].body)
        with closing(sqlite3.connect(self.database)) as second:
            self.assertEqual(accepted, self.dispatch(connection=second))
            piped_body = self.requests[0].body.replace("\n", "\r\n")
            delivered = self.readback(piped_body, connection=second)
        self.assertEqual((delivered.state, delivered.inbox_message_id), ("delivered", "simulated-inbox-1"))
        self.assertEqual(delivered, self.readback(self.requests[0].body))
        self.assertEqual(delivered, self.dispatch())
        self.assertEqual(len(self.requests), 1)

    def test_incorrect_report_or_owner_never_invokes_transport(self):
        report_id, raw = self.receipt
        mismatched = self.create_report("b" * 40, key="other-task")
        bad_shape = self.create_report("c" * 40, extra="private unapproved field")
        wrong_scope = self.create_report("d" * 40, employee="unrelated")
        attempts = [
            self.bound(report=(report_id, raw.replace(b"74", b"75"))),
            self.bound(report=("2" * 32, raw)),
            self.bound(report=mismatched), self.bound(report=bad_shape), self.bound(report=wrong_scope),
            self.bound(recipient="someone@example.test"), self.bound(owner=None),
            self.bound(recipient=OWNER + "\nBcc: someone@example.test"),
        ]
        for args in attempts:
            with self.assertRaises((ValueError, ledger.TaskConflict)):
                delivery.dispatch(self.db, **args, send=self.accept, clock=lambda: NOW + 2)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM scheduled_report_delivery").fetchone()[0], 0)

    def test_release_change_cannot_replace_existing_day_or_owner_binding(self):
        self.dispatch()
        later = self.create_report("b" * 40)
        with self.assertRaises(ledger.TaskConflict):
            self.dispatch(report=later)
        with self.assertRaises(ledger.TaskConflict):
            self.dispatch(recipient="new@example.test", owner="new@example.test")
        self.assertEqual(len(self.requests), 1)

    def test_timeout_holds_replay_for_exact_inbox_evidence(self):
        def timeout(mail):
            self.requests.append(mail)
            raise TimeoutError("delivery could already have been accepted")

        self.assertEqual(self.dispatch(send=timeout).state, "unknown")
        self.assertEqual(self.dispatch().state, "unknown")
        body = self.requests[0].body
        for bad_body in (body.replace("EMPTY", "PENDING"), body.split("\n\n")[1], body + "extra"):
            with self.assertRaises(ledger.TaskConflict):
                self.readback(bad_body)
        with self.assertRaises(ledger.TaskConflict):
            self.readback(body, now=NOW)
        self.assertEqual(self.readback(body).state, "delivered")
        with self.assertRaises(ledger.TaskConflict):
            self.readback(body, message_id="another-inbox-match")
        self.assertEqual(len(self.requests), 1)

    def test_concurrent_observer_sees_committed_dispatch_and_can_reconcile_first(self):
        def send(mail):
            with closing(sqlite3.connect(self.database)) as second:
                self.assertEqual(self.dispatch(connection=second).state, "unknown")
                self.assertEqual(self.readback(mail.body, connection=second).state, "delivered")
            return self.accept(mail)

        final = self.dispatch(send=send)
        self.assertEqual((final.state, final.provider_message_id, final.inbox_message_id),
                         ("delivered", "simulated-acceptance-1", "simulated-inbox-1"))
        self.assertEqual(len(self.requests), 1)

    def test_child_exit_during_callback_never_reopens_dispatch(self):
        script = """
import os, sqlite3, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import scheduled_report_delivery as delivery
report_id = sys.argv[3]
db = sqlite3.connect(sys.argv[2])
delivery.dispatch(db, report_id=report_id, report_bytes=Path(sys.argv[4]).read_bytes(),
                  recipient=sys.argv[5], owner_recipient=sys.argv[5],
                  send=lambda mail: os._exit(41), clock=lambda: int(sys.argv[6]))
"""
        report_id, _ = self.receipt
        command = [sys.executable, "-I", "-B", "-c", script, str(SCRIPTS), str(self.database), report_id,
                   str(self.root / "outputs" / (report_id + ".json")), OWNER, str(NOW + 2)]
        result = subprocess.run(command, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 41, result.stderr.decode())
        self.assertEqual(self.dispatch().state, "unknown")
        self.assertEqual(self.requests, [])

    def test_definite_rejection_stays_terminal(self):
        def reject(mail):
            self.requests.append(mail)
            return {"status": "failed", "sent": False, "delivery_state": "rejected_by_server",
                    "provider": "gmail", "to": mail.recipient}

        self.assertEqual(self.dispatch(send=reject).state, "rejected")
        self.assertEqual(self.dispatch().state, "rejected")
        self.assertEqual(len(self.requests), 1)

    def test_existing_zoho_contract_accepts_the_bound_body_with_synthetic_transport(self):
        sender = "scheduled@example.test"
        path = "/synthetic-account"
        posts = []

        def request(url, *, token, message=None):
            self.assertEqual(token, "synthetic-token")
            if url == path:
                return {"status": {"code": 200}, "data": {
                    "primaryEmailAddress": sender,
                    "sendMailDetails": [{"fromAddress": sender, "status": True}],
                }}
            self.assertEqual(url, path + "/messages")
            posts.append(message)
            return {"status": {"code": 200}}

        def send(mail):
            with (patch.object(adapter_email, "allow_list", return_value=OWNER),
                  patch.object(adapter_email, "_zoho_session", return_value=(sender, path, "synthetic-token"))):
                return adapter_email.zoho_sender_action("live", "oauth-send", mailbox=sender, sender=sender,
                                                         recipient=mail.recipient, request=request, body=mail.body)

        receipt = self.dispatch(send=send)
        self.assertEqual((receipt.state, receipt.provider, receipt.provider_message_id), ("accepted", "zoho", None))
        self.assertEqual(self.dispatch(send=send), receipt)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["subject"], "CommandOS Layer 1 operational report")
        self.assertEqual(posts[0]["toAddress"], OWNER)
        self.assertEqual(self.readback(posts[0]["content"]).state, "delivered")

    def test_no_transport_from_nondurable_outer_transaction(self):
        with closing(sqlite3.connect(":memory:")) as transient, self.assertRaises(ledger.TaskConflict):
            delivery.initialize(transient)
        self.db.execute("BEGIN")
        with self.assertRaises(ledger.TaskConflict):
            self.dispatch()
        self.db.rollback()
        self.db.execute("PRAGMA synchronous=OFF")
        with self.assertRaises(ledger.TaskConflict):
            self.dispatch()
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
