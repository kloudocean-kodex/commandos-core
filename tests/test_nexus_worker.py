import datetime as dt
import json
import tempfile
import unittest
from unittest.mock import patch
import subprocess
import sqlite3
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import nexus_worker as w

class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime.now(dt.timezone.utc)
        self.issue = {"id": 123, "number": 2, "state": "open", "title": w.TITLE,
                      "user": {"id": 7}, "body": '{"job":"healthcheck","version":2}',
                      "created_at": self.now.isoformat()}
    def test_allowed(self):
        for job in w.JOBS:
            issue = dict(self.issue, body=json.dumps({"job": job, "version": 2}))
            self.assertEqual(w.job_type(issue, 7, self.now), job)
    def test_other_author(self):
        self.assertIsNone(w.job_type(self.issue, 8, self.now))
    def test_extra_arguments(self):
        issue = dict(self.issue, body='{"job":"healthcheck","version":2,"cmd":"anything"}')
        self.assertIsNone(w.job_type(issue, 7, self.now))
    def test_unknown(self):
        self.assertIsNone(w.job_type(dict(self.issue, body='{"job":"shell","version":2}'), 7, self.now))
    def test_expired(self):
        issue = dict(self.issue, created_at=(self.now-dt.timedelta(hours=25)).isoformat())
        self.assertIsNone(w.job_type(issue, 7, self.now))
    def test_pull_request(self):
        self.assertIsNone(w.job_type(dict(self.issue, pull_request={}), 7, self.now))
    def test_drive_inventory_fixed_job(self):
        with tempfile.TemporaryDirectory() as d, patch.object(w, "ROOT", Path(d)):
            with patch("drive_inventory.inventory", return_value={"summary":{"entries":71}}) as inv:
                result=w.execute("drive-inventory",None,"")
            inv.assert_called_once()
            self.assertTrue(result["local_manifest_written"])
            self.assertEqual(result["summary"],{"entries":71})
            manifests=list((Path(d)/"private/manifests").glob("drive-job-*.json"))
            self.assertEqual(len(manifests),1)
            self.assertEqual(manifests[0].stat().st_mode & 0o777,0o600)
    def test_oci_discovery(self):
        names = ("compartments", "region_subscriptions", "current_compartment_instances",
                 "limit_services", "limits:compute", "limits:block-storage", "limits:object-storage")
        payload = {"provider": "oci", "local_report_written": True,
                   "checks": {n: {"status": "passed"} for n in names}}
        with patch.object(w.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), "")) as run:
            self.assertEqual(w.execute("oci-discovery", None, ""), payload)
            self.assertEqual(run.call_args.kwargs["timeout"], 150)
            self.assertTrue(run.call_args.kwargs["check"])
        del payload["checks"]["limits:compute"]
        with patch.object(w.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), "")):
            with self.assertRaises(RuntimeError):
                w.execute("oci-discovery", None, "")
    def test_oci_discovery_failed(self):
        with patch.object(w.subprocess, "run", side_effect=subprocess.CalledProcessError(1, [])):
            with self.assertRaises(subprocess.CalledProcessError):
                w.execute("oci-discovery", None, "")
    def test_atomic_write(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)/"status.json"
            w.atomic_write(p, "first")
            w.atomic_write(p, "second")
            self.assertEqual(p.read_text(), "second")
            self.assertEqual(list(Path(d).iterdir()), [p])

    def test_installed_revision_valid_and_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertIsNone(w.installed_revision(root))
            (root / "runtime").mkdir()
            marker = root / "runtime" / "installed-commit"
            marker.write_text("a" * 40 + "\n")
            self.assertEqual(w.installed_revision(root), "a" * 40)
            marker.write_text("main\n")
            self.assertIsNone(w.installed_revision(root))

    def test_dashboard_reports_revision_locally(self):
        with tempfile.TemporaryDirectory() as d, sqlite3.connect(":memory:") as db:
            root = Path(d)
            (root / "runtime").mkdir()
            (root / "runtime" / "installed-commit").write_text("b" * 40)
            state = root / "state"
            state.mkdir()
            db.execute("CREATE TABLE task_results (number INTEGER, kind TEXT, status TEXT, finished TEXT, reported INTEGER)")
            with patch.object(w, "ROOT", root), patch.object(w, "health", return_value={
                "cpus": 2, "memory_available": 1024, "disk_free": 1024
            }):
                w.dashboard(db, state, "online")
            self.assertEqual(json.loads((state / "status.json").read_text())["installed_commit"], "b" * 40)
            self.assertIn("b" * 12, (state / "index.html").read_text())

    def test_healthcheck_reply_reports_host_metrics(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "runtime").mkdir()
            (root / "runtime" / "installed-commit").write_text("c" * 40 + "\n")
            measured = {"cpus": 2, "load_1m": 0.5, "memory_total": 4096, "memory_available": 2048,
                        "disk_total": 8192, "disk_free": 4096, "uptime_seconds": 60}
            with patch.object(w, "health", return_value=measured) as health:
                report = w.healthcheck_report(root, runner=lambda unit: "active")
            health.assert_called_once_with(root)
            reply = w.public_reply("healthcheck", "passed", report)
        self.assertIn("CPU: " + str(report["cpu_count"]), reply)
        self.assertIn("RAM_total_bytes: " + str(report["ram_total_bytes"]), reply)
        self.assertIn("RAM_available_bytes: " + str(report["ram_available_bytes"]), reply)
        self.assertIn("Disk_total_bytes: " + str(report["disk_total_bytes"]), reply)
        self.assertIn("Disk_free_bytes: " + str(report["disk_free_bytes"]), reply)
        self.assertIn("Uptime_seconds: " + str(report["uptime_seconds"]), reply)
        self.assertIn("OS: " + report["os"], reply)
        self.assertIn("commandos-nexus.timer=active", reply)
        self.assertIn("commandos-heartbeat.timer=active", reply)
        self.assertIn("Revision: " + "c" * 40, reply)
        self.assertIn("Spend_usd: unknown", reply)
        self.assertIn("Operational_health: unknown", reply)
        self.assertIsNone(report["spend_usd"])
        self.assertGreater(report["ram_total_bytes"], 0)
        self.assertGreater(report["disk_free_bytes"], 0)
        self.assertEqual(w.public_reply("inventory", "passed", {"cpu_count": 1}),
                         w.MARKER + "\nTask: inventory\nResult: passed")

    def test_timers_do_not_substitute_for_a_recent_oneshot_result(self):
        now_us = 1_000_000_000
        timer = {"LoadState": "loaded", "ActiveState": "active", "SubState": "waiting", "UnitFileState": "enabled"}
        service = {"LoadState": "loaded", "ActiveState": "inactive", "SubState": "dead", "Result": "success",
                   "ExecMainCode": "1", "ExecMainStatus": "0", "ExecMainExitTimestampMonotonic": str(now_us - 1)}
        checks = {
            **{unit: w.unit_observation(unit, timer, now_us) for unit in w.HEALTH_TIMERS},
            **{unit: w.unit_observation(unit, service, now_us) for unit in w.HEALTH_SERVICES},
        }
        heartbeat = "commandos-heartbeat.service"
        self.assertEqual(checks[heartbeat], {"active": "inactive", "health": "succeeded"})
        self.assertEqual(w.operational_health("c" * 40, checks, "online"), "healthy")
        self.assertEqual(w.operational_health("c" * 40, checks, "rate-limit-backoff"), "degraded")
        checks[heartbeat] = w.unit_observation(heartbeat, dict(service, Result="exit-code"), now_us)
        self.assertEqual(w.operational_health("c" * 40, checks, "online"), "degraded")
        checks[heartbeat] = w.unit_observation(heartbeat, dict(service, ExecMainExitTimestampMonotonic="1"), now_us)
        self.assertEqual(checks[heartbeat]["health"], "stale")
        checks[heartbeat] = w.unit_observation(heartbeat, dict(service, ExecMainExitTimestampMonotonic="0"), now_us)
        self.assertEqual(w.operational_health("c" * 40, checks, "online"), "unknown")
        checks[heartbeat] = w.unit_observation(heartbeat, dict(service, ActiveState="activating"), now_us)
        self.assertEqual(w.operational_health("c" * 40, checks, "online"), "in-progress")
        timer_id = "commandos-heartbeat.timer"
        checks[timer_id] = w.unit_observation(timer_id, dict(timer, UnitFileState="disabled"), now_us)
        self.assertEqual(checks[timer_id], {"active": "active", "health": "unpersisted"})
        self.assertEqual(w.operational_health("c" * 40, checks, "online"), "degraded")

    def test_worker_snapshot_must_match_revision_and_be_fresh(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            state = root / "state"
            state.mkdir()
            status = state / "status.json"
            revision = "b" * 40
            snapshot = {"worker_status": "online", "installed_commit": revision, "updated_at": self.now.isoformat()}
            status.write_text(json.dumps(snapshot))
            self.assertEqual(w.worker_snapshot_health(root, revision), "online")
            self.assertEqual(w.worker_snapshot_health(root, "c" * 40), "unknown")
            snapshot["worker_status"] = "rate-limit backoff"
            status.write_text(json.dumps(snapshot))
            self.assertEqual(w.worker_snapshot_health(root, revision), "rate-limit-backoff")
            snapshot["updated_at"] = (self.now - dt.timedelta(minutes=10)).isoformat()
            status.write_text(json.dumps(snapshot))
            self.assertEqual(w.worker_snapshot_health(root, revision), "stale")

    def test_systemd_query_is_read_only_and_hides_manager_errors(self):
        text = "LoadState=loaded\nActiveState=active\nSubState=waiting\nUnitFileState=enabled\nPrivatePath=sensitive\n"
        with patch.object(w.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, text, "")) as run:
            states = w.systemd_health()
        self.assertEqual(states["commandos-heartbeat.timer"]["health"], "scheduled")
        self.assertNotIn("sensitive", repr(states))
        self.assertTrue(all(call.args[0][:3] == ["systemctl", "--user", "show"] for call in run.call_args_list))
        with patch.object(w.subprocess, "run", side_effect=OSError("private bus path")):
            self.assertTrue(all(item["health"] == "unavailable" for item in w.systemd_health().values()))

    def test_public_health_reply_sanitizes_units_and_legacy_cost(self):
        result = {"systemd": {"commandos-nexus.timer": "active", "private.timer": "secret"},
                  "systemd_health": {"commandos-nexus.timer": "scheduled", "commandos-nexus.service": "private"},
                  "spend_usd": 0, "load_1m": float("inf")}
        reply = w.public_reply("healthcheck", "passed", result)
        self.assertIn("Load_1m: unknown", reply)
        self.assertIn("Unit_health: commandos-nexus.timer=scheduled", reply)
        self.assertIn("Spend_usd: unknown", reply)
        self.assertNotIn("private", reply)
        self.assertNotIn("secret", reply)

    def test_existing_v2_health_receipt_is_repeat_safe_across_format_upgrade(self):
        result = {"systemd": {"commandos-nexus.timer": "active"}, "spend_usd": 0}
        reply = w.public_reply("healthcheck", "passed", result)
        legacy = "\n".join(line for line in reply.splitlines()
                           if not line.startswith(("Unit_health:", "Operational_health:", "Worker_snapshot:", "Spend_usd:")))
        legacy += "\nSpend_usd: 0"
        comment = {"user": {"id": 7}, "body": legacy}
        self.assertTrue(w.has_reported_reply(comment, 7, reply, "healthcheck", result))
        self.assertFalse(w.has_reported_reply(comment, 8, reply, "healthcheck", result))
        self.assertFalse(w.has_reported_reply(dict(comment, body=legacy.replace("Result: passed", "Result: failed")),
                                              7, reply, "healthcheck", result))
        original = {"cpus": 4, "memory_total": 4096, "memory_available": 2048}
        original_reply = w.public_reply("healthcheck", "passed", original)
        header_only = {"user": {"id": 7}, "body": w.MARKER + "\nTask: healthcheck\nResult: passed"}
        self.assertIn("CPU: 4", original_reply)
        self.assertIn("RAM_total_bytes: 4096", original_reply)
        self.assertTrue(w.has_reported_reply(header_only, 7, original_reply, "healthcheck", original))
        self.assertFalse(w.has_reported_reply(header_only, 7, original_reply, "healthcheck", {"systemd_health": {}}))


if __name__ == "__main__":
    unittest.main()
