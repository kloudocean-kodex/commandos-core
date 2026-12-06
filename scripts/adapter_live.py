#!/usr/bin/env python3
"""Run one registered adapter through the named-job path and store its real outcome."""
import argparse
from pathlib import Path
import sqlite3
import sys

import adapter_dispatch as dispatch
import nexus_heartbeat as heartbeat
import private_task_ledger as ledger

EMPLOYEE = "nexus-adapter"
COMPLETED = {"ok", "offline", "dry-run", "ready", "succeeded", "unknown"}


def _reason(payload):
    text = payload.get("reason") if isinstance(payload, dict) else None
    if not isinstance(text, str) or not text.strip():
        text = "adapter result was not ok"
    return " ".join(text.split())[:200]


def record(db, output_dir, adapter, params, now, *, key, max_attempts=3, deadline=None, invoke=None):
    """Submit one idempotent job. BLOCKED and failed stay failed records, with the reason in JSON."""
    names = dispatch.default_names()
    if adapter not in names:
        raise ValueError("adapter is not registered")
    if not ledger.IDENTIFIER.fullmatch(key):
        raise ValueError("invalid idempotency key")
    loaded = dispatch.load(Path(dispatch.__file__).resolve().parent, names)
    clean = heartbeat._params(params)
    digest = heartbeat._digest(adapter, key, clean)
    if deadline is None:
        deadline = now + 3600
    task_id = ledger.submit(
        db, tenant="nexus", employee=EMPLOYEE, operation=adapter, idempotency_key=key,
        input_sha256=digest, now=now, deadline=deadline, max_attempts=max_attempts)
    scope = dict(tenant="nexus", employee=EMPLOYEE, operation=adapter, task_id=task_id)
    lease = ledger.claim(
        db, tenant="nexus", employee=EMPLOYEE, operation=adapter, now=now,
        lease_seconds=60, task_id=task_id, max_leased=1)
    if lease is None:
        return heartbeat._no_claim(db, scope, output_dir)
    if heartbeat._digest(lease.operation, lease.idempotency_key, clean) != lease.input_sha256:
        raise ledger.TaskConflict("Stored input binding differs")
    exec_id = ledger.open_execution(db, lease, now)
    try:
        payload = invoke(clean) if invoke is not None else dispatch.run(loaded, adapter, clean)
        if not isinstance(payload, dict):
            payload = {"status": "failed", "reason": "adapter result must be an object"}
    except (TimeoutError, BlockingIOError, heartbeat.RetryableProbe):
        payload = {"status": "failed", "reason": "adapter retryable failure", "retry": True}
    except Exception:
        payload = {"status": "failed", "reason": "adapter raised"}
    rel, file_digest = heartbeat.write_output(output_dir, exec_id, payload)
    status = payload.get("status")
    if status in COMPLETED:
        ledger.close_execution(
            db, lease, exec_id, now, status="succeeded", result=rel, result_sha256=file_digest)
        return {"status": "succeeded", "exec_id": exec_id, "task_id": task_id,
                "attempt": lease.attempt, "adapter_status": status}
    reason = _reason(payload)
    retry = status == "failed" and payload.get("retry") is True and lease.attempt < max_attempts
    outcome = ledger.close_execution(
        db, lease, exec_id, now, status="failed",
        error_type="Blocked" if status == "BLOCKED" else "Failed",
        error_detail=reason, retry=retry)
    return {"status": outcome, "exec_id": exec_id, "task_id": task_id, "attempt": lease.attempt,
            "adapter_status": status, "reason": reason}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adapter", required=True)
    parser.add_argument("--mode", default="offline")
    parser.add_argument("--provider", default="")
    parser.add_argument("--action", default="")
    parser.add_argument("--file-id", default="")
    parser.add_argument("--to", default="")
    args = parser.parse_args(argv)
    params = {"mode": args.mode}
    if args.provider:
        params["provider"] = args.provider
    if args.action:
        params["action"] = args.action
    if args.file_id:
        params["file_id"] = args.file_id
    if args.to:
        params["to"] = args.to
    root = Path.home() / "commandos"
    state = root / "state"
    output = state / "outputs"
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    with sqlite3.connect(state / "worker.sqlite3", timeout=30) as db:
        ledger.initialize(db)
        now = heartbeat.utc_now()
        result = record(db, output, args.adapter, params, now, key=f"l1b-{args.adapter}-{args.mode}")
    print({key: result.get(key) for key in ("status", "exec_id", "attempt", "adapter_status", "reason")})
    if result.get("status") in ("queued", "waiting"):
        return 75
    return 0 if result.get("status") == "succeeded" else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("Adapter live error: " + type(exc).__name__, file=sys.stderr)
        raise SystemExit(1) from None
