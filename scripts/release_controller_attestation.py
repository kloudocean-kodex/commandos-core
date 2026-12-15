#!/usr/bin/env python3
"""Read-only RELEASE controller attestation against one reviewed Git revision.

This deliberately does not activate releases, execute installed modules, change
permissions, disclose private source data, or grant remote shell access.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess

MODULES = ("release_controller.py", "reconcile_release.py",
           "activate_release.py", "stage_release.py")
APPROVAL_MODULES = ("release_approval_intake.py", "approval_evidence.py",
                    "release_evidence.py", "import_release_artifact.py")
MAX_BYTES = 1024 * 1024


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read_regular(path):
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("symlink")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise ValueError("not a bounded regular file")
        raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("file too large")
        return raw


def git_read(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=20).stdout


def verify_revision(repo, revision):
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("full reviewed commit SHA required")
    if git_read(repo, "rev-parse", "--verify", revision + "^{commit}").decode().strip() != revision:
        raise ValueError("commit mismatch")


def reference_file(repo, revision, path):
    entry = git_read(repo, "ls-tree", revision, "--", path)
    if not entry or entry.split()[0] not in (b"100644", b"100755"):
        raise ValueError("candidate file is not regular")
    raw = git_read(repo, "show", revision + ":" + path)
    if len(raw) > MAX_BYTES:
        raise ValueError("candidate file too large")
    return raw


def modules_for_revision(repo, revision):
    """Keep legacy four-module recovery valid; attest all new dependencies."""
    entry = git_read(repo, "ls-tree", revision, "--", "scripts/release_approval_intake.py")
    return MODULES + APPROVAL_MODULES if entry else MODULES


def inspect(root, repo, revision):
    verify_revision(repo, revision)
    root = Path(root).absolute()
    files = {}
    for name in modules_for_revision(repo, revision):
        expected = reference_file(repo, revision, "scripts/" + name)
        try:
            actual = read_regular(root / "release-controller" / "bin" / name)
            files[name] = "match" if digest(actual) == digest(expected) else "mismatch"
        except FileNotFoundError:
            files[name] = "missing"
        except (ValueError, OSError):
            files[name] = "unreadable-or-unsafe"
    try:
        runtime = read_regular(root / "runtime" / "installed-commit").decode("ascii").strip()
        if not re.fullmatch(r"[0-9a-f]{40}", runtime):
            runtime = None
    except (ValueError, OSError):
        runtime = None
    control_state = "unknown"
    try:
        state = json.loads(read_regular(root / "release-controller" / "state.json"))
        if isinstance(state, dict) and state.get("status") in ("pending", "activated", "failed-recovered"):
            control_state = state["status"]
    except FileNotFoundError:
        control_state = "absent"
    except (ValueError, OSError):
        pass
    try:
        desired = read_regular(root / "release-controller" / "desired-commit").decode("ascii").strip()
        approval = ("matches-runtime" if runtime and desired == runtime else
                    "different-revision" if re.fullmatch(r"[0-9a-f]{40}", desired) else "invalid")
    except FileNotFoundError:
        approval = "absent"
    except (ValueError, OSError):
        approval = "unknown"
    return {"schema": 1, "reference_commit": revision,
            "runtime_marker": runtime, "controller_files": files,
            "controller_matches_reference": all(v == "match" for v in files.values()),
            "controller_transaction_state": control_state,
            "desired_revision_state": approval,
            "scope": "read-only snapshot; not service health or release authorization"}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--commit", required=True)
    p.add_argument("--root", type=Path, default=Path.home() / "commandos")
    a = p.parse_args()
    result = inspect(a.root, a.repo, a.commit)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["controller_matches_reference"] and result["runtime_marker"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
