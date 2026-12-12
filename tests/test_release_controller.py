import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release_controller as m


@unittest.skipUnless(sys.platform == "linux", "release controller uses Linux advisory locks")
class PersistentControllerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.control = self.root / "release-controller"
        self.control.mkdir()
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.old, self.new = "a" * 40, "b" * 40
        (self.runtime / "installed-commit").write_text(self.old)
        self.desired = self.control / "desired-commit"
        self.state = self.control / "state.json"
        self.ctl = patch.object(m, "ctl").start()
        self.probe = patch.object(m, "probe").start()
        self.checkout = patch.object(m, "checkout").start()
        self.reconcile = patch.object(m, "reconcile").start()
        self.addCleanup(patch.stopall)

    def test_idle(self):
        self.assertEqual(m.tick(self.root)["status"], "awaiting-owner-approved-revision")
        self.checkout.assert_not_called()

    def test_reject_moving_ref(self):
        self.desired.write_text("main")
        with self.assertRaises(ValueError):
            m.tick(self.root)
        self.checkout.assert_not_called()

    def test_same_revision(self):
        self.desired.write_text(self.old)
        self.assertEqual(m.tick(self.root)["status"], "already-installed")
        self.reconcile.assert_not_called()

    def test_activation_records_transaction(self):
        self.desired.write_text(self.new)
        def run(*args, **kwargs):
            self.assertEqual(json.loads(self.state.read_text())["status"], "pending")
            (self.runtime / "installed-commit").write_text(self.new)
        self.reconcile.side_effect = run
        self.assertEqual(m.tick(self.root)["status"], "activated")
        self.assertEqual(m.tick(self.root)["status"], "already-installed")
        self.reconcile.assert_called_once()

    def test_rollback_guard_binds_and_records_exact_transition(self):
        self.desired.write_text(self.new)
        request = self.control / "verify-rollback"
        request.write_text(f"{self.old} {'c' * 40}\n")
        request.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "bind the approved"):
            m.tick(self.root)
        self.reconcile.assert_not_called()

        request.write_text(f"{self.old} {self.new}\n")
        proof = {"revision": self.old, "worker_online": True, "runtime_hashes_match": True}
        self.reconcile.return_value = {"rollback": proof}
        self.assertEqual(m.tick(self.root)["rollback"], proof)
        self.assertEqual(json.loads(self.state.read_text())["rollback"], proof)
        self.assertFalse(request.exists())
        self.assertTrue(self.reconcile.call_args.kwargs["verify_rollback"])

    def test_failed_candidate_not_retried(self):
        self.desired.write_text(self.new)
        self.reconcile.side_effect = RuntimeError("candidate")
        with self.assertRaises(RuntimeError):
            m.tick(self.root)
        self.assertEqual(m.tick(self.root)["status"], "failed-recovered")
        self.reconcile.assert_called_once()

    def interrupted(self, candidate):
        backup = self.root / "runtime-backups" / self.old
        backup.parent.mkdir()
        self.runtime.rename(backup)
        if candidate:
            self.runtime.mkdir()
            (self.runtime / "installed-commit").write_text(self.new)
        m.record(self.state, {"status": "pending", "previous": self.old, "target": self.new})

    def test_interruption_between_renames(self):
        self.interrupted(False)
        self.assertEqual(m.tick(self.root)["status"], "failed-recovered")
        self.assertEqual(m.installed(self.root), self.old)

    def test_interruption_after_candidate_install(self):
        self.interrupted(True)
        self.assertEqual(m.tick(self.root)["status"], "failed-recovered")
        self.assertEqual(m.installed(self.root), self.old)
        self.assertTrue((self.root / "runtime-backups" / (self.new + ".interrupted")).is_dir())

    def test_missing_backup_fails_closed(self):
        self.interrupted(False)
        (self.root / "runtime-backups" / self.old / "installed-commit").unlink()
        with self.assertRaises((RuntimeError, FileNotFoundError)):
            m.tick(self.root)
        self.assertEqual(json.loads(self.state.read_text())["status"], "pending")

    def test_checkout_failure_does_not_touch_runtime(self):
        self.desired.write_text(self.new)
        self.checkout.side_effect = RuntimeError("fetch")
        with self.assertRaises(RuntimeError):
            m.tick(self.root)
        self.assertEqual(m.installed(self.root), self.old)
        self.assertFalse(self.state.exists())
