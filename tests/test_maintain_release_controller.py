from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import maintain_release_controller as m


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
        self.assertEqual(self.maintain()["status"], "already-installed")
        for name in m.MODULES:
            self.assertEqual((Path(result["backup"]) / name).read_text(), "VALUE = 'old'\n")
        reverted = m.maintain(self.root, self.repo, self.candidate, self.previous, self.units)
        self.assertEqual(reverted["status"], "updated")
        self.installed("old")

    def test_failed_service_restores_predecessor_and_restarts_timer(self):
        def systemctl(*args):
            if args == ("start", m.SERVICE):
                raise RuntimeError("Service failed")

        self.ctl.side_effect = systemctl
        with self.assertRaisesRegex(RuntimeError, "Service failed"):
            self.maintain()
        self.installed("old")
        self.ctl.assert_called_with("start", m.TIMER)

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
        self.ctl.assert_called_with("start", m.TIMER)
