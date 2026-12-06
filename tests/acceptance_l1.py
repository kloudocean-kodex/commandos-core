"""Phase 1A acceptance suite.

Run with pytest or unittest. These tests do not make any Layer 1 item PASS on
Nexus; that requires the same checks on the Nexus host.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import adapter_dispatch as dispatch
import deploy_verify_rollback as deploy
import nexus_heartbeat as hb
import nexus_worker as worker
import private_task_ledger as ledger

TENANT = "nexus"
EMPLOYEE = "nexus-timer"
OPERATION = "nexus.job"


class Phase1A(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.output = self.state / "outputs"
        self.state.mkdir()
        (self.root / "runtime").mkdir()
        (self.root / "runtime" / "installed-commit").write_text("a" * 40 + "\n")
        self.path = self.state / "worker.sqlite3"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self._close_db)
        ledger.initialize(self.db)

    def _close_db(self):
        try:
            self.db.close()
        except sqlite3.ProgrammingError:
            pass

    def submit(self, key, **updates):
        args = dict(tenant=TENANT, employee=EMPLOYEE, operation=OPERATION, idempotency_key=key,
                    input_sha256=hashlib.sha256(key.encode()).hexdigest(), now=1000, deadline=9000,
                    max_attempts=5)
        args.update(updates)
        return ledger.submit(self.db, **args)

    def claim(self, db=None, **updates):
        args = dict(tenant=TENANT, employee=EMPLOYEE, operation=OPERATION, now=1000, lease_seconds=30)
        args.update(updates)
        return ledger.claim(db or self.db, **args)

    def succeed(self, db, lease, now):
        exec_id = ledger.open_execution(db, lease, now)
        rel = "outputs/" + exec_id + ".json"
        ledger.complete(db, lease, "d" * 64, now)
        ledger.close_execution(db, lease, exec_id, now, status="succeeded", result=rel)
        return exec_id


class ExecutionRecordTests(Phase1A):
    def test_create_read_update_search_persists_across_restart(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                """INSERT INTO execution_records
                   (exec_id, tenant, task_id, operation, attempt, status, started_at)
                   VALUES (?, 'nexus', 'missing-task', 'nexus.job', 1, 'running', 1)""",
                ("ab" * 16,),
            )
        self.db.rollback()
        task_id = self.submit("stored")
        lease = self.claim()
        exec_id = ledger.open_execution(self.db, lease, 1000)
        created = ledger.get_execution(self.db, tenant=TENANT, exec_id=exec_id)
        self.assertEqual(created["status"], "running")
        self.assertEqual(created["task_id"], task_id)
        self.assertEqual(created["attempt"], 1)
        self.assertIsNone(created["ended_at"])
        rel = "outputs/" + exec_id + ".json"
        ledger.close_execution(self.db, lease, exec_id, 1001, status="succeeded", result=rel)
        updated = ledger.get_execution(self.db, tenant=TENANT, exec_id=exec_id)
        self.assertEqual(updated["status"], "succeeded")
        self.assertEqual(updated["ended_at"], 1001)
        self.assertEqual(updated["result"], rel)
        self.assertIsNone(updated["error_type"])
        found = ledger.search_executions(self.db, tenant=TENANT, employee=EMPLOYEE,
                                         operation=OPERATION, status="succeeded")
        self.assertEqual([row["exec_id"] for row in found], [exec_id])
        self.db.close()
        with closing(sqlite3.connect(self.path)) as restarted:
            ledger.initialize(restarted)
            again = ledger.search_executions(restarted, tenant=TENANT, employee=EMPLOYEE)
            self.assertEqual(again[0]["exec_id"], exec_id)
            self.assertEqual(again[0]["status"], "succeeded")
            self.assertEqual(ledger.execution_history(
                restarted, tenant=TENANT, employee=EMPLOYEE, operation=OPERATION, task_id=task_id
            )[0]["attempt"], 1)

    def test_failure_then_retry_records_both_attempts(self):
        calls = {"n": 0}

        def invoke(_params):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("forced failure")
            return {"ok": True}

        deadline = 20_000
        common = dict(tenant=TENANT, employee=EMPLOYEE, operation="nexus.retry",
                      idempotency_key="retry-job", params={"label": "retry"}, deadline=deadline,
                      invoke=invoke, output_dir=self.output, max_attempts=5)
        first = hb.run_named(self.db, now=1000, **common)
        self.assertEqual(first["status"], "queued")
        self.assertEqual(first["attempt"], 1)
        self.assertEqual(first["error_type"], "RuntimeError")
        waiting = hb.run_named(self.db, now=1029, **common)
        self.assertEqual(waiting["status"], "waiting")
        second = hb.run_named(self.db, now=1030, **common)
        self.assertEqual(second["status"], "succeeded")
        self.assertEqual(second["attempt"], 2)
        history = ledger.execution_history(self.db, tenant=TENANT, employee=EMPLOYEE,
                                           operation="nexus.retry", task_id=first["task_id"])
        self.assertEqual([row["attempt"] for row in history], [1, 2])
        self.assertEqual(history[0]["status"], "failed")
        self.assertEqual(history[0]["error_detail"], "forced failure")
        self.assertEqual(history[1]["status"], "succeeded")
        self.assertTrue((self.output / (second["exec_id"] + ".json")).is_file())
        failed = ledger.search_executions(self.db, tenant=TENANT, employee=EMPLOYEE,
                                          error_type="RuntimeError")
        self.assertEqual(failed[0]["exec_id"], first["exec_id"])
        self.assertNotEqual(history[0]["exec_id"], history[1]["exec_id"])


class QueueTests(Phase1A):
    def test_five_tasks_stay_within_concurrency_bound(self):
        for index in range(5):
            self.submit("wave-" + str(index))
        barrier = Barrier(5)

        def once(_index):
            with closing(sqlite3.connect(self.path, timeout=5)) as db:
                ledger.initialize(db)
                barrier.wait(5)
                return ledger.claim(db, tenant=TENANT, employee=EMPLOYEE, operation=OPERATION,
                                    now=1000, lease_seconds=30, max_leased=2)

        with ThreadPoolExecutor(max_workers=5) as pool:
            leases = [item for item in pool.map(once, range(5)) if item]
        self.assertEqual(len(leases), 2)
        self.assertEqual(len({item.task_id for item in leases}), 2)
        with closing(sqlite3.connect(self.path)) as db:
            ledger.initialize(db)
            finished = set()
            for lease in leases:
                self.succeed(db, lease, 1001)
                finished.add(lease.task_id)
            while len(finished) < 5:
                batch = []
                for _ in range(2):
                    lease = ledger.claim(db, tenant=TENANT, employee=EMPLOYEE, operation=OPERATION,
                                         now=1002, lease_seconds=30, max_leased=2)
                    if lease is None:
                        break
                    batch.append(lease)
                self.assertGreater(len(batch), 0)
                self.assertLessEqual(len(batch), 2)
                for lease in batch:
                    self.succeed(db, lease, 1002)
                    finished.add(lease.task_id)
            self.assertEqual(len(finished), 5)
            rows = ledger.search_executions(db, tenant=TENANT, employee=EMPLOYEE, status="succeeded", limit=10)
            self.assertEqual(len(rows), 5)

    def test_restart_recovers_queued_work_after_mid_lease_kill(self):
        now = 5000
        for index in range(3):
            self.submit("recover-" + str(index), now=now)
        lease = self.claim(now=now, lease_seconds=1)
        killed = lease.task_id
        exec_id = ledger.open_execution(self.db, lease, now)
        self.assertEqual(ledger.queue_depth(self.db, tenant=TENANT, employee=EMPLOYEE), 3)
        self.db.close()
        later = now + 1 + 30
        with closing(sqlite3.connect(self.path)) as restarted:
            ledger.initialize(restarted)
            self.assertEqual(ledger.recover_expired_executions(
                restarted, tenant=TENANT, employee=EMPLOYEE, now=later), 1)
            failed = ledger.get_execution(restarted, tenant=TENANT, exec_id=exec_id)
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["error_type"], "LeaseExpired")
            self.assertEqual(failed["attempt"], 1)
            done = []
            for _ in range(4):
                nxt = ledger.claim(restarted, tenant=TENANT, employee=EMPLOYEE, operation=OPERATION,
                                   now=later, lease_seconds=30)
                if nxt is None:
                    break
                self.succeed(restarted, nxt, later)
                done.append(nxt)
            self.assertEqual(len(done), 3)
            self.assertIn(killed, [item.task_id for item in done])
            history = ledger.execution_history(restarted, tenant=TENANT, employee=EMPLOYEE,
                                               operation=OPERATION, task_id=killed)
            self.assertEqual([(row["attempt"], row["status"]) for row in history],
                             [(1, "failed"), (2, "succeeded")])
            others = [item for item in done if item.task_id != killed]
            self.assertTrue(all(item.attempt == 1 for item in others))

    def test_worker_startup_records_expired_lease(self):
        self.submit("startup-job", now=100, deadline=9_000_000_000)
        lease = self.claim(now=100, lease_seconds=30)
        exec_id = ledger.open_execution(self.db, lease, 100)
        with patch.object(worker, "ROOT", self.root):
            with self.assertRaises(SystemExit):
                worker.main()
        with closing(sqlite3.connect(self.path)) as db:
            ledger.initialize(db)
            row = ledger.get_execution(db, tenant=TENANT, exec_id=exec_id)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error_type"], "LeaseExpired")


class SchedulerTests(Phase1A):
    def test_heartbeat_slots_write_three_execution_records(self):
        timer = Path(__file__).resolve().parents[1] / "systemd" / "commandos-heartbeat.timer"
        service = Path(__file__).resolve().parents[1] / "systemd" / "commandos-heartbeat.service"
        self.assertIn("OnCalendar=*:0/5", timer.read_text(encoding="utf-8"))
        self.assertIn("nexus_heartbeat.py", service.read_text(encoding="utf-8"))
        start = 1_800_000_000
        ids = []
        for step in range(3):
            result = hb.run_heartbeat(self.db, start + step * hb.INTERVAL, self.output, self.root,
                                      system_runner=lambda unit: "active")
            self.assertEqual(result["status"], "succeeded")
            ids.append(result["exec_id"])
        duplicate = hb.run_heartbeat(self.db, start + 10, self.output, self.root,
                                     system_runner=lambda unit: "active")
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["exec_id"], ids[0])
        rows = ledger.search_executions(self.db, tenant=TENANT, employee=EMPLOYEE,
                                        operation=hb.HEARTBEAT, status="succeeded", limit=10)
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(set(ids)), 3)
        payload = json.loads((self.output / (ids[0] + ".json")).read_text(encoding="utf-8"))
        self.assertEqual(payload["report"]["spend_usd"], 0)
        self.assertGreater(payload["probe"]["memory_available_bytes"], 0)
        self.assertGreater(payload["report"]["disk_free_bytes"], 0)
        self.assertIn("queue_depth", payload["report"])

    def test_resource_report_includes_capacity_queue_and_zero_spend(self):
        self.submit("depth-check")
        report = hb.resource_report(self.db, tenant=TENANT, employee=EMPLOYEE, root=self.root,
                                    runner=lambda unit: "active")
        self.assertGreater(report["cpu_count"], 0)
        self.assertGreater(report["ram_available_bytes"], 0)
        self.assertGreater(report["disk_free_bytes"], 0)
        self.assertGreater(report["uptime_seconds"], 0)
        self.assertGreaterEqual(report["queue_depth"], 1)
        self.assertEqual(report["spend_usd"], 0)
        reply = worker.public_reply("healthcheck", "passed", report)
        for label in ("CPU:", "RAM_total_bytes:", "RAM_available_bytes:", "Disk_free_bytes:",
                      "Uptime_seconds:", "OS:", "Systemd:", "Revision: " + "a" * 40, "Spend_usd: 0"):
            self.assertIn(label, reply)
        self.assertNotIn("token", reply.lower())


class AdapterTests(Phase1A):
    def test_new_adapter_file_runs_without_editing_dispatcher(self):
        directory = self.root / "adapters"
        directory.mkdir()
        (directory / "phase1_echo.py").write_text(
            "def describe():\n"
            "    return {'name': 'phase1_echo'}\n"
            "def run(params):\n"
            "    return {'echo': params['value']}\n",
            encoding="utf-8",
        )
        names = dispatch.names_from_text("phase1_echo\n# local registration\n")
        loaded = dispatch.load(directory, names)
        self.assertEqual(dispatch.run(loaded, "phase1_echo", {"value": "phase1"}), {"echo": "phase1"})
        self.assertNotIn("phase1_echo", Path(dispatch.__file__).read_text(encoding="utf-8"))
        sample = dispatch.load(Path(dispatch.__file__).resolve().parent, dispatch.default_names())
        probed = dispatch.run(sample, "adapter_resource_probe", {})
        self.assertGreater(probed["memory_available_bytes"], 0)
        self.assertGreater(probed["disk_free_bytes"], 0)
        self.assertEqual(probed["label"], "nexus")


class DeployTests(Phase1A):
    def _repo(self):
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.check_call(["git", "-C", str(repo), "init", "-q"])
        subprocess.check_call(["git", "-C", str(repo), "config", "user.email", "fixture@example.invalid"])
        subprocess.check_call(["git", "-C", str(repo), "config", "user.name", "Fixture"])
        readme = repo / "README"
        readme.write_text("previous\n", encoding="utf-8")
        subprocess.check_call(["git", "-C", str(repo), "add", "README"])
        subprocess.check_call(["git", "-C", str(repo), "commit", "-qm", "previous"])
        subprocess.check_call(["git", "-C", str(repo), "tag", "phase1a-prev"])
        previous = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        readme.write_text("candidate\n", encoding="utf-8")
        subprocess.check_call(["git", "-C", str(repo), "add", "README"])
        subprocess.check_call(["git", "-C", str(repo), "commit", "-qm", "candidate"])
        subprocess.check_call(["git", "-C", str(repo), "tag", "phase1a"])
        target = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        return repo, previous, target

    def test_dry_run_plans_rollback_without_writing_release_state(self):
        repo, previous, target = self._repo()
        marker = self.root / "runtime" / "installed-commit"
        marker.write_text(previous + "\n", encoding="utf-8")
        plan = deploy.dry_run(repo, self.root, tag="phase1a", previous_tag="phase1a-prev")
        self.assertEqual(plan["mode"], "dry-run")
        self.assertEqual(plan["target"], target)
        self.assertEqual(plan["previous"], previous)
        self.assertEqual(plan["if_verify_passes"]["action"], "keep")
        self.assertEqual(plan["if_verify_passes"]["revision"], target)
        self.assertEqual(plan["if_verify_fails"]["action"], "rollback")
        self.assertEqual(plan["if_verify_fails"]["revision"], previous)
        self.assertFalse(plan["desired_commit_written"])
        self.assertFalse(plan["systemd_called"])
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), previous)
        self.assertFalse((self.root / "release-controller" / "desired-commit").exists())
        script = Path(deploy.__file__).resolve()
        proc = subprocess.run([sys.executable, str(script), "--repo", str(repo), "--root", str(self.root),
                               "--tag", "phase1a", "--previous-tag", "phase1a-prev", "--dry-run"],
                              check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(proc.stdout)["target"], target)
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), previous)

    def test_staging_verify_failure_restores_previous_revision(self):
        _repo, previous, target = self._repo()
        marker = self.root / "runtime" / "installed-commit"
        marker.write_text(previous + "\n", encoding="utf-8")
        failed = deploy.apply_staging(self.root, target, previous, lambda: False)
        self.assertEqual(failed["action"], "rollback")
        self.assertEqual(failed["revision"], previous)
        self.assertEqual(failed["failed"], target)
        self.assertFalse(failed["desired_commit_written"])
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), previous)
        marker.write_text(previous + "\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            deploy.apply_staging(self.root, target, previous, lambda: (_ for _ in ()).throw(RuntimeError("verify failed")))
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), previous)
        kept = deploy.apply_staging(self.root, target, previous, lambda: True)
        self.assertEqual(kept["action"], "keep")
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), target)
        self.assertFalse((self.root / "release-controller" / "desired-commit").exists())
        marker.write_text(previous + "\n", encoding="utf-8")
        (self.root / "release-controller").mkdir()
        with self.assertRaises(RuntimeError):
            deploy.apply_staging(self.root, target, previous, lambda: True)
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), previous)


if __name__ == "__main__":
    unittest.main()
