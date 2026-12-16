import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile


class Layer2PackageTests(unittest.TestCase):
    def test_nonactivatable_bundle_runs_layer2_tests_from_clean_runtime_layout(self):
        repo = Path(__file__).resolve().parents[1]
        stager = repo / "scripts" / "stage_layer2_validation.py"
        with tempfile.TemporaryDirectory(prefix="commandos-layer2-package-") as scratch:
            scratch = Path(scratch)
            archive_path = scratch / "layer2-validation.zip"
            second_archive_path = scratch / "layer2-validation-repeat.zip"
            result = subprocess.run(
                [sys.executable, str(stager), "--repo", str(repo), "--output", str(archive_path)],
                check=True, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(Path(result.stdout.strip()), archive_path)
            subprocess.run(
                [sys.executable, str(stager), "--repo", str(repo), "--output", str(second_archive_path)],
                check=True, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(archive_path.read_bytes(), second_archive_path.read_bytes())

            package_root = scratch / "package"
            package_root.mkdir()
            with zipfile.ZipFile(archive_path) as archive:
                names = archive.namelist()
                self.assertEqual(len(names), len(set(names)))
                self.assertIn("layer2-validation.json", names)
                manifest = json.loads(archive.read("layer2-validation.json"))
                self.assertEqual(manifest["schema"], "commandos-layer2-validation-bundle.v1")
                self.assertFalse(manifest["activated"])
                self.assertTrue(manifest["default_release_package_unchanged"])
                self.assertRegex(manifest["source_commit"], r"^[0-9a-f]{40}$")
                self.assertEqual(
                    manifest["default_release_contract_sha256"],
                    hashlib.sha256((repo / "release-package.json").read_bytes()).hexdigest(),
                )
                default_contract = json.loads((repo / "release-package.json").read_bytes())
                expected_base = ["runtime/" + Path(name).name for name in default_contract["runtime"]]
                expected_layer2 = [
                    "runtime/layer2_catalog.py", "runtime/layer2_chatgpt.py",
                    "runtime/layer2_inventory.py", "runtime/layer2_sources.py",
                    "runtime/layer2_whatsapp.py", "runtime/layer2_worker.py",
                ]
                expected_tools = ["tools/layer2_demo.py"]
                expected_tests = [
                    "tests/test_layer2_catalog.py", "tests/test_layer2_chatgpt.py",
                    "tests/test_layer2_process.py", "tests/test_layer2_whatsapp.py",
                    "tests/test_layer2_worker.py",
                ]
                self.assertEqual(manifest["base_runtime_files"], expected_base)
                self.assertEqual(manifest["layer2_runtime_files"], expected_layer2)
                self.assertEqual(manifest["tool_files"], expected_tools)
                self.assertEqual(manifest["test_files"], expected_tests)
                expected_files = set(expected_base + expected_layer2 + expected_tools + expected_tests)
                self.assertEqual(set(manifest["files"]), expected_files)
                expected_names = expected_files | {"layer2-validation.json"}
                self.assertEqual(set(names), expected_names)
                for name, expected_hash in manifest["files"].items():
                    safe = PurePosixPath(name)
                    self.assertFalse(safe.is_absolute())
                    self.assertNotIn("..", safe.parts)
                    self.assertNotIn("\\", name)
                    raw = archive.read(name)
                    self.assertEqual(hashlib.sha256(raw).hexdigest(), expected_hash, name)
                    destination = package_root.joinpath(*safe.parts)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(raw)

            env = os.environ.copy()
            completed = subprocess.run(
                [sys.executable, "-I", "-B", "-m", "unittest", "discover",
                 "-s", str(package_root / "tests"), "-p", "test_layer2_*.py", "-v"],
                cwd=package_root, env=env, capture_output=True, text=True, timeout=180,
            )
            if completed.returncode:
                self.fail("Clean-layout Layer 2 tests failed:\n" + completed.stdout + completed.stderr)
            summary = completed.stdout + completed.stderr
            count = re.search(r"Ran (\d+) tests? in", summary)
            status = re.search(r"(?m)^OK(?: \(skipped=(\d+)\))?\s*$", summary)
            self.assertIsNotNone(count, summary)
            self.assertIsNotNone(status, summary)
            self.assertGreater(int(count.group(1)), 0)
            print(f"Clean-layout Layer 2 bundle: {count.group(1)} tests passed; {status.group(1) or 0} skipped")


if __name__ == "__main__":
    unittest.main()
