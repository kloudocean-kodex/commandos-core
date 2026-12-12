#!/usr/bin/env python3
"""Five-minute Nexus heartbeat. The private task ledger is the only queue."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import json
import os
import signal
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

import adapter_dispatch as dispatch
import private_task_ledger as ledger

NEXUS_TENANT = "nexus"
NEXUS_EMPLOYEE = "nexus-timer"
HEARTBEAT = "nexus.heartbeat"
PROBE_EMPLOYEE = "nexus-owner"
PROBE = "nexus.host_probe"
PROBE_MODES = ("normal", "retry-proof", "recovery-proof")
PROBE_CONCURRENCY = 2
PROBE_LEASE_SECONDS = 15
PROBE_WORKER_LIMIT = 3
INTERVAL = 300
MAX_REPORTING_SECONDS = 25
REPORTING_DEADLINE_SECONDS = 105
DELIVERY_BUDGET_SECONDS = 55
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


class RetryableProbe(RuntimeError):
    """An allowlisted probe failure with no external effect."""


def utc_now():
    return int(time.time())


def write_output(directory, exec_id, payload):
    if not ledger.EXEC_ID.fullmatch(exec_id):
        raise ValueError("Invalid execution id")
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = (json.dumps(payload, sort_keys=True, allow_nan=False) + "\n").encode()
    if len(raw) > 8000:
        raise ValueError("Result too large")
    path = directory / (exec_id + ".json")
    fd, temp_name = tempfile.mkstemp(prefix=".pending-", dir=directory)
    temporary = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if hasattr(os, "O_DIRECTORY"):
            parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
    finally:
        temporary.unlink(missing_ok=True)
    return f"outputs/{exec_id}.json", hashlib.sha256(raw).hexdigest()


def resource_report(db, *, tenant, employee, root, runner=None):
    import nexus_worker
    report = nexus_worker.healthcheck_report(root, runner=runner)
    report["queue_depth"] = ledger.queue_depth(db, tenant=tenant, employee=employee)
    return report


def _run_lease(db, lease, params, invoke, output_dir, clock, execution_provider=None):
    exec_id = ledger.open_execution(db, lease, clock(), execution_provider=execution_provider)
    try:
        if _digest(lease.operation, lease.idempotency_key, params) != lease.input_sha256:
            raise ValueError("Stored input binding differs")
        payload = invoke(params)
        if not isinstance(payload, dict):
            raise TypeError("Job result must be an object")
        result, digest = write_output(output_dir, exec_id, payload)
    except Exception as exc:
        error_type = type(exc).__name__
        if not ledger.IDENTIFIER.fullmatch(error_type):
            error_type = "Error"
        outcome = ledger.close_execution(
            db, lease, exec_id, clock(), status="failed", error_type=error_type,
            error_detail="Local operation failed", retry=isinstance(exc, (RetryableProbe, TimeoutError, BlockingIOError)),
        )
        return {"status": outcome, "exec_id": exec_id, "task_id": lease.task_id,
                "attempt": lease.attempt, "error_type": error_type}
    ledger.close_execution(db, lease, exec_id, clock(), status="succeeded", result=result, result_sha256=digest)
    return {"status": "succeeded", "exec_id": exec_id, "task_id": lease.task_id,
            "attempt": lease.attempt, "result": result}


def _no_claim(db, scope, output_dir):
    state = ledger.task_state(db, **scope)
    if state == "completed":
        history = ledger.execution_history(db, **scope)
        receipt = ledger.completed_receipt(db, **scope)
        last = history[-1] if history else {}
        exec_id = last.get("exec_id")
        if last.get("status") != "succeeded" or receipt is None or receipt[1] != last["attempt"]:
            return {"status": "evidence_missing", "task_id": scope["task_id"]}
        path = Path(output_dir) / (exec_id + ".json")
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                return {"status": "evidence_missing", "task_id": scope["task_id"]}
            with path.open("rb") as stream:
                contents = stream.read(8001)
            if len(contents) > 8000 or hashlib.sha256(contents).hexdigest() != receipt[0]:
                return {"status": "evidence_missing", "task_id": scope["task_id"]}
        except OSError:
            return {"status": "evidence_missing", "task_id": scope["task_id"]}
        return {"status": "succeeded", "duplicate": True, "task_id": scope["task_id"],
                "exec_id": exec_id, "attempt": last["attempt"]}
    return {"status": state if state in ("failed", "blocked") else "waiting", "task_id": scope["task_id"]}


def run_named(db, *, tenant, employee, operation, idempotency_key, params, now, deadline,
              invoke, output_dir, max_attempts=5, lease_seconds=60, max_leased=1, clock=utc_now):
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
        return _no_claim(db, scope, output_dir)
    return _run_lease(db, lease, params, invoke, output_dir, clock)


def run_heartbeat(db, now, output_dir, root, adapters=None, system_runner=None, clock=utc_now,
                  execution_provider=None):
    started = slot_start(now)
    if adapters is None:
        adapters = dispatch.load(Path(__file__).resolve().parent, dispatch.default_names())

    def invoke(params):
        probed = dispatch.run(adapters, "adapter_resource_probe", {"label": "heartbeat"})
        report = resource_report(db, tenant=NEXUS_TENANT, employee=NEXUS_EMPLOYEE,
                                 root=root, runner=system_runner)
        return {"probe": probed, "report": report, "slot": params["slot"]}

    scope = {"tenant": NEXUS_TENANT, "employee": NEXUS_EMPLOYEE, "operation": HEARTBEAT}
    key = f"{HEARTBEAT}:{started}"
    task_id = ledger.submit(db, **scope, idempotency_key=key, input_sha256=_digest(HEARTBEAT, key, {"slot": started}),
                            now=now, deadline=started + INTERVAL, max_attempts=3)
    lease = ledger.claim(db, **scope, now=now, lease_seconds=60, max_leased=1)
    if lease is None:
        return _no_claim(db, {**scope, "task_id": task_id}, output_dir)
    prefix, sep, value = lease.idempotency_key.partition(":")
    params = {"slot": int(value)} if prefix == HEARTBEAT and sep and value.isascii() and value.isdecimal() else {}
    return _run_lease(db, lease, params, invoke, output_dir, clock, execution_provider)


def submit_probe(db, *, key, mode, now, deadline):
    if not ledger.IDENTIFIER.fullmatch(key) or len(key) > 64 or mode not in PROBE_MODES:
        raise ValueError("Invalid fixed probe request")
    idempotency_key = f"{PROBE}:{mode}:{key}"
    return ledger.submit(db, tenant=NEXUS_TENANT, employee=PROBE_EMPLOYEE, operation=PROBE,
                         idempotency_key=idempotency_key, input_sha256=_digest(PROBE, idempotency_key, {"mode": mode}),
                         now=now, deadline=deadline, max_attempts=3)


def work_probe(db, *, now, output_dir, clock=utc_now, wait=time.sleep, adapters=None,
               execution_provider="nexus-owner-probe"):
    lease = ledger.claim(db, tenant=NEXUS_TENANT, employee=PROBE_EMPLOYEE, operation=PROBE,
                         now=now, lease_seconds=PROBE_LEASE_SECONDS, max_leased=PROBE_CONCURRENCY)
    if lease is None:
        pending = ledger.queue_depth(db, tenant=NEXUS_TENANT, employee=PROBE_EMPLOYEE)
        return {"status": "waiting" if pending else "idle"}
    prefix, _, remainder = lease.idempotency_key.partition(":")
    mode, sep, key = remainder.partition(":")
    params = {"mode": mode} if prefix == PROBE and sep and key and mode in PROBE_MODES else {}
    if adapters is None:
        adapters = dispatch.load(Path(__file__).resolve().parent, dispatch.default_names())

    def invoke(values):
        mode = values["mode"]
        if lease.attempt == 1 and mode == "retry-proof":
            raise RetryableProbe("First rehearsal attempt")
        if lease.attempt == 1 and mode == "recovery-proof":
            wait(10)
        elif mode == "recovery-proof":
            wait(2)
        return dispatch.run(adapters, "adapter_resource_probe", {"label": "owner-probe"})

    return _run_lease(db, lease, params, invoke, output_dir, clock, execution_provider)


def _owner_path(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Owner-only task state required")


def _owner_file(path):
    fd = os.open(path, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    try:
        _owner_path(path, stat.S_ISREG)
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def process_slot(state, operation, count):
    """Keep a cross-process resource slot until the local operation returns."""
    import fcntl

    for number in range(count):
        with os.fdopen(_owner_file(state / f".{operation}.{number}.lock"), "r+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            yield True
            return
    yield False


def drain_probes(database, state, output, execution_provider):
    """Drain a bounded batch of due host probes through two independent workers."""
    def worker(_):
        results = []
        with process_slot(state, PROBE, PROBE_CONCURRENCY) as acquired:
            if not acquired:
                return results
            with closing(sqlite3.connect(database, timeout=30)) as db:
                ledger.initialize(db)
                for _ in range(PROBE_WORKER_LIMIT):
                    item = work_probe(db, now=utc_now(), output_dir=output, clock=utc_now,
                                     execution_provider=execution_provider)
                    if item["status"] in ("idle", "waiting"):
                        break
                    results.append(item["status"])
        return results

    with ThreadPoolExecutor(max_workers=PROBE_CONCURRENCY) as pool:
        return dict(Counter(status for results in pool.map(worker, range(PROBE_CONCURRENCY))
                            for status in results))


def systemd_provider(role):
    invocation = os.environ.get("INVOCATION_ID", "")
    if ledger.EXEC_ID.fullmatch(invocation):
        return f"nexus-timer-{role}.{invocation}"
    return f"nexus-default-{role}"


def natural_timer_trigger(db, heartbeat, provider):
    """Corroborate the running service invocation with this timer's real trigger."""
    prefix = "nexus-timer-heartbeat."
    if (heartbeat.get("status") != "succeeded" or heartbeat.get("duplicate")
            or not provider.startswith(prefix) or not ledger.EXEC_ID.fullmatch(provider[len(prefix):])):
        return None
    try:
        done = ledger.get_execution(db, tenant=NEXUS_TENANT, exec_id=heartbeat["exec_id"])
        identifier = subprocess.check_output(
            ["systemctl", "--user", "show", "commandos-heartbeat.service", "--property=InvocationID", "--value"],
            text=True, timeout=2, stderr=subprocess.DEVNULL).strip()
        trigger = subprocess.check_output(
            ["busctl", "--user", "get-property", "org.freedesktop.systemd1",
             "/org/freedesktop/systemd1/unit/commandos_2dheartbeat_2etimer",
             "org.freedesktop.systemd1.Timer", "LastTriggerUSec"],
            text=True, timeout=2, stderr=subprocess.DEVNULL).split()
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
        return None
    if (done is None or identifier != provider[len(prefix):] or len(trigger) != 2
            or trigger[0] != "t" or not trigger[1].isascii() or not trigger[1].isdecimal()
            or len(trigger[1]) > 18):
        return None
    usec = int(trigger[1])
    event = usec // 1000000
    if not 0 <= event <= done["started_at"] or slot_start(event) != slot_start(done["started_at"]):
        return None
    return usec


