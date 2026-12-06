#!/usr/bin/env python3
"""Project only owner-local evidence to a private dashboard JSON file."""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import tempfile
import time

import adapter_inventory as inventory
import adapter_oci_usage as oci
from private_task_broker import private, unique_fields
from private_task_ledger import TaskConflict, check_utc_second


HEARTBEAT_MAX_AGE = 15 * 60
UNITS = tuple(f"commandos-{name}.{kind}" for name in ("nexus", "heartbeat", "release")
              for kind in ("timer", "service"))
UNIT_STATES = frozenset(("active", "inactive", "failed", "activating", "deactivating", "reloading"))
HEALTH_STATES = frozenset(("healthy", "in-progress", "degraded", "unknown"))
ERROR_TYPES = frozenset(("Blocked", "Failed", "LeaseExpired", "RetryableProbe", "TimeoutError", "BlockingIOError"))
ATTEMPT_STATES = frozenset(("leased", "expired", "retry_queued", "failed", "completed"))
METRICS = ("cpu_count", "load_1m", "ram_total_bytes", "ram_available_bytes",
           "disk_total_bytes", "disk_free_bytes", "uptime_seconds")
EXEC_ID = re.compile(r"[0-9a-f]{32}")
SHA256 = re.compile(r"[0-9a-f]{64}")
REVISION = re.compile(r"[0-9a-f]{40}")
TIMER_PROVIDER = re.compile(r"nexus-timer-heartbeat\.[0-9a-f]{32}")

RECORDS = """
SELECT t.operation, t.status AS task_state, t.result_sha256, t.completed_at, t.idempotency_key,
       a.state AS attempt_state, a.claimed_at, a.observed_closed_at, a.execution_provider,
       e.exec_id, e.status AS execution_state, e.started_at, e.ended_at, e.result, e.error_type, e.error_detail
FROM private_tasks t
JOIN private_task_attempts a ON a.tenant=t.tenant AND a.task_id=t.task_id AND a.attempt=t.attempts
LEFT JOIN execution_records e ON e.tenant=a.tenant AND e.task_id=a.task_id AND e.attempt=a.attempt
WHERE t.tenant='nexus' AND t.employee=? AND (? IS NULL OR t.operation=?)
  AND (? IS NULL OR t.idempotency_key LIKE ?)
ORDER BY a.claimed_at DESC, a.observed_closed_at DESC, t.task_id DESC
LIMIT ?
"""


def _at(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc)


def _utc(epoch):
    return oci.utc_text(_at(epoch))


