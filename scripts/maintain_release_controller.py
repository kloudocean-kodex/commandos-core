#!/usr/bin/env python3
"""Replace the installed RELEASE modules between two reviewed Git revisions."""

import argparse
from contextlib import ExitStack, contextmanager
import ctypes
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import time

from activate_release import ctl
from release_controller import syncdir
from release_controller_attestation import (MODULES, modules_for_revision, digest, inspect,
                                            read_regular, reference_file, verify_revision)

SERVICE = "commandos-release.service"
TIMER = "commandos-release.timer"
AT_FDCWD = -100
RENAME_EXCHANGE = 2
RECOVERY_TIMER_RESTORE_TIMEOUT = 30


@contextmanager
def maintenance_guard(root):
    """Serialize the full maintenance/recovery transaction across service checks."""
    import fcntl
    path = Path(root) / ".release-maintenance.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def exchange(first, second):
    """Atomically exchange two directories on the same Linux filesystem."""
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(AT_FDCWD, os.fsencode(first), AT_FDCWD, os.fsencode(second), RENAME_EXCHANGE):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def properties(unit, *names, timeout=15):
    result = subprocess.run(["systemctl", "--user", "show", unit, "--property", ",".join(names)],
                            check=True, capture_output=True, text=True, timeout=timeout)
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


def write_transaction(path, data):
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".maintenance-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        syncdir(path.parent)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def module_directory_matches(directory, repo, revision):
    try:
        for name in modules_for_revision(repo, revision):
            expected = reference_file(repo, revision, "scripts/" + name)
            if digest(read_regular(directory / name)) != digest(expected):
                return False
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _transaction_backup(control, transaction):
    relative = transaction.get("backup")
    if not isinstance(relative, str) or "\\" in relative:
        raise ValueError("Invalid maintenance backup path")
    path = PurePosixPath(relative)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError("Invalid maintenance backup path")
    backup = control.joinpath(*path.parts)
    if backup.is_symlink() or any(parent.is_symlink() for parent in backup.parents if parent != control.parent):
        raise ValueError("Unsafe maintenance backup path")
    if control not in backup.parents:
        raise ValueError("Maintenance backup escaped controller directory")
    return backup


