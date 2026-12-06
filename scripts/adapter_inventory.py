"""Private inventory and a dry-run plan for the 5.34 GiB export. No content ingest."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import zipfile

from adapter_credentials import blocked

EXPORT_FILE_ID = "1a1CMMbU5e1Fxtk0bWbTtW55qxZbfea-O"
# Stated 5.34 GiB, rounded to the nearest byte. A live metadata size may replace it later.
EXPORT_BYTES = round(5.34 * 1024 ** 3)
RANGE_BYTES = 16 * 1024 * 1024


def describe():
    return {"name": "adapter_inventory", "kind": "inventory", "network": False, "ingest": False}


def run(params=None):
    mode = (params or {}).get("mode", "offline")
    if mode == "export-plan":
        return export_plan()
    if mode != "write":
        return {"status": "offline", "ingest": False, "export_file_id": EXPORT_FILE_ID}
    return {"status": "offline", "ingest": False}


def need_bytes(size):
    if type(size) is not int or size <= 0:
        raise ValueError("invalid export size")
    return (size * 5) // 2


def export_plan(size=EXPORT_BYTES, disk_free=None, dry_run=True, file_id=EXPORT_FILE_ID):
    if file_id != EXPORT_FILE_ID:
        return {"status": "rejected", "reason": "unexpected export id"}
    try:
        required = need_bytes(size)
    except ValueError:
        return {"status": "rejected", "reason": "invalid export size"}
    if disk_free is None:
        disk_free = shutil.disk_usage("/").free
    if type(disk_free) is not int or disk_free < 0:
        return {"status": "failed", "reason": "disk free unavailable"}
    ranges = (size + RANGE_BYTES - 1) // RANGE_BYTES
    plan = {"file_id": file_id, "size": size, "size_source": "stated-5.34GiB" if size == EXPORT_BYTES else "caller",
            "need_bytes": required, "free_bytes": disk_free, "range_bytes": RANGE_BYTES, "range_count": ranges,
            "original": "read-only", "ingest": False, "copy_executed": False,
            "member_manifest": "sha256 per member after an authorized local copy; not computed in dry-run"}
    if disk_free < required:
        return {"status": "BLOCKED", "reason": "free disk is below 2.5 times the export", **plan}
    if not dry_run:
        return blocked("export copy is not enabled")
    return {"status": "dry-run", **plan}


def member_manifest(path):
    path = Path(path)
    rows = []
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            if info.is_dir() or info.filename.startswith("/") or ".." in Path(info.filename).parts:
                continue
            digest = hashlib.sha256()
            with archive.open(info, "r") as stream:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
            rows.append({"name": info.filename, "size": info.file_size, "sha256": digest.hexdigest()})
    return rows


def list_sources(directory):
    directory = Path(directory)
    rows = []
    if not directory.is_dir():
        return rows
    for path in sorted(directory.iterdir(), key=lambda item: item.name):
        if path.is_symlink():
            continue
        try:
            info = path.stat()
        except OSError:
            continue
        if not path.is_file():
            continue
        rows.append({"path": path.name, "size": info.st_size})
    return rows


def write_inventory(destination, *, repo, sources, drive_quota, disk=None, adapter_health=None):
    destination = Path(destination)
    repo = Path(repo)
    disk = disk or shutil.disk_usage("/")
    timers = sorted(path.name for path in (repo / "systemd").glob("*.timer") if path.is_file() and not path.is_symlink())
    repos = sorted(path.name for path in repo.iterdir() if path.is_dir() and not path.is_symlink() and path.name != ".git")
    try:
        import adapter_dispatch
        import adapter_registry
        loaded = adapter_dispatch.load(Path(adapter_dispatch.__file__).resolve().parent, adapter_registry.ADAPTERS)
        adapters = [{"name": name, "kind": loaded[name].describe().get("kind")} for name in adapter_registry.ADAPTERS]
    except (OSError, ValueError, ImportError):
        adapters = []
    payload = {"schema": 1, "ingest": False, "repos": repos, "timers": timers, "adapters": adapters,
               "adapter_health": adapter_health or [],
               "drive_quota": drive_quota, "disk": {"total": disk.total, "free": disk.free},
               "historical_sources": list_sources(sources),
               "export_plan": export_plan(disk_free=disk.free)}
    raw = json.dumps(payload, sort_keys=True)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = destination.with_suffix(".tmp")
    temporary.write_text(raw + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, destination)
    return {"status": payload["export_plan"]["status"], "bytes": destination.stat().st_size, "ingest": False}
