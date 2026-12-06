#!/usr/bin/env python3
"""Write a read-only JSON snapshot for the existing loopback dashboard."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import subprocess
import tempfile

import adapter_oci_usage as oci

HEARTBEAT_MAX_AGE = 15 * 60
UNITS = ("commandos-nexus.service", "commandos-nexus.timer", "commandos-heartbeat.timer")


def _utc(now):
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _connect(database):
    return sqlite3.connect(f"file:{database}?mode=ro", uri=True)


def _heartbeat(db, now):
    try:
        row = db.execute(
            """SELECT e.ended_at FROM execution_records e
               JOIN private_tasks t ON t.tenant=e.tenant AND t.task_id=e.task_id
               WHERE t.operation='nexus.heartbeat' AND e.status='succeeded' AND e.ended_at IS NOT NULL
               ORDER BY e.ended_at DESC LIMIT 1"""
        ).fetchone()
    except sqlite3.Error:
        return {"last_heartbeat_at": None, "stale": True, "reason": "ledger unread"}
    if not row or type(row[0]) is not int:
        return {"last_heartbeat_at": None, "stale": True, "reason": "no heartbeat"}
    age = now - row[0]
    return {"last_heartbeat_at": _utc(row[0]), "age_seconds": age, "stale": age > HEARTBEAT_MAX_AGE}


def _queue_depth(db):
    try:
        row = db.execute(
            "SELECT count(*) FROM private_tasks WHERE status IN ('queued','leased')"
        ).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def _adapters(db):
    try:
        rows = db.execute(
            """SELECT operation, exec_id, status, error_type, error_detail
               FROM execution_records WHERE operation LIKE 'adapter_%'
               ORDER BY started_at DESC LIMIT 20"""
        ).fetchall()
    except sqlite3.Error:
        return []
    items = []
    for operation, exec_id, status, error_type, error_detail in rows:
        items.append({"operation": operation, "exec_id": exec_id, "status": status,
                      "blocked_reason": error_detail if error_type == "Blocked" else None})
    return items


def _timers(runner=None):
    states = {}
    for unit in UNITS:
        if runner is None:
            try:
                proc = subprocess.run(["systemctl", "--user", "is-active", unit],
                                      capture_output=True, text=True, timeout=2)
                state = (proc.stdout or "").strip().split()[:1]
                states[unit] = state[0] if state else "unknown"
            except (OSError, subprocess.TimeoutExpired):
                states[unit] = "unknown"
        else:
            states[unit] = runner(unit)
    return states


def _commit(root):
    try:
        value = (Path(root) / "runtime" / "installed-commit").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return "unknown"
    return value if len(value) == 40 and all(ch in "0123456789abcdef" for ch in value) else "unknown"


def _usage(result):
    if not isinstance(result, dict):
        result = {}
    return {"currency": result.get("currency"), "period_start": result.get("period_start"),
            "period_end": result.get("period_end"), "amount": result.get("amount"),
            "freshness": result.get("freshness"), "spend_usd": None if result.get("currency") != "USD" else result.get("spend_usd"),
            "status": result.get("status"), "reason": result.get("reason")}


def write_snapshot(root, *, now, database=None, usage=None, timer_runner=None):
    root = Path(root)
    state = root / "state"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    database = Path(database) if database else state / "worker.sqlite3"
    heartbeat = {"last_heartbeat_at": None, "stale": True, "reason": "ledger missing"}
    depth = None
    adapters = []
    if database.is_file():
        db = _connect(database)
        try:
            heartbeat = _heartbeat(db, now)
            depth = _queue_depth(db)
            adapters = _adapters(db)
        finally:
            db.close()
    if usage is None:
        usage = oci.query()
    payload = {"as_of": _utc(now), "installed_commit": _commit(root), "timers": _timers(timer_runner),
               "heartbeat": heartbeat, "queue_depth": depth, "oci_usage": _usage(usage),
               "adapters": adapters}
    raw = (json.dumps(payload, sort_keys=True) + "\n").encode()
    fd, temporary = tempfile.mkstemp(prefix=".dashboard-", dir=state)
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_path, 0o600)
        destination = state / "dashboard-snapshot.json"
        os.replace(temp_path, destination)
    finally:
        temp_path.unlink(missing_ok=True)
    return {"status": "ok", "bytes": len(raw), "stale": heartbeat.get("stale") is True}


def main():
    root = Path.home() / "commandos"
    result = write_snapshot(root, now=int(__import__("time").time()))
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
