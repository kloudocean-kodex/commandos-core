from contextlib import closing
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import adapter_inventory as inventory
import adapter_ai as ai
import adapter_email as mail
import adapter_oci_usage as oci
import nexus_heartbeat as heartbeat
import dashboard_snapshot as snapshot
import private_task_ledger as ledger

QUERY_START = datetime(2026, 12, 6, 13, 0, 24, tzinfo=timezone.utc)
QUERY_END = QUERY_START + timedelta(seconds=3)


class ZohoOauthReadTests(unittest.TestCase):
    def test_binds_owner_and_inbox_and_records_no_mail_metadata(self):
        calls = []
        responses = iter((
            {"access_token": "fixture.token"},
            {"status": {"code": 200}, "data": [
                {"accountId": "88", "primaryEmailAddress": "other@example.com"},
                {"accountId": "12", "primaryEmailAddress": "owner@example.com"}]},
            {"status": {"code": 200}, "data": [{"folderName": "Inbox", "folderId": "29"}]},
            {"status": {"code": 200}, "data": [{"subject": "private fixture"}]},
        ))

        def request(url, **kwargs):
            calls.append((url, kwargs))
            return next(responses)

        grant = {"client_id": "client.testing", "client_secret": "secret.testing", "refresh_token": "refresh.testing"}
        with patch.object(mail, "read_owner_file", side_effect=[json.dumps(grant), "owner@example.com"]):
            result = mail.zoho_oauth_read("live", request=request)
        self.assertEqual([url for url, _ in calls], [
            "https://accounts.zoho.in/oauth/v2/token",
            "https://mail.zoho.in/api/accounts",
            "https://mail.zoho.in/api/accounts/12/folders",
            "https://mail.zoho.in/api/accounts/12/messages/view?folderId=29&start=1&limit=1",
        ])
        self.assertEqual(calls[0][1]["form"]["grant_type"], "refresh_token")
        self.assertEqual(result, {"provider": "zoho", "transport": "oauth-rest-india", "read_only": True,
                                  "status": "ok", "mailbox_matches": True, "inbox_found": True,
                                  "message_metadata_count": 1})

    def test_dry_run_and_missing_grant_make_no_requests(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("OAuth transport invoked")

        self.assertEqual(mail.zoho_oauth_read("offline", request=forbidden)["status"], "dry-run")
        with patch.object(mail, "read_owner_file", side_effect=[None, "owner@example.com"]):
            self.assertEqual(mail.zoho_oauth_read("live", request=forbidden)["status"], "BLOCKED")

    def test_zoho_sender_must_be_enabled_for_the_selected_mailbox(self):
        mailbox = "owner@example.com"
        address = "owner-inbox@example.com"
        account = {"status": {"code": 200}, "data": {"primaryEmailAddress": mailbox, "sendMailDetails": [
            {"fromAddress": "alias@example.com", "status": True},
            {"fromAddress": "disabled@example.com", "status": False}]}}
        path = mail.ZOHO_ACCOUNTS + "/12"
        with patch.object(mail, "_zoho_session", return_value=(mailbox, path, "test.token")), patch.object(
                mail, "allow_list", return_value=address):
            calls = []
            def request(url, **options):
                calls.append((url, options))
                return account if url == path else {"status": {"code": 200}}

            senders = mail.zoho_sender_action("live", "oauth-senders", mailbox=mailbox, request=request)
            self.assertEqual(senders["senders"], ["alias@example.com"])
            for mode, sender, status in (("live", "disabled@example.com", "rejected"),
                                         ("dry-run", "alias@example.com", "dry-run"),
                                         ("live", "alias@example.com", "ok")):
                result = mail.zoho_sender_action(mode, "oauth-send", mailbox=mailbox, sender=sender,
                                                 recipient=address, request=request)
                self.assertEqual(result["status"], status)
        writes = [(url, kwargs["message"]) for url, kwargs in calls if "message" in kwargs]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][0], path + "/messages")
        self.assertEqual(writes[0][1]["fromAddress"], "alias@example.com")
        self.assertEqual(writes[0][1]["toAddress"], address)


