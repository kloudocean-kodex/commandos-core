"""Owner-operated activation of a reviewed, locally staged release.
Never invoked by public issues. Preserve the previous runtime for recovery.
"""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from stage_release import FILES

RUNTIME = ("nexus_worker.py", "oci_discovery.py", "capability_catalog.py",
           "resource_headroom.py", "execution_router.py", "integration_demo.py",
           "vision_fixture.py", "drive_inventory.py")
TIMER = "commandos-nexus.timer"
SERVICE = "commandos-nexus.service"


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
    if (m.get("schema") != 1 or m.get("commit") != commit or m.get("tests") != "passed"
            or m.get("activated") is not False or set(m.get("files", {})) != set(FILES)):
        raise ValueError("Invalid staging manifest")
    for name, digest in m["files"].items():
        p = candidate / name
        if any((candidate / parent).is_symlink() for parent in Path(name).parents if str(parent) != "."):
            raise ValueError("Symlink directory")
        if p.is_symlink() or not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != digest:
            raise ValueError("Candidate integrity mismatch: " + name)
    return m


def probe(root):
    started = dt.datetime.now(dt.timezone.utc)
    ctl("start", SERVICE)
    snapshot = json.loads((root / "state/status.json").read_text())
    if (snapshot.get("worker_status") != "online" or
            dt.datetime.fromisoformat(snapshot["updated_at"]) < started):
        raise RuntimeError("No fresh online worker snapshot")


def activate(root, commit):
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
        if runtime.is_symlink() or not runtime.is_dir():
            raise ValueError("Existing runtime required")
        old = (runtime / "installed-commit").read_text().strip()
        if not re.fullmatch(r"[0-9a-f]{40}", old) or old == commit:
            raise ValueError("Invalid previous version or already installed")
        backup = backups / old
        failed = backups / (commit + ".failed")
        if backup.exists() or failed.exists() or backup.is_symlink() or failed.is_symlink():
            raise FileExistsError("Existing recovery path; inspect before proceeding")
        ctl("is-active", TIMER)
        with tempfile.TemporaryDirectory(prefix=".activation-", dir=root) as tmp:
            prepared = Path(tmp) / "runtime"
            prepared.mkdir(mode=0o700)
            for name in RUNTIME:
                raw = (candidate / "scripts" / name).read_bytes()
                if hashlib.sha256(raw).hexdigest() != m["files"]["scripts/" + name]:
                    raise ValueError("Candidate changed after verification")
                p = prepared / name
                p.write_bytes(raw)
                p.chmod(0o700)
            (prepared / "installed-commit").write_text(commit + "\n")
            subprocess.run([sys.executable, "-B", "-c", "from integration_demo import run_demo; run_demo()"],
                           cwd=prepared, check=True, timeout=30,
                           env={"PATH": os.defpath, "HOME": str(tmp), "LANG": "C.UTF-8"})
            try:
                ctl("stop", TIMER)
                ctl("stop", SERVICE)
                runtime.rename(backup)
                prepared.rename(runtime)
                probe(root)
                ctl("start", TIMER)
            except BaseException:
                # Do not remove either version. If recovery itself fails, retain paths for owner.
                ctl("stop", TIMER)
                ctl("stop", SERVICE)
                if backup.exists():
                    if runtime.exists():
                        runtime.rename(failed)
                    backup.rename(runtime)
                ctl("start", TIMER)
                raise
        return {"installed": commit, "previous": old, "backup": str(backup)}


if __name__ == "__main__":
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--commit", required=True)
    args = p.parse_args()
    print(json.dumps(activate(Path.home() / "commandos", args.commit)))