def _recover_interrupted(root, repo, unit_dir):
    """Recover a SIGKILLed maintenance run before considering another update."""
    control = root / "release-controller"
    pending = []
    for path in control.glob("maintenance-*.json"):
        if path.is_symlink():
            raise ValueError("Unsafe maintenance transaction record")
        try:
            data = json.loads(read_regular(path))
        except FileNotFoundError:
            continue
        if isinstance(data, dict) and data.get("status") == "pending":
            pending.append((path, data))
    if not pending:
        return None
    if len(pending) != 1:
        raise RuntimeError("Multiple interrupted maintenance transactions require owner review")
    record_path, transaction = pending[0]
    previous, candidate = transaction.get("previous"), transaction.get("candidate")
    if (not isinstance(previous, str) or not isinstance(candidate, str) or previous == candidate
            or transaction.get("timer_was_active") is not True):
        raise ValueError("Invalid interrupted maintenance transaction")
    verify_revision(repo, previous)
    verify_revision(repo, candidate)
    verify_units(repo, previous, candidate, unit_dir)
    backup = _transaction_backup(control, transaction)
    runtime = transaction.get("runtime")
    if not isinstance(runtime, str) or not re.fullmatch(r"[0-9a-f]{40}", runtime):
        raise ValueError("Invalid interrupted runtime marker")
    current = control / "bin"
    if not module_directory_matches(current, repo, previous) and not module_directory_matches(current, repo, candidate):
        raise RuntimeError("Interrupted controller modules match neither reviewed revision")

    timer_stopped = False
    try:
        with ExitStack() as locks:
            import fcntl
            for file in (control / "lock", root / ".release-coordinator.lock", root / ".activate.lock"):
                fd = os.open(file, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                lock = locks.enter_context(os.fdopen(fd, "w"))
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = properties(SERVICE, "ActiveState", "Job")
            if release.get("ActiveState") != "inactive" or release.get("Job") != "":
                raise RuntimeError("Release service still has work in progress")
            # The journal exists before stopping the timer. First acquire every
            # cooperating lock and prove the service idle, so a lock conflict or
            # active job cannot strand the timer in the stopped state.
            ctl("stop", TIMER)
            timer_stopped = True
            release = properties(SERVICE, "ActiveState", "Job")
            if release.get("ActiveState") != "inactive" or release.get("Job") != "":
                raise RuntimeError("Release service started while recovery stopped its timer")
            report = check_idle(root, repo, previous, runtime)
            if not module_directory_matches(current, repo, previous):
                if (not module_directory_matches(backup, repo, previous)
                        or not module_directory_matches(current, repo, candidate)):
                    raise RuntimeError("Interrupted maintenance backup cannot safely restore the previous controller")
                exchange(current, backup)
                syncdir(backup.parent)
                syncdir(control)
            if not inspect(root, repo, previous)["controller_matches_reference"]:
                raise RuntimeError("Previous controller did not verify after interrupted maintenance recovery")
        verify_service()
        ctl("start", TIMER)
        ctl("is-active", "--quiet", TIMER)
        timer_stopped = False
    except BaseException as recovery_error:
        if timer_stopped and module_directory_matches(current, repo, previous):
            try:
                deadline = time.monotonic() + RECOVERY_TIMER_RESTORE_TIMEOUT
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RuntimeError("Release service stayed busy; recovery timer remains stopped")
                    release = properties(SERVICE, "ActiveState", "Job", timeout=min(15, remaining))
                    if release.get("ActiveState") == "inactive" and release.get("Job") == "":
                        ctl("start", TIMER)
                        ctl("is-active", "--quiet", TIMER)
                        timer_stopped = False
                        break
                    time.sleep(0.25)
            except BaseException as timer_error:
                raise RuntimeError(
                    f"Interrupted controller recovery failed ({recovery_error}); "
                    f"could not safely restore the release timer ({timer_error})"
                ) from recovery_error
        elif timer_stopped:
            raise RuntimeError(
                f"Interrupted controller recovery failed ({recovery_error}); "
                "the previous controller is not verified live, so the release timer remains stopped "
                "and the pending transaction requires owner recovery"
            ) from recovery_error
        raise
    transaction.update({"status": "failed-recovered", "phase": "restored-previous-controller",
                        "recovered_at_unix": int(time.time()), "runtime": report["runtime_marker"]})
    write_transaction(record_path, transaction)
    return {"status": "interrupted-maintenance-recovered", "previous": previous,
            "candidate": candidate, "runtime": report["runtime_marker"]}


def recover_interrupted(root, repo, unit_dir):
    root = Path(root)
    with maintenance_guard(root):
        return _recover_interrupted(root, repo, unit_dir)


def _maintain_locked(root, repo, previous, candidate, unit_dir):
    root = Path(root)
    recovered = _recover_interrupted(root, repo, unit_dir)
    if recovered is not None:
        return recovered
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
    for name in modules_for_revision(repo, candidate):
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

    transaction_path = control / f"maintenance-{candidate}-{time.time_ns()}.json"
    transaction = {
        "schema": 1,
        "status": "pending",
        "phase": "prepared",
        "previous": previous,
        "candidate": candidate,
        "runtime": runtime,
        "backup": backup.relative_to(control).as_posix(),
        "timer_was_active": True,
        "started_at_unix": int(time.time()),
    }
    write_transaction(transaction_path, transaction)
    changed = False
    try:
        ctl("stop", TIMER)
        with ExitStack() as locks:
            import fcntl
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
            transaction["phase"] = "exchanged"
            write_transaction(transaction_path, transaction)
        if not check_idle(root, repo, candidate, runtime)["controller_matches_reference"]:
            raise RuntimeError("Candidate modules failed post-exchange attestation")
        verify_service()
        ctl("start", TIMER)
        ctl("is-active", "--quiet", TIMER)
        transaction.update({"status": "completed", "phase": "verified-and-restored-timer",
                            "completed_at_unix": int(time.time())})
        write_transaction(transaction_path, transaction)
    except BaseException as exc:
        try:
            previous_active = module_directory_matches(current, repo, previous)
            candidate_active = module_directory_matches(current, repo, candidate)
            if not previous_active:
                if not module_directory_matches(backup, repo, previous):
                    raise RuntimeError("Previous controller backup cannot be verified")
                exchange(current, backup)
                syncdir(backup.parent)
                syncdir(control)
                changed = True
            if not module_directory_matches(current, repo, previous):
                raise RuntimeError("Previous controller did not verify after rollback")
            if changed or candidate_active:
                verify_service()
            ctl("start", TIMER)
            ctl("is-active", "--quiet", TIMER)
            transaction.update({"status": "failed-recovered", "phase": "restored-previous-controller",
                                "failure_type": type(exc).__name__, "recovered_at_unix": int(time.time())})
            write_transaction(transaction_path, transaction)
        except BaseException:
            # Leave a pending record for deterministic recovery on the next invocation.
            pass
        raise
    return {"status": "updated", "candidate": candidate, "runtime": runtime, "backup": str(backup)}


def maintain(root, repo, previous, candidate, unit_dir):
    with maintenance_guard(root):
        return _maintain_locked(root, repo, previous, candidate, unit_dir)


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
