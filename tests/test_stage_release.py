import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import stage_release as s


class StageTests(unittest.TestCase):
    def setUp(self):
        inherited_git_config = {key: value for key, value in os.environ.items()
                                if key == "GIT_CONFIG_COUNT" or key.startswith("GIT_CONFIG_KEY_")
                                or key.startswith("GIT_CONFIG_VALUE_")}
        for key in inherited_git_config:
            os.environ.pop(key, None)
        def restore_git_config():
            os.environ.update(inherited_git_config)
        self.addCleanup(restore_git_config)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.releases = self.root / "releases"
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.contract = {
            "schema": 1,
            "runtime": ["scripts/nexus_worker.py", "scripts/scheduled_report_delivery.py"],
            "heartbeat_units": ["systemd/commandos-heartbeat.service", "systemd/commandos-heartbeat.timer"],
            "support": ["scripts/stage_release.py", "scripts/activate_release.py"],
            "tests": ["tests/test_fixture.py"],
            "smoke_imports": [],
        }
        self.files = [s.CONTRACT_PATH, *(name for group in s.CONTRACT_GROUPS for name in self.contract[group])]
        (self.repo / s.CONTRACT_PATH).write_text(json.dumps(self.contract), encoding="utf-8")
        for name in self.files[1:]:
            p = self.repo / name
            p.parent.mkdir(exist_ok=True)
            p.write_text("# fixture\n", encoding="utf-8")
        (self.repo / self.contract["tests"][0]).write_text(
            "import unittest\nclass T(unittest.TestCase):\n def test_ok(self): self.assertTrue(True)\n",
            encoding="utf-8")
        self.commit = self.save()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args]).decode().strip()

    def save(self):
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def test_contract_rejects_traversal_paths(self):
        invalid = dict(self.contract)
        invalid["runtime"] = ["scripts/../outside.py"]
        with self.assertRaises(ValueError):
            s.validate_contract(json.dumps(invalid).encode())

    def test_contract_rejects_duplicate_paths(self):
        invalid = dict(self.contract)
        invalid["support"] = [self.contract["runtime"][0]]
        with self.assertRaises(ValueError):
            s.validate_contract(json.dumps(invalid).encode())

    def test_contract_rejects_duplicate_json_keys(self):
        with self.assertRaises(ValueError):
            s.validate_contract(b'{"schema":1,"schema":1}')

    def test_manifest_and_pinned_content(self):
        (self.repo / self.files[0]).write_text("# dirty checkout\n")
        target = s.stage(self.repo, self.commit, self.releases)
        m = json.loads((target / "manifest.json").read_text())
        self.assertEqual(m["commit"], self.commit)
        self.assertFalse(m["activated"])
        for name in m["files"]:
            self.assertEqual(m["files"][name], hashlib.sha256((target / name).read_bytes()).hexdigest())
        for name in self.contract["runtime"]:
            flattened = target / "runtime" / Path(name).name
            self.assertEqual(flattened.read_bytes(), (target / name).read_bytes())
        self.assertEqual((target / s.CONTRACT_PATH).read_text(), json.dumps(self.contract))

    def test_no_overwrite(self):
        s.stage(self.repo, self.commit, self.releases)
        with self.assertRaises(FileExistsError):
            s.stage(self.repo, self.commit, self.releases)

    def test_reject_symbolic_ref(self):
        with self.assertRaises(ValueError):
            s.stage(self.repo, "HEAD", self.releases)

    def test_missing_file(self):
        (self.repo / self.contract["runtime"][0]).unlink()
        commit = self.save()
        with self.assertRaises(ValueError):
            s.stage(self.repo, commit, self.releases)
        self.assertFalse((self.releases / commit).exists())

    def test_failure_does_not_publish(self):
        (self.repo / self.contract["tests"][0]).write_text(
            "import unittest\nclass T(unittest.TestCase):\n def test_fail(self): self.fail()\n")
        commit = self.save()
        with self.assertRaises(subprocess.CalledProcessError):
            s.stage(self.repo, commit, self.releases)
        self.assertFalse((self.releases / commit).exists())

    def test_empty_suite_rejected(self):
        (self.repo / self.contract["tests"][0]).write_text("# no tests\n")
        commit = self.save()
        with self.assertRaises(subprocess.CalledProcessError):
            s.stage(self.repo, commit, self.releases)
        self.assertFalse((self.releases / commit).exists())

    def test_symlink_rejected(self):
        p = self.repo / self.contract["runtime"][0]
        p.unlink()
        try:
            p.symlink_to("oci_discovery.py")
        except OSError:
            self.skipTest("the current Windows account cannot create symlinks")
        commit = self.save()
        with self.assertRaises(ValueError):
            s.stage(self.repo, commit, self.releases)


if __name__ == "__main__":
    unittest.main()
