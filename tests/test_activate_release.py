import hashlib
import json
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import activate_release as a


class ActivationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.old, self.new = "a" * 40, "b" * 40
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        (self.runtime / "installed-commit").write_text(self.old)
        (self.runtime / "old.txt").write_text("known-good")
        self.candidate = self.root / "releases" / self.new
        self.candidate.mkdir(parents=True)
        hashes = {}
        for name in a.FILES:
            p = self.candidate / name
            p.parent.mkdir(exist_ok=True)
            raw = b"def run_demo(): return {}\n"
            p.write_bytes(raw)
            hashes[name] = hashlib.sha256(raw).hexdigest()
        (self.candidate / "manifest.json").write_text(json.dumps(dict(schema=1, commit=self.new, tests="passed", activated=False, files=hashes)))

    def test_success_preserves_old_runtime(self):
        with patch.object(a, "ctl"), patch.object(a, "probe"):
            result = a.activate(self.root, self.new)
        self.assertEqual(result["installed"], self.new)
        self.assertEqual((self.runtime / "installed-commit").read_text().strip(), self.new)
        self.assertEqual((Path(result["backup"]) / "old.txt").read_text(), "known-good")
        for name in ("archive_inventory.py", "archive_ingest.py", "archive_transfer.py"):
            self.assertEqual((self.runtime / name).read_bytes(), (self.candidate / "scripts" / name).read_bytes())

    def test_archive_import_failure_does_not_stop_worker(self):
        bad = self.candidate / "scripts/archive_ingest.py"
        raw = b"import missing_archive_dependency\n"
        bad.write_bytes(raw)
        manifest = self.candidate / "manifest.json"
        parsed = json.loads(manifest.read_text())
        parsed["files"]["scripts/archive_ingest.py"] = hashlib.sha256(raw).hexdigest()
        manifest.write_text(json.dumps(parsed))
        with patch.object(a, "ctl") as ctl:
            with self.assertRaises(subprocess.CalledProcessError):
                a.activate(self.root, self.new)
        ctl.assert_called_once_with("is-active", a.TIMER)
        self.assertEqual((self.runtime / "installed-commit").read_text(), self.old)

    def test_failed_probe_restores_runtime(self):
        with patch.object(a, "ctl") as ctl, patch.object(a, "probe", side_effect=RuntimeError("probe")):
            with self.assertRaises(RuntimeError):
                a.activate(self.root, self.new)
        self.assertEqual((self.runtime / "old.txt").read_text(), "known-good")
        self.assertTrue((self.root / "runtime-backups" / (self.new + ".failed")).exists())
        self.assertEqual(ctl.call_args.args, ("start", a.TIMER))

    def test_real_swap_sequence_for_opt_in_verified_rollback(self):
        revisions = []
        unit_states = []

        def probe(_):
            revisions.append((self.runtime / "installed-commit").read_text().strip())
            unit_states.append(a.heartbeat_files(a.unit_directory(self.root)))

        with patch.object(a, "ctl") as ctl, patch.object(a, "probe", side_effect=probe):
            result = a.activate(self.root, self.new, verify_rollback=True)
        self.assertEqual(revisions, [self.new, self.old, self.new])
        self.assertEqual(unit_states, [{}, {}, {}])
        self.assertEqual(result["rollback"]["revision"], self.old)
        self.assertTrue(result["rollback"]["runtime_hashes_match"])
        self.assertTrue(result["rollback"]["heartbeat_units_restored"])
        self.assertEqual(a.heartbeat_files(a.unit_directory(self.root)),
                         a.heartbeat_files(self.runtime / "systemd"))
        commands = [entry.args for entry in ctl.call_args_list]
        self.assertEqual(commands.count(("enable", "--now", a.HEARTBEAT_TIMER)), 1)
        self.assertNotIn(("start", a.HEARTBEAT_SERVICE), commands)

    def test_heartbeat_start_failure_restores_previous_runtime_and_units(self):
        def ctl(*args):
            if args == ("enable", "--now", a.HEARTBEAT_TIMER):
                raise RuntimeError("heartbeat start")

        with patch.object(a, "ctl", side_effect=ctl), patch.object(a, "probe"):
            with self.assertRaisesRegex(RuntimeError, "heartbeat start"):
                a.activate(self.root, self.new)
        self.assertEqual((self.runtime / "installed-commit").read_text(), self.old)
        self.assertEqual(a.heartbeat_files(a.unit_directory(self.root)), {})

    def test_tamper_rejected_before_service_changes(self):
        (self.candidate / "scripts/nexus_worker.py").write_text("changed")
        with patch.object(a, "ctl") as ctl:
            with self.assertRaises(ValueError):
                a.activate(self.root, self.new)
            ctl.assert_not_called()

    def test_nonpinned_commit_rejected(self):
        with self.assertRaises(ValueError):
            a.activate(self.root, "main")

    def test_inactive_timer_does_not_swap(self):
        with patch.object(a, "ctl", side_effect=RuntimeError("inactive")):
            with self.assertRaises(RuntimeError):
                a.activate(self.root, self.new)
        self.assertTrue((self.runtime / "old.txt").exists())