def refresh_reporting(db, root, output, *, clock=utc_now, timer_runner=None, execution_provider=None):
    """Refresh owner reports independently of heartbeat and probe outcomes."""
    from adapter_inventory import refresh_inventory
    from dashboard_snapshot import _timers, write_daily_report, write_snapshot

    states = _timers(timer_runner)

    def cached_state(unit):
        return states[unit]

    try:
        inventory_status = refresh_inventory(db, root, output, now=clock(),
                                             timer_runner=cached_state, clock=clock)
    except (OSError, ValueError, sqlite3.Error):
        inventory_status = "unavailable"
    try:
        dashboard_status = write_snapshot(root, now=clock(), timer_runner=cached_state)["status"]
    except (OSError, ValueError, sqlite3.Error):
        dashboard_status = "unavailable"
    try:
        report_status = write_daily_report(root, now=clock()) if dashboard_status == "ok" else "unavailable"
    except (OSError, ValueError, sqlite3.Error):
        report_status = "unavailable"
    try:
        analysis = (record_daily_analysis(db, root, output, clock=clock, execution_provider=execution_provider)
                    if report_status in ("recorded", "already-recorded") else {"status": "deferred"})
    except (OSError, ValueError, sqlite3.Error):
        analysis = {"status": "unavailable"}
    return {"inventory": inventory_status, "dashboard": dashboard_status, "daily_report": report_status,
            "daily_analysis": analysis}


