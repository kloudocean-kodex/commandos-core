import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import reconcile_release as m


class ReleaseCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.root / "runtime").mkdir()
        self.old, self.new = "a" * 40, "b" * 40
        self.marker = self.root / "runtime" / "installed-commit"
        self.marker.write_text(self.old)
        self.g = patch.object(m, "git", side_effect=[self.new.encode(), b""]).start()
        self.addCleanup(patch.stopall)
        self.s = patch.object(m, "stage").start()
        self.v = patch.object(m, "validate").start()
        self.c = patch.object(m, "ctl").start()
        self.p = patch.object(m, "probe").start()
        def activate(root, commit, *, verify_rollback=False):
            self.marker.write_text(commit)
            return {"installed": commit}
        self.a = patch.object(m, "activate", side_effect=activate).start()

    def test_stage_and_activate(self):
        self.assertEqual(m.reconcile(self.repo, self.root, self.new)["status"], "activated")
        self.s.assert_called_once()
        self.v.assert_called_once()
        self.a.assert_called_once()

    def test_already_installed(self):
        self.marker.write_text(self.new)
        self.assertEqual(m.reconcile(self.repo, self.root, self.new)["status"], "already-installed-verified")
        self.s.assert_not_called()
        self.a.assert_not_called()
        self.p.assert_called_once()

    def test_existing_candidate(self):
        (self.root / "releases" / self.new).mkdir(parents=True)
        m.reconcile(self.repo, self.root, self.new)
        self.s.assert_not_called()
        self.v.assert_called_once()

    def test_wrong_checkout(self):
        self.g.side_effect = [self.old.encode()]
        with self.assertRaises(ValueError):
            m.reconcile(self.repo, self.root, self.new)
        self.a.assert_not_called()

    def test_dirty_checkout(self):
        self.g.side_effect = [self.new.encode(), b" M file"]
        with self.assertRaises(ValueError):
            m.reconcile(self.repo, self.root, self.new)
        self.a.assert_not_called()

    def test_failed_validation(self):
        self.v.side_effect = ValueError("bad manifest")
        with self.assertRaises(ValueError):
            m.reconcile(self.repo, self.root, self.new)
        self.a.assert_not_called()

    def test_failed_activation(self):
        self.a.side_effect = RuntimeError("failed probe")
        with self.assertRaises(RuntimeError):
            m.reconcile(self.repo, self.root, self.new)
        self.assertEqual(self.marker.read_text(), self.old)

    def test_symbolic_commit(self):
        with self.assertRaises(ValueError):
            m.reconcile(self.repo, self.root, "main")
        self.g.assert_not_called()
