import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import stage_release as s


class StageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.releases = self.root / "releases"
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        for name in s.FILES:
            p = self.repo / name
            p.parent.mkdir(exist_ok=True)
            p.write_text("# fixture\n")
        (self.repo / s.FILES[-1]).write_text("import unittest\nclass T(unittest.TestCase):\n def test_ok(self): self.assertTrue(True)\n")
        self.commit = self.save()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args]).decode().strip()

    def save(self):
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def test_manifest_and_pinned_content(self):
        (self.repo / s.FILES[0]).write_text("# dirty checkout\n")
        target = s.stage(self.repo, self.commit, self.releases)
        m = json.loads((target / "manifest.json").read_text())
        self.assertEqual(m["commit"], self.commit)
        self.assertFalse(m["activated"])
        for name in s.FILES:
            self.assertEqual(m["files"][name], hashlib.sha256((target / name).read_bytes()).hexdigest())
        self.assertEqual((target / s.FILES[0]).read_text(), "# fixture\n")

    def test_no_overwrite(self):
        s.stage(self.repo, self.commit, self.releases)
        with self.assertRaises(FileExistsError):
            s.stage(self.repo, self.commit, self.releases)

    def test_reject_symbolic_ref(self):
        with self.assertRaises(ValueError):
            s.stage(self.repo, "HEAD", self.releases)

    def test_missing_file(self):
        (self.repo / s.FILES[0]).unlink()
        commit = self.save()
        with self.assertRaises(ValueError):
            s.stage(self.repo, commit, self.releases)
        self.assertFalse((self.releases / commit).exists())

    def test_failure_does_not_publish(self):
        (self.repo / s.FILES[-1]).write_text("import unittest\nclass T(unittest.TestCase):\n def test_fail(self): self.fail()\n")
        commit = self.save()
        with self.assertRaises(subprocess.CalledProcessError):
            s.stage(self.repo, commit, self.releases)
        self.assertFalse((self.releases / commit).exists())

    def test_empty_suite_rejected(self):
        (self.repo / s.FILES[-1]).write_text("# no tests\n")
        commit = self.save()
        with self.assertRaises(subprocess.CalledProcessError):
            s.stage(self.repo, commit, self.releases)
        self.assertFalse((self.releases / commit).exists())

    def test_symlink_rejected(self):
        p = self.repo / s.FILES[0]
        p.unlink()
        p.symlink_to("oci_discovery.py")
        commit = self.save()
        with self.assertRaises(ValueError):
            s.stage(self.repo, commit, self.releases)


if __name__ == "__main__":
    unittest.main()
