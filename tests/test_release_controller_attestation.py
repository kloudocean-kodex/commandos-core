import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release_controller_attestation as m


class AttestationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "release-controller" / "bin"
        self.bin.mkdir(parents=True)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.rev = "a" * 40
        (self.runtime / "installed-commit").write_text("b" * 40 + "\n")
        for name in m.MODULES:
            (self.bin / name).write_bytes(name.encode())

        def fake_git(repo, *args):
            if args[0] == "rev-parse":
                return self.rev.encode() + b"\n"
            if args[0] == "ls-tree":
                if args[-1] == "scripts/release_approval_intake.py":
                    return b""
                return b"100644 blob x\tscripts/file"
            if args[0] == "show":
                return args[1].rsplit("/", 1)[-1].encode()
            raise AssertionError(args)

        self.git = patch.object(m, "git_read", side_effect=fake_git).start()
        self.addCleanup(patch.stopall)

    def inspect(self):
        return m.inspect(self.root, self.root, self.rev)

    def test_exact_match_and_runtime_distinction(self):
        result = self.inspect()
        self.assertTrue(result["controller_matches_reference"])
        self.assertEqual(result["runtime_marker"], "b" * 40)
        self.assertEqual(result["reference_commit"], self.rev)
        self.assertEqual(result["desired_revision_state"], "absent")

    def test_mixed_and_missing_controller(self):
        (self.bin / m.MODULES[0]).write_text("older")
        (self.bin / m.MODULES[1]).unlink()
        result = self.inspect()
        self.assertFalse(result["controller_matches_reference"])
        self.assertEqual(result["controller_files"][m.MODULES[0]], "mismatch")
        self.assertEqual(result["controller_files"][m.MODULES[1]], "missing")

    def test_symlink_rejected(self):
        p = self.bin / m.MODULES[0]
        p.unlink()
        p.symlink_to(self.bin / m.MODULES[1])
        self.assertEqual(self.inspect()["controller_files"][m.MODULES[0]], "unreadable-or-unsafe")

    def test_pending_approval_is_not_authorization(self):
        control = self.bin.parent
        (control / "state.json").write_text(json.dumps({"status": "pending", "private": "not exported"}))
        (control / "desired-commit").write_text("c" * 40)
        result = self.inspect()
        self.assertEqual(result["controller_transaction_state"], "pending")
        self.assertEqual(result["desired_revision_state"], "different-revision")
        self.assertNotIn("not exported", json.dumps(result))

    def test_invalid_runtime_and_moving_ref(self):
        (self.runtime / "installed-commit").write_text("main")
        self.assertIsNone(self.inspect()["runtime_marker"])
        with self.assertRaises(ValueError):
            m.inspect(self.root, self.root, "main")

    def test_oversized_file(self):
        (self.bin / m.MODULES[0]).write_bytes(b"x" * (m.MAX_BYTES + 1))
        self.assertFalse(self.inspect()["controller_matches_reference"])
