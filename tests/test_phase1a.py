"""Phase 1A acceptance suite.

Run with unittest. These tests do not make any Layer 1 item PASS on
Nexus; that requires the same checks on the Nexus host.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier, Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import adapter_dispatch as dispatch
import deploy_verify_rollback as deploy
import nexus_heartbeat as hb
import private_task_ledger as ledger
if sys.platform.startswith("linux"):
    import nexus_worker as worker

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
        ledger.close_execution(db, lease, exec_id, now, status="succeeded", result=rel, result_sha256="d" * 64)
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
        ledger.close_execution(self.db, lease, exec_id, 1001, status="succeeded", result=rel, result_sha256="d" * 64)
        updated = ledger.get_execution(self.db, tenant=TENANT, exec_id=exec_id)
        self.assertEqual(updated["status"], "succeeded")
        self.assertEqual(updated["ended_at"], 1001)
        self.assertEqual(updated["result"], rel)
        self.assertIsNone(updated["error_type"])
        self.assertEqual(ledger.task_state(
            self.db, tenant=TENANT, employee=EMPLOYEE, operation=OPERATION, task_id=task_id,
        ), "completed")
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
                raise hb.RetryableProbe("private exception text must stay out of the receipt")
            return {"ok": True}

        deadline = 20_000
        common = dict(tenant=TENANT, employee=EMPLOYEE, operation="nexus.retry",
                      idempotency_key="retry-job", params={"label": "retry"}, deadline=deadline,
                      invoke=invoke, output_dir=self.output, max_attempts=5)
        first_times = iter((1000, 1005))
        first = hb.run_named(self.db, now=1000, clock=lambda: next(first_times), **common)
        self.assertEqual(first["status"], "queued")
        self.assertEqual(first["attempt"], 1)
        self.assertEqual(first["error_type"], "RetryableProbe")
        waiting = hb.run_named(self.db, now=1034, clock=lambda: 1034, **common)
        self.assertEqual(waiting["status"], "waiting")
        second_times = iter((1035, 1037))
        second = hb.run_named(self.db, now=1035, clock=lambda: next(second_times), **common)
        self.assertEqual(second["status"], "succeeded")
        self.assertEqual(second["attempt"], 2)
        history = ledger.execution_history(self.db, tenant=TENANT, employee=EMPLOYEE,
                                           operation="nexus.retry", task_id=first["task_id"])
        self.assertEqual([row["attempt"] for row in history], [1, 2])
        self.assertEqual(history[0]["status"], "failed")
        self.assertEqual(history[0]["error_detail"], "Local operation failed")
        self.assertEqual(history[0]["ended_at"], 1005)
        self.assertEqual(history[1]["ended_at"], 1037)
        self.assertEqual(history[1]["status"], "succeeded")
        self.assertTrue((self.output / (second["exec_id"] + ".json")).is_file())
        failed = ledger.search_executions(self.db, tenant=TENANT, employee=EMPLOYEE,
                                           error_type="RetryableProbe")
        self.assertEqual(failed[0]["exec_id"], first["exec_id"])
        self.assertNotEqual(history[0]["exec_id"], history[1]["exec_id"])

    def test_open_and_terminal_execution_are_fenced_by_the_authoritative_lease(self):
        self.submit("fence")
        lease = self.claim()
        with self.assertRaises(ledger.TaskConflict):
            ledger.open_execution(self.db, lease, 999)
        exec_id = ledger.open_execution(self.db, lease, 1000)
        with self.assertRaises(ledger.TaskConflict):
            ledger.open_execution(self.db, lease, 1001)
        with self.assertRaises(ledger.TaskConflict):
            ledger.complete(self.db, lease, "d" * 64, 1001)
        for holder, when in ((replace(lease, token="x" * 32), 1001), (lease, 1030)):
            with self.subTest(when=when), self.assertRaises(ledger.TaskConflict):
                ledger.close_execution(
                    self.db, holder, exec_id, when, status="succeeded",
                    result=f"outputs/{exec_id}.json", result_sha256="d" * 64,
                )
        self.assertIsNone(self.claim(now=1030))
        self.assertEqual(ledger.get_execution(self.db, tenant=TENANT, exec_id=exec_id)["error_type"], "LeaseExpired")
        self.assertEqual(self.claim(now=1060).attempt, 2)

    def test_expired_work_sweeps_even_when_a_different_task_is_requested(self):
        expired = self.submit("expired", now=1000, deadline=1040)
        old = self.claim(task_id=expired, lease_seconds=10)
        exec_id = ledger.open_execution(self.db, old, 1000)
        current = self.submit("current", now=1040)
        fresh = self.claim(now=1040, task_id=current, max_leased=1)
        self.assertEqual(fresh.task_id, current)
        self.assertEqual(ledger.task_state(
            self.db, tenant=TENANT, employee=EMPLOYEE, operation=OPERATION, task_id=expired,
        ), "failed")
        self.assertEqual(ledger.get_execution(self.db, tenant=TENANT, exec_id=exec_id)["status"], "failed")

    def test_duplicate_success_requires_bound_output_bytes(self):
        invokes = []

        def invoke(_params):
            invokes.append(True)
            return {"ok": True}

        spec = dict(tenant=TENANT, employee=EMPLOYEE, operation=OPERATION, idempotency_key="missing-evidence",
                    params={}, now=1000, deadline=2000, invoke=invoke, output_dir=self.output, clock=lambda: 1000)
        first = hb.run_named(self.db, **spec)
        self.assertEqual(first["status"], "succeeded")
        self.assertTrue(hb.run_named(self.db, **spec)["duplicate"])
        (self.output / (first["exec_id"] + ".json")).write_text('{"ok":false}\n', encoding="utf-8")
        self.assertEqual(hb.run_named(self.db, **spec)["status"], "evidence_missing")
        self.assertEqual(invokes, [True])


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

    @unittest.skipUnless(sys.platform.startswith("linux"), "Requires the Linux worker")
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
    @unittest.skipUnless(sys.platform.startswith("linux"), "Requires Linux host metrics")
    def test_heartbeat_slots_write_three_execution_records(self):
        timer = Path(__file__).resolve().parents[1] / "systemd" / "commandos-heartbeat.timer"
        service = Path(__file__).resolve().parents[1] / "systemd" / "commandos-heartbeat.service"
        self.assertIn("OnCalendar=*:0/5", timer.read_text(encoding="utf-8"))
        self.assertIn("nexus_heartbeat.py", service.read_text(encoding="utf-8"))
        start = 1_800_000_000
        ids = []
        for step in range(3):
            now = start + step * hb.INTERVAL
            result = hb.run_heartbeat(self.db, now, self.output, self.root,
                                      system_runner=lambda unit: "active", clock=lambda: now)
            self.assertEqual(result["status"], "succeeded")
            ids.append(result["exec_id"])
        duplicate = hb.run_heartbeat(self.db, start + 10, self.output, self.root,
                                     system_runner=lambda unit: "active", clock=lambda: start + 10)
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["exec_id"], ids[0])
        rows = ledger.search_executions(self.db, tenant=TENANT, employee=EMPLOYEE,
                                        operation=hb.HEARTBEAT, status="succeeded", limit=10)
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(set(ids)), 3)
        payload = json.loads((self.output / (ids[0] + ".json")).read_text(encoding="utf-8"))
        self.assertIsNone(payload["report"].get("spend_usd"))
        self.assertGreater(payload["probe"]["memory_available_bytes"], 0)
        self.assertGreater(payload["report"]["disk_free_bytes"], 0)
        self.assertIn("queue_depth", payload["report"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Requires Linux host metrics")
    def test_resource_report_includes_capacity_queue_and_unknown_spend(self):
        self.submit("depth-check")
        report = hb.resource_report(self.db, tenant=TENANT, employee=EMPLOYEE, root=self.root,
                                    runner=lambda unit: "active")
        self.assertGreater(report["cpu_count"], 0)
        self.assertGreater(report["ram_available_bytes"], 0)
        self.assertGreater(report["disk_free_bytes"], 0)
        self.assertGreater(report["uptime_seconds"], 0)
        self.assertGreaterEqual(report["queue_depth"], 1)
        self.assertIsNone(report.get("spend_usd"))
        reply = worker.public_reply("healthcheck", "passed", report)
        for label in ("CPU:", "RAM_total_bytes:", "RAM_available_bytes:", "Disk_free_bytes:",
                      "Uptime_seconds:", "OS:", "Systemd:", "Revision: " + "a" * 40, "Spend_usd: unknown"):
            self.assertIn(label, reply)
        self.assertNotIn("token", reply.lower())

    def test_retry_uses_same_slot_and_later_ticks_retire_expired_slots(self):
        start = 1_800_000_000
        with patch.object(hb, "resource_report", return_value={"queue_depth": 1}):
            adapter = SimpleNamespace(run=lambda _: {"cpu_count": 1})
            adapters = {"adapter_resource_probe": adapter}
            with patch.object(adapter, "run", side_effect=hb.RetryableProbe("fixture")):
                first = hb.run_heartbeat(self.db, start, self.output, self.root, adapters, clock=lambda: start)
                self.assertEqual(first["status"], "queued")
                self.assertEqual(
                    hb.run_heartbeat(self.db, start + 29, self.output, self.root, adapters,
                                     clock=lambda: start + 29)["status"], "waiting",
                )
            resumed = hb.run_heartbeat(self.db, start + 30, self.output, self.root, adapters,
                                       clock=lambda: start + 30)
            self.assertEqual((resumed["task_id"], resumed["attempt"]), (first["task_id"], 2))
            following = start + hb.INTERVAL
            with patch.object(adapter, "run", side_effect=hb.RetryableProbe("fixture")):
                old = hb.run_heartbeat(self.db, following, self.output, self.root, adapters,
                                       clock=lambda: following)
            self.assertEqual(old["status"], "queued")
            latest = following + hb.INTERVAL
            self.assertEqual(
                hb.run_heartbeat(self.db, latest, self.output, self.root, adapters,
                                 clock=lambda: latest)["status"], "succeeded",
            )
            self.assertEqual(ledger.task_state(
                self.db, tenant=TENANT, employee=EMPLOYEE, operation=hb.HEARTBEAT, task_id=old["task_id"],
            ), "failed")
            self.assertEqual(ledger.queue_depth(self.db, tenant=TENANT, employee=EMPLOYEE), 0)

    def test_owner_probe_retry_and_restart_only_use_bound_safe_input(self):
        adapters = {"adapter_resource_probe": SimpleNamespace(run=lambda params: {"label": params["label"]})}
        retry = hb.submit_probe(self.db, key="retry-a", mode="retry-proof", now=1000, deadline=2000)
        recovery = hb.submit_probe(self.db, key="restart-b", mode="recovery-proof", now=1001, deadline=2000)
        first = hb.work_probe(self.db, now=1001, output_dir=self.output, clock=lambda: 1001, adapters=adapters)
        self.assertEqual((first["task_id"], first["status"]), (retry, "queued"))

        def interrupt(_sleep):
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            hb.work_probe(self.db, now=1002, output_dir=self.output, clock=lambda: 1002,
                          wait=interrupt, adapters=adapters)
        self.db.close()
        with closing(sqlite3.connect(self.path)) as db:
            ledger.initialize(db)
            for when, expected in ((1031, retry), (1047, recovery)):
                result = hb.work_probe(db, now=when, output_dir=self.output, clock=lambda: when,
                                       wait=lambda _: None, adapters=adapters)
                self.assertEqual((result["task_id"], result["status"], result["attempt"]), (expected, "succeeded", 2))
            history = ledger.execution_history(
                db, tenant=TENANT, employee=hb.PROBE_EMPLOYEE, operation=hb.PROBE, task_id=recovery,
            )
            self.assertEqual([row["status"] for row in history], ["failed", "succeeded"])
            self.assertEqual(history[0]["error_type"], "LeaseExpired")
            self.assertEqual(hb.work_probe(db, now=1050, output_dir=self.output)["status"], "idle")

    @unittest.skipUnless(os.name == "posix", "Requires POSIX process locks")
    def test_automatic_probe_workers_drain_five_jobs_under_real_parallel_bound(self):
        workers_ready = Barrier(2)
        guard = Lock()
        live = {"running": 0, "peak": 0, "total": 0}
        for number in range(5):
            hb.submit_probe(self.db, key=f"normal-{number}", mode="normal", now=1000, deadline=2000)

        def measured_probe(_adapters, name, params):
            self.assertEqual((name, params), ("adapter_resource_probe", {"label": "owner-probe"}))
            with guard:
                live["running"] += 1
                live["total"] += 1
                live["peak"] = max(live["peak"], live["running"])
                first_two = live["total"] <= 2
            try:
                if first_two:
                    workers_ready.wait(timeout=8)
                return {"cpu_count": 1}
            finally:
                with guard:
                    live["running"] -= 1

        provider = "nexus-timer-probe." + "a" * 32
        with patch.object(hb, "utc_now", return_value=1000), patch.object(hb.dispatch, "run", measured_probe):
            result = hb.drain_probes(self.path, self.state, self.output, provider)
        self.assertEqual(result, {"succeeded": 5})
        self.assertEqual(live, {"running": 0, "peak": 2, "total": 5})
        rows = self.db.execute("SELECT DISTINCT execution_provider FROM private_task_attempts").fetchall()
        self.assertEqual(rows, [(provider,)])

    def test_systemd_execution_identity_has_distinct_manual_values(self):
        with patch.dict(os.environ, {"INVOCATION_ID": "a" * 32}):
            self.assertEqual(hb.systemd_provider("probe"), "nexus-timer-probe." + "a" * 32)
        with patch.dict(os.environ, {"INVOCATION_ID": "unavailable"}):
            self.assertEqual(hb.systemd_provider("probe"), "nexus-default-probe")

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
        if sys.platform.startswith("linux"):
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