@contextmanager
def _open_private(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        private(os.fstat(stream.fileno()), stat.S_ISREG)
        yield stream


def _read_private(path, limit):
    with _open_private(path) as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("local evidence too large")
    return data


def _connect(database):
    private(database.parent.lstat(), stat.S_ISDIR)
    with _open_private(database) as stream:
        header = stream.read(100)
    if not header.startswith(b"SQLite format 3\x00") or header[18:20] not in (b"\x01\x01", b"\x02\x02"):
        raise ValueError("invalid SQLite header")
    if header[18:20] == b"\x02\x02":
        for suffix in ("-wal", "-shm"):
            private(database.with_name(database.name + suffix).lstat(), stat.S_ISREG)
    conn = sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
    except BaseException:
        conn.close()
        raise
    return closing(conn)


def _attempts(db, employee, operation, count=1, *, key_prefix=None):
    pattern = key_prefix + "%" if key_prefix is not None else None
    return db.execute(RECORDS, (employee, operation, operation, pattern, pattern, count)).fetchall()


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _project_attempt(row, now):
    def valid_time(value):
        return _utc(value) if type(value) is int and 0 <= value <= now else None

    return {
        "operation": row["operation"],
        "exec_id": row["exec_id"] if _matches(EXEC_ID, row["exec_id"]) else None,
        "attempt_state": row["attempt_state"] if row["attempt_state"] in ATTEMPT_STATES else "unknown",
        "execution_status": row["execution_state"] if row["execution_state"] in ("running", "succeeded", "failed")
        else "unverified",
        "started_at": valid_time(row["started_at"]),
        "ended_at": valid_time(row["ended_at"]),
        "error_type": row["error_type"] if row["error_type"] in ERROR_TYPES else None,
    }


def _artifact(outputs, row, now):
    identifier, checksum = row["exec_id"], row["result_sha256"]
    claimed, opened, closed = (row[name] for name in ("claimed_at", "started_at", "ended_at"))
    if (row["task_state"] != "completed" or row["attempt_state"] != "completed"
            or row["execution_state"] != "succeeded" or not _matches(EXEC_ID, identifier)
            or not _matches(SHA256, checksum) or row["result"] != f"outputs/{identifier}.json"
            or any(type(value) is not int for value in (claimed, opened, closed))
            or not 0 <= claimed <= opened <= closed <= now
            or closed != row["completed_at"] or closed != row["observed_closed_at"]):
        return None
    try:
        private(outputs.lstat(), stat.S_ISDIR)
        data = _read_private(outputs / (identifier + ".json"), 8000)
        if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), checksum):
            return None
        payload = json.loads(data, object_pairs_hook=unique_fields)
        return payload if isinstance(payload, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def _commit(root):
    try:
        revision = _read_private(root / "runtime" / "installed-commit", 64).decode("ascii").strip()
        return revision if REVISION.fullmatch(revision) else None
    except (OSError, ValueError, UnicodeError):
        return None


def _boot_time():
    try:
        with Path("/proc/stat").open(encoding="ascii") as values:
            for line in values:
                if line.startswith("btime "):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _heartbeat(db, outputs, now, revision, boot_time, timer_state):
    result = {"last_heartbeat_at": None, "stale": True, "reason": "no-heartbeat"}
    rows = _attempts(db, "nexus-timer", "nexus.heartbeat")
    if not rows:
        return result
    row = rows[0]
    result["latest_attempt"] = _project_attempt(row, now)
    payload = _artifact(outputs, row, now)
    if payload is None:
        result["reason"] = "heartbeat-receipt-unverified"
        return result
    report = payload.get("report")
    slot = payload.get("slot")
    observed = oci.utc_time(report.get("observed_at")) if isinstance(report, dict) else None
    if (revision is None or observed is None or report.get("revision") != revision
            or not _matches(TIMER_PROVIDER, row["execution_provider"])
            or type(boot_time) is not int or not 0 <= boot_time < row["started_at"]
            or type(slot) is not int or slot < 0 or slot % 300 != 0
            or row["idempotency_key"] != f"nexus.heartbeat:{slot}"
            or not slot <= row["claimed_at"] <= row["ended_at"] < slot + 300
            or not row["started_at"] <= observed.timestamp() < row["ended_at"] + 1
            or observed.timestamp() >= now + 1):
        result["reason"] = "heartbeat-runtime-or-time-unverified"
        return result
    age = now - row["ended_at"]
    reason = ("timer-not-active" if timer_state != "active" else
              "heartbeat-aged" if age > HEARTBEAT_MAX_AGE else None)
    metrics = {}
    for field in METRICS:
        value = report.get(field)
        if type(value) is int and 0 <= value < (1 << 63):
            metrics[field] = value
        elif field == "load_1m" and type(value) is float and math.isfinite(value) and value >= 0:
            metrics[field] = value
    result.update(last_heartbeat_at=_utc(row["ended_at"]), age_seconds=age, stale=reason is not None,
                  reason=reason, evidence_sha256=row["result_sha256"], measured_resources=metrics,
                  observed_operational_health=report.get("operational_health") if
                  report.get("operational_health") in HEALTH_STATES else "unknown")
    return result


def _usage(db, outputs, now):
    rows = _attempts(db, "nexus-adapter", "adapter_oci_usage", 20)
    latest = None
    for row in rows:
        payload = _artifact(outputs, row, now)
        if payload is not None and payload.get("status") == "offline":
            continue
        attempt = _project_attempt(row, now)
        if row["error_detail"] in oci.FAILURES:
            attempt["reason"] = row["error_detail"]
        if latest is None:
            latest = attempt
        if not oci.verified_receipt(payload):
            continue
        start = oci.utc_time(payload["query_started_at"])
        queried = oci.utc_time(payload["queried_at"])
        if not row["started_at"] <= start.timestamp() <= queried.timestamp() < row["ended_at"] + 1:
            continue
        _, current_period_end = oci.period_for(_at(now))
        current = oci.utc_time(payload["period_end"]) == current_period_end
        projection = {key: payload[key] for key in (
            "currency", "amount", "spend_usd", "period_start", "period_end", "query_started_at", "queried_at",
            "freshness", "provider_status", "page_count", "row_count",
        )}
        projection.update(status="verified", evidence_sha256=row["result_sha256"],
                          observation_state="current-period" if current and latest == attempt else "historical",
                          latest_attempt=latest)
        return projection
    return {"status": "unknown", "reason": "no-verified-billing-receipt", "latest_attempt": latest,
            "currency": None, "amount": None, "spend_usd": None, "freshness": None}


def _inventory(db, outputs, now, revision):
    missing = {"status": "unknown", "reason": "no-verified-inventory", "stale": True}
    for row in _attempts(db, "nexus-adapter", inventory.INVENTORY_OPERATION, 10,
                         key_prefix=inventory.INVENTORY_RUN_PREFIX):
        payload = _artifact(outputs, row, now)
        if (payload is None or payload.get("status") != "ok" or payload.get("schema") != 1
                or revision is None or payload.get("revision") != revision):
            continue
        observed = oci.utc_time(payload.get("observed_at"))
        adapters = payload.get("adapters")
        registry = payload.get("registry")
        if (observed is None or not row["started_at"] <= observed.timestamp() <= row["ended_at"]
                or not isinstance(adapters, list) or not isinstance(registry, dict)):
            continue
        age = now - int(observed.timestamp())
        registry_status = registry.get("status")
        return {"status": "verified", "observed_at": _utc(int(observed.timestamp())),
                "age_seconds": age, "stale": age > inventory.INVENTORY_INTERVAL + 300,
                "evidence_sha256": row["result_sha256"], "registered_adapters": len(adapters),
                "installed_adapters": sum(isinstance(adapter, dict) and adapter.get("installed") is True
                                          for adapter in adapters),
                "owner_registry_status": registry_status if registry_status in
                ("owner-declared", "missing", "unverified") else "unknown"}
    return missing


def _timers(runner, *, units=UNITS):
    states = {}
    for unit in units:
        try:
            if runner is None:
                reply = subprocess.run(["systemctl", "--user", "is-active", unit],
                                       capture_output=True, text=True, timeout=2, check=False)
                state = reply.stdout.strip()
            else:
                state = runner(unit)
            states[unit] = state if state in UNIT_STATES else "unknown"
        except (OSError, subprocess.TimeoutExpired, TypeError):
            states[unit] = "unknown"
    return states


def _atomic_snapshot(state, payload, name="dashboard-snapshot.json"):
    raw = (json.dumps(payload, sort_keys=True, allow_nan=False) + "\n").encode()
    fd, pending = tempfile.mkstemp(prefix=".dashboard-", dir=state)
    temporary = Path(pending)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, state / name)
        parent = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        temporary.unlink(missing_ok=True)
    return len(raw)


