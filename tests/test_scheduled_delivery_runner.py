from contextlib import ExitStack, closing, nullcontext, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from email.message import EmailMessage
from email import policy
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import adapter_ai
import adapter_email
import adapter_inventory
import dashboard_snapshot
import nexus_heartbeat as heartbeat
import private_task_ledger as ledger
import scheduled_report_delivery as delivery


NOW = int(datetime(2026, 12, 7, 0, 30, tzinfo=timezone.utc).timestamp())
REVISION = "a" * 40
MAILBOX = "scheduled@example.test"
OWNER = "owner@example.test"


class ScheduledDeliveryRunnerTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="commandos-scheduler-")))
        self.root = self.home / "commandos"
        self.database = self.root / "state" / "worker.sqlite3"
        self.config_file = self.root / "config" / delivery.CONFIG_FILENAME
        self.config_file.parent.mkdir(parents=True)
        self.time = NOW
        self.posts = []
        self.mask = os.umask(0o077)
        self.addCleanup(os.umask, self.mask)
        self.tested_paths = []
        self.provider_error = None
        self.trigger_offset = 0

        def private_read(path, limit):
            self.tested_paths.append(path)
            raw = path.read_bytes()
            if len(raw) > limit:
                raise ValueError("Synthetic file exceeds bound")
            return raw

        stack.enter_context(patch.object(Path, "home", return_value=self.home))
        stack.enter_context(patch.object(heartbeat, "utc_now", side_effect=lambda: self.time))
        stack.enter_context(patch.object(heartbeat, "_owner_path"))
        stack.enter_context(patch.object(heartbeat, "_owner_file",
                                         side_effect=lambda path: os.open(path, os.O_CREAT | os.O_RDWR)))
        stack.enter_context(patch.object(heartbeat, "process_slot", return_value=nullcontext(True)))
        stack.enter_context(patch.object(heartbeat, "_run_with_alarm", side_effect=lambda call, budget: call()
                                         if budget > 0 else {"status": "deferred"}))
        stack.enter_context(patch.object(heartbeat, "drain_probes", return_value={}))
        stack.enter_context(patch.object(heartbeat.subprocess, "check_output", side_effect=self.systemd_response))
        stack.enter_context(patch.object(heartbeat, "resource_report", return_value={"revision": REVISION}))
        stack.enter_context(patch.object(heartbeat.dispatch, "load", return_value={}))
        stack.enter_context(patch.object(heartbeat.dispatch, "run", return_value={"status": "ok"}))
        stack.enter_context(patch.object(adapter_inventory, "refresh_inventory", return_value="recorded"))
        stack.enter_context(patch.object(dashboard_snapshot, "_timers", return_value={}))
        stack.enter_context(patch.object(dashboard_snapshot, "write_snapshot", return_value={"status": "ok"}))
        stack.enter_context(patch.object(dashboard_snapshot, "write_daily_report", return_value="recorded"))
        stack.enter_context(patch.object(dashboard_snapshot, "daily_evidence", side_effect=self.daily_evidence))
        fixture_quota = stack.enter_context(patch.object(adapter_ai, "PersistentQuota"))
        fixture_quota.return_value.reserve.return_value = True
        stack.enter_context(patch.object(adapter_ai, "local_inference", return_value="EMPTY"))
        stack.enter_context(patch.object(delivery, "_read_private", side_effect=private_read))
        stack.enter_context(patch.object(delivery, "_owner_path"))
        stack.enter_context(patch.object(delivery, "_commit", return_value=REVISION))
        stack.enter_context(patch.object(adapter_email, "allow_list", return_value=OWNER))
        stack.enter_context(patch.object(adapter_email, "_zoho_session",
                                         return_value=(MAILBOX, "/fixture-account", "fixture-token")))
        stack.enter_context(patch.object(adapter_email, "_zoho_json", side_effect=self.zoho_request))

    def enable(self, *, since=NOW, revision=REVISION):
        self.config_file.write_text(json.dumps({"revision": revision, "enabled_at": since, "mailbox": MAILBOX,
                                               "sender": MAILBOX}), encoding="utf-8")

    def tick(self, invocation="b" * 32):
        # Exercise the ordinary entry point used by the service, with controlled time and fixture I/O.
        stdout = io.StringIO()
        with patch.dict(os.environ, {"INVOCATION_ID": invocation}), redirect_stdout(stdout):
            self.assertEqual(heartbeat.main([]), 0)
        return json.loads(stdout.getvalue())

    def systemd_response(self, args, **_kwargs):
        if args[0] == "systemctl":
            return os.environ["INVOCATION_ID"] + "\n"
        self.assertEqual(args[-1], "LastTriggerUSec")
        return f"t {(self.time + self.trigger_offset) * 1000000}\n"

    def daily_evidence(self, root, *, now):
        with closing(sqlite3.connect(self.database)) as db:
            digest = db.execute("SELECT result_sha256 FROM private_tasks WHERE idempotency_key=?",
                                (f"nexus.heartbeat:{heartbeat.slot_start(now)}",)).fetchone()[0]
        return {"queue_depth": 0, "report_date_ist": "2026-12-07", "installed_commit": REVISION,
                "generated_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                "observed_successful_slots": 4, "inventory": {"status": "verified", "stale": False,
                                                               "evidence_sha256": "1" * 64},
                "oci_usage": {"evidence_sha256": None}, "heartbeat": {"evidence_sha256": digest}}

    def zoho_request(self, url, *, token, message=None):
        self.assertEqual(token, "fixture-token")
        if url == "/fixture-account":
            return {"status": {"code": 200}, "data": {"primaryEmailAddress": MAILBOX,
                    "sendMailDetails": [{"fromAddress": MAILBOX, "status": True}]}}
        self.assertEqual(url, "/fixture-account/messages")
        # This connection sees durable provenance before the outbound call can begin.
        with closing(sqlite3.connect(self.database)) as other:
            self.assertEqual(other.execute("SELECT state FROM scheduled_report_delivery").fetchone(), ("unknown",))
            actual = other.execute("""SELECT heartbeat_provider, report_sha256, trigger_timestamp_usec
                                      FROM scheduled_report_provenance""").fetchone()
            self.assertRegex(actual[0], r"^nexus-timer-heartbeat\.[a-f0-9]{32}$")
            self.assertIn(actual[1], message["content"])
            self.assertEqual(actual[2], self.time * 1000000)
        self.posts.append(message)
        if self.provider_error:
            raise self.provider_error
        return {"status": {"code": 200}}

    def test_disabled_default_preserves_report_and_creates_no_outbox(self):
        result = self.tick()
        self.assertEqual(result["reporting"]["daily_analysis"]["status"], "succeeded")
        self.assertEqual(result["reporting"]["scheduled_delivery"], {"state": "disabled"})
        with closing(sqlite3.connect(self.database)) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_schema WHERE name='scheduled_report_delivery'").fetchone())
        self.assertEqual(self.posts, [])

    def test_exact_natural_release_posts_once_with_preserved_heartbeat_and_report(self):
        self.enable()
        first = self.tick()
        scheduled = first["reporting"]["scheduled_delivery"]
        self.assertEqual(scheduled["state"], "accepted")
        self.assertEqual(scheduled["report_id"], first["reporting"]["daily_analysis"]["exec_id"])
        self.assertNotIn(OWNER, json.dumps(first))
        self.assertEqual(self.tick("c" * 32)["reporting"]["scheduled_delivery"]["state"],
                         "awaiting-natural-heartbeat")
        self.time += 300
        self.assertEqual(self.tick("d" * 32)["reporting"]["scheduled_delivery"], scheduled)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["toAddress"], OWNER)
        self.assertIn(scheduled["report_sha256"], self.posts[0]["content"])
        with closing(sqlite3.connect(self.database)) as db:
            saved = db.execute("SELECT heartbeat_id,heartbeat_provider,analysis_heartbeat_id,analysis_provider "
                               "FROM scheduled_report_provenance").fetchone()
        self.assertEqual(saved, (first["exec_id"], "nexus-timer-heartbeat." + "b" * 32) * 2)

    def test_prior_natural_report_can_be_reused_only_inside_the_approved_window(self):
        self.enable()
        with patch.object(heartbeat, "bounded_delivery", return_value={"state": "deferred-for-time-budget"}):
            first = self.tick()
        self.time += 300
        later = self.tick("c" * 32)
        self.assertEqual(later["reporting"]["scheduled_delivery"]["state"], "accepted")
        self.assertEqual(later["reporting"]["daily_analysis"]["exec_id"], first["reporting"]["daily_analysis"]["exec_id"])
        with closing(sqlite3.connect(self.database)) as db:
            ids = db.execute("SELECT heartbeat_id,analysis_heartbeat_id FROM scheduled_report_provenance").fetchone()
        self.assertEqual(ids, (later["exec_id"], first["exec_id"]))

    def test_manual_or_preapproval_report_cannot_be_promoted_to_a_natural_send(self):
        for invocation, since in (("", NOW), ("b" * 32, NOW + 1)):
            with self.subTest(invocation=invocation):
                if self.database.exists():
                    self.database.unlink()
                self.time = NOW
                self.enable()
                with patch.object(heartbeat, "bounded_delivery", return_value={"state": "deferred-for-time-budget"}):
                    self.tick(invocation)
                self.enable(since=since)
                self.time += 300
                result = self.tick("c" * 32)
                self.assertEqual(result["reporting"]["scheduled_delivery"], {"state": "delivery-unavailable"})
                self.config_file.unlink()
        self.assertEqual(self.posts, [])

    def test_wrong_release_and_imminent_unit_deadline_are_fail_closed(self):
        self.enable(revision="d" * 40)
        result = self.tick()
        self.assertEqual(result["reporting"]["scheduled_delivery"], {"state": "delivery-unavailable"})
        self.enable()
        with closing(sqlite3.connect(self.database)) as db:
            status = heartbeat.bounded_delivery(db, self.root, self.root / "state" / "outputs", result,
                                                result["reporting"], elapsed=51,
                                                execution_provider="nexus-timer-heartbeat." + "b" * 32,
                                                timer_trigger_usec=NOW * 1000000)
        self.assertEqual(status, {"state": "deferred-for-time-budget"})
        self.assertEqual(self.posts, [])

    def test_invocation_id_without_a_matching_systemd_timer_trigger_cannot_send(self):
        self.enable()
        self.trigger_offset = -300
        report = self.tick()
        self.assertEqual(report["reporting"]["scheduled_delivery"], {"state": "awaiting-natural-heartbeat"})
        self.assertEqual(self.posts, [])

    def test_invalid_inbox_id_or_mismatched_provenance_cannot_close_unknown_dispatch(self):
        self.enable()
        self.provider_error = TimeoutError("Fixture provider may have accepted the operation")
        scheduled = self.tick()["reporting"]["scheduled_delivery"]
        self.assertEqual(scheduled["state"], "unknown")
        message = EmailMessage(policy=policy.SMTP)
        message["From"] = MAILBOX
        message["To"] = OWNER
        message["Subject"] = delivery.REPORT_SUBJECT
        message["Message-ID"] = "<fixture-message@example.test>"
        message.set_content(self.posts[0]["content"])
        original = message.as_bytes()
        invalid = original.replace(b"<fixture-message@example.test>", b"malformed-id")
        args = dict(day="2026-12-07", config=delivery.load_delivery_config(self.root), now=self.time)
        with closing(sqlite3.connect(self.database)) as db:
            with self.subTest(evidence="invalid Message-ID"), self.assertRaises(ledger.TaskConflict):
                delivery.reconcile_inbox_export(db, message_bytes=invalid, **args)
            with db:
                db.execute("UPDATE scheduled_report_provenance SET report_sha256=?", ("0" * 64,))
            with self.subTest(evidence="different report digest"), self.assertRaises(ledger.TaskConflict):
                delivery.reconcile_inbox_export(db, message_bytes=original, **args)
            self.assertEqual(db.execute("SELECT state, inbox_message_id, inbox_observed_at "
                                        "FROM scheduled_report_delivery").fetchone(), ("unknown", None, None))
            with db:
                db.execute("UPDATE scheduled_report_provenance SET report_sha256=?", (scheduled["report_sha256"],))
            receipt = delivery.reconcile_inbox_export(db, message_bytes=original, **args)
            self.assertEqual(receipt.state, "delivered")
            self.assertEqual(delivery.reconcile_inbox_export(db, message_bytes=original, **args), receipt)
        self.assertEqual(len(self.posts), 1)

    def test_provider_timeout_holds_and_matches_only_the_exact_owner_inbox_message(self):
        self.enable()
        self.provider_error = TimeoutError("Fixture provider may have accepted the operation")
        first = self.tick()
        self.assertEqual(first["reporting"]["scheduled_delivery"]["state"], "unknown")
        self.time += 300
        self.assertEqual(self.tick("c" * 32)["reporting"]["scheduled_delivery"]["state"], "unknown")
        self.assertEqual(len(self.posts), 1)
        message = EmailMessage(policy=policy.SMTP)
        message["From"] = "different@example.test"
        message["To"] = OWNER
        message["Subject"] = delivery.REPORT_SUBJECT
        message["Message-ID"] = "<fixture-message@example.test>"
        message.set_content(self.posts[0]["content"])
        config = delivery.load_delivery_config(self.root)
        with closing(sqlite3.connect(self.database)) as db:
            args = dict(day="2026-12-07", config=config, now=self.time)
            with self.assertRaises(ledger.TaskConflict):
                delivery.reconcile_inbox_export(db, message_bytes=message.as_bytes(), **args)
            message.replace_header("From", MAILBOX)
            with self.assertRaises(ledger.TaskConflict):
                delivery.reconcile_inbox_export(db, day=args["day"], message_bytes=message.as_bytes(),
                                                config=replace(config, revision="b" * 40), now=self.time)
            delivered = delivery.reconcile_inbox_export(db, message_bytes=message.as_bytes(), **args)
        self.assertEqual((delivered.state, delivered.inbox_message_id),
                         ("delivered", "<fixture-message@example.test>"))


if __name__ == "__main__":
    unittest.main()
