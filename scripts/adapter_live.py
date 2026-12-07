#!/usr/bin/env python3
"""Run one registered owner adapter through the private task ledger."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

import adapter_dispatch as dispatch
import nexus_heartbeat as heartbeat
import private_task_ledger as ledger

EMPLOYEE = "nexus-adapter"
COMPLETED = {"ok", "offline", "dry-run", "ready", "succeeded"}
OWNER_ADAPTER_LEASE_SECONDS = 300


def _params(adapter, params):
    mail_fields = ("to", "mailbox", "from_email")
    clean = heartbeat._params({key: value for key, value in params.items() if key not in mail_fields})
    if adapter == "adapter_email":
        clean.setdefault("provider", "gmail")
        clean.setdefault("action", "send")
    for name in mail_fields:
        if name not in params:
            continue
        if adapter != "adapter_email":
            raise ValueError("Mail addresses require the mail adapter")
        if name != "to" and (clean["provider"] != "zoho" or not clean["action"].startswith("oauth-")):
            raise ValueError("Mailbox and From selection require Zoho OAuth")
        from adapter_email import normalize_recipient
        address = normalize_recipient(params[name])
        if address is None:
            raise ValueError("Use one valid email address")
        clean[name] = address
    return clean


def _reason(payload):
    text = payload.get("reason")
    if not isinstance(text, str) or not text.strip():
        text = "adapter result was not ok"
    return " ".join(text.split())[:200]


def record(db, output_dir, adapter, params, now, *, key=None, run_id="default",
           max_attempts=3, deadline=None, invoke=None, clock=None, execution_provider=None):
    """Run a new or due attempt while retaining the original task binding."""
    if adapter not in dispatch.default_names():
        raise ValueError("adapter is not registered")
    clean = _params(adapter, params)
    if key is None:
        ledger.checked(ledger.IDENTIFIER, run_id)
        key = "l1b-" + heartbeat._digest(adapter, run_id, clean)
    ledger.checked(ledger.IDENTIFIER, key)
    if (adapter == "adapter_email" and clean.get("mode") == "live"
            and clean.get("action", "send") in ("send", "oauth-send")):
        # Never reclaim a delivery that may already have been accepted by SMTP.
        max_attempts = 1
    digest = heartbeat._digest(adapter, key, clean)
    start = time.monotonic()
    if clock is None:
        def clock():
            return now + int(time.monotonic() - start)

    task_id = ledger.submit(
        db, tenant="nexus", employee=EMPLOYEE, operation=adapter, idempotency_key=key,
        input_sha256=digest, now=now, deadline=now + 3600 if deadline is None else deadline,
        max_attempts=max_attempts, reuse_deadline=deadline is None)
    scope = dict(tenant="nexus", employee=EMPLOYEE, operation=adapter, task_id=task_id)
    lease = ledger.claim(
        db, tenant="nexus", employee=EMPLOYEE, operation=adapter, now=now,
        lease_seconds=OWNER_ADAPTER_LEASE_SECONDS, task_id=task_id, max_leased=1)
    if lease is None:
        result = heartbeat._no_claim(db, scope, output_dir)
        if result["status"] == "failed":
            history = ledger.execution_history(db, **scope)
            if history:
                previous = history[-1]
                result.update(exec_id=previous["exec_id"], attempt=previous["attempt"],
                              reason=previous["error_detail"])
        return result
    if heartbeat._digest(lease.operation, lease.idempotency_key, clean) != lease.input_sha256:
        raise ledger.TaskConflict("Stored input binding differs")
    exec_id = ledger.open_execution(db, lease, now, execution_provider=execution_provider)
    try:
        if invoke is None:
            loaded = dispatch.load(Path(dispatch.__file__).resolve().parent, (adapter,))
            payload = dispatch.run(loaded, adapter, clean)
        else:
            payload = invoke(clean)
        if not isinstance(payload, dict):
            payload = {"status": "failed", "reason": "adapter result must be an object"}
    except (TimeoutError, BlockingIOError, heartbeat.RetryableProbe):
        payload = {"status": "failed", "reason": "adapter retryable failure", "retry": True}
    except Exception:
        payload = {"status": "failed", "reason": "adapter raised"}
    try:
        rel, file_digest = heartbeat.write_output(output_dir, exec_id, payload)
    except (OSError, TypeError, ValueError):
        reason = "adapter output could not be saved"
        ledger.close_execution(db, lease, exec_id, clock(), status="failed",
                               error_type="EvidenceWriteFailed", error_detail=reason)
        return {"status": "failed", "exec_id": exec_id, "task_id": task_id,
                "attempt": lease.attempt, "reason": reason}
    status = payload.get("status")
    if status in COMPLETED:
        ledger.close_execution(
            db, lease, exec_id, clock(), status="succeeded", result=rel, result_sha256=file_digest)
        return {"status": "succeeded", "exec_id": exec_id, "task_id": task_id,
                "attempt": lease.attempt, "adapter_status": status}
    reason = _reason(payload)
    retry = status == "failed" and payload.get("retry") is True and lease.attempt < max_attempts
    error = {"BLOCKED": "Blocked", "unknown": "Unavailable"}.get(status, "Failed")
    outcome = ledger.close_execution(
        db, lease, exec_id, clock(), status="failed", error_type=error,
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
    parser.add_argument("--mailbox", default="")
    parser.add_argument("--from-email", default="")
    parser.add_argument("--probe", choices=("availability", "arithmetic", "fallback"))
    parser.add_argument("--url", default="")
    parser.add_argument("--kind", choices=("html", "json", "render"))
    parser.add_argument("--run-id", default="default",
                        help="Identifier for a deliberate new run. Reuse it to resume the same job.")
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
    if args.mailbox:
        params["mailbox"] = args.mailbox
    if args.from_email:
        params["from_email"] = args.from_email
    if args.probe:
        if args.adapter != "adapter_ai":
            parser.error("--probe requires the AI adapter")
        params["probe"] = args.probe
    if args.url or args.kind:
        if args.adapter != "adapter_web":
            parser.error("--url and --kind require the web adapter")
        if args.url:
            params["url"] = args.url
        if args.kind:
            params["kind"] = args.kind
    root = Path.home() / "commandos"
    state = root / "state"
    output = state / "outputs"
    original_umask = os.umask(0o077)
    try:
        output.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(state / "worker.sqlite3", timeout=30)) as db, db:
            ledger.initialize(db)
            result = record(db, output, args.adapter, params, heartbeat.utc_now(),
                            run_id=args.run_id)
    finally:
        os.umask(original_umask)
    print(json.dumps({key: result.get(key) for key in
          ("status", "exec_id", "task_id", "attempt", "adapter_status", "reason")}, sort_keys=True))
    if result["status"] in ("queued", "waiting"):
        return 75
    return 0 if result["status"] == "succeeded" else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("Adapter live error: " + type(exc).__name__, file=sys.stderr)
        raise SystemExit(1) from None
