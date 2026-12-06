#!/usr/bin/env python3
"""Run one registered adapter and store the result as an execution record."""
import argparse
from pathlib import Path
import sqlite3
import sys

import adapter_dispatch as dispatch
import nexus_heartbeat as heartbeat
import private_task_ledger as ledger

EMPLOYEE = "nexus-adapter"


def record(db, output_dir, adapter, params, now, *, key):
    names = dispatch.default_names()
    if adapter not in names:
        raise ValueError("adapter is not registered")
    loaded = dispatch.load(Path(dispatch.__file__).resolve().parent, names)

    def invoke(values):
        return dispatch.run(loaded, adapter, values)

    return heartbeat.run_named(
        db, tenant="nexus", employee=EMPLOYEE, operation=adapter, idempotency_key=key,
        params=params, now=now, deadline=now + 3600, invoke=invoke, output_dir=output_dir,
        max_attempts=1, lease_seconds=60, clock=lambda: now)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adapter", required=True)
    parser.add_argument("--mode", default="offline")
    parser.add_argument("--provider", default="")
    parser.add_argument("--action", default="")
    parser.add_argument("--file-id", default="")
    args = parser.parse_args(argv)
    params = {"mode": args.mode}
    if args.provider:
        params["provider"] = args.provider
    if args.action:
        params["action"] = args.action
    if args.file_id:
        params["file_id"] = args.file_id
    root = Path.home() / "commandos"
    state = root / "state"
    output = state / "outputs"
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    with sqlite3.connect(state / "worker.sqlite3", timeout=30) as db:
        ledger.initialize(db)
        now = heartbeat.utc_now()
        result = record(db, output, args.adapter, params, now, key=f"l1b-{args.adapter}-{args.mode}")
    print({"status": result.get("status"), "exec_id": result.get("exec_id"), "attempt": result.get("attempt")})
    return 0 if result.get("status") in ("succeeded", "waiting") else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("Adapter live error: " + type(exc).__name__, file=sys.stderr)
        raise SystemExit(1) from None
