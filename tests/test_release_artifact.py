import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import activate_release as activation
import import_release_artifact as importer
import stage_release


COMMIT = "b" * 40
ARCH = "X64"
RUN_ID = 8
RUN_ATTEMPT = 1
WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "verification.yml"


class GitHubArtifactVerificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.archive = Path(self.tmp.name) / "artifact.zip"
        self.archive.write_bytes(b"a" * 128)
        self.digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        self.bundle = Path(self.tmp.name) / activation.ARTIFACT_BUNDLE
        self.trusted_root = Path(self.tmp.name) / activation.ARTIFACT_TRUSTED_ROOT
        self.bundle.write_bytes(b"bundle fixture\n")
        trusted_root_bytes = b"trusted root fixture\n"
        self.trusted_root.write_bytes(trusted_root_bytes)
        self.root_pin = patch.object(activation, "ARTIFACT_TRUSTED_ROOT_SHA256",
                                     hashlib.sha256(trusted_root_bytes).hexdigest())
        self.root_pin.start()
        self.addCleanup(self.root_pin.stop)

    def gh_result(self, *, name=None, digest=None, invocation_id=None):
        return SimpleNamespace(stdout=json.dumps([{
            "verificationResult": {"statement": {
                "predicateType": "https://slsa.dev/provenance/v1",
                "predicate": {"runDetails": {"metadata": {"invocationId": invocation_id or (
                    f"https://github.com/{activation.ARTIFACT_REPOSITORY}/actions/runs/"
                    f"{RUN_ID}/attempts/{RUN_ATTEMPT}")}}},
                "subject": [{"name": name or activation.artifact_subject_name(
                                COMMIT, ARCH, RUN_ID, RUN_ATTEMPT),
                             "digest": {"sha256": digest or self.digest}}],
            }, "signature": {"certificate": {
                "sourceRepositoryIdentifier": int(activation.ARTIFACT_REPOSITORY_ID),
            }}}
        }]))

    def current_gh(self):
        return SimpleNamespace(stdout="gh version 2.102.0 (2026-09-30)\n")

    def test_verification_pins_source_workflow_repo_architecture_and_digest(self):
        with patch.object(activation.subprocess, "run",
                          side_effect=(self.current_gh(), self.gh_result())) as run:
            result = activation.verify_artifact_attestation(
                self.archive, COMMIT, ARCH, run_id=RUN_ID, run_attempt=RUN_ATTEMPT,
                bundle=self.bundle, trusted_root=self.trusted_root)
        args = run.call_args_list[1].args[0]
        self.assertEqual(result["sha256"], self.digest)
        self.assertEqual(result["architecture"], ARCH)
        self.assertEqual(result["gh_version"], "2.102.0")
        self.assertIn("--repo", args)
        self.assertIn(activation.ARTIFACT_REPOSITORY, args)
        self.assertIn("--signer-workflow", args)
        self.assertIn(activation.ARTIFACT_WORKFLOW, args)
        self.assertIn("--source-digest", args)
        self.assertIn(COMMIT, args)
        self.assertIn("--bundle", args)
        self.assertIn(str(self.bundle), args)
        self.assertIn("--custom-trusted-root", args)
        self.assertIn(str(self.trusted_root), args)
        self.assertIn("--source-ref", args)
        self.assertIn(activation.ARTIFACT_SOURCE_REF, args)
        self.assertEqual(result["repository_id"], activation.ARTIFACT_REPOSITORY_ID)
        self.assertEqual(result["invocation_id"],
                         f"https://github.com/{activation.ARTIFACT_REPOSITORY}/actions/runs/{RUN_ID}/attempts/{RUN_ATTEMPT}")

    def test_expected_runtime_readback_binds_manifest_bytes_and_commit_marker(self):
        manifest = {"files": {
            "runtime/nexus_worker.py": "a" * 64,
            "runtime/archive_ingest.py": "b" * 64,
            "scripts/nexus_worker.py": "c" * 64,
        }}
        expected = activation.expected_runtime_hashes(manifest, COMMIT)
        self.assertEqual(expected["nexus_worker.py"], "a" * 64)
        self.assertEqual(expected["archive_ingest.py"], "b" * 64)
        self.assertEqual(expected["installed-commit"], hashlib.sha256((COMMIT + "\n").encode()).hexdigest())
        self.assertEqual(len(expected), 3)

    def test_architecture_subject_uses_runner_arch_in_reviewed_matrix_workflow(self):
        if not WORKFLOW.is_file():
            self.skipTest("flattened package intentionally excludes the source workflow")
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("os: [ubuntu-24.04, ubuntu-24.04-arm]", workflow)
        self.assertIn("commandos-runtime-${{ github.sha }}-${{ runner.arch }}-run-${{ github.run_id }}-attempt-${{ github.run_attempt }}", workflow)

    def test_wrong_architecture_subject_rejected(self):
        with patch.object(activation.subprocess, "run", side_effect=(
            self.current_gh(), self.gh_result(name=f"commandos-runtime-{COMMIT}-ARM64"))):
            with self.assertRaisesRegex(ValueError, "did not bind"):
                activation.verify_artifact_attestation(
                    self.archive, COMMIT, ARCH, run_id=RUN_ID, run_attempt=RUN_ATTEMPT,
                    bundle=self.bundle, trusted_root=self.trusted_root)

    def test_previous_attempt_subject_rejected(self):
        previous_attempt = RUN_ATTEMPT + 1
        with patch.object(activation.subprocess, "run", side_effect=(
            self.current_gh(), self.gh_result(name=activation.artifact_subject_name(
                COMMIT, ARCH, RUN_ID, previous_attempt)))):
            with self.assertRaisesRegex(ValueError, "did not bind"):
                activation.verify_artifact_attestation(
                    self.archive, COMMIT, ARCH, run_id=RUN_ID, run_attempt=RUN_ATTEMPT,
                    bundle=self.bundle, trusted_root=self.trusted_root)

    def test_previous_attempt_invocation_id_rejected(self):
        previous_invocation = (
            f"https://github.com/{activation.ARTIFACT_REPOSITORY}/actions/runs/"
            f"{RUN_ID}/attempts/{RUN_ATTEMPT + 1}")
        with patch.object(activation.subprocess, "run", side_effect=(
            self.current_gh(), self.gh_result(invocation_id=previous_invocation))):
            with self.assertRaisesRegex(ValueError, "did not bind"):
                activation.verify_artifact_attestation(
                    self.archive, COMMIT, ARCH, run_id=RUN_ID, run_attempt=RUN_ATTEMPT,
                    bundle=self.bundle, trusted_root=self.trusted_root)

    def test_wrong_archive_digest_rejected(self):
        with patch.object(activation.subprocess, "run",
                          side_effect=(self.current_gh(), self.gh_result(digest="0" * 64))):
            with self.assertRaisesRegex(ValueError, "did not bind"):
                activation.verify_artifact_attestation(
                    self.archive, COMMIT, ARCH, run_id=RUN_ID, run_attempt=RUN_ATTEMPT,
                    bundle=self.bundle, trusted_root=self.trusted_root)

    def test_wrong_repository_identifier_rejected(self):
        result = self.gh_result()
        payload = json.loads(result.stdout)
        payload[0]["verificationResult"]["signature"]["certificate"]["sourceRepositoryIdentifier"] = 42
        result.stdout = json.dumps(payload)
        with patch.object(activation.subprocess, "run", side_effect=(self.current_gh(), result)):
            with self.assertRaisesRegex(ValueError, "did not bind"):
                activation.verify_artifact_attestation(
                    self.archive, COMMIT, ARCH, run_id=RUN_ID, run_attempt=RUN_ATTEMPT,
                    bundle=self.bundle, trusted_root=self.trusted_root)

    def test_unpinned_trusted_root_rejected_before_signature_verification(self):
        self.trusted_root.write_bytes(b"attacker-controlled root\n")
        with patch.object(activation, "gh_cli_version", return_value="2.106.1"), \
                patch.object(activation.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "independently pinned root"):
                activation.verify_artifact_attestation(
                    self.archive, COMMIT, ARCH, run_id=RUN_ID, run_attempt=RUN_ATTEMPT,
                    bundle=self.bundle, trusted_root=self.trusted_root)
        run.assert_not_called()

    def test_native_offline_material_collection_uses_gh_bundle_and_trusted_root(self):
        calls = []

        def gh_run(command, **kwargs):
            calls.append((command, kwargs))
            if command[1:3] == ["attestation", "download"]:
                filename = f"sha256-{self.digest}.jsonl" if os.name == "nt" else f"sha256:{self.digest}.jsonl"
                output = Path(kwargs["cwd"]) / filename
                output.write_bytes(b"native bundle\n")
                return SimpleNamespace(stdout="Wrote attestations\n")
            if command == ["gh", "attestation", "trusted-root"]:
                return SimpleNamespace(stdout=b"native trusted root\n")
            self.fail(f"Unexpected GitHub CLI command: {command[1:3]}")

        with patch.object(importer, "gh_cli_version", return_value="2.106.1"), \
                patch.object(importer.subprocess, "run", side_effect=gh_run):
            bundle, trusted_root = importer.download_attestation_material(self.archive)
        self.assertEqual(bundle, b"native bundle\n")
        self.assertEqual(trusted_root, b"native trusted root\n")
        self.assertIn("--repo", calls[0][0])
        self.assertEqual(calls[0][0][-1], activation.ARTIFACT_REPOSITORY)
        self.assertEqual(calls[1][0], ["gh", "attestation", "trusted-root"])

    def test_artifact_id_metadata_binds_the_release_run_sha_branch_and_attempt_name(self):
        artifact = {
            "id": 44,
            "name": activation.artifact_subject_name(COMMIT, ARCH, RUN_ID, RUN_ATTEMPT),
            "expired": False,
            "workflow_run": {
                "id": RUN_ID,
                "head_sha": COMMIT,
                "head_branch": "phase4/persistent-release",
            },
        }
        api = SimpleNamespace(fetch=lambda path: artifact)
        with patch.object(importer, "_release_evidence_module", return_value=api):
            self.assertEqual(importer.verify_artifact_metadata(
                Path("."), "44", COMMIT, ARCH, RUN_ID, RUN_ATTEMPT), artifact)

        for field, value in (("name", activation.artifact_subject_name(COMMIT, ARCH, RUN_ID, RUN_ATTEMPT + 1)),
                             ("workflow_run", {"id": 99, "head_sha": COMMIT,
                                               "head_branch": "phase4/persistent-release"}),
                             ("expired", True)):
            bad = dict(artifact, **{field: value})
            with patch.object(importer, "_release_evidence_module",
                              return_value=SimpleNamespace(fetch=lambda path, row=bad: row)):
                with self.assertRaisesRegex(ValueError, "exact release CI attempt"):
                    importer.verify_artifact_metadata(Path("."), "44", COMMIT, ARCH,
                                                      RUN_ID, RUN_ATTEMPT)

    def test_invalid_commit_and_architecture_rejected_before_gh(self):
        with patch.object(activation.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                activation.verify_artifact_attestation(
                    self.archive, "main", ARCH, run_id=RUN_ID, run_attempt=RUN_ATTEMPT)
            with self.assertRaises(ValueError):
                activation.verify_artifact_attestation(
                    self.archive, COMMIT, "x86_64", run_id=RUN_ID, run_attempt=RUN_ATTEMPT)
        run.assert_not_called()

    def test_vulnerable_github_cli_version_rejected_before_verification(self):
        with patch.object(activation.subprocess, "run",
                          return_value=SimpleNamespace(stdout="gh version 2.101.0 (2026-09-01)\n")) as run:
            with self.assertRaisesRegex(RuntimeError, "v2.102.0 or newer"):
                activation.verify_artifact_attestation(
                    self.archive, COMMIT, ARCH, run_id=RUN_ID, run_attempt=RUN_ATTEMPT)
        run.assert_called_once()

    def test_archive_path_traversal_rejected_without_extraction(self):
        with zipfile.ZipFile(self.archive, "w") as bundle:
            bundle.writestr("../outside.txt", "bad")
        with self.assertRaisesRegex(ValueError, "Unsafe artifact path"):
            activation.artifact_archive_files(self.archive)


class ArtifactImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inherited = {key: value for key, value in os.environ.items()
                         if key == "GIT_CONFIG_COUNT" or key.startswith("GIT_CONFIG_KEY_")
                         or key.startswith("GIT_CONFIG_VALUE_")}
        for key in cls.inherited:
            os.environ.pop(key, None)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.repo = cls.root / "repo"
        cls.repo.mkdir()
        cls.staging = cls.root / "staging"
        cls.git("init", "-q")
        cls.git("config", "user.name", "Fixture")
        cls.git("config", "user.email", "fixture@example.invalid")
        contract = {
            "schema": 1,
            "runtime": ["scripts/nexus_worker.py"],
            "heartbeat_units": ["systemd/commandos-heartbeat.service",
                                 "systemd/commandos-heartbeat.timer"],
            "support": ["scripts/activate_release.py"],
            "tests": ["tests/test_fixture.py"],
            "smoke_imports": [],
        }
        (cls.repo / "release-package.json").write_text(json.dumps(contract))
        contents = {
            "scripts/nexus_worker.py": "VALUE = 1\n",
            "scripts/activate_release.py": "VALUE = 2\n",
            "systemd/commandos-heartbeat.service": "[Service]\nExecStart=/bin/true\n",
            "systemd/commandos-heartbeat.timer": "[Timer]\nOnCalendar=*:0/5\n",
            "tests/test_fixture.py": "import unittest\nclass Fixture(unittest.TestCase):\n def test_ok(self): self.assertTrue(True)\n",
        }
        for name, content in contents.items():
            path = cls.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        cls.git("add", ".")
        cls.git("commit", "-qm", "artifact fixture")
        cls.commit = cls.git("rev-parse", "HEAD")
        with patch.object(stage_release, "_smoke_installed_runtime", return_value="passed"):
            staged = stage_release.stage(cls.repo, cls.commit, cls.staging)
        cls.archive = cls.root / "raw-artifact.zip"
        with zipfile.ZipFile(cls.archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for path in staged.rglob("*"):
                if path.is_file():
                    bundle.write(path, path.relative_to(staged).as_posix())
        cls.bundle_bytes, cls.trusted_root_bytes = b"fixture bundle\n", b"fixture trusted root\n"
        cls.proof = {
            "repository": activation.ARTIFACT_REPOSITORY,
            "repository_id": activation.ARTIFACT_REPOSITORY_ID,
            "workflow": activation.ARTIFACT_WORKFLOW,
            "source_ref": activation.ARTIFACT_SOURCE_REF,
            "invocation_id": f"https://github.com/{activation.ARTIFACT_REPOSITORY}/actions/runs/{RUN_ID}/attempts/{RUN_ATTEMPT}",
            "commit": cls.commit,
            "architecture": ARCH,
            "run_id": RUN_ID,
            "run_attempt": RUN_ATTEMPT,
            "sha256": hashlib.sha256(cls.archive.read_bytes()).hexdigest(),
            "subject": activation.artifact_subject_name(cls.commit, ARCH, RUN_ID, RUN_ATTEMPT),
            "gh_version": "2.106.1",
            "bundle_sha256": hashlib.sha256(cls.bundle_bytes).hexdigest(),
            "trusted_root_sha256": hashlib.sha256(cls.trusted_root_bytes).hexdigest(),
        }

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()
        os.environ.update(cls.inherited)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.__class__.repo
        self.commit = self.__class__.commit
        self.releases = self.root / "releases"
        self.archive = self.root / "raw-artifact.zip"
        shutil.copyfile(self.__class__.archive, self.archive)
        self.proof = self.__class__.proof
        self.root_pin = patch.object(
            activation, "ARTIFACT_TRUSTED_ROOT_SHA256", self.proof["trusted_root_sha256"])
        self.root_pin.start()
        self.addCleanup(self.root_pin.stop)
        self.material = patch.object(
            importer, "download_attestation_material",
            return_value=(self.__class__.bundle_bytes, self.__class__.trusted_root_bytes)).start()
        self.attestation = patch.object(importer, "verify_artifact_attestation",
                                        return_value=self.proof).start()
        self.ci_evidence = patch.object(importer, "verify_release_run", return_value={
            "revision": self.commit, "run_id": RUN_ID, "run_attempt": RUN_ATTEMPT,
            "status": "ci-evidence-verified", "deployment_authorized": False,
        }).start()
        self.addCleanup(patch.stopall)

    @staticmethod
    def git(*args):
        return subprocess.check_output(["git", "-C", str(ArtifactImportTests.repo), *args]).decode().strip()

    def test_import_is_atomic_non_overwriting_and_retains_original_archive(self):
        result = importer.import_artifact(self.repo, self.archive, self.releases, self.commit, ARCH,
                                          run_id=RUN_ID, run_attempt=RUN_ATTEMPT)
        candidate = self.releases / self.commit
        self.assertEqual(result["artifact_sha256"], self.proof["sha256"])
        self.assertEqual(result["gh_version"], "2.106.1")
        self.assertEqual(result["repository_id"], activation.ARTIFACT_REPOSITORY_ID)
        self.assertEqual(result["attestation_bundle_sha256"], self.proof["bundle_sha256"])
        self.assertEqual(result["run_id"], RUN_ID)
        self.assertEqual(result["run_attempt"], RUN_ATTEMPT)
        self.assertTrue((candidate / activation.ARTIFACT_ARCHIVE).is_file())
        self.assertEqual((candidate / activation.ARTIFACT_BUNDLE).read_bytes(), self.__class__.bundle_bytes)
        self.assertEqual((candidate / activation.ARTIFACT_TRUSTED_ROOT).read_bytes(),
                         self.__class__.trusted_root_bytes)
        evidence = json.loads((candidate / activation.ARTIFACT_PROOF).read_text())
        self.assertEqual(evidence["commit"], self.commit)
        activation.verify_extracted_artifact(candidate, candidate / activation.ARTIFACT_ARCHIVE,
                                             self.commit, ARCH)
        (candidate / activation.ARTIFACT_BUNDLE).write_bytes(b"modified bundle\n")
        with self.assertRaisesRegex(ValueError, "Retained evidence does not bind"):
            activation.verify_extracted_artifact(candidate, candidate / activation.ARTIFACT_ARCHIVE,
                                                 self.commit, ARCH)
        with self.assertRaises(FileExistsError):
            importer.import_artifact(self.repo, self.archive, self.releases, self.commit, ARCH,
                                     run_id=RUN_ID, run_attempt=RUN_ATTEMPT)

    def test_untrusted_artifact_is_not_imported(self):
        self.attestation.side_effect = ValueError("untrusted")
        with self.assertRaisesRegex(ValueError, "untrusted"):
            importer.import_artifact(self.repo, self.archive, self.releases, self.commit, ARCH,
                                     run_id=RUN_ID, run_attempt=RUN_ATTEMPT)
        self.assertFalse((self.releases / self.commit).exists())

    def test_changed_archive_bytes_fail_manifest_validation_before_import(self):
        with zipfile.ZipFile(self.archive, "a") as bundle:
            bundle.writestr("extra.txt", "unlisted")
        with self.assertRaisesRegex(ValueError, "exactly match"):
            importer.import_artifact(self.repo, self.archive, self.releases, self.commit, ARCH,
                                     run_id=RUN_ID, run_attempt=RUN_ATTEMPT)
        self.assertFalse((self.releases / self.commit).exists())


if __name__ == "__main__":
    unittest.main()
