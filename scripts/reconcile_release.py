"""Owner-operated, idempotent coordinator for a pinned CommandOS release.

Run from a reviewed checkout, outside the Nexus worker service. No public
issue dispatch, network fetch, credentials, IAM changes or root required.
"""
import argparse
import json
import os
from pathlib import Path
import re

from stage_release import CONTRACT_GROUPS, CONTRACT_PATH, git, validate_contract
from activate_release import activate, validate, probe, ctl, TIMER


def verify_candidate_sources(repo, candidate, commit):
    """Bind every packaged source file to the approved Git commit."""
    contract_path = candidate / CONTRACT_PATH
    expected_contract = git(repo, "show", commit + ":" + CONTRACT_PATH)
    if contract_path.is_symlink() or not contract_path.is_file() or contract_path.read_bytes() != expected_contract:
        raise ValueError("Imported runtime artifact contract differs from the approved Git commit")
    contract = validate_contract(expected_contract)
    for group in CONTRACT_GROUPS:
        for name in contract[group]:
            path = candidate / name
            expected = git(repo, "show", commit + ":" + name)
            if path.is_symlink() or not path.is_file() or path.read_bytes() != expected:
                raise ValueError("Imported runtime artifact differs from the approved Git commit: " + name)
    return contract


def reconcile(repo, root, commit, *, verify_rollback=False, authorize=None):
    import fcntl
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
            raise FileNotFoundError("The exact tested CI runtime artifact must be imported before activation")
        validate(candidate, commit)
        verify_candidate_sources(repo, candidate, commit)
        options = {"authorize": authorize} if authorize is not None else {}
        result = activate(root, commit, verify_rollback=verify_rollback, **options)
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
