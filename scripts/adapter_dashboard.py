"""Registry entry for the read-only dashboard snapshot. Offline until mode is write."""
from pathlib import Path
import time

import dashboard_snapshot
from private_task_ledger import TaskConflict


def describe():
    return {"name": "adapter_dashboard", "kind": "dashboard-snapshot", "network": False}


def run(params=None):
    mode = (params or {}).get("mode", "offline")
    if mode != "write":
        return {"status": "offline", "path": "state/dashboard-snapshot.json"}
    try:
        return dashboard_snapshot.write_snapshot(Path.home() / "commandos", now=int(time.time()))
    except (OSError, TaskConflict, AttributeError):
        return {"status": "BLOCKED", "reason": "owner-local-snapshot-unavailable"}
