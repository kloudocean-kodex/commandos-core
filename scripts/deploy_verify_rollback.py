#!/usr/bin/env python3
"""Plan a tagged or pinned transition without changing Nexus."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

SHA = re.compile(r"[0-9a-f]{40}")
TAG = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("Expected full commit SHA")
    return value


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=30).stdout


def resolve_tag(repo, tag):
    if not isinstance(tag, str) or not TAG.fullmatch(tag) or tag.startswith("-") or ".." in tag:
        raise ValueError("Invalid tag")
    raw = _git(repo, "rev-parse", "--verify", "--end-of-options", "refs/tags/" + tag + "^{commit}")
    return _sha(raw.decode().strip())


def resolve_commit(repo, commit):
    commit = _sha(commit)
    kind = _git(repo, "cat-file", "-t", commit).decode().strip()
    if kind != "commit":
        raise ValueError("Revision is not a commit")
    return commit


def decide(target, previous, verified):
    target, previous = _sha(target), _sha(previous)
    if not verified:
        return {"action": "rollback", "revision": previous, "failed": target}
    if target == previous:
        return {"action": "unchanged", "revision": target}
    return {"action": "keep", "revision": target, "previous": previous}


def dry_run(repo, root, *, tag=None, commit=None, previous_tag=None, previous=None):
    repo, root = Path(repo), Path(root)
    if tag:
        target = resolve_tag(repo, tag)
    elif commit:
        target = resolve_commit(repo, commit)
    else:
        raise ValueError("Tag or commit required")
    if previous_tag:
        previous = resolve_tag(repo, previous_tag)
    elif previous is None:
        marker = root / "runtime" / "installed-commit"
        previous = _sha(marker.read_text().strip())
    else:
        previous = _sha(previous)
    return {"mode": "dry-run", "target": target, "previous": previous,
            "if_verify_passes": decide(target, previous, True),
            "if_verify_fails": decide(target, previous, False),
            "desired_commit_written": False, "systemd_called": False}


def _write_marker(path, revision):
    path.write_text(_sha(revision) + "\n", encoding="utf-8")


def apply_staging(root, target, previous, verify):
    """Exercise marker changes in a fixture. This does not test runtime rollback."""
    target, previous = _sha(target), _sha(previous)
    if target == previous:
        raise ValueError("Refusing identical revisions")
    root = Path(root)
    if root.resolve() == (Path.home() / "commandos").resolve() or (root / "release-controller").exists():
        raise RuntimeError("Refusing to rehearse against a Nexus or controller root")
    marker = root / "runtime" / "installed-commit"
    if marker.read_text().strip() != previous:
        raise RuntimeError("Staging root revision mismatch")
    _write_marker(marker, target)
    try:
        ok = verify() is True
    except Exception:
        _write_marker(marker, previous)
        raise
    if not ok:
        _write_marker(marker, previous)
        decision = decide(target, previous, False)
    else:
        decision = decide(target, previous, True)
    decision["desired_commit_written"] = False
    return decision


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--tag")
    parser.add_argument("--commit")
    parser.add_argument("--previous-tag")
    parser.add_argument("--previous")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)
    result = dry_run(args.repo, args.root, tag=args.tag, commit=args.commit,
                     previous_tag=args.previous_tag, previous=args.previous)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(type(exc).__name__ + ": " + str(exc), file=sys.stderr)
        raise SystemExit(1) from None
