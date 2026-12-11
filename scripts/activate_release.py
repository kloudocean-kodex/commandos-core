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
import subprocess
import sys
import tempfile
from stage_release import CONTRACT_PATH, validate_contract

TIMER = "commandos-nexus.timer"
SERVICE = "commandos-nexus.service"
HEARTBEAT_UNITS = ("commandos-heartbeat.service", "commandos-heartbeat.timer")
HEARTBEAT_SERVICE, HEARTBEAT_TIMER = HEARTBEAT_UNITS


def ctl(*args):
    subprocess.run(["systemctl", "--user", *args], check=True, timeout=270)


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


def activate(root, commit, *, verify_rollback=False):
    import fcntl
    root = Path(root)
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Full reviewed commit required")
    runtime = root / "runtime"
    candidate = root / "releases" / commit
    backups = root / "runtime-backups"
    backups.mkdir(mode=0o700, exist_ok=True)
    with (root / ".activate.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        m = validate(candidate, commit)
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
            def stop():
                ctl("stop", TIMER)
                ctl("stop", SERVICE)
                stop_heartbeat(units)

            def install(*, enable_heartbeat=True):
                stop()
                runtime.rename(backup)
                prepared.rename(runtime)
                probe(root)
                sync_heartbeat(units, next_heartbeat, previous_heartbeat, enable=enable_heartbeat)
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
