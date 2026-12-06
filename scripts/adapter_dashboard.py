"""Registry entry for the read-only dashboard snapshot. Offline until mode is write."""
from pathlib import Path

import dashboard_snapshot


def describe():
    return {"name": "adapter_dashboard", "kind": "dashboard-snapshot", "network": False}


def run(params=None):
    mode = (params or {}).get("mode", "offline")
    if mode != "write":
        return {"status": "offline", "path": "state/dashboard-snapshot.json"}
    return dashboard_snapshot.write_snapshot(Path.home() / "commandos", now=int(__import__("time").time()))
