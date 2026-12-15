import ast
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_FILE = ROOT / "release-package.json"


def tracked_stage_source(revision):
    return subprocess.check_output(
        ["git", "-C", str(ROOT), "show", revision + ":scripts/stage_release.py"],
        text=True, stderr=subprocess.PIPE)


def runtime_from_source(source):
    tree = ast.parse(source)
    end = next(node.lineno - 1 for node in tree.body
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "git")
    namespace = {}
    exec("\n".join(source.splitlines()[:end]), namespace)
    return tuple(namespace["RUNTIME"])


class ReleasePackageContractTests(unittest.TestCase):
    def setUp(self):
        inherited_git_config = {key: value for key, value in os.environ.items()
                                if key == "GIT_CONFIG_COUNT" or key.startswith("GIT_CONFIG_KEY_")
                                or key.startswith("GIT_CONFIG_VALUE_")}
        for key in inherited_git_config:
            os.environ.pop(key, None)
        self.addCleanup(lambda: os.environ.update(inherited_git_config))

    def test_runtime_manifest_contains_all_installed_entrypoints(self):
        contract = json.loads(CONTRACT_FILE.read_text(encoding="utf-8"))
        runtime = {PurePosixPath(name).stem for name in contract["runtime"]}
        self.assertTrue({"nexus_worker", "nexus_heartbeat", "scheduled_report_delivery"} <= runtime)
        self.assertEqual(set(contract["smoke_imports"]),
                         {"nexus_worker", "nexus_heartbeat", "scheduled_report_delivery"})
        self.assertEqual(len({PurePosixPath(name).name for name in contract["runtime"]}),
                         len(contract["runtime"]))

    def test_exact_historical_29_to_30_module_drift_is_reproduced(self):
        if not (ROOT / ".git").exists():
            self.skipTest("candidate test bundle has no Git history")
        previous = "3a4284ba15206720d49a7836e0cf2bf41737dc1c"
        failed = "e2a2756e177581c13649763c0c94fcc4f0cea60a"
        old_runtime = runtime_from_source(tracked_stage_source(previous))
        failed_runtime = runtime_from_source(tracked_stage_source(failed))
        contract = json.loads(CONTRACT_FILE.read_text(encoding="utf-8"))
        contract_runtime = tuple(PurePosixPath(name).name for name in contract["runtime"])
        self.assertEqual(len(old_runtime), 29)
        self.assertEqual(len(failed_runtime), 30)
        self.assertEqual(set(failed_runtime) - set(old_runtime), {"scheduled_report_delivery.py"})
        self.assertEqual(set(contract_runtime), set(failed_runtime))


if __name__ == "__main__":
    unittest.main()
