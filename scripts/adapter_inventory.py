"""Private inventory and a dry-run plan for the 5.34 GiB export. No content ingest."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile

from adapter_credentials import blocked

EXPORT_FILE_ID = "1a1CMMbU5e1Fxtk0bWbTtW55qxZbfea-O"
# Stated 5.34 GiB, rounded to the nearest byte. A live metadata size may replace it later.
EXPORT_BYTES = round(5.34 * 1024 ** 3)
RANGE_BYTES = 16 * 1024 * 1024
INVENTORY_INTERVAL = 60 * 60
INVENTORY_START_MARGIN = 30
CACHE_MAX_AGE = 24 * 60 * 60
INVENTORY_OPERATION = "adapter_inventory"
INVENTORY_RUN_PREFIX = "inventory-hour-"
REGISTRATION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
LOCAL_RECEIPT = frozenset(("offline", "dry-run", "ready"))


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
    size = _publish(destination, payload)
    return {"status": payload["export_plan"]["status"], "bytes": size, "ingest": False}


def _publish(destination, payload):
    raw = (json.dumps(payload, sort_keys=True, allow_nan=False) + "\n").encode()
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, pending = tempfile.mkstemp(prefix=".inventory-", dir=destination.parent)
    temporary = Path(pending)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
        if hasattr(os, "O_DIRECTORY"):
            parent = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
    finally:
        temporary.unlink(missing_ok=True)
    return len(raw)


def _registry(path):
    from dashboard_snapshot import _read_private
    from private_task_broker import unique_fields

    try:
        if path.parent.is_symlink():
            raise ValueError("redirected inventory registry directory")
        registry = json.loads(_read_private(path, 4096), object_pairs_hook=unique_fields)
        if (not isinstance(registry, dict) or set(registry) != {"schema", "repositories", "sources"}
                or type(registry["schema"]) is not int or registry["schema"] != 1):
            raise ValueError("invalid inventory registry")
        for group in ("repositories", "sources"):
            entries = registry[group]
            if (not isinstance(entries, list) or len(entries) > 16
                    or any(not isinstance(item, str) or not REGISTRATION.fullmatch(item) for item in entries)
                    or len(set(entries)) != len(entries)):
                raise ValueError("invalid inventory registry")
        return {"status": "owner-declared", "repositories": sorted(registry["repositories"]),
                "sources": sorted(registry["sources"])}
    except FileNotFoundError:
        return {"status": "missing", "repositories": None, "sources": None}
    except (OSError, ValueError):
        return {"status": "unverified", "repositories": None, "sources": None}


def _cached_time(ended_at, now, utc):
    if type(ended_at) is not int or not 0 <= ended_at <= now:
        return {}
    age = now - ended_at
    return {"observed_at": utc(ended_at), "age_seconds": age,
            "freshness": "stale" if age > CACHE_MAX_AGE else "recent"}


def _observations(db, outputs, now, names):
    from dashboard_snapshot import _artifact, _attempts, _utc

    result = {}
    for name in names:
        rows = _attempts(db, "nexus-adapter", name)
        if not rows:
            continue
        row = rows[0]
        data = _artifact(outputs, row, now)
        status = data.get("status") if data else None
        age = _cached_time(row["ended_at"], now, _utc)
        if status in ("ok", "succeeded"):
            result[name] = {"status": "recorded-success", **age, "evidence_sha256": row["result_sha256"]}
        elif isinstance(status, str) and status in LOCAL_RECEIPT:
            result[name] = {"status": "unknown", "last_receipt_status": status, **age}
        elif row["execution_state"] == "failed":
            result[name] = {"status": "unknown", "last_receipt_status": "recorded-failure", **age}
    quota = {"status": "unknown"}
    for row in _attempts(db, "nexus-adapter", "adapter_drive", 10):
        data = _artifact(outputs, row, now)
        if data and data.get("action") == "quota" and data.get("status") == "ok":
            amounts = {key: data.get(key) for key in ("total", "used", "free")}
            if any(type(value) is int and value >= 0 for value in amounts.values()):
                quota = {key: value if type(value) is int and value >= 0 else None
                         for key, value in amounts.items()}
                quota.update(status="recorded", evidence_sha256=row["result_sha256"],
                             **_cached_time(row["ended_at"], now, _utc))
                break
    return result, quota


def capture_inventory(root, *, now, timer_runner=None):
    """Collect only declared labels, installed adapters, local health and existing receipts."""
    from adapter_registry import ADAPTERS
    from dashboard_snapshot import UNITS, _commit, _connect, _timers, _utc

    root = Path(root)
    state = root / "state"
    runtime = root / "runtime"
    try:
        capacity = shutil.disk_usage(state)
        disk = {"total": capacity.total, "free": capacity.free}
    except OSError:
        disk = {"total": None, "free": None}
    try:
        with _connect(state / "worker.sqlite3") as db:
            observations, quota = _observations(db, state / "outputs", now, ADAPTERS)
    except (OSError, sqlite3.Error, ValueError):
        observations, quota = {}, {"status": "unknown"}
    adapters = []
    for name in ADAPTERS:
        source = runtime / (name + ".py")
        installed = source.is_file() and not source.is_symlink()
        observation = observations.get(name, {"status": "unknown"}) if installed else {"status": "unsupported"}
        adapters.append({"name": name, "installed": installed, "observation": observation})
    return {"status": "ok", "schema": 1, "revision": _commit(root), "observed_at": _utc(now),
            "registry": _registry(root / "config" / "inventory-registry.json"),
            "adapters": adapters, "timers": _timers(timer_runner, units=tuple(
                unit for unit in UNITS if unit.endswith(".timer"))),
            "disk": disk, "drive_quota": quota, "ingest": False}


def refresh_inventory(db, root, output_dir, *, now, timer_runner=None, clock=None):
    """Run at most one verified inventory observation per UTC hour via the private ledger."""
    from adapter_live import record
    from dashboard_snapshot import _artifact, _attempts, _commit, _connect, _read_private

    root = Path(root)
    clock = clock or (lambda: int(time.time()))
    slot = now - now % INVENTORY_INTERVAL
    deadline = slot + INVENTORY_INTERVAL
    if deadline - now < INVENTORY_START_MARGIN:
        return "deferred"
    revision = _commit(root)
    if revision is None:
        return "unverified"
    key = f"{INVENTORY_RUN_PREFIX}{slot}-{revision}"
    result = record(db, output_dir, INVENTORY_OPERATION, {"mode": "scheduled"}, now,
                    key=key, clock=clock, deadline=deadline,
                    invoke=lambda _: capture_inventory(root, now=clock(), timer_runner=timer_runner))
    if result["status"] != "succeeded":
        return result["status"]
    with _connect(root / "state" / "worker.sqlite3") as reader:
        rows = _attempts(reader, "nexus-adapter", INVENTORY_OPERATION, 10, key_prefix=key)
        row = next((value for value in rows if value["exec_id"] == result["exec_id"]), None)
        payload = _artifact(output_dir, row, clock()) if row else None
    if payload is None:
        return "unverified"
    view = {**payload, "evidence_sha256": row["result_sha256"]}
    destination = root / "state" / "inventory.json"
    try:
        saved = json.loads(_read_private(destination, 9000))
    except (OSError, ValueError):
        saved = None
    if saved != view:
        _publish(destination, view)
    return "current"
