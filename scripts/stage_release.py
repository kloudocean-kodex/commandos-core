#!/usr/bin/env python3
"""Prepare a reviewed local Git commit; never activate it or consume remote jobs."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

RUNTIME = ("nexus_worker.py", "oci_discovery.py", "capability_catalog.py",
           "resource_headroom.py", "execution_router.py", "integration_demo.py",
           "vision_fixture.py", "drive_inventory.py", "archive_inventory.py",
           "private_task_ledger.py", "private_task_broker.py", "private_task_transport.py",
           "archive_transfer.py", "archive_ingest.py",
           "adapter_dispatch.py", "adapter_registry.py", "adapter_resource_probe.py",
           "adapter_credentials.py", "adapter_cloudflare.py", "adapter_email.py",
           "adapter_ai.py", "adapter_web.py", "adapter_drive.py", "adapter_inventory.py",
           "adapter_oci_usage.py", "adapter_dashboard.py", "adapter_live.py",
           "dashboard_snapshot.py", "nexus_heartbeat.py", "scheduled_report_delivery.py")
HEARTBEAT_UNITS = ("commandos-heartbeat.service", "commandos-heartbeat.timer")
FILES = tuple("scripts/" + name for name in RUNTIME) + (
         "scripts/stage_release.py", "scripts/activate_release.py",
         "scripts/deploy_verify_rollback.py",
         "scripts/install_playwright_chromium.sh",
         "tests/test_phase1a.py",
         *("systemd/" + name for name in HEARTBEAT_UNITS),
         "tests/test_drive_inventory.py", "tests/test_archive_inventory.py",
         "tests/test_archive_ingest.py", "tests/test_private_task_ledger.py", "tests/test_private_task_broker.py",
         "tests/test_private_task_transport.py", "tests/test_stage_release.py",
         "tests/test_capability_catalog.py", "tests/test_resource_headroom.py",
         "tests/test_execution_router.py", "tests/test_integration_demo.py",
         "tests/test_activate_release.py", "tests/test_phase1b.py",
         "tests/test_phase1b_provider_regressions.py", "tests/test_phase1b_reporting.py",
         "tests/test_scheduled_report_delivery.py", "tests/test_scheduled_delivery_runner.py",
         "tests/test_nexus_worker.py")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30).stdout


def stage(repo, commit, releases):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("A full reviewed commit SHA is required")
    if git(repo, "rev-parse", "--verify", commit + "^{commit}").decode().strip() != commit:
        raise ValueError("Commit mismatch")
    releases = Path(releases).resolve()
    releases.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = releases / commit
    if target.exists() or target.is_symlink():
        raise FileExistsError("Candidate already exists; do not overwrite")
    with tempfile.TemporaryDirectory(prefix=".stage-", dir=releases) as tmp:
        candidate = Path(tmp) / "candidate"
        candidate.mkdir(mode=0o700)
        hashes = {}
        for name in FILES:
            entry = git(repo, "ls-tree", commit, "--", name).decode().strip()
            if not entry or entry.split()[0] not in ("100644", "100755"):
                raise ValueError("Missing or nonregular release file: " + name)
            raw = git(repo, "show", commit + ":" + name)
            dest = candidate / name
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if dest.suffix == ".py":
                compile(raw, name, "exec")
            dest.write_bytes(raw)
            dest.chmod(0o600)
            hashes[name] = hashlib.sha256(raw).hexdigest()
        home = Path(tmp) / "test-home"
        home.mkdir(mode=0o700)
        env = {"PATH": os.defpath, "HOME": str(home), "LANG": "C.UTF-8"}
        runner = ("import sys, unittest; suite = unittest.defaultTestLoader.discover('tests'); "
                  "sys.exit(not (suite.countTestCases() and unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()))")
        subprocess.run([sys.executable, "-B", "-c", runner],
                       cwd=candidate, env=env, check=True, timeout=120)
        for name, digest in hashes.items():
            if hashlib.sha256((candidate / name).read_bytes()).hexdigest() != digest:
                raise RuntimeError("Candidate changed during tests")
        (candidate / "manifest.json").write_text(json.dumps({"schema": 1, "commit": commit,
            "files": hashes, "tests": "passed", "activated": False}, indent=2) + "\n")
        # Cooperative staging lock; never replace an existing release directory.
        import fcntl
        with (releases / ".stage.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if target.exists() or target.is_symlink():
                raise FileExistsError("Candidate already exists")
            candidate.rename(target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--releases", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    print(stage(args.repo, args.commit, args.releases))


if __name__ == "__main__":
    main()
