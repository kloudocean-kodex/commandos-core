#!/usr/bin/env python3
"""Replace the installed RELEASE modules between two reviewed Git revisions."""

import argparse
from contextlib import ExitStack
import ctypes
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile

from activate_release import ctl
from release_controller import syncdir
from release_controller_attestation import MODULES, inspect, read_regular, reference_file, verify_revision

SERVICE = "commandos-release.service"
TIMER = "commandos-release.timer"
AT_FDCWD = -100
RENAME_EXCHANGE = 2


def exchange(first, second):
    """Atomically exchange two directories on the same Linux filesystem."""
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(AT_FDCWD, os.fsencode(first), AT_FDCWD, os.fsencode(second), RENAME_EXCHANGE):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def properties(unit, *names):
    result = subprocess.run(["systemctl", "--user", "show", unit, "--property", ",".join(names)],
                            check=True, capture_output=True, text=True, timeout=15)
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def verify_units(repo, revision, candidate, unit_dir):
    for unit in (TIMER, SERVICE):
        expected = reference_file(repo, revision, "systemd/" + unit)
        if expected != reference_file(repo, candidate, "systemd/" + unit):
            raise ValueError(f"{unit} differs between revisions; module-only maintenance cannot proceed")
        expected_path = unit_dir / unit
        state = properties(unit, "FragmentPath", "DropInPaths", "NeedDaemonReload")
        if (state.get("FragmentPath") != str(expected_path) or state.get("DropInPaths") != ""
                or state.get("NeedDaemonReload") != "no" or read_regular(expected_path) != expected):
            raise RuntimeError(f"{unit} does not match the reviewed unit")


def check_idle(root, repo, revision, runtime=None):
    report = inspect(root, repo, revision)
    installed = report["runtime_marker"]
    if (not installed or (runtime is not None and installed != runtime)
            or report["controller_transaction_state"] not in ("activated", "absent", "failed-recovered")
            or report["desired_revision_state"] not in ("matches-runtime", "absent")):
        raise RuntimeError("Runtime or release state requires reconciliation before maintenance")
    return report


def verify_service():
    ctl("start", SERVICE)
    state = properties(SERVICE, "ActiveState", "Result", "ExecMainStatus")
    if state != {"ActiveState": "inactive", "Result": "success", "ExecMainStatus": "0"}:
        raise RuntimeError("Release service did not finish successfully")


def maintain(root, repo, previous, candidate, unit_dir):
    verify_revision(repo, previous)
    verify_revision(repo, candidate)
    control = root / "release-controller"
    current = control / "bin"
    verify_units(repo, previous, candidate, unit_dir)
    ctl("is-enabled", "--quiet", TIMER)
    ctl("is-active", "--quiet", TIMER)
    existing = check_idle(root, repo, candidate)
    runtime = existing["runtime_marker"]
    if existing["controller_matches_reference"]:
        return {"status": "already-installed", "candidate": candidate, "runtime": runtime}
    if not inspect(root, repo, previous)["controller_matches_reference"]:
        raise RuntimeError("Installed modules do not match the reviewed previous revision")

    # Prepare and retain an exchange partner under the same filesystem as the live modules.
    backup = Path(tempfile.mkdtemp(prefix=".modules-", dir=control)) / f"modules-{previous}"
    backup.mkdir(mode=0o700)
    for name in MODULES:
        raw = reference_file(repo, candidate, "scripts/" + name)
        compile(raw, name, "exec")
        file = backup / name
        with file.open("wb") as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
    syncdir(backup)
    syncdir(backup.parent)
    syncdir(control)

    changed = False
    try:
        ctl("stop", TIMER)
        with ExitStack() as locks:
            for file in (control / "lock", root / ".release-coordinator.lock", root / ".activate.lock"):
                fd = os.open(file, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                lock = locks.enter_context(os.fdopen(fd, "w"))
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = properties(SERVICE, "ActiveState", "Job")
            if release.get("ActiveState") != "inactive" or release.get("Job") != "":
                raise RuntimeError("Release service still has work in progress")
            if not check_idle(root, repo, previous, runtime)["controller_matches_reference"]:
                raise RuntimeError("Previous modules changed during preparation")
            exchange(current, backup)
            changed = True
            syncdir(backup.parent)
            syncdir(control)
        if not check_idle(root, repo, candidate, runtime)["controller_matches_reference"]:
            raise RuntimeError("Candidate modules failed post-exchange attestation")
        verify_service()
        ctl("start", TIMER)
        ctl("is-active", "--quiet", TIMER)
    except BaseException:
        try:
            if changed:
                exchange(current, backup)
                syncdir(backup.parent)
                syncdir(control)
        finally:
            ctl("start", TIMER)
        raise
    return {"status": "updated", "candidate": candidate, "runtime": runtime, "backup": str(backup)}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--previous", required=True, help="Reviewed full SHA of the installed modules")
    parser.add_argument("--candidate", required=True, help="Reviewed full SHA of the replacement modules")
    args = parser.parse_args()
    result = maintain(Path.home() / "commandos", args.repo, args.previous, args.candidate,
                      Path.home() / ".config/systemd/user")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
