from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import oci_native_proof as p


class NativeProofTests(unittest.TestCase):
    instance = "ocid1.instance.oc1.ap-mumbai-1.fixture123456"
    command = "ocid1.instanceagentcommand.oc1.ap-mumbai-1.fixture123456"
    compartment = "ocid1.tenancy.oc1..fixture123456"

    def fixture(self, **changes):
        return dict({"instance-id": self.instance, "instance-agent-command-id": self.command,
                     "lifecycle-state": "SUCCEEDED", "delivery-state": "ACKED",
                     "content": {"output-type": "TEXT", "exit-code": 0, "text": p.MARKER + "\n"}}, **changes)

    def test_submit_fixed_script(self):
        with patch.object(p, "cli", return_value={"id": self.command}) as cli:
            self.assertEqual(p.submit(self.compartment, self.instance, "ap-mumbai-1"), self.command)
            args = cli.call_args.args[0]
            self.assertIn("create", args)
            self.assertIn(p.MARKER, args[args.index("--content") + 1])
            self.assertNotIn("sudo", args[args.index("--content") + 1])

    def test_success(self):
        with patch.object(p, "cli", return_value=self.fixture()):
            self.assertTrue(p.inspect(self.command, self.instance, "ap-mumbai-1")["verified"])

    def test_pending(self):
        with patch.object(p, "cli", return_value=self.fixture(**{"lifecycle-state": "ACCEPTED", "content": None})):
            self.assertFalse(p.inspect(self.command, self.instance, "ap-mumbai-1")["verified"])

    def test_expired(self):
        with patch.object(p, "cli", return_value=self.fixture(**{"delivery-state": "EXPIRED"})):
            self.assertFalse(p.inspect(self.command, self.instance, "ap-mumbai-1")["verified"])

    def test_wrong_output(self):
        for content in ({"output-type": "TEXT", "exit-code": 1, "text": p.MARKER},
                        {"output-type": "TEXT", "exit-code": 0, "text": "other"},
                        {"output-type": "TEXT", "exit-code": False, "text": p.MARKER}):
            with patch.object(p, "cli", return_value=self.fixture(content=content)):
                self.assertFalse(p.inspect(self.command, self.instance, "ap-mumbai-1")["verified"])

    def test_console_label_is_not_api_enum(self):
        with patch.object(p, "cli", return_value=self.fixture(**{"delivery-state": "ACKNOWLEDGED"})):
            self.assertFalse(p.inspect(self.command, self.instance, "ap-mumbai-1")["verified"])

    def test_null_text(self):
        with patch.object(p, "cli", return_value=self.fixture(content={"output-type": "TEXT", "exit-code": 0, "text": None})):
            self.assertFalse(p.inspect(self.command, self.instance, "ap-mumbai-1")["verified"])

    def test_wrong_target(self):
        with patch.object(p, "cli", return_value=self.fixture(**{"instance-id": "other"})):
            with self.assertRaises(ValueError):
                p.inspect(self.command, self.instance, "ap-mumbai-1")

    def test_bad_id(self):
        with patch.object(p, "cli") as cli:
            with self.assertRaises(ValueError):
                p.submit(self.compartment, "--debug", "ap-mumbai-1")
            cli.assert_not_called()

    def test_cli_no_retry(self):
        with patch.object(p.subprocess, "run") as run:
            run.return_value.stdout = '{"data":{}}'
            self.assertEqual(p.cli(["example"], "ap-mumbai-1"), {})
            self.assertIn("--no-retry", run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs["timeout"], 60)
