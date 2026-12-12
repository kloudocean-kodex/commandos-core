"""Verify and atomically import an exact GitHub runtime package artifact."""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import tempfile

from activate_release import (ARTIFACT_ARCHIVE, ARTIFACT_ARCHITECTURES, ARTIFACT_BUNDLE,
                              ARTIFACT_PROOF, ARTIFACT_REPOSITORY, ARTIFACT_TRUSTED_ROOT,
                              ARTIFACT_SOURCE_REF, MAX_ATTESTATION_BYTES, MAX_ARTIFACT_BYTES,
                              artifact_subject_name,
                              artifact_archive_files, gh_cli_version, verify_artifact_attestation,
                              verify_extracted_artifact)
from stage_release import _stage_lock


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, timeout=60).stdout


def _release_evidence_module(repo):
    path = Path(repo) / "scripts" / "release_evidence.py"
    if path.is_symlink() or not path.is_file():
        raise ValueError("Reviewed release evidence verifier is unavailable")
    spec = importlib.util.spec_from_file_location("commandos_release_evidence", path)
    if spec is None or spec.loader is None:
        raise ValueError("Reviewed release evidence verifier could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_release_run(repo, commit, run_id, run_attempt):
    evidence = _release_evidence_module(repo).verify_run(commit, run_id, run_attempt)
    if (evidence.get("status") != "ci-evidence-verified"
            or evidence.get("revision") != commit or evidence.get("run_id") != run_id
            or evidence.get("run_attempt") != run_attempt
            or evidence.get("deployment_authorized") is not False):
        raise ValueError("Exact release CI attempt did not verify")
    return evidence


def verify_artifact_metadata(repo, artifact_id, commit, architecture, run_id, run_attempt):
    if not isinstance(artifact_id, str) or not artifact_id.isascii() or not artifact_id.isdecimal():
        raise ValueError("GitHub Actions artifact ID must be numeric")
    artifact = _release_evidence_module(repo).fetch(f"/actions/artifacts/{artifact_id}")
    workflow_run = artifact.get("workflow_run") if isinstance(artifact, dict) else None
    expected_name = artifact_subject_name(commit, architecture, run_id, run_attempt)
    if (not isinstance(workflow_run, dict) or str(artifact.get("id")) != artifact_id
            or artifact.get("name") != expected_name or artifact.get("expired") is not False
            or workflow_run.get("id") != run_id or workflow_run.get("head_sha") != commit
            or workflow_run.get("head_branch") != "phase4/persistent-release"):
        raise ValueError("Artifact ID does not belong to the exact release CI attempt")
    return artifact


def download_artifact_archive(artifact_id, destination, *, repo, commit, architecture,
                              run_id, run_attempt):
    if not isinstance(artifact_id, str) or not artifact_id.isascii() or not artifact_id.isdecimal():
        raise ValueError("GitHub Actions artifact ID must be numeric")
    verify_artifact_metadata(repo, artifact_id, commit, architecture, run_id, run_attempt)
    gh_cli_version()
    result = subprocess.run(
        ["gh", "api", f"repos/{ARTIFACT_REPOSITORY}/actions/artifacts/{artifact_id}/zip"],
        check=True, capture_output=True, timeout=180,
    )
    if not result.stdout or len(result.stdout) > 64 * 1024 * 1024:
        raise ValueError("GitHub returned an empty or oversized artifact archive")
    destination = Path(destination)
    with destination.open("xb") as stream:
        stream.write(result.stdout)
        stream.flush()
        os.fsync(stream.fileno())
    destination.chmod(0o600)
    return destination


def download_attestation_material(archive):
    """Collect GitHub's native offline bundle and Sigstore/GitHub trusted roots."""
    gh_cli_version()
    archive = Path(archive)
    if archive.is_symlink() or not archive.is_file() or archive.stat().st_size > MAX_ARTIFACT_BYTES:
        raise ValueError("Invalid or oversized GitHub artifact archive")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix="commandos-attestation-") as temporary:
        subprocess.run(
            ["gh", "attestation", "download", str(archive), "--repo", ARTIFACT_REPOSITORY],
            check=True, capture_output=True, text=True, timeout=180, cwd=temporary,
        )
        bundle_name = f"sha256-{digest}.jsonl" if os.name == "nt" else f"sha256:{digest}.jsonl"
        bundle = Path(temporary) / bundle_name
        if (bundle.is_symlink() or not bundle.is_file() or bundle.stat().st_size == 0
                or bundle.stat().st_size > MAX_ATTESTATION_BYTES):
            raise ValueError("GitHub did not return a bounded attestation bundle for this artifact")
        bundle_bytes = bundle.read_bytes()
    trusted_root = subprocess.run(
        ["gh", "attestation", "trusted-root"],
        check=True, capture_output=True, timeout=180,
    ).stdout
    if not trusted_root or len(trusted_root) > MAX_ATTESTATION_BYTES:
        raise ValueError("GitHub CLI returned an empty or oversized trusted root")
    return bundle_bytes, trusted_root


