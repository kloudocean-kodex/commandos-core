#!/usr/bin/env python3
"""Five-minute Nexus heartbeat. The private task ledger is the only queue."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

import adapter_dispatch as dispatch
import private_task_ledger as ledger

NEXUS_TENANT = "nexus"
NEXUS_EMPLOYEE = "nexus-timer"
HEARTBEAT = "nexus.heartbeat"
INTERVAL = 300
FORBIDDEN = {"token", "password", "secret", "authorization", "api_key", "credential", "private_key"}


def slot_start(now):
    ledger.check_utc_second(now)
    return now - (now % INTERVAL)


def _params(params):
    if params is None:
        params = {}
    if not isinstance(params, dict) or len(params) > 8:
        raise ValueError("Invalid params")
    clean = {}
    for key, value in params.items():
        if not isinstance(key, str) or key.lower() in FORBIDDEN or not ledger.IDENTIFIER.fullmatch(key):
            raise ValueError("Invalid param name")
        if type(value) not in (str, int, bool):
            raise ValueError("Invalid param value")
        if type(value) is int and (type(value) is bool or value < 0):
            raise ValueError("Invalid param value")
        if isinstance(value, str) and (len(value) > 80 or any(ch not in " -_.:/" and not ch.isalnum() for ch in value)):
            raise ValueError("Invalid param value")
        clean[key] = value
    return clean


def _digest(operation, idempotency_key, params):
    blob = json.dumps({"key": idempotency_key, "operation": operation, "params": params},
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def _detail(exc):
    text = "".join(ch for ch in " ".join(str(exc).split()) if ch.isprintable())[:240]
    return text or type(exc).__name__


def write_output(directory, exec_id, payload):
    if not ledger.EXEC_ID.fullmatch(exec_id):
        raise ValueError("Invalid execution id")
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = json.dumps(payload, sort_keys=True)
    if len(raw) > 8000:
        raise ValueError("Result too large")
    path = directory / (exec_id + ".json")
    tmp = directory / (exec_id + ".json.tmp")
    tmp.write_text(raw + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return "outputs/" + exec_id + ".json"


def resource_report(db, *, tenant, employee, root, runner=None):
    import nexus_worker
    report = nexus_worker.healthcheck_report(root, runner=runner)
    report["queue_depth"] = ledger.queue_depth(db, tenant=tenant, employee=employee)
    report["spend_usd"] = 0
    return report


def run_named(db, *, tenant, employee, operation, idempotency_key, params, now, deadline,
              invoke, output_dir, max_attempts=5, lease_seconds=60, max_leased=None):
    """Submit, lease, and record one named job on the existing task ledger."""
    params = _params(params)
    digest = _digest(operation, idempotency_key, params)
    task_id = ledger.submit(db, tenant=tenant, employee=employee, operation=operation,
                            idempotency_key=idempotency_key, input_sha256=digest, now=now,
                            deadline=deadline, max_attempts=max_attempts)
    scope = dict(tenant=tenant, employee=employee, operation=operation, task_id=task_id)
    lease = ledger.claim(db, tenant=tenant, employee=employee, operation=operation, now=now,
                         lease_seconds=lease_seconds, task_id=task_id, max_leased=max_leased)
    if lease is None:
        if ledger.completed_receipt(db, **scope):
            history = ledger.execution_history(db, **scope)
            last = history[-1] if history else {}
            return {"status": "succeeded", "duplicate": True, "task_id": task_id,
                    "exec_id": last.get("exec_id"), "attempt": last.get("attempt")}
        return {"status": "waiting", "task_id": task_id}
    exec_id = ledger.open_execution(db, lease, now)
    try:
        payload = invoke(params)
        if not isinstance(payload, dict):
            raise TypeError("Job result must be an object")
        rel = write_output(output_dir, exec_id, payload)
        file_digest = hashlib.sha256((Path(output_dir) / (exec_id + ".json")).read_bytes()).hexdigest()
    except Exception as exc:
        error_type = type(exc).__name__
        if not ledger.IDENTIFIER.fullmatch(error_type):
            error_type = "Error"
        with ledger.transaction(db):
            ledger.close_execution(db, lease, exec_id, now, status="failed",
                                   error_type=error_type, error_detail=_detail(exc))
            outcome = ledger.fail(db, lease, now, retry=True)
        return {"status": outcome, "exec_id": exec_id, "task_id": task_id,
                "attempt": lease.attempt, "error_type": error_type}
    with ledger.transaction(db):
        ledger.complete(db, lease, file_digest, now)
        ledger.close_execution(db, lease, exec_id, now, status="succeeded", result=rel)
    return {"status": "succeeded", "exec_id": exec_id, "task_id": task_id,
            "attempt": lease.attempt, "result": rel}


def run_heartbeat(db, now, output_dir, root, adapters=None, system_runner=None):
    started = slot_start(now)
    if adapters is None:
        adapters = dispatch.load(Path(__file__).resolve().parent, dispatch.default_names())

    def invoke(params):
        probed = dispatch.run(adapters, "adapter_resource_probe", {"label": "heartbeat"})
        report = resource_report(db, tenant=NEXUS_TENANT, employee=NEXUS_EMPLOYEE,
                                 root=root, runner=system_runner)
        return {"probe": probed, "report": report, "slot": params["slot"]}

    return run_named(db, tenant=NEXUS_TENANT, employee=NEXUS_EMPLOYEE, operation=HEARTBEAT,
                     idempotency_key="nexus.heartbeat:" + str(started), params={"slot": started},
                     now=now, deadline=started + INTERVAL, invoke=invoke, output_dir=output_dir,
                     max_attempts=3, lease_seconds=60)


def main():
    os.umask(0o077)
    root = Path.home() / "commandos"
    state = root / "state"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    output = state / "outputs"
    with sqlite3.connect(state / "worker.sqlite3", timeout=30) as db:
        ledger.initialize(db)
        now = int(time.time())
        ledger.recover_expired_executions(db, tenant=NEXUS_TENANT, employee=NEXUS_EMPLOYEE, now=now)
        result = run_heartbeat(db, now, output, root)
    summary = {key: result.get(key) for key in ("status", "exec_id", "attempt", "error_type") if key in result}
    print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("Heartbeat error: " + type(exc).__name__, file=sys.stderr)
        raise SystemExit(1) from None