def record_daily_analysis(db, root, output, *, clock, execution_provider=None):
    from adapter_ai import PersistentQuota, local_inference
    from adapter_live import record
    from dashboard_snapshot import daily_evidence

    now = clock()
    report = daily_evidence(root, now=now)
    if report is None or report["inventory"].get("status") != "verified" or report["inventory"].get("stale"):
        return {"status": "awaiting-current-inventory"}
    depth = report["queue_depth"]
    if type(depth) is not int or depth < 0:
        return {"status": "awaiting-queue-evidence"}

    def analyze(_params):
        quota = PersistentQuota(Path(root) / "state" / "ai-quota")
        if not quota.reserve("nexus-local", now):
            return {"status": "BLOCKED", "reason": "local inference quota unavailable"}
        prompt = (f"An operations report measured a task queue depth of {depth}. "
                  "If depth is zero, answer EMPTY. If greater than zero, answer PENDING. "
                  "Reply with one word only.")
        try:
            answer = local_inference(prompt, max_tokens=8)
        except (OSError, ValueError):
            return {"status": "failed", "reason": "local inference unavailable"}
        if answer != ("EMPTY" if depth == 0 else "PENDING"):
            return {"status": "failed", "reason": "unverified queue analysis"}
        return {"status": "ok", "provider": "nexus-local", "queue_analysis": answer,
                "queue_depth": depth, "report_date_ist": report["report_date_ist"],
                "revision": report["installed_commit"], "generated_at": report["generated_at"],
                "observed_successful_slots": report["observed_successful_slots"],
                "inventory_sha256": report["inventory"]["evidence_sha256"],
                "billing_sha256": report["oci_usage"].get("evidence_sha256"),
                "heartbeat_sha256": report["heartbeat"]["evidence_sha256"]}

    key = f"l1-report:{report['report_date_ist']}:{report['installed_commit']}"
    return record(db, output, "adapter_ai", {"mode": "daily-report"}, now,
                  key=key, max_attempts=1, invoke=analyze, clock=clock, execution_provider=execution_provider)


