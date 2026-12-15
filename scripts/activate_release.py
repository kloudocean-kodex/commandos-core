"""Owner-operated activation of a reviewed, locally staged release.
Never invoked by public issues. Preserve the previous runtime for recovery.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from platform import machine
from stage_release import CONTRACT_PATH, validate_contract

TIMER = "commandos-nexus.timer"
SERVICE = "commandos-nexus.service"
HEARTBEAT_UNITS = ("commandos-heartbeat.service", "commandos-heartbeat.timer")
HEARTBEAT_SERVICE, HEARTBEAT_TIMER = HEARTBEAT_UNITS
ARTIFACT_REPOSITORY = "kloudocean-kodex/commandos-core"
ARTIFACT_REPOSITORY_ID = "1482647033"
ARTIFACT_WORKFLOW = ARTIFACT_REPOSITORY + "/.github/workflows/verification.yml"
ARTIFACT_SOURCE_REF = "refs/heads/phase4/persistent-release"
ARTIFACT_TRUSTED_ROOT_SHA256 = "b751601b8a079b8cbacff365715fa4f4dd769f90aed105cf517debc3903fcd91"
ARTIFACT_ARCHIVE = ".github-artifact.zip"
ARTIFACT_BUNDLE = ".github-attestation.jsonl"
ARTIFACT_TRUSTED_ROOT = ".github-trusted-root.jsonl"
ARTIFACT_PROOF = ".github-verification.json"
ARTIFACT_EVIDENCE_FILES = (ARTIFACT_ARCHIVE, ARTIFACT_BUNDLE, ARTIFACT_TRUSTED_ROOT, ARTIFACT_PROOF)
ARTIFACT_ARCHITECTURES = ("X64", "ARM64")
MIN_GH_VERSION = (2, 102, 0)
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_ARTIFACT_UNCOMPRESSED_BYTES = 128 * 1024 * 1024
MAX_ARTIFACT_MEMBERS = 512
MAX_ATTESTATION_BYTES = 16 * 1024 * 1024


def ctl(*args):
    subprocess.run(["systemctl", "--user", *args], check=True, timeout=270)


def host_architecture():
    value = machine().lower()
    if value in ("x86_64", "amd64", "x64"):
        return "X64"
    if value in ("aarch64", "arm64"):
        return "ARM64"
    raise ValueError("Unsupported release host architecture")


def gh_cli_version():
    result = subprocess.run(["gh", "--version"], check=True, capture_output=True,
                            text=True, timeout=10)
    match = re.search(r"\bgh version (\d+)\.(\d+)\.(\d+)\b", result.stdout)
    if not match:
        raise RuntimeError("Could not determine GitHub CLI version")
    version = tuple(map(int, match.groups()))
    if version < MIN_GH_VERSION:
        raise RuntimeError("GitHub CLI v2.102.0 or newer is required for exact signer-workflow verification")
    return ".".join(map(str, version))


def artifact_subject_name(commit, architecture, run_id, run_attempt):
    if (not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit)
            or architecture not in ARTIFACT_ARCHITECTURES
            or type(run_id) is not int or run_id < 1
            or type(run_attempt) is not int or run_attempt < 1):
        raise ValueError("Exact commit, architecture, run ID and attempt required")
    return f"commandos-runtime-{commit}-{architecture}-run-{run_id}-attempt-{run_attempt}"


def _safe_artifact_name(value, *, directory=False):
    if not isinstance(value, str) or "\\" in value or "\x00" in value or ":" in value:
        raise ValueError("Unsafe artifact path")
    if directory and value.endswith("/"):
        value = value[:-1]
    path = PurePosixPath(value)
    if (not value or path.is_absolute() or str(path) != value
            or any(part in ("", ".", "..") for part in path.parts)):
        raise ValueError("Unsafe artifact path")
    return value


def artifact_archive_files(archive):
    """Read a bounded, flat package archive without writing untrusted paths."""
    archive = Path(archive)
    if archive.is_symlink() or not archive.is_file() or archive.stat().st_size > MAX_ARTIFACT_BYTES:
        raise ValueError("Invalid or oversized GitHub artifact archive")
    files, directories = {}, set()
    try:
        with zipfile.ZipFile(archive) as bundle:
            entries = bundle.infolist()
            if not entries or len(entries) > MAX_ARTIFACT_MEMBERS:
                raise ValueError("Invalid artifact member count")
            expanded = 0
            for info in entries:
                is_directory = info.is_dir()
                name = _safe_artifact_name(info.filename, directory=is_directory)
                mode = stat.S_IFMT(info.external_attr >> 16)
                if info.flag_bits & 1 or mode not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ValueError("Encrypted, linked, or special artifact member")
                if is_directory:
                    if name in files or name in directories:
                        raise ValueError("Duplicate artifact path")
                    directories.add(name)
                    continue
                if mode == stat.S_IFDIR or name in files or name in directories:
                    raise ValueError("Duplicate or conflicting artifact path")
                expanded += info.file_size
                if info.file_size > MAX_ARTIFACT_UNCOMPRESSED_BYTES or expanded > MAX_ARTIFACT_UNCOMPRESSED_BYTES:
                    raise ValueError("Artifact expands beyond the allowed size")
                if info.file_size and info.compress_size == 0:
                    raise ValueError("Invalid compressed artifact member")
                files[name] = bundle.read(info)
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise ValueError("Unreadable GitHub artifact archive") from exc
    if "manifest.json" not in files or "release-package.json" not in files:
        raise ValueError("Artifact is missing its release manifest")
    try:
        manifest = json.loads(files["manifest.json"], object_pairs_hook=_unique_json_fields)
        if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
            raise ValueError("Invalid artifact file manifest")
        listed = {_safe_artifact_name(name) for name in manifest["files"]}
        if len(listed) != len(manifest["files"]) or set(files) != listed | {"manifest.json"}:
            raise ValueError("Artifact contents do not exactly match the staged manifest")
        contract = validate_contract(files[CONTRACT_PATH])
        expected = {CONTRACT_PATH, *(name for group in ("runtime", "heartbeat_units", "support", "tests")
                                     for name in contract[group])}
        expected.update("runtime/" + PurePosixPath(name).name for name in contract["runtime"])
        if listed != expected:
            raise ValueError("Artifact manifest differs from the release package contract")
        required_directories = {"/".join(PurePosixPath(name).parts[:index])
                                for name in files for index in range(1, len(PurePosixPath(name).parts))}
        if not directories <= required_directories:
            raise ValueError("Artifact contains an unexpected directory")
        return files
    except (json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError) as exc:
        raise ValueError("Invalid GitHub artifact manifest") from exc


def _unique_json_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def verify_artifact_attestation(archive, commit, architecture, *, run_id, run_attempt,
                                bundle=None, trusted_root=None):
    """Verify saved GitHub provenance offline against the exact source and signer."""
    expected_name = artifact_subject_name(commit, architecture, run_id, run_attempt)
    expected_invocation = (
        f"https://github.com/{ARTIFACT_REPOSITORY}/actions/runs/{run_id}/attempts/{run_attempt}")
    cli_version = gh_cli_version()
    archive = Path(archive)
    if (archive.is_symlink() or not archive.is_file()
            or archive.stat().st_size > MAX_ARTIFACT_BYTES):
        raise ValueError("Verified GitHub artifact archive required")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    bundle = Path(bundle) if bundle is not None else archive.parent / ARTIFACT_BUNDLE
    trusted_root = Path(trusted_root) if trusted_root is not None else archive.parent / ARTIFACT_TRUSTED_ROOT
    for path in (bundle, trusted_root):
        if (path.is_symlink() or not path.is_file() or path.stat().st_size == 0
                or path.stat().st_size > MAX_ATTESTATION_BYTES):
            raise ValueError("Saved GitHub attestation bundle and trusted root are required")
    trusted_root_digest = hashlib.sha256(trusted_root.read_bytes()).hexdigest()
    if trusted_root_digest != ARTIFACT_TRUSTED_ROOT_SHA256:
        raise ValueError("Saved GitHub trusted root differs from the independently pinned root")
    result = subprocess.run(
        ["gh", "attestation", "verify", str(archive), "--repo", ARTIFACT_REPOSITORY,
         "--signer-workflow", ARTIFACT_WORKFLOW, "--source-digest", commit,
         "--source-ref", ARTIFACT_SOURCE_REF,
         "--bundle", str(bundle), "--custom-trusted-root", str(trusted_root), "--format", "json"],
        check=True, capture_output=True, text=True, timeout=180,
    )
    try:
        attestations = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError("GitHub attestation verification returned invalid JSON") from exc
    for item in attestations if isinstance(attestations, list) else ():
        verification = item.get("verificationResult") if isinstance(item, dict) else None
        statement = verification.get("statement") if isinstance(verification, dict) else None
        if not isinstance(statement, dict) or statement.get("predicateType") != "https://slsa.dev/provenance/v1":
            continue
        predicate = statement.get("predicate")
        run_details = predicate.get("runDetails") if isinstance(predicate, dict) else None
        metadata = run_details.get("metadata") if isinstance(run_details, dict) else None
        if not isinstance(metadata, dict) or metadata.get("invocationId") != expected_invocation:
            continue
        signature = verification.get("signature") if isinstance(verification, dict) else None
        certificate = signature.get("certificate") if isinstance(signature, dict) else None
        if (not isinstance(certificate, dict)
                or str(certificate.get("sourceRepositoryIdentifier")) != ARTIFACT_REPOSITORY_ID):
            continue
        subjects = statement.get("subject")
        if not isinstance(subjects, list) or len(subjects) != 1 or not isinstance(subjects[0], dict):
            continue
        subject = subjects[0]
        digests = subject.get("digest")
        if (subject.get("name") == expected_name and isinstance(digests, dict)
                and digests.get("sha256") == digest):
            return {"repository": ARTIFACT_REPOSITORY, "workflow": ARTIFACT_WORKFLOW,
                    "commit": commit, "architecture": architecture, "sha256": digest,
                    "source_ref": ARTIFACT_SOURCE_REF, "run_id": run_id, "run_attempt": run_attempt,
                    "invocation_id": expected_invocation,
                    "repository_id": ARTIFACT_REPOSITORY_ID, "subject": expected_name,
                    "gh_version": cli_version,
                    "bundle_sha256": hashlib.sha256(bundle.read_bytes()).hexdigest(),
                    "trusted_root_sha256": trusted_root_digest}
    raise ValueError("Verified attestation did not bind the exact commit, architecture, and archive digest")


def verify_extracted_artifact(candidate, archive, commit, architecture):
    """Check staged bytes and retained evidence against the verified archive."""
    candidate = Path(candidate)
    if candidate.is_symlink() or not candidate.is_dir():
        raise ValueError("Invalid imported candidate directory")
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or architecture not in ARTIFACT_ARCHITECTURES:
        raise ValueError("Full source SHA and supported artifact architecture required")
    archive = Path(archive)
    if archive.resolve() != (candidate / ARTIFACT_ARCHIVE).resolve():
        raise ValueError("Attested archive must be retained beside the imported candidate")
    files = artifact_archive_files(archive)
    found = set()
    evidence = set()
    for path in candidate.rglob("*"):
        relative = path.relative_to(candidate).as_posix()
        if path.is_symlink():
            raise ValueError("Symlink in imported artifact")
        if path.is_dir():
            continue
        if relative in ARTIFACT_EVIDENCE_FILES:
            limit = MAX_ARTIFACT_BYTES if relative == ARTIFACT_ARCHIVE else MAX_ATTESTATION_BYTES
            if not path.is_file() or path.stat().st_size == 0 or path.stat().st_size > limit:
                raise ValueError("Invalid retained GitHub release evidence")
            evidence.add(relative)
            continue
        if not path.is_file() or relative not in files:
            raise ValueError("Unexpected imported artifact path")
        if path.read_bytes() != files[relative]:
            raise ValueError("Imported candidate differs from the attested archive: " + relative)
        found.add(relative)
    if found != set(files):
        raise ValueError("Imported candidate is incomplete")
    if evidence != set(ARTIFACT_EVIDENCE_FILES):
        raise ValueError("Imported candidate is missing retained GitHub recovery evidence")
    try:
        proof = json.loads((candidate / ARTIFACT_PROOF).read_text(encoding="utf-8"),
                           object_pairs_hook=_unique_json_fields)
        manifest = json.loads((candidate / "manifest.json").read_text(encoding="utf-8"),
                              object_pairs_hook=_unique_json_fields)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
        raise ValueError("Invalid retained GitHub verification record") from exc
    if not isinstance(proof, dict) or not isinstance(manifest, dict):
        raise ValueError("Invalid retained GitHub verification record")
    bundle = candidate / ARTIFACT_BUNDLE
    trusted_root = candidate / ARTIFACT_TRUSTED_ROOT
    archive_digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    run_id, run_attempt = proof.get("run_id"), proof.get("run_attempt")
    expected_name = artifact_subject_name(commit, architecture, run_id, run_attempt)
    expected_invocation = (
        f"https://github.com/{ARTIFACT_REPOSITORY}/actions/runs/{run_id}/attempts/{run_attempt}")
    version_match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(proof.get("verified_by_gh", "")))
    if (proof.get("schema") != 2
            or proof.get("repository") != ARTIFACT_REPOSITORY
            or proof.get("repository_id") != ARTIFACT_REPOSITORY_ID
            or proof.get("workflow") != ARTIFACT_WORKFLOW
            or proof.get("source_ref") != ARTIFACT_SOURCE_REF
            or proof.get("invocation_id") != expected_invocation
            or proof.get("commit") != commit or proof.get("commit") != manifest.get("commit")
            or proof.get("architecture") != architecture
            or proof.get("subject") != expected_name
            or proof.get("artifact_sha256") != archive_digest
            or proof.get("attestation_bundle_sha256") != hashlib.sha256(bundle.read_bytes()).hexdigest()
            or proof.get("trusted_root_sha256") != ARTIFACT_TRUSTED_ROOT_SHA256
            or hashlib.sha256(trusted_root.read_bytes()).hexdigest() != ARTIFACT_TRUSTED_ROOT_SHA256
            or not version_match or tuple(map(int, version_match.groups())) < MIN_GH_VERSION):
        raise ValueError("Retained evidence does not bind the approved repository, subject, archive, and source")


def validate(candidate, commit):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Full reviewed commit required")
    if candidate.name != commit or candidate.is_symlink() or not candidate.is_dir():
        raise ValueError("Invalid candidate")
    manifest_path = candidate / "manifest.json"
    if manifest_path.is_symlink():
        raise ValueError("Invalid manifest")
    m = json.loads(manifest_path.read_text())
    contract_path = candidate / CONTRACT_PATH
    if contract_path.is_symlink() or not contract_path.is_file():
        raise ValueError("Invalid release package contract")
    contract_raw = contract_path.read_bytes()
    contract = validate_contract(contract_raw)
    if set(PurePosixPath(name).name for name in contract["heartbeat_units"]) != set(HEARTBEAT_UNITS):
        raise ValueError("Unsupported heartbeat unit set")
    expected_files = {CONTRACT_PATH, *(name for group in ("runtime", "heartbeat_units", "support", "tests")
                                       for name in contract[group])}
    expected_files.update("runtime/" + PurePosixPath(name).name for name in contract["runtime"])
    if not isinstance(m.get("files"), dict):
        raise ValueError("Invalid staging file manifest")
    if (m.get("schema") != 2 or m.get("commit") != commit or m.get("tests") != "passed"
            or m.get("installed_runtime_smoke") != "passed"
            or m.get("contract_sha256") != hashlib.sha256(contract_raw).hexdigest()
            or m.get("activated") is not False or set(m.get("files", {})) != expected_files):
        raise ValueError("Invalid staging manifest")
    for name, digest in m["files"].items():
        p = candidate / name
        if any((candidate / parent).is_symlink() for parent in Path(name).parents if str(parent) != "."):
            raise ValueError("Symlink directory")
        if p.is_symlink() or not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != digest:
            raise ValueError("Candidate integrity mismatch: " + name)
    for source_name in contract["runtime"]:
        installed_name = "runtime/" + PurePosixPath(source_name).name
        if m["files"].get(source_name) != m["files"].get(installed_name):
            raise ValueError("Flattened runtime differs from its pinned source: " + source_name)
    return m


def probe(root):
    started = dt.datetime.now(dt.timezone.utc)
    ctl("start", SERVICE)
    snapshot = json.loads((root / "state/status.json").read_text())
    if (snapshot.get("worker_status") != "online" or
            snapshot.get("installed_commit") != (root / "runtime/installed-commit").read_text().strip() or
            dt.datetime.fromisoformat(snapshot["updated_at"]) < started):
        raise RuntimeError("No fresh online worker snapshot")


def unit_directory(root):
    if root.resolve() == (Path.home() / "commandos").resolve():
        return Path.home() / ".config/systemd/user"
    return root / "systemd-user"


def heartbeat_files(directory):
    files = {}
    for name in HEARTBEAT_UNITS:
        entry = directory / name
        if entry.is_symlink() or (entry.exists() and not entry.is_file()):
            raise ValueError("Unexpected heartbeat unit path: " + name)
        if entry.is_file():
            files[name] = entry.read_bytes()
    return files


def runtime_hashes(runtime):
    paths = [*runtime.glob("*.py"), runtime / "installed-commit"]
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}


def expected_runtime_hashes(manifest, commit):
    expected = {PurePosixPath(name).name: digest for name, digest in manifest["files"].items()
                if name.startswith("runtime/")}
    expected["installed-commit"] = hashlib.sha256((commit + "\n").encode()).hexdigest()
    return expected


def stop_heartbeat(directory):
    files = heartbeat_files(directory)
    if HEARTBEAT_TIMER in files:
        ctl("stop", HEARTBEAT_TIMER)
    if HEARTBEAT_SERVICE in files:
        ctl("stop", HEARTBEAT_SERVICE)


def sync_heartbeat(directory, expected, other, *, enable=True):
    """Reconcile only the reviewed heartbeat unit pair with the selected runtime."""
    current = heartbeat_files(directory)
    for name, raw in current.items():
        if raw not in (expected.get(name), other.get(name)):
            raise ValueError("Unexpected heartbeat unit content: " + name)
    if expected and set(expected) != set(HEARTBEAT_UNITS):
        raise ValueError("Incomplete heartbeat unit pair")
    if not expected and not current:
        return
    if not expected and HEARTBEAT_TIMER in current:
        ctl("disable", HEARTBEAT_TIMER)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, raw in expected.items():
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".heartbeat-", delete=False) as stream:
            staged = Path(stream.name)
            try:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                staged.replace(directory / name)
            finally:
                staged.unlink(missing_ok=True)
    for name in current.keys() - expected.keys():
        (directory / name).unlink()
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    ctl("daemon-reload")
    if expected and enable:
        ctl("enable", "--now", HEARTBEAT_TIMER)
        ctl("is-enabled", "--quiet", HEARTBEAT_TIMER)
        ctl("is-active", "--quiet", HEARTBEAT_TIMER)


def activate(root, commit, *, verify_rollback=False, authorize=None):
    import fcntl
    root = Path(root)
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Full reviewed commit required")
    runtime = root / "runtime"
    candidate = root / "releases" / commit
    backups = root / "runtime-backups"
    with (root / ".activate.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        m = validate(candidate, commit)
        artifact = candidate / ARTIFACT_ARCHIVE
        architecture = host_architecture()
        verify_extracted_artifact(candidate, artifact, commit, architecture)
        proof = json.loads((candidate / ARTIFACT_PROOF).read_text(encoding="utf-8"),
                           object_pairs_hook=_unique_json_fields)
        if not isinstance(proof, dict):
            raise ValueError("Invalid retained GitHub verification record")
        verify_artifact_attestation(artifact, commit, architecture,
                                    run_id=proof.get("run_id"), run_attempt=proof.get("run_attempt"))
        contract = validate_contract((candidate / CONTRACT_PATH).read_bytes())
        if runtime.is_symlink() or not runtime.is_dir():
            raise ValueError("Existing runtime required")
        old = (runtime / "installed-commit").read_text().strip()
        if not re.fullmatch(r"[0-9a-f]{40}", old) or old == commit:
            raise ValueError("Invalid previous version or already installed")
        previous_hashes = runtime_hashes(runtime) if verify_rollback else None
        backup = backups / old
        failed = backups / (commit + ".failed")
        if backup.exists() or failed.exists() or backup.is_symlink() or failed.is_symlink():
            raise FileExistsError("Existing recovery path; inspect before proceeding")
        units = unit_directory(root)
        previous_heartbeat = heartbeat_files(runtime / "systemd")
        next_heartbeat = heartbeat_files(candidate / "systemd")
        if heartbeat_files(units) != previous_heartbeat or (previous_heartbeat and
                set(previous_heartbeat) != set(HEARTBEAT_UNITS)):
            raise ValueError("Installed heartbeat units differ from the runtime")
        if previous_heartbeat:
            ctl("is-enabled", "--quiet", HEARTBEAT_TIMER)
            ctl("is-active", "--quiet", HEARTBEAT_TIMER)
        ctl("is-active", TIMER)
        backups.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".activation-", dir=root) as tmp:
            prepared = Path(tmp) / "runtime"
            prepared.mkdir(mode=0o700)
            for source_name in contract["runtime"]:
                name = PurePosixPath(source_name).name
                raw = (candidate / "runtime" / name).read_bytes()
                if hashlib.sha256(raw).hexdigest() != m["files"]["runtime/" + name]:
                    raise ValueError("Candidate changed after verification")
                p = prepared / name
                p.write_bytes(raw)
                p.chmod(0o700)
            packaged_units = prepared / "systemd"
            packaged_units.mkdir(mode=0o700)
            for name, raw in next_heartbeat.items():
                if hashlib.sha256(raw).hexdigest() != m["files"]["systemd/" + name]:
                    raise ValueError("Candidate heartbeat unit changed after verification")
                path = packaged_units / name
                path.write_bytes(raw)
                path.chmod(0o600)
            (prepared / "installed-commit").write_text(commit + "\n")
            smoke = ("import importlib, sys; "
                     "[importlib.import_module(name) for name in sys.argv[1:]]; "
                     "import archive_ingest; from integration_demo import run_demo; run_demo()")
            subprocess.run([sys.executable, "-B", "-c", smoke, *contract["smoke_imports"]],
                           cwd=prepared, check=True, timeout=60,
                           env={"PATH": os.defpath, "HOME": str(tmp), "LANG": "C.UTF-8"})
            if authorize is not None:
                authorize()
            def stop():
                ctl("stop", TIMER)
                ctl("stop", SERVICE)
                stop_heartbeat(units)

            def install(*, enable_heartbeat=True):
                stop()
                runtime.rename(backup)
                prepared.rename(runtime)
                if runtime_hashes(runtime) != expected_runtime_hashes(m, commit):
                    raise RuntimeError("Installed runtime bytes differ from the attested release")
                probe(root)
                sync_heartbeat(units, next_heartbeat, previous_heartbeat, enable=enable_heartbeat)
                if heartbeat_files(units) != next_heartbeat:
                    raise RuntimeError("Installed heartbeat units differ from the attested release")
                ctl("start", TIMER)

            def restore(save):
                stop()
                if backup.exists():
                    if runtime.exists():
                        runtime.rename(save)
                    backup.rename(runtime)
                sync_heartbeat(units, previous_heartbeat, next_heartbeat)
                ctl("start", TIMER)

            rollback = None
            try:
                install(enable_heartbeat=not verify_rollback)
                if verify_rollback:
                    restore(prepared)
                    probe(root)
                    ctl("is-active", "--quiet", TIMER)
                    if (runtime_hashes(runtime) != previous_hashes
                            or heartbeat_files(units) != previous_heartbeat):
                        raise RuntimeError("Restored runtime or heartbeat unit mismatch")
                    rollback = {"revision": old, "worker_online": True,
                                "heartbeat_units_restored": True, "runtime_hashes_match": True,
                                "runtime_files_verified": len(previous_hashes),
                                "observed_at": dt.datetime.now(dt.timezone.utc).isoformat()}
                    install()
            except BaseException:
                # If recovery itself fails, retain both paths for the controller's pending recovery.
                restore(failed)
                raise
        return {"installed": commit, "previous": old, "backup": str(backup), "rollback": rollback}


if __name__ == "__main__":
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--commit", required=True)
    args = p.parse_args()
    print(json.dumps(activate(Path.home() / "commandos", args.commit)))