@unittest.skipUnless(sys.platform.startswith("linux"), "Checks owner-only quota filesystem")
class PersistentAiQuotaTests(unittest.TestCase):
    def test_attempts_survive_new_instances_and_fallback_is_bounded(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder) / "quota"
            for _ in range(5):
                self.assertTrue(ai.PersistentQuota(work).reserve("pollinations", 1000))
            def fail(*args):
                raise AssertionError("limited provider was invoked")
            result = ai.generate(ai.ARITHMETIC,
                                 transports={"pollinations": fail, "openrouter": lambda *args: ("42", 3)},
                                 keys={"openrouter": "test-key"}, quota=ai.PersistentQuota(work), now=1001)
            self.assertTrue(result["fallback_used"])
            self.assertEqual(result["provider_observations"], ["pollinations:quota", "gemini"])
            self.assertEqual(result["provider"], "openrouter")
            self.assertEqual(ai.PersistentQuota(work).reserve("pollinations", 1060), True)
            self.assertEqual((work / "attempts.json").stat().st_mode & 0o777, 0o600)


def usage_item(currency="SGD", amount=Decimal("0.00"), offset=0):
    start, end = oci.period_for(QUERY_START + timedelta(days=offset))
    return SimpleNamespace(currency=currency, computed_amount=amount,
                           time_usage_started=start, time_usage_ended=end)


def page(rows, next_page=None, status=200):
    headers = {} if next_page is None else {"opc-next-page": next_page}
    return SimpleNamespace(status=status, data=SimpleNamespace(items=rows), headers=headers)


def receipt(currency="SGD"):
    return oci.fetch_complete_usage(lambda *_: page([usage_item(currency)]),
                                    started=QUERY_START, clock_now=lambda: QUERY_END)