class ReportingTimeout(BaseException):
    """Interrupt optional reporting without interrupting heartbeat or probe work."""


def _reporting_timeout(signum, frame):
    raise ReportingTimeout


def _run_with_alarm(action, budget):
    if budget <= 0 or signal.getitimer(signal.ITIMER_REAL)[0]:
        return {"status": "deferred"}
    previous_handler = signal.signal(signal.SIGALRM, _reporting_timeout)
    try:
        signal.setitimer(signal.ITIMER_REAL, budget)
        return action()
    except ReportingTimeout:
        return {"status": "timed-out"}
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)


def bounded_reporting(db, root, output, *, elapsed, execution_provider=None):
    # The oneshot has a 120-second timeout. Leave 15 seconds for cleanup and shutdown.
    budget = min(MAX_REPORTING_SECONDS, REPORTING_DEADLINE_SECONDS - elapsed)
    return _run_with_alarm(
        lambda: refresh_reporting(db, root, output, clock=utc_now, execution_provider=execution_provider), budget)


def bounded_delivery(db, root, output, heartbeat, reporting, *, elapsed, execution_provider, timer_trigger_usec):
    from scheduled_report_delivery import load_delivery_config, send_scheduled_report

    try:
        config = load_delivery_config(root)
        if config is None:
            return {"state": "disabled"}
        if timer_trigger_usec is None:
            return {"state": "awaiting-natural-heartbeat"}
        daily = reporting.get("daily_analysis", {})
        if daily.get("status") != "succeeded":
            return {"state": "awaiting-daily-analysis"}
        # Zoho can need four sequential requests. Do not start near the unit deadline.
        if REPORTING_DEADLINE_SECONDS - elapsed < DELIVERY_BUDGET_SECONDS:
            return {"state": "deferred-for-time-budget"}
        return _run_with_alarm(
            lambda: send_scheduled_report(db, output, config, heartbeat_id=heartbeat["exec_id"],
                                          report_id=daily["exec_id"], execution_provider=execution_provider,
                                          timer_trigger_usec=timer_trigger_usec, clock=utc_now),
            DELIVERY_BUDGET_SECONDS,
        )
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return {"state": "delivery-unavailable"}