def import_artifact(repo, archive, releases, commit, architecture, *, run_id, run_attempt,
                    artifact_id=None):
    if architecture not in ARTIFACT_ARCHITECTURES:
        raise ValueError("Select X64 or ARM64 from the artifact name")
    repo = Path(repo).resolve()
    archive = Path(archive)
    if archive.is_symlink():
        raise ValueError("Artifact archive must not be a symlink")
    archive = archive.resolve()
    releases = Path(releases)
    if releases.is_symlink():
        raise ValueError("Release directory must not be a symlink")
    releases.mkdir(mode=0o700, parents=True, exist_ok=True)
    releases = releases.resolve()
    if _git(repo, "rev-parse", "--verify", "HEAD^{commit}").decode().strip() != commit:
        raise ValueError("Reviewed checkout must be at the artifact source commit")
    if _git(repo, "status", "--porcelain", "--untracked-files=no").strip():
        raise ValueError("Reviewed checkout has tracked changes")
    verify_release_run(repo, commit, run_id, run_attempt)
    if artifact_id is not None:
        verify_artifact_metadata(repo, artifact_id, commit, architecture, run_id, run_attempt)

    target = releases / commit
    if target.exists() or target.is_symlink():
        raise FileExistsError("Candidate already exists; never overwrite an imported release")
    files = artifact_archive_files(archive)
    bundle_bytes, trusted_root_bytes = download_attestation_material(archive)
    if len(bundle_bytes) > MAX_ATTESTATION_BYTES or len(trusted_root_bytes) > MAX_ATTESTATION_BYTES:
        raise ValueError("GitHub release evidence exceeds the allowed size")
    with tempfile.TemporaryDirectory(prefix=".artifact-evidence-", dir=releases) as evidence_temp:
        evidence_root = Path(evidence_temp)
        bundle_path, trusted_root_path = evidence_root / ARTIFACT_BUNDLE, evidence_root / ARTIFACT_TRUSTED_ROOT
        bundle_path.write_bytes(bundle_bytes)
        trusted_root_path.write_bytes(trusted_root_bytes)
        bundle_path.chmod(0o600)
        trusted_root_path.chmod(0o600)
        proof = verify_artifact_attestation(archive, commit, architecture,
                                            run_id=run_id, run_attempt=run_attempt,
                                            bundle=bundle_path, trusted_root=trusted_root_path)
    with _stage_lock(releases / ".stage.lock"):
        if target.exists() or target.is_symlink():
            raise FileExistsError("Candidate already exists; never overwrite an imported release")
        with tempfile.TemporaryDirectory(prefix=".artifact-import-", dir=releases) as temporary:
            candidate = Path(temporary) / commit
            candidate.mkdir(mode=0o700)
            for name, raw in files.items():
                path = candidate.joinpath(*PurePosixPath(name).parts)
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                path.chmod(0o700 if name.startswith("runtime/") else 0o600)
            from activate_release import validate
            from reconcile_release import verify_candidate_sources

            validate(candidate, commit)
            verify_candidate_sources(repo, candidate, commit)
            artifact_copy = candidate / ARTIFACT_ARCHIVE
            with archive.open("rb") as source, artifact_copy.open("xb") as destination:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    destination.write(chunk)
                destination.flush()
                os.fsync(destination.fileno())
            artifact_copy.chmod(0o600)
            evidence = {
                ARTIFACT_BUNDLE: bundle_bytes,
                ARTIFACT_TRUSTED_ROOT: trusted_root_bytes,
            }
            for name, raw in evidence.items():
                path = candidate / name
                with path.open("xb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                path.chmod(0o600)
            proof_record = {
                "schema": 2,
                "repository": proof["repository"],
                "repository_id": proof["repository_id"],
                "workflow": proof["workflow"],
                "source_ref": proof["source_ref"],
                "invocation_id": proof["invocation_id"],
                "commit": proof["commit"],
                "architecture": proof["architecture"],
                "run_id": proof["run_id"],
                "run_attempt": proof["run_attempt"],
                "subject": proof["subject"],
                "artifact_sha256": proof["sha256"],
                "attestation_bundle_sha256": proof["bundle_sha256"],
                "trusted_root_sha256": proof["trusted_root_sha256"],
                "verified_by_gh": proof["gh_version"],
            }
            proof_path = candidate / ARTIFACT_PROOF
            with proof_path.open("x", encoding="utf-8") as stream:
                json.dump(proof_record, stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            proof_path.chmod(0o600)
            verify_extracted_artifact(candidate, artifact_copy, commit, architecture)
            if target.exists() or target.is_symlink():
                raise FileExistsError("Candidate appeared during import; refusing overwrite")
            candidate.rename(target)
            if hasattr(os, "O_DIRECTORY"):
                descriptor = os.open(releases, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
    return {"candidate": str(target), "commit": commit, "architecture": architecture,
            "run_id": run_id, "run_attempt": run_attempt, "artifact_id": artifact_id,
            "invocation_id": proof["invocation_id"],
            "artifact_sha256": proof["sha256"], "subject": proof["subject"],
            "gh_version": proof["gh_version"], "repository_id": proof["repository_id"],
            "attestation_bundle_sha256": proof["bundle_sha256"],
            "trusted_root_sha256": proof["trusted_root_sha256"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--archive", type=Path, help="Raw GitHub Actions artifact ZIP")
    source.add_argument("--artifact-id", help="Download the exact artifact ID through gh api")
    parser.add_argument("--releases", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--architecture", required=True, choices=ARTIFACT_ARCHITECTURES)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--run-attempt", type=int, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if args.archive:
        result = import_artifact(args.repo, args.archive, args.releases, args.commit, args.architecture,
                                 run_id=args.run_id, run_attempt=args.run_attempt)
    else:
        releases = args.releases
        if releases.is_symlink():
            raise ValueError("Release directory must not be a symlink")
        releases.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".artifact-download-", dir=releases) as temporary:
            archive = download_artifact_archive(
                args.artifact_id, Path(temporary) / "artifact.zip", repo=args.repo, commit=args.commit,
                architecture=args.architecture, run_id=args.run_id, run_attempt=args.run_attempt)
            result = import_artifact(args.repo, archive, releases, args.commit, args.architecture,
                                     run_id=args.run_id, run_attempt=args.run_attempt,
                                     artifact_id=args.artifact_id)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