def write_daily_report(root, *, now):
    """Save one owner-only report per IST date using the existing runtime evidence."""
    check_utc_second(now)
    state = Path(root) / "state"
    private(state.lstat(), stat.S_ISDIR)
    day = (_at(now) + timedelta(hours=5, minutes=30)).date()
    report_name = f"layer1-report-{day}.json"
    try:
        payload = json.loads(_read_private(state / report_name, 16000))
    except FileNotFoundError:
        pass
    else:
        if payload.get("schema_version") != 1 or payload.get("report_date_ist") != str(day):
            raise ValueError("invalid existing daily report")
        return "already-recorded"

    report = daily_evidence(root, now=now)
    if report is None:
        return "awaiting-current-heartbeat"
    _atomic_snapshot(state, report, report_name)
    return "recorded"


def daily_evidence(root, *, now):
    """Read current inputs for the daily report and its local inference step."""
    check_utc_second(now)
    state = Path(root) / "state"
    snapshot = json.loads(_read_private(state / "dashboard-snapshot.json", 64000))
    heartbeat = snapshot.get("heartbeat") or {}
    revision = _commit(Path(root))
    observed = oci.utc_time(heartbeat.get("last_heartbeat_at"))
    if revision is None or snapshot.get("installed_commit") != revision or heartbeat.get("stale") is not False or observed is None:
        return None
    start = max(0, (now // 300 - 287) * 300)
    with _connect(state / "worker.sqlite3") as db:
        rows = db.execute("SELECT t.idempotency_key, a.execution_provider, e.status, e.ended_at "
                          "FROM execution_records e JOIN private_tasks t ON (e.tenant,e.task_id)=(t.tenant,t.task_id) "
                          "JOIN private_task_attempts a ON (e.tenant,e.task_id,e.attempt)=(a.tenant,a.task_id,a.attempt) "
                          "WHERE e.tenant='nexus' AND e.operation='nexus.heartbeat' AND e.ended_at BETWEEN ? AND ?",
                          (start, now))
        slots = set()
        failures = 0
        for key, provider, status, ended in rows:
            if not _matches(TIMER_PROVIDER, provider):
                continue
            if status != "succeeded":
                failures += 1
                continue
            slot = ended - ended % 300
            if key == f"nexus.heartbeat:{slot}":
                slots.add(slot)
    day = (_at(now) + timedelta(hours=5, minutes=30)).date()
    return {"schema_version": 1, "report_date_ist": str(day), "generated_at": _utc(now),
              "installed_commit": revision, "window_start": _utc(start),
              "scheduled_heartbeat_slots": (now - start) // 300 + 1,
              "observed_successful_slots": len(slots), "failed_timer_attempts": failures,
              "heartbeat": heartbeat, "queue_depth": snapshot.get("queue_depth"),
              "inventory": snapshot.get("inventory"), "oci_usage": snapshot.get("oci_usage"),
              "adapter_attempts": snapshot.get("adapters"), "timers": snapshot.get("timers")}


def write_snapshot(root, *, now, database=None, timer_runner=None, boot_time=None):
    check_utc_second(now)
    root = Path(root)
    state = root / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    private(state.lstat(), stat.S_ISDIR)
    outputs = state / "outputs"
    revision = _commit(root)
    timers = _timers(timer_runner)
    payload = {
        "as_of": _utc(now), "installed_commit": revision or "unknown", "timers": timers,
        "heartbeat": {"last_heartbeat_at": None, "stale": True, "reason": "ledger-unavailable"},
        "queue_depth": None, "oci_usage": {"status": "unknown", "reason": "ledger-unavailable", "spend_usd": None},
        "adapters": [],
        "inventory": {"status": "unknown", "reason": "ledger-unavailable", "stale": True},
    }
    try:
        with _connect(Path(database) if database is not None else state / "worker.sqlite3") as db:
            payload["heartbeat"] = _heartbeat(db, outputs, now, revision,
                                             _boot_time() if boot_time is None else boot_time,
                                             timers["commandos-heartbeat.timer"])
            payload["queue_depth"] = db.execute(
                "SELECT count(*) FROM private_tasks WHERE tenant='nexus' AND status IN ('queued','leased')"
            ).fetchone()[0]
            payload["oci_usage"] = _usage(db, outputs, now)
            payload["inventory"] = _inventory(db, outputs, now, revision)
            payload["adapters"] = [_project_attempt(row, now)
                                   for row in _attempts(db, "nexus-adapter", None, 20)
                                   if re.fullmatch(r"adapter_[a-z0-9_]{1,40}", row["operation"])]
    except (OSError, sqlite3.Error, OverflowError, ValueError):
        pass
    size = _atomic_snapshot(state, payload)
    return {"status": "ok", "bytes": size, "stale": payload["heartbeat"]["stale"]}


def main():
    try:
        result = write_snapshot(Path.home() / "commandos", now=int(time.time()))
    except (OSError, TaskConflict, AttributeError):
        print(json.dumps({"status": "BLOCKED", "reason": "owner-local-snapshot-unavailable"}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