def main(argv=None):
    started = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_subparsers(dest="action")
    submit = action.add_parser("probe-submit")
    submit.add_argument("--idempotency-key", required=True)
    submit.add_argument("--deadline", type=int, required=True)
    submit.add_argument("--mode", choices=PROBE_MODES, default="normal")
    action.add_parser("probe-work")
    args = parser.parse_args(argv)
    os.umask(0o077)
    root = Path.home() / "commandos"
    state = root / "state"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    output = state / "outputs"
    _owner_path(state, stat.S_ISDIR)
    output.mkdir(mode=0o700, exist_ok=True)
    _owner_path(output, stat.S_ISDIR)
    database = state / "worker.sqlite3"
    os.close(_owner_file(database))
    with closing(sqlite3.connect(database, timeout=30)) as db:
        ledger.initialize(db)
        if args.action == "probe-submit":
            task_id = submit_probe(db, key=args.idempotency_key, mode=args.mode, now=utc_now(), deadline=args.deadline)
            result = {"status": "submitted", "task_id": task_id}
        else:
            owner_probe = args.action == "probe-work"
            operation = PROBE if owner_probe else HEARTBEAT
            with process_slot(state, operation, PROBE_CONCURRENCY if owner_probe else 1) as acquired:
                if not acquired:
                    result = {"status": "busy"}
                elif owner_probe:
                    result = work_probe(db, now=utc_now(), output_dir=output)
                else:
                    provider = systemd_provider("heartbeat")
                    result = run_heartbeat(db, utc_now(), output, root, execution_provider=provider, clock=utc_now)
                    result["probe_counts"] = drain_probes(database, state, output, systemd_provider("probe"))
                    from scheduled_report_delivery import CONFIG_FILENAME
                    trigger = (natural_timer_trigger(db, result, provider)
                               if (root / "config" / CONFIG_FILENAME).is_file() else None)
                    result["reporting"] = bounded_reporting(db, root, output, elapsed=time.monotonic() - started,
                                                           execution_provider=provider if trigger is not None else None)
                    result["reporting"]["scheduled_delivery"] = bounded_delivery(
                        db, root, output, result, result["reporting"],
                        elapsed=time.monotonic() - started, execution_provider=provider, timer_trigger_usec=trigger)
    summary = {key: result[key] for key in ("status", "task_id", "exec_id", "attempt", "error_type", "probe_counts", "reporting")
               if key in result}
    print(json.dumps(summary, sort_keys=True))
    if result["status"] in ("failed", "blocked", "evidence_missing") or result.get("probe_counts", {}).get("failed"):
        return 1
    if result["status"] in ("waiting", "queued", "busy"):
        return 75
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("Heartbeat error: " + type(exc).__name__, file=sys.stderr)
        raise SystemExit(1) from None
