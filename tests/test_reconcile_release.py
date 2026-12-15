import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import reconcile_release as m
_verify_candidate_sources = m.verify_candidate_sources


@unittest.skipUnless(sys.platform == "linux", "release coordination uses Linux advisory locks")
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
        self.v = patch.object(m, "validate").start()
        self.vs = patch.object(m, "verify_candidate_sources").start()
        self.c = patch.object(m, "ctl").start()
        self.p = patch.object(m, "probe").start()
        def activate(root, commit, *, verify_rollback=False):
            self.marker.write_text(commit)
            return {"installed": commit}
        self.a = patch.object(m, "activate", side_effect=activate).start()

    def test_missing_tested_artifact_fails_closed_without_rebuilding(self):
        with self.assertRaisesRegex(FileNotFoundError, "exact tested CI runtime artifact"):
            m.reconcile(self.repo, self.root, self.new)
        self.v.assert_not_called()
        self.a.assert_not_called()

    def test_already_installed(self):
        self.marker.write_text(self.new)
        self.assertEqual(m.reconcile(self.repo, self.root, self.new)["status"], "already-installed-verified")
        self.a.assert_not_called()
        self.p.assert_called_once()

    def test_existing_candidate(self):
        (self.root / "releases" / self.new).mkdir(parents=True)
        m.reconcile(self.repo, self.root, self.new)
        self.v.assert_called_once()

    def test_imported_package_is_bound_to_exact_commit_sources(self):
        candidate = self.root / "releases" / self.new
        contract = {
            "schema": 1,
            "runtime": ["scripts/nexus_worker.py"],
            "heartbeat_units": ["systemd/commandos-heartbeat.service", "systemd/commandos-heartbeat.timer"],
            "support": ["scripts/activate_release.py"],
            "tests": ["tests/test_fixture.py"],
            "smoke_imports": ["nexus_worker"],
        }
        expected = {"release-package.json": json.dumps(contract).encode(),
                    "scripts/nexus_worker.py": b"VALUE = 1\n",
                    "systemd/commandos-heartbeat.service": b"[Service]\n",
                    "systemd/commandos-heartbeat.timer": b"[Timer]\n",
                    "scripts/activate_release.py": b"VALUE = 2\n",
                    "tests/test_fixture.py": b"VALUE = 3\n"}
        for name, raw in expected.items():
            path = candidate / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        self.g.side_effect = lambda _repo, *args: expected[args[1].split(":", 1)[1]]
        _verify_candidate_sources(self.repo, candidate, self.new)
        (candidate / "scripts/nexus_worker.py").write_bytes(b"changed\n")
        with self.assertRaisesRegex(ValueError, "differs from the approved Git commit"):
            _verify_candidate_sources(self.repo, candidate, self.new)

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
        (self.root / "releases" / self.new).mkdir(parents=True)
        self.v.side_effect = ValueError("bad manifest")
        with self.assertRaises(ValueError):
            m.reconcile(self.repo, self.root, self.new)
        self.a.assert_not_called()

    def test_failed_activation(self):
        (self.root / "releases" / self.new).mkdir(parents=True)
        self.a.side_effect = RuntimeError("failed probe")
        with self.assertRaises(RuntimeError):
            m.reconcile(self.repo, self.root, self.new)
        self.assertEqual(self.marker.read_text(), self.old)

    def test_final_authorization_callback_reaches_activation(self):
        (self.root / "releases" / self.new).mkdir(parents=True)
        authorize = lambda: None
        self.a.side_effect = None
        self.a.return_value = {"installed": self.new}
        # Stop after inspecting the forwarded callback; no fake installation.
        self.a.side_effect = RuntimeError("isolated activation boundary")
        with self.assertRaisesRegex(RuntimeError, "activation boundary"):
            m.reconcile(self.repo, self.root, self.new, authorize=authorize)
        self.assertIs(self.a.call_args.kwargs["authorize"], authorize)

    def test_symbolic_commit(self):
        with self.assertRaises(ValueError):
            m.reconcile(self.repo, self.root, "main")
        self.g.assert_not_called()
