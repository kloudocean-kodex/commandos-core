from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import integration_demo
import nexus_worker


class IntegrationTests(unittest.TestCase):
    def test_demo(self):
        result = integration_demo.run_demo()
        self.assertEqual(len(result["checks"]), 5)
        self.assertTrue(all(result["checks"].values()))
        self.assertFalse(result["network_executed"])

    def test_worker_dispatch(self):
        self.assertIn("capabilities-demo", nexus_worker.JOBS)
        self.assertTrue(nexus_worker.execute("capabilities-demo", None, "")["fixture"])

    def test_failed_acceptance(self):
        with patch.object(integration_demo, "eligible", return_value=[]):
            with self.assertRaises(RuntimeError):
                integration_demo.run_demo()
