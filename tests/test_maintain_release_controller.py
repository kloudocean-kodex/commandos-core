from pathlib import Path
import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import maintain_release_controller as m


def _kill_after_exchange(root, repo, previous, candidate, units):
    exchange = m.exchange

    def terminate(first, second):
        exchange(first, second)
        os._exit(86)

    m.exchange = terminate
    m.maintain(root, repo, previous, candidate, units)


@unittest.skipUnless(sys.platform == "linux", "uses Linux atomic directory exchange")
class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        scripts = self.repo / "scripts"
        scripts.mkdir()
        systemd = self.repo / "systemd"
        systemd.mkdir()
        self.units = self.root / "systemd"
        self.units.mkdir()
        for unit in (m.TIMER, m.SERVICE):
            (systemd / unit).write_text("[Unit]\nDescription=A test unit\n")
            (self.units / unit).write_bytes((systemd / unit).read_bytes())
        for name in m.MODULES:
            (scripts / name).write_text("VALUE = 'old'\n")
        self.previous = self.commit("Previous")
        for name in m.MODULES:
            (scripts / name).write_text("VALUE = 'new'\n")
        self.candidate = self.commit("Candidate")

        self.bin = self.root / "release-controller/bin"
        self.bin.mkdir(parents=True)
        for name in m.MODULES:
            (self.bin / name).write_text("VALUE = 'old'\n")
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        (self.runtime / "installed-commit").write_text(self.previous)
        self.ctl = patch.object(m, "ctl").start()
        patch.object(m, "properties", side_effect=self.properties).start()
        self.addCleanup(patch.stopall)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def properties(self, unit, *names):
        values = {"FragmentPath": str(self.units / unit), "DropInPaths": "", "NeedDaemonReload": "no",
                  "ActiveState": "inactive", "Job": "", "Result": "success", "ExecMainStatus": "0"}
        return {name: values[name] for name in names}

    def maintain(self):
        return m.maintain(self.root, self.repo, self.previous, self.candidate, self.units)

    def installed(self, expected):
        for name in m.MODULES:
            self.assertEqual((self.bin / name).read_text(), f"VALUE = '{expected}'\n")
        self.assertEqual((self.runtime / "installed-commit").read_text(), self.previous)

    def test_switch_keeps_predecessor_and_can_be_reversed(self):
        result = self.maintain()
        self.assertEqual(result["status"], "updated")
        self.installed("new")
        self.ctl.assert_any_call("start", m.SERVICE)
        transaction = next((self.root / "release-controller").glob("maintenance-*.json"))
        saved = json.loads(transaction.read_text())
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["runtime"], self.previous)
        self.assertEqual(self.maintain()["status"], "already-installed")
        for name in m.MODULES:
            self.assertEqual((Path(result["backup"]) / name).read_text(), "VALUE = 'old'\n")
        reverted = m.maintain(self.root, self.repo, self.candidate, self.previous, self.units)
        self.assertEqual(reverted["status"], "updated")
        self.installed("old")

    def test_legacy_upgrade_installs_every_approval_dependency_and_can_reverse(self):
        from release_controller_attestation import APPROVAL_MODULES, inspect
        for name in APPROVAL_MODULES:
            (self.repo / "scripts" / name).write_text("APPROVAL = True\n")
        self.candidate = self.commit("Add opt-in approval dependencies")
        self.assertFalse(inspect(self.root, self.repo, self.candidate)["controller_matches_reference"])
        result = self.maintain()
        self.assertEqual(result["status"], "updated")
        for name in APPROVAL_MODULES:
            self.assertEqual((self.bin / name).read_text(), "APPROVAL = True\n")
            self.assertFalse((Path(result["backup"]) / name).exists())
        self.assertTrue(inspect(self.root, self.repo, self.candidate)["controller_matches_reference"])
        (self.bin / APPROVAL_MODULES[1]).unlink()
        self.assertFalse(inspect(self.root, self.repo, self.candidate)["controller_matches_reference"])
        (self.bin / APPROVAL_MODULES[1]).write_text("APPROVAL = True\n")
        self.assertEqual(m.maintain(self.root, self.repo, self.candidate, self.previous, self.units)["status"], "updated")
        self.installed("old")
        self.assertFalse(any((self.bin / name).exists() for name in APPROVAL_MODULES))

    def test_failed_service_restores_predecessor_and_restarts_timer(self):
        attempts = 0

        def systemctl(*args):
            nonlocal attempts
            if args == ("start", m.SERVICE):
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("Service failed")

        self.ctl.side_effect = systemctl
        with self.assertRaisesRegex(RuntimeError, "Service failed"):
            self.maintain()
        self.installed("old")
        self.ctl.assert_any_call("start", m.TIMER)
        self.ctl.assert_any_call("is-active", "--quiet", m.TIMER)

    def test_locked_release_writer_blocks_exchange_and_restores_timer(self):
        import fcntl
        path = self.root / ".release-coordinator.lock"
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                self.maintain()
        self.installed("old")
        self.ctl.assert_any_call("start", m.TIMER)
        self.ctl.assert_any_call("is-active", "--quiet", m.TIMER)

    def test_concurrent_maintenance_is_rejected_before_timer_changes(self):
        import fcntl
        path = self.root / ".release-maintenance.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                self.maintain()
        self.ctl.assert_not_called()
        self.installed("old")

    def test_hard_kill_after_exchange_recovers_previous_modules_and_timer(self):
        process = multiprocessing.get_context("fork").Process(
            target=_kill_after_exchange,
            args=(self.root, self.repo, self.previous, self.candidate, self.units))
        process.start()
        process.join(timeout=10)
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
            self.fail("Maintenance child did not reach the injected hard-kill point")
        self.assertEqual(process.exitcode, 86)
        pending = [json.loads(path.read_text()) for path in (self.root / "release-controller").glob("maintenance-*.json")]
        self.assertEqual([state["status"] for state in pending], ["pending"])

        result = m.recover_interrupted(self.root, self.repo, self.units)
        self.assertEqual(result["status"], "interrupted-maintenance-recovered")
        self.installed("old")
        self.assertEqual((self.runtime / "installed-commit").read_text(), self.previous)
        state = json.loads(next((self.root / "release-controller").glob("maintenance-*.json")).read_text())
        self.assertEqual(state["status"], "failed-recovered")
        self.ctl.assert_any_call("start", m.TIMER)

    def test_recovery_stops_timer_if_interrupted_before_original_stop(self):
        transaction = {
            "schema": 1,
            "status": "pending",
            "phase": "prepared",
            "previous": self.previous,
            "candidate": self.candidate,
            "runtime": self.previous,
            "backup": ".modules-interrupted/modules-previous",
            "timer_was_active": True,
        }
        record = self.root / "release-controller" / f"maintenance-{self.candidate}-interrupted.json"
        record.write_text(json.dumps(transaction))

        result = m.recover_interrupted(self.root, self.repo, self.units)

        self.assertEqual(result["status"], "interrupted-maintenance-recovered")
        calls = [call.args for call in self.ctl.call_args_list]
        self.assertLess(calls.index(("stop", m.TIMER)), calls.index(("start", m.TIMER)))
        self.installed("old")

    def test_interrupted_recovery_lock_conflict_does_not_stop_timer(self):
        transaction = {
            "schema": 1,
            "status": "pending",
            "phase": "prepared",
            "previous": self.previous,
            "candidate": self.candidate,
            "runtime": self.previous,
            "backup": ".modules-interrupted/modules-previous",
            "timer_was_active": True,
        }
        record = self.root / "release-controller" / f"maintenance-{self.candidate}-locked.json"
        record.write_text(json.dumps(transaction))
        lock_path = self.root / ".release-coordinator.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as lock:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                m.recover_interrupted(self.root, self.repo, self.units)
        self.ctl.assert_not_called()
        self.installed("old")

    def test_interrupted_recovery_race_restores_timer_after_release_service_finishes(self):
        transaction = {
            "schema": 1,
            "status": "pending",
            "phase": "prepared",
            "previous": self.previous,
            "candidate": self.candidate,
            "runtime": self.previous,
            "backup": ".modules-interrupted/modules-previous",
            "timer_was_active": True,
        }
        record = self.root / "release-controller" / f"maintenance-{self.candidate}-raced.json"
        record.write_text(json.dumps(transaction))
        active_states = iter(("inactive", "active", "active", "inactive"))
        base_properties = self.properties

        def raced_properties(unit, *names, timeout=15):
            result = base_properties(unit, *names)
            if unit == m.SERVICE and "ActiveState" in names:
                result["ActiveState"] = next(active_states)
            return result

        with patch.object(m, "properties", side_effect=raced_properties), patch.object(m.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "service started while recovery stopped its timer"):
                m.recover_interrupted(self.root, self.repo, self.units)
        calls = [call.args for call in self.ctl.call_args_list]
        self.assertLess(calls.index(("stop", m.TIMER)), calls.index(("start", m.TIMER)))
        self.assertIn(("is-active", "--quiet", m.TIMER), calls)
        self.assertNotIn(("start", m.SERVICE), calls)
        self.installed("old")

    def test_candidate_controller_race_keeps_timer_stopped_for_owner_recovery(self):
        transaction = {
            "schema": 1,
            "status": "pending",
            "phase": "exchanged",
            "previous": self.previous,
            "candidate": self.candidate,
            "runtime": self.previous,
            "backup": ".modules-interrupted/modules-previous",
            "timer_was_active": True,
        }
        record = self.root / "release-controller" / f"maintenance-{self.candidate}-after-exchange.json"
        record.write_text(json.dumps(transaction))
        backup = self.root / "release-controller/.modules-interrupted/modules-previous"
        backup.mkdir(parents=True)
        for name in m.MODULES:
            (self.bin / name).write_text("VALUE = 'new'\n")
            (backup / name).write_text("VALUE = 'old'\n")
        active_states = iter(("inactive", "active"))
        base_properties = self.properties

        def raced_properties(unit, *names, timeout=15):
            result = base_properties(unit, *names)
            if unit == m.SERVICE and "ActiveState" in names:
                result["ActiveState"] = next(active_states)
            return result

        with patch.object(m, "properties", side_effect=raced_properties):
            with self.assertRaisesRegex(RuntimeError, "release timer remains stopped.*owner recovery"):
                m.recover_interrupted(self.root, self.repo, self.units)
        self.assertTrue(m.module_directory_matches(self.bin, self.repo, self.candidate))
        calls = [call.args for call in self.ctl.call_args_list]
        self.assertIn(("stop", m.TIMER), calls)
        self.assertNotIn(("start", m.TIMER), calls)

    def test_pending_transaction_keeps_runtime_untouched(self):
        (self.bin.parent / "state.json").write_text('{"status":"pending"}')
        with self.assertRaisesRegex(RuntimeError, "requires reconciliation"):
            self.maintain()
        self.installed("old")
        self.assertNotIn(("stop", m.TIMER), [call.args for call in self.ctl.call_args_list])

    def test_modified_installed_unit_refused(self):
        (self.units / m.TIMER).write_text("[Timer]\n")
        with self.assertRaisesRegex(RuntimeError, "reviewed unit"):
            self.maintain()
        self.ctl.assert_not_called()
        self.installed("old")

    def test_existing_release_job_preserves_modules(self):
        def active_job(unit, *names):
            report = self.properties(unit, *names)
            if "Job" in report:
                report["Job"] = "7"
            return report

        with patch.object(m, "properties", side_effect=active_job):
            with self.assertRaisesRegex(RuntimeError, "work in progress"):
                self.maintain()
        self.installed("old")
        self.ctl.assert_any_call("start", m.TIMER)
        self.ctl.assert_any_call("is-active", "--quiet", m.TIMER)
