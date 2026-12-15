"""Persistent, owner-approved release reconciliation, independent of runtime.
Only a locally approved full SHA is consumed; public jobs cannot approve code.
"""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

from activate_release import (ctl, probe, TIMER, SERVICE, heartbeat_files,
                              stop_heartbeat, sync_heartbeat, unit_directory)
from reconcile_release import reconcile

ORIGIN = "https://github.com/kloudocean-kodex/commandos-core.git"


def sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("Expected full commit SHA")
    return value


def syncdir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def record(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".controller-")
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(data, out, sort_keys=True)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        syncdir(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def installed(root):
    runtime = root / "runtime"
    if runtime.is_symlink():
        raise ValueError("Unexpected runtime symlink")
    if not runtime.exists():
        return None
    return sha((runtime / "installed-commit").read_text().strip())


def checkout(repo, target):
    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True,
                       timeout=120, env={"PATH": os.defpath, "HOME": str(repo.parent),
                                         "GIT_TERMINAL_PROMPT": "0"})
    repo.mkdir(mode=0o700, exist_ok=True)
    if not (repo / ".git").exists():
        git("init")
    git("fetch", "--no-tags", ORIGIN, target)
    git("checkout", "--detach", target)


def recover(root, previous, target):
    """Conservatively restore the previously recorded runtime after interruption."""
    import fcntl
    previous, target = sha(previous), sha(target)
    if previous == target:
        raise ValueError("Invalid transaction")
    runtime = root / "runtime"
    backups = root / "runtime-backups"
    backup = backups / previous
    quarantine = backups / (target + ".interrupted")
    units = unit_directory(root)
    with (root / ".activate.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = installed(root)
        if current not in (None, previous, target):
            raise RuntimeError("Unexpected runtime; owner recovery required")
        if current != previous:
            if (backup.is_symlink() or not backup.is_dir() or
                    sha((backup / "installed-commit").read_text().strip()) != previous):
                raise RuntimeError("Known previous runtime unavailable")
            if current == target and (quarantine.exists() or quarantine.is_symlink()):
                raise RuntimeError("Quarantine already exists")
            ctl("stop", TIMER)
            ctl("stop", SERVICE)
            stop_heartbeat(units)
            if current == target:
                runtime.rename(quarantine)
                syncdir(backups)
                syncdir(root)
            backup.rename(runtime)
            syncdir(backups)
            syncdir(root)
        else:
            # An interrupted earlier rollback may have restored only the runtime.
            stop_heartbeat(units)
        sync_heartbeat(units, heartbeat_files(runtime / "systemd"),
                       heartbeat_files(root / "releases" / target / "systemd"))
        ctl("start", TIMER)
        probe(root)
        ctl("is-active", TIMER)


def tick(root):
    import fcntl
    root = Path(root).resolve()
    control = root / "release-controller"
    control.mkdir(mode=0o700, exist_ok=True)
    state = control / "state.json"
    desired = control / "desired-commit"
    with (control / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        old = json.loads(state.read_text()) if state.exists() else {}
        if old.get("status") == "pending":
            recover(root, old["previous"], old["target"])
            result = {**old, "status": "failed-recovered"}
            record(state, result)
            return result
        if not desired.exists():
            return {"status": "awaiting-owner-approved-revision"}
        # The optional intake shares this lock and timer. Without an owner policy
        # it performs no network requests and preserves local approval behavior.
        from release_approval_intake import poll, authorize_activation
        previous = installed(root)
        if previous is None:
            raise RuntimeError("No installed runtime; owner recovery required")
        approval = poll(root, current=previous, controller_state=old)
        target = sha(desired.read_text().strip())
        if old.get("status") == "failed-recovered" and old.get("target") == target:
            return old
        if previous == target:
            ctl("is-active", TIMER)
            return {"status": "already-installed", "target": target}
        rollback_request = control / "verify-rollback"
        verify_rollback = rollback_request.exists() or rollback_request.is_symlink()
        if verify_rollback:
            info = rollback_request.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or rollback_request.read_text().strip() != f"{previous} {target}"):
                raise ValueError("Rollback check must bind the approved transition")
        repo = control / "checkout"
        checkout(repo, target)
        txn = {"status": "pending", "previous": previous, "target": target}
        guarded = approval.get("status") == "approved-release-armed"
        begun = False
        def begin_activation():
            nonlocal begun
            txn["approval"] = authorize_activation(root, current=previous, target=target, receipt=approval)
            record(state, txn)
            begun = True
        if not guarded:
            record(state, txn)
        try:
            options = {"authorize": begin_activation} if guarded else {}
            activation = reconcile(repo, root, target, verify_rollback=verify_rollback, **options)
            if guarded and not begun:
                raise RuntimeError("Runtime activation bypassed the approval gate")
            if verify_rollback and not activation.get("rollback"):
                raise RuntimeError("Requested rollback verification was not recorded")
        except Exception:
            if guarded and not begun:
                raise
            recover(root, previous, target)
            record(state, {**txn, "status": "failed-recovered"})
            raise
        result = {**txn, "status": "activated"}
        if verify_rollback:
            result["rollback"] = activation["rollback"]
        record(state, result)
        if verify_rollback:
            rollback_request.unlink()
            syncdir(control)
        return result


if __name__ == "__main__":
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=Path.home() / "commandos")
    print(json.dumps(tick(p.parse_args().root), sort_keys=True))
