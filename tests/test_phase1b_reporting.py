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
import adapter_oci_usage as oci
import dashboard_snapshot as snapshot
import private_task_ledger as ledger

QUERY_START = datetime(2026, 12, 6, 13, 0, 24, tzinfo=timezone.utc)
QUERY_END = QUERY_START + timedelta(seconds=3)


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