class OciReportingTests(unittest.TestCase):
    def test_verified_cost_aggregates_only_complete_pages_in_one_utc_bucket(self):
        requests = []

        def fetch(start, end, token):
            requests.append((start, end, token))
            if token is None:
                return page([usage_item(amount=Decimal("0.10"))], next_page="page-2")
            return page([usage_item(amount=Decimal("0.20"))])

        actual = oci.fetch_complete_usage(fetch, started=QUERY_START, clock_now=lambda: QUERY_END)
        self.assertEqual(actual["amount"], "0.30")
        self.assertEqual(actual["currency"], "SGD")
        self.assertIsNone(actual["spend_usd"])
        self.assertEqual(actual["queried_at"], "2026-12-06T13:00:27Z")
        self.assertEqual(actual["freshness"], {
            "ingestion_lag_hours": 48, "ingestion_window_ends_at": "2026-12-08T00:00:00Z",
            "state_at_query": "provisional",
        })
        self.assertTrue(oci.verified_receipt(actual))
        self.assertEqual(requests, [(*oci.period_for(QUERY_START), token) for token in (None, "page-2")])
        self.assertEqual(receipt("USD")["spend_usd"], "0.00")

    def test_mixed_period_currency_and_nonfinite_amount_do_not_report_zero(self):
        for invalid in (usage_item("USD"), usage_item(currency="ZZZ"),
                        usage_item(offset=-1), usage_item(amount=float("nan")),
                        usage_item(amount=float("inf")), usage_item(amount=True)):
            with self.subTest(invalid=invalid):
                output = oci.fetch_complete_usage(lambda *_: page([usage_item(), invalid]),
                                                   started=QUERY_START, clock_now=lambda: QUERY_END)
                self.assertEqual(output["status"], "unknown")
                self.assertEqual(output["reason"], "usage-shape")
                self.assertIsNone(output["amount"])

    def test_empty_denied_and_unfinished_pages_are_separate(self):
        for fetch, reason, http in (
            (lambda *_: page([]), "empty-usage", 200),
            (lambda *_: page([], status=404), "not-authorized-or-not-found", 404),
            (lambda *_: page([], status=429), "rate-limited", 429),
            (lambda _, __, token: page([usage_item()], next_page=token or "repeated"), "incomplete-pagination", 200),
        ):
            with self.subTest(reason=reason):
                result = oci.fetch_complete_usage(fetch, started=QUERY_START, clock_now=lambda: QUERY_END)
                self.assertEqual(result["reason"], reason)
                self.assertEqual(result["provider_status"], http)
                self.assertFalse(result["pagination_complete"])
                self.assertIsNone(result["spend_usd"])

    def test_sdk_uses_explicit_instance_principal_and_home_region(self):
        signer = SimpleNamespace(region="local-region-1", tenancy_id="fixture-signer-tenancy")
        calls = {}

        def identity(config, **options):
            calls["identity"] = config, options
            return SimpleNamespace(list_region_subscriptions=lambda _: SimpleNamespace(
                data=[SimpleNamespace(region_name="verified-home-1", is_home_region=True)], headers={},
            ))

        def usage(config, **options):
            calls["usage"] = config, options

            def fetch(details, **kwargs):
                calls["request"] = details, kwargs
                return page([usage_item()])

            return SimpleNamespace(request_summarized_usages=fetch)

        sdk = SimpleNamespace(
            auth=SimpleNamespace(signers=SimpleNamespace(InstancePrincipalsSecurityTokenSigner=lambda: signer)),
            identity=SimpleNamespace(IdentityClient=identity),
            retry=SimpleNamespace(NoneRetryStrategy=lambda: "no-auto-retry"),
            usage_api=SimpleNamespace(UsageapiClient=usage, models=SimpleNamespace(
                RequestSummarizedUsagesDetails=lambda **fields: fields)),
        )
        read_usage = oci.fetch_complete_usage
        with (
            patch.dict(sys.modules, {"oci": sdk}),
            patch.object(oci, "clock", return_value=QUERY_START),
            patch.object(oci, "fetch_complete_usage",
                         side_effect=lambda fn, **kwargs: read_usage(fn, **kwargs, clock_now=lambda: QUERY_END)),
        ):
            result = oci.sdk_query()
        self.assertTrue(oci.verified_receipt(result))
        self.assertIs(calls["usage"][1]["signer"], signer)
        self.assertEqual(calls["usage"][0], {"region": "verified-home-1"})
        details, options = calls["request"]
        self.assertEqual((details["tenant_id"], details["granularity"], details["query_type"]),
                         (signer.tenancy_id, "DAILY", "COST"))
        self.assertEqual(options, {"limit": oci.PAGE_SIZE})
        self.assertNotIn(signer.tenancy_id, json.dumps(result))

    def test_normal_adapter_uses_existing_isolated_venv_without_credentials(self):
        response = subprocess.CompletedProcess([], 0, json.dumps(receipt()), "ignored")
        with patch.object(oci.subprocess, "run", return_value=response) as runner:
            self.assertEqual(oci.run({})["status"], "offline")
            runner.assert_not_called()
            self.assertTrue(oci.verified_receipt(oci.run({"mode": "live"})))
        args, kwargs = runner.call_args
        self.assertTrue(Path(args[0][0]).as_posix().endswith("/commandos/venvs/oci/bin/python"))
        self.assertEqual(args[0][1:3], ["-I", "-B"])
        self.assertEqual(args[0][-1], "--sdk-worker")
        self.assertEqual(set(kwargs["env"]), {"PATH", "HOME", "LANG"})


class SnapshotReportingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.outputs = self.root / "state" / "outputs"
        self.outputs.mkdir(mode=0o700, parents=True)
        self.outputs.parent.chmod(0o700)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.revision = "a" * 40
        self.write(self.runtime / "installed-commit", (self.revision + "\n").encode())
        self.database = self.outputs.parent / "worker.sqlite3"
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        ledger.initialize(self.db)
        self.database.chmod(0o600)
        self.now = int(QUERY_END.timestamp()) + 8
        if os.name != "posix":
            fixture_files = patch.object(snapshot, "_read_private", side_effect=lambda path, _: path.read_bytes())
            fixture_modes = patch.object(snapshot, "private", return_value=None)
            fixture_files.start()
            fixture_modes.start()
            self.addCleanup(fixture_files.stop)
            self.addCleanup(fixture_modes.stop)

    @staticmethod
    def write(path, data):
        path.write_bytes(data)
        path.chmod(0o600)

    def test_daily_analysis_reuses_the_ledger_receipt_without_repeating_inference(self):
        aggregate = {"queue_depth": 2, "report_date_ist": "2026-12-06",
                     "installed_commit": self.revision, "generated_at": snapshot._utc(self.now),
                     "observed_successful_slots": 48, "heartbeat": {"evidence_sha256": "b" * 64},
                     "inventory": {"status": "verified", "stale": False, "evidence_sha256": "c" * 64},
                     "oci_usage": {"evidence_sha256": "d" * 64}}
        with patch.object(snapshot, "daily_evidence", return_value=aggregate), patch.object(
                ai.PersistentQuota, "reserve", return_value=True) as reserve, patch.object(
                ai, "local_inference", return_value="PENDING") as model:
            first = heartbeat.record_daily_analysis(self.db, self.root, self.outputs, clock=lambda: self.now)
            second = heartbeat.record_daily_analysis(self.db, self.root, self.outputs, clock=lambda: self.now + 300)
        self.assertEqual(first["status"], "succeeded")
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["exec_id"], second["exec_id"])
        reserve.assert_called_once_with("nexus-local", self.now)
        model.assert_called_once()
        payload = json.loads((self.outputs / (first["exec_id"] + ".json")).read_bytes())
        self.assertEqual(payload["queue_analysis"], "PENDING")
        self.assertEqual(payload["inventory_sha256"], "c" * 64)

    def produce(self, *, employee, operation, key, started, ended, artifact=None, failure=None, provider=None):
        task = ledger.submit(self.db, tenant="nexus", employee=employee, operation=operation,
                             idempotency_key=key, input_sha256="a" * 64,
                             now=started, deadline=started + 90)
        lease = ledger.claim(self.db, tenant="nexus", employee=employee, operation=operation,
                             now=started, task_id=task)
        exec_id = ledger.open_execution(self.db, lease, started, execution_provider=provider)
        if failure:
            ledger.close_execution(self.db, lease, exec_id, ended, status="failed",
                                   error_type="Failed", error_detail=failure)
            return exec_id
        data = json.dumps(artifact).encode()
        self.write(self.outputs / f"{exec_id}.json", data)
        ledger.close_execution(self.db, lease, exec_id, ended, status="succeeded",
                               result=f"outputs/{exec_id}.json", result_sha256=hashlib.sha256(data).hexdigest())
        return exec_id

    def produce_heartbeat(self, *, provider="nexus-timer-heartbeat." + "b" * 32, revision=None):
        started = self.now - 5
        slot = started - started % 300
        return self.produce(
            employee="nexus-timer", operation="nexus.heartbeat", key=f"nexus.heartbeat:{slot}",
            started=started, ended=self.now - 1, provider=provider,
            artifact={"slot": slot, "report": {
                "revision": revision or self.revision, "observed_at": snapshot._utc(started + 1),
                "cpu_count": 2, "operational_health": "in-progress", "private_path": "sentinel",
            }},
        )

    def test_heartbeat_refuses_wrong_revision_prior_boot_future_and_tampering(self):
        exec_id = self.produce_heartbeat()
        for now, revision, boot, timer, reason in (
            (self.now, self.revision, self.now - 600, "active", None),
            (self.now, "f" * 40, self.now - 600, "active", "heartbeat-runtime-or-time-unverified"),
            (self.now, self.revision, self.now - 1, "active", "heartbeat-runtime-or-time-unverified"),
            (self.now - 2, self.revision, self.now - 600, "active", "heartbeat-receipt-unverified"),
            (self.now, self.revision, self.now - 600, "failed", "timer-not-active"),
            (self.now + 1000, self.revision, self.now - 600, "active", "heartbeat-aged"),
        ):
            with self.subTest(reason=reason):
                observed = snapshot._heartbeat(self.db, self.outputs, now, revision, boot, timer)
                self.assertEqual(observed["reason"], reason)
                self.assertEqual(observed["stale"], reason is not None)
                self.assertNotIn("sentinel", json.dumps(observed))
        self.write(self.outputs / f"{exec_id}.json", b"{}")
        observed = snapshot._heartbeat(self.db, self.outputs, self.now, self.revision, self.now - 600, "active")
        self.assertEqual(observed["reason"], "heartbeat-receipt-unverified")

    def test_usage_retains_query_and_failure_provenance_without_raw_detail_or_upgrade(self):
        started = int(QUERY_START.timestamp())
        exec_id = self.produce(employee="nexus-adapter", operation="adapter_oci_usage",
                               key="observed-cost", started=started - 1, ended=started + 4,
                               artifact={**receipt(), "raw_provider": "sentinel"})
        self.produce(employee="nexus-adapter", operation="adapter_oci_usage", key="new-cost",
                     started=started + 5, ended=started + 6, failure="do not expose sentinel")
        stored = snapshot._usage(self.db, self.outputs, self.now + 3 * 86400)
        self.assertEqual(stored["observation_state"], "historical")
        self.assertEqual(stored["amount"], "0.00")
        self.assertEqual(stored["queried_at"], "2026-12-06T13:00:27Z")
        self.assertEqual(stored["freshness"]["state_at_query"], "provisional")
        self.assertEqual(stored["latest_attempt"]["execution_status"], "failed")
        self.assertNotIn("sentinel", json.dumps(stored))
        self.write(self.outputs / f"{exec_id}.json", b"{}")
        self.assertIsNone(snapshot._usage(self.db, self.outputs, self.now)["amount"])

    def inventory_reader(self, database):
        conn = sqlite3.connect(database)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return closing(conn)

    def test_hourly_inventory_keeps_verified_metadata_private_and_reuses_receipt(self):
        self.now = self.now - self.now % 3600 + 10
        config = self.root / "config"
        config.mkdir(mode=0o700)
        self.write(config / "inventory-registry.json",
                   b'{"schema":1,"repositories":["declared-only"],"sources":["source-private-label"]}')
        self.write(config / "unrelated-owner-file", b"sentinel-not-for-inventory")
        self.write(self.runtime / "adapter_drive.py", b"")
        self.write(self.runtime / "adapter_email.py", b"")
        self.produce(employee="nexus-adapter", operation="adapter_email", key="email-offline",
                     started=self.now - 7, ended=self.now - 5, artifact={"status": "offline"})
        self.produce(employee="nexus-adapter", operation="adapter_drive", key="drive-quota-receipt",
                     started=self.now - 5, ended=self.now - 3,
                     artifact={"status": "ok", "action": "quota", "total": 50, "used": 10, "free": 40,
                               "private_response": "sentinel-not-for-inventory"})
        with patch.object(snapshot, "_connect", side_effect=self.inventory_reader):
            for observed in (self.now, self.now + 300):
                self.assertEqual(inventory.refresh_inventory(
                    self.db, self.root, self.outputs, now=observed, clock=lambda: observed,
                    timer_runner=lambda _: "active"), "current")
        self.assertEqual(self.db.execute("SELECT count(*) FROM execution_records WHERE operation=?",
                                         (inventory.INVENTORY_OPERATION,)).fetchone()[0], 1)
        manifest = json.loads((self.outputs.parent / "inventory.json").read_bytes())
        self.assertEqual(manifest["registry"]["sources"], ["source-private-label"])
        self.assertEqual(manifest["drive_quota"]["free"], 40)
        self.assertEqual(manifest["drive_quota"]["age_seconds"], 3)
        by_name = {item["name"]: item for item in manifest["adapters"]}
        self.assertEqual(by_name["adapter_email"]["observation"]["status"], "unknown")
        self.assertEqual(by_name["adapter_email"]["observation"]["last_receipt_status"], "offline")
        self.assertEqual(by_name["adapter_cloudflare"]["observation"]["status"], "unsupported")
        self.assertEqual(len(manifest["timers"]), 3)
        self.assertTrue(next(item for item in manifest["adapters"] if item["name"] == "adapter_drive")["installed"])
        self.assertNotIn("sentinel-not-for-inventory", json.dumps(manifest))
        view = snapshot._inventory(self.db, self.outputs, self.now + 4, self.revision)
        self.assertFalse(view["stale"])
        self.assertEqual(view["installed_adapters"], 2)
        self.assertNotIn("source-private-label", json.dumps(view))
        self.assertTrue(snapshot._inventory(self.db, self.outputs, self.now + 3901, self.revision)["stale"])
        next_revision = "b" * 40
        self.assertEqual(snapshot._inventory(self.db, self.outputs, self.now + 4, next_revision)["status"], "unknown")
        self.write(self.runtime / "installed-commit", (next_revision + "\n").encode())
        with patch.object(snapshot, "_connect", side_effect=self.inventory_reader):
            self.assertEqual(inventory.refresh_inventory(self.db, self.root, self.outputs, now=self.now + 5,
                                                         clock=lambda: self.now + 5,
                                                         timer_runner=lambda _: "active"), "current")
        self.assertEqual(self.db.execute("SELECT count(*) FROM execution_records WHERE operation=?",
                                         (inventory.INVENTORY_OPERATION,)).fetchone()[0], 2)
        new_manifest = json.loads((self.outputs.parent / "inventory.json").read_bytes())
        self.assertEqual(new_manifest["revision"], next_revision)
        self.assertFalse(snapshot._inventory(self.db, self.outputs, self.now + 5, next_revision)["stale"])
        digest = new_manifest["evidence_sha256"]
        row = self.db.execute("SELECT e.exec_id FROM execution_records e JOIN private_tasks t "
                              "ON e.task_id=t.task_id WHERE t.result_sha256=?", (digest,)).fetchone()
        self.write(self.outputs / f"{row[0]}.json", b"{}")
        self.assertEqual(snapshot._inventory(self.db, self.outputs, self.now + 5, next_revision)["status"], "unknown")

    def test_inventory_retry_expires_at_hour_boundary_and_reporting_budget_defers(self):
        deadline = self.now - self.now % 3600 + 3600
        with patch.object(snapshot, "_connect", side_effect=self.inventory_reader):
            with patch.object(inventory, "capture_inventory", side_effect=TimeoutError):
                first = deadline - 90
                self.assertEqual(inventory.refresh_inventory(self.db, self.root, self.outputs, now=first,
                                                             clock=lambda: first), "queued")
                row = self.db.execute("SELECT task_id, deadline, attempts FROM private_tasks WHERE operation=?",
                                      (inventory.INVENTORY_OPERATION,)).fetchone()
                self.assertEqual((row["deadline"], row["attempts"]), (deadline, 1))
                late = deadline - 10
                self.assertEqual(inventory.refresh_inventory(self.db, self.root, self.outputs, now=late,
                                                             clock=lambda: late), "deferred")
            next_hour = deadline + 5
            self.assertEqual(inventory.refresh_inventory(self.db, self.root, self.outputs, now=next_hour,
                                                         clock=lambda: next_hour,
                                                         timer_runner=lambda _: "active"), "current")
        expired = self.db.execute("SELECT status, attempts FROM private_tasks WHERE task_id=?",
                                  (row["task_id"],)).fetchone()
        self.assertEqual(tuple(expired), ("failed", 1))
        with patch.object(heartbeat, "refresh_reporting") as reporting:
            self.assertEqual(heartbeat.bounded_reporting(self.db, self.root, self.outputs, elapsed=119),
                             {"status": "deferred"})
            reporting.assert_not_called()

    def test_inventory_and_dashboard_refresh_without_registry_or_provider_access(self):
        self.produce_heartbeat()
        with patch.object(snapshot, "_connect", side_effect=self.inventory_reader), patch.object(
                snapshot, "_atomic_snapshot", side_effect=lambda state, payload:
                inventory._publish(state / "dashboard-snapshot.json", payload)), patch.object(
                oci, "query", side_effect=AssertionError("reporting made a provider request")), patch.object(
                snapshot, "write_daily_report", return_value="recorded") as daily:
            result = heartbeat.refresh_reporting(self.db, self.root, self.outputs,
                                                 clock=lambda: self.now, timer_runner=lambda _: "active")
        self.assertEqual(result, {"inventory": "current", "dashboard": "ok", "daily_report": "recorded",
                                 "daily_analysis": {"status": "awaiting-current-inventory"}})
        daily.assert_called_once_with(self.root, now=self.now)
        manifest = json.loads((self.outputs.parent / "inventory.json").read_bytes())
        rendered = json.loads((self.outputs.parent / "dashboard-snapshot.json").read_bytes())
        self.assertEqual(manifest["registry"], {"status": "missing", "repositories": None, "sources": None})
        self.assertEqual(manifest["drive_quota"], {"status": "unknown"})
        self.assertFalse(manifest["ingest"])
        self.assertEqual(rendered["inventory"]["evidence_sha256"], manifest["evidence_sha256"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Checks Linux private and SQLite file modes")
    def test_daily_report_preserves_one_snapshot_and_uses_actual_timer_evidence(self):
        self.produce_heartbeat()
        snapshot.write_snapshot(self.root, now=self.now, boot_time=self.now - 600,
                                timer_runner=lambda _: "active")
        self.assertEqual(snapshot.write_daily_report(self.root, now=self.now), "recorded")
        paths = list((self.root / "state").glob("layer1-report-*.json"))
        self.assertEqual(len(paths), 1)
        raw = paths[0].read_bytes()
        report = json.loads(raw)
        self.assertEqual(report["installed_commit"], self.revision)
        self.assertEqual(report["observed_successful_slots"], 1)
        self.assertEqual(report["scheduled_heartbeat_slots"], 288)
        self.assertEqual(paths[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(snapshot.write_daily_report(self.root, now=self.now + 60), "already-recorded")
        self.assertEqual(paths[0].read_bytes(), raw)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Checks Linux private and SQLite file modes")
    def test_snapshot_is_local_only_and_does_not_mutate_the_ledger(self):
        self.produce_heartbeat()
        started = int(QUERY_START.timestamp())
        self.produce(employee="nexus-adapter", operation="adapter_oci_usage", key="today-cost",
                     started=started - 1, ended=started + 4, artifact=receipt())
        before = self.database.read_bytes()
        with patch.object(oci, "query", side_effect=AssertionError("snapshot attempted network")):
            result = snapshot.write_snapshot(self.root, now=self.now, boot_time=self.now - 600,
                                             timer_runner=lambda _: "active")
        self.assertFalse(result["stale"])
        path = self.outputs.parent / "dashboard-snapshot.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        published = json.loads(path.read_bytes())
        self.assertEqual(published["oci_usage"]["observation_state"], "current-period")
        self.assertEqual(published["oci_usage"]["amount"], "0.00")
        self.assertEqual(published["heartbeat"]["measured_resources"]["cpu_count"], 2)
        self.assertEqual(self.database.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
