"""Owner-operated, idempotent coordinator for a pinned CommandOS release.

Run from a reviewed checkout, outside the Nexus worker service. No public
issue dispatch, network fetch, credentials, IAM changes or root required.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re

from stage_release import git, stage
from activate_release import activate, validate, probe, ctl, TIMER


def reconcile(repo, root, commit, *, verify_rollback=False):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Full reviewed commit required")
    repo, root = Path(repo).resolve(), Path(root).resolve()
    if git(repo, "rev-parse", "--verify", "HEAD^{commit}").decode().strip() != commit:
        raise ValueError("Checkout must be at approved revision")
    if git(repo, "status", "--porcelain", "--untracked-files=no").strip():
        raise ValueError("Tracked checkout changes")
    with (root / ".release-coordinator.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        installed = (root / "runtime" / "installed-commit").read_text().strip()
        if not re.fullmatch(r"[0-9a-f]{40}", installed):
            raise ValueError("Invalid installed revision")
        if installed == commit:
            ctl("is-active", TIMER)
            probe(root)
            return {"installed": commit, "status": "already-installed-verified"}
        releases = root / "releases"
        candidate = releases / commit
        if not candidate.exists() and not candidate.is_symlink():
            stage(repo, commit, releases)
        validate(candidate, commit)
        result = activate(root, commit, verify_rollback=verify_rollback)
        if result.get("installed") != commit:
            raise RuntimeError("Activation result mismatch")
        if (root / "runtime" / "installed-commit").read_text().strip() != commit:
            raise RuntimeError("Installed revision mismatch")
        ctl("is-active", TIMER)
        return {"installed": commit, "previous": installed, "status": "activated",
                "rollback": result.get("rollback")}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--commit", required=True)
    p.add_argument("--root", type=Path, default=Path.home() / "commandos")
    a = p.parse_args()
    os.umask(0o077)
    print(json.dumps(reconcile(a.repo, a.root, a.commit), sort_keys=True))


if __name__ == "__main__":
    main()
