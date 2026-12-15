import hashlib
import json
import subprocess
from pathlib import Path, PurePosixPath
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import activate_release as a


@unittest.skipUnless(sys.platform == "linux", "activation uses Linux advisory locks and systemd units")
class ActivationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.old, self.new = "a" * 40, "b" * 40
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        (self.runtime / "installed-commit").write_text(self.old)
        (self.runtime / "old.txt").write_text("known-good")
        self.candidate = self.root / "releases" / self.new
        self.candidate.mkdir(parents=True)
        self.contract = {
            "schema": 1,
            "runtime": ["scripts/nexus_worker.py", "scripts/archive_inventory.py",
                        "scripts/archive_ingest.py", "scripts/archive_transfer.py",
                        "scripts/integration_demo.py", "scripts/nexus_heartbeat.py",
                        "scripts/scheduled_report_delivery.py"],
            "heartbeat_units": ["systemd/commandos-heartbeat.service", "systemd/commandos-heartbeat.timer"],
            "support": ["scripts/stage_release.py", "scripts/activate_release.py"],
            "tests": ["tests/test_fixture.py"],
            "smoke_imports": ["nexus_worker", "nexus_heartbeat", "scheduled_report_delivery"],
        }
        contract_raw = json.dumps(self.contract).encode()
        (self.candidate / a.CONTRACT_PATH).write_bytes(contract_raw)
        hashes = {}
        names = [a.CONTRACT_PATH, *(name for group in ("runtime", "heartbeat_units", "support", "tests")
                                    for name in self.contract[group])]
        for name in names:
            p = self.candidate / name
            p.parent.mkdir(exist_ok=True)
            if name == a.CONTRACT_PATH:
                raw = contract_raw
            elif name == "scripts/integration_demo.py":
                raw = b"def run_demo(): return {}\n"
            elif name.startswith("tests/"):
                raw = b"import unittest\nclass T(unittest.TestCase):\n def test_ok(self): self.assertTrue(True)\n"
            else:
                raw = b"VALUE = 'old'\n"
            p.write_bytes(raw)
            hashes[name] = hashlib.sha256(raw).hexdigest()
        for source_name in self.contract["runtime"]:
            name = PurePosixPath(source_name).name
            flat = self.candidate / "runtime" / name
            raw = (self.candidate / source_name).read_bytes()
            flat.parent.mkdir(parents=True, exist_ok=True)
            flat.write_bytes(raw)
            hashes["runtime/" + name] = hashlib.sha256(raw).hexdigest()
        (self.candidate / "manifest.json").write_text(json.dumps(dict(
            schema=2, commit=self.new, contract_sha256=hashlib.sha256(contract_raw).hexdigest(),
            tests="passed", installed_runtime_smoke="passed", activated=False, files=hashes)))
        self._refresh_artifact()
        self.attestation = patch.object(a, "verify_artifact_attestation").start()
        self.addCleanup(patch.stopall)

    def _refresh_artifact(self):
        archive = self.candidate / a.ARTIFACT_ARCHIVE
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for path in self.candidate.rglob("*"):
                if (path.is_file()
                        and path.relative_to(self.candidate).as_posix() not in a.ARTIFACT_EVIDENCE_FILES):
                    bundle.write(path, path.relative_to(self.candidate).as_posix())
        bundle_bytes, root_bytes = b"fixture attestation bundle\n", b"fixture trusted root\n"
        self.root_pin = patch.object(a, "ARTIFACT_TRUSTED_ROOT_SHA256",
                                     hashlib.sha256(root_bytes).hexdigest())
        self.root_pin.start()
        self.addCleanup(self.root_pin.stop)
        (self.candidate / a.ARTIFACT_BUNDLE).write_bytes(bundle_bytes)
        (self.candidate / a.ARTIFACT_TRUSTED_ROOT).write_bytes(root_bytes)
        architecture = a.host_architecture()
        run_id, run_attempt = 12345, 1
        proof = {
            "schema": 2,
            "repository": a.ARTIFACT_REPOSITORY,
            "repository_id": a.ARTIFACT_REPOSITORY_ID,
            "workflow": a.ARTIFACT_WORKFLOW,
            "source_ref": a.ARTIFACT_SOURCE_REF,
            "invocation_id": f"https://github.com/{a.ARTIFACT_REPOSITORY}/actions/runs/{run_id}/attempts/{run_attempt}",
            "commit": self.new,
            "architecture": architecture,
            "run_id": run_id,
            "run_attempt": run_attempt,
            "subject": a.artifact_subject_name(self.new, architecture, run_id, run_attempt),
            "artifact_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "attestation_bundle_sha256": hashlib.sha256(bundle_bytes).hexdigest(),
            "trusted_root_sha256": hashlib.sha256(root_bytes).hexdigest(),
            "verified_by_gh": "2.106.1",
        }
        (self.candidate / a.ARTIFACT_PROOF).write_text(json.dumps(proof))

    def test_success_preserves_old_runtime(self):
        with patch.object(a, "ctl"), patch.object(a, "probe"):
            result = a.activate(self.root, self.new)
        self.assertEqual(result["installed"], self.new)
        self.assertEqual((self.runtime / "installed-commit").read_text().strip(), self.new)
        self.assertEqual((Path(result["backup"]) / "old.txt").read_text(), "known-good")
        for name in ("archive_inventory.py", "archive_ingest.py", "archive_transfer.py"):
            self.assertEqual((self.runtime / name).read_bytes(), (self.candidate / "runtime" / name).read_bytes())

    def test_final_authorization_failure_after_smoke_does_not_stop_services(self):
        def reject():
            self.assertEqual((self.runtime / "installed-commit").read_text(), self.old)
            raise ValueError("approval expired after preparation")
        with patch.object(a, "ctl") as ctl, patch.object(a, "probe") as probe, \
                patch.object(a.subprocess, "run") as smoke:
            with self.assertRaisesRegex(ValueError, "approval expired"):
                a.activate(self.root, self.new, authorize=reject)
            smoke.assert_called_once()
            ctl.assert_called_once_with("is-active", a.TIMER)
            probe.assert_not_called()
        self.assertEqual((self.runtime / "old.txt").read_text(), "known-good")
        self.assertFalse((self.root / "runtime-backups" / self.old).exists())

    def test_installed_runtime_readback_mismatch_rolls_back_before_probe(self):
        actual_hashes = a.runtime_hashes

        def corrupt_installed_runtime(runtime):
            if Path(runtime) == self.runtime and (self.runtime / "installed-commit").read_text().strip() == self.new:
                (self.runtime / "archive_ingest.py").write_bytes(b"corrupted after swap\n")
            return actual_hashes(runtime)

        with patch.object(a, "runtime_hashes", side_effect=corrupt_installed_runtime), \
                patch.object(a, "ctl") as ctl, patch.object(a, "probe") as probe:
            with self.assertRaisesRegex(RuntimeError, "Installed runtime bytes differ"):
                a.activate(self.root, self.new)
        probe.assert_not_called()
        self.assertEqual((self.runtime / "installed-commit").read_text().strip(), self.old)
        self.assertTrue((self.root / "runtime-backups" / (self.new + ".failed")).exists())
        ctl.assert_called_with("start", a.TIMER)

    def test_archive_import_failure_does_not_stop_worker(self):
        bad = self.candidate / "scripts/archive_ingest.py"
        flat = self.candidate / "runtime/archive_ingest.py"
        raw = b"import missing_archive_dependency\n"
        bad.write_bytes(raw)
        flat.write_bytes(raw)
        manifest = self.candidate / "manifest.json"
        parsed = json.loads(manifest.read_text())
        parsed["files"]["scripts/archive_ingest.py"] = hashlib.sha256(raw).hexdigest()
        parsed["files"]["runtime/archive_ingest.py"] = hashlib.sha256(raw).hexdigest()
        manifest.write_text(json.dumps(parsed))
        self._refresh_artifact()
        with patch.object(a, "ctl") as ctl:
            with self.assertRaises(subprocess.CalledProcessError):
                a.activate(self.root, self.new)
        ctl.assert_called_once_with("is-active", a.TIMER)
        self.assertEqual((self.runtime / "installed-commit").read_text(), self.old)

    def test_failed_probe_restores_runtime(self):
        with patch.object(a, "ctl") as ctl, patch.object(a, "probe", side_effect=RuntimeError("probe")):
            with self.assertRaises(RuntimeError):
                a.activate(self.root, self.new)
        self.assertEqual((self.runtime / "old.txt").read_text(), "known-good")
        self.assertTrue((self.root / "runtime-backups" / (self.new + ".failed")).exists())
        self.assertEqual(ctl.call_args.args, ("start", a.TIMER))

    def test_real_swap_sequence_for_opt_in_verified_rollback(self):
        revisions = []
        unit_states = []

        def probe(_):
            revisions.append((self.runtime / "installed-commit").read_text().strip())
            unit_states.append(a.heartbeat_files(a.unit_directory(self.root)))

        with patch.object(a, "ctl") as ctl, patch.object(a, "probe", side_effect=probe):
            result = a.activate(self.root, self.new, verify_rollback=True)
        self.assertEqual(revisions, [self.new, self.old, self.new])
        self.assertEqual(unit_states, [{}, {}, {}])
        self.assertEqual(result["rollback"]["revision"], self.old)
        self.assertTrue(result["rollback"]["runtime_hashes_match"])
        self.assertTrue(result["rollback"]["heartbeat_units_restored"])
        self.assertEqual(a.heartbeat_files(a.unit_directory(self.root)),
                         a.heartbeat_files(self.runtime / "systemd"))
        commands = [entry.args for entry in ctl.call_args_list]
        self.assertEqual(commands.count(("enable", "--now", a.HEARTBEAT_TIMER)), 1)
        self.assertNotIn(("start", a.HEARTBEAT_SERVICE), commands)

    def test_heartbeat_start_failure_restores_previous_runtime_and_units(self):
        def ctl(*args):
            if args == ("enable", "--now", a.HEARTBEAT_TIMER):
                raise RuntimeError("heartbeat start")

        with patch.object(a, "ctl", side_effect=ctl), patch.object(a, "probe"):
            with self.assertRaisesRegex(RuntimeError, "heartbeat start"):
                a.activate(self.root, self.new)
        self.assertEqual((self.runtime / "installed-commit").read_text(), self.old)
        self.assertEqual(a.heartbeat_files(a.unit_directory(self.root)), {})

    def test_tamper_rejected_before_service_changes(self):
        (self.candidate / "scripts/nexus_worker.py").write_text("changed")
        with patch.object(a, "ctl") as ctl:
            with self.assertRaises(ValueError):
                a.activate(self.root, self.new)
            ctl.assert_not_called()

    def test_unverified_artifact_rejected_before_service_changes(self):
        self.attestation.side_effect = ValueError("untrusted attestation")
        with patch.object(a, "ctl") as ctl:
            with self.assertRaisesRegex(ValueError, "untrusted attestation"):
                a.activate(self.root, self.new)
        ctl.assert_not_called()

    def test_nonpinned_commit_rejected(self):
        with self.assertRaises(ValueError):
            a.activate(self.root, "main")

    def test_inactive_timer_does_not_swap(self):
        with patch.object(a, "ctl", side_effect=RuntimeError("inactive")):
            with self.assertRaises(RuntimeError):
                a.activate(self.root, self.new)
        self.assertTrue((self.runtime / "old.txt").exists())
