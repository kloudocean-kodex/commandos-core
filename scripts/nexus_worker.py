#!/usr/bin/env python3
"""CommandOS Nexus worker v2: fixed typed jobs, local ledger and dashboard.
No dependencies beyond Python 3 on Linux. Health replies use allowlisted host metrics.
"""
import datetime as dt
import fcntl
import html
import json
import math
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from private_task_ledger import initialize as initialize_private_tasks

ROOT = Path.home() / "commandos"
TITLE = "CommandOS: task v2"
MARKER = "<!-- commandos-task-v2 -->"
JOBS = {"healthcheck", "connectivity", "inventory", "dashboard-refresh", "oci-discovery", "capabilities-demo", "drive-inventory"}
HEALTH_TIMERS = ("commandos-nexus.timer", "commandos-heartbeat.timer")
HEALTH_SERVICES = ("commandos-nexus.service", "commandos-heartbeat.service")
HEALTH_UNITS = tuple(sorted(HEALTH_TIMERS + HEALTH_SERVICES))
UNIT_STATES = {"active", "activating", "deactivating", "failed", "inactive", "maintenance", "reloading"}
UNIT_HEALTH = {"scheduled", "running", "succeeded", "failed", "inactive", "unpersisted", "stale", "unknown", "unavailable"}
UNIT_PROPERTIES = ("LoadState", "ActiveState", "SubState", "UnitFileState", "Result",
                   "ExecMainCode", "ExecMainStatus", "ExecMainExitTimestampMonotonic")
# Allow each timer's configured interval, accuracy and maximum service runtime.
SERVICE_RESULT_MAX_AGE = {"commandos-nexus.service": 360, "commandos-heartbeat.service": 420}

def stamp():
    return dt.datetime.now(dt.timezone.utc).isoformat()

def health(disk_path="/"):
    mem = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, value = line.partition(":")
            match = re.fullmatch(r"\s*([0-9]+)\s+kB\s*", value)
            if key in ("MemTotal", "MemAvailable") and match:
                mem[key] = int(match[1]) * 1024
    except (OSError, UnicodeError):
        pass
    try:
        disk = shutil.disk_usage(disk_path)
    except OSError:
        disk = None
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
        uptime = int(uptime) if math.isfinite(uptime) and uptime >= 0 else None
    except (OSError, UnicodeError, IndexError, ValueError):
        uptime = None
    try:
        load = os.getloadavg()[0]
    except OSError:
        load = None
    return {"architecture": platform.machine(), "cpus": os.cpu_count(),
            "memory_total": mem.get("MemTotal"), "memory_available": mem.get("MemAvailable"),
            "disk_total": disk.total if disk else None, "disk_free": disk.free if disk else None,
            "uptime_seconds": uptime, "load_1m": load}

def atomic_write(path, content):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)

def job_type(issue, author_id, now):
    if ("pull_request" in issue or issue.get("title") != TITLE or
            issue.get("state") != "open" or
            issue.get("user", {}).get("id") != author_id):
        return None
    try:
        raw = issue.get("body") or ""
        if len(raw) > 200:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != {"job", "version"}:
            return None
        if type(data["version"]) is not int or data["version"] != 2:
            return None
        if not isinstance(data["job"], str) or data["job"] not in JOBS:
            return None
        created = dt.datetime.fromisoformat(issue["created_at"].replace("Z", "+00:00"))
        if not dt.timedelta(0) <= now - created <= dt.timedelta(hours=24):
            return None
        if type(issue["id"]) is not int or type(issue["number"]) is not int:
            return None
        return data["job"]
    except (ValueError, TypeError, KeyError, AttributeError):
        return None

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

class GitHub:
    def __init__(self, token, state):
        self.token = token
        self.state = state
        self.opener = urllib.request.build_opener(NoRedirect())
        self.remaining = None
    def call(self, path, method="GET", payload=None):
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Invalid API path")
        req = urllib.request.Request("https://api.github.com" + path,
            method=method, data=None if payload is None else json.dumps(payload).encode(),
            headers={"Authorization": "Bearer " + self.token, "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", "User-Agent": "CommandOS-Nexus/2",
                     "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with self.opener.open(req, timeout=15) as response:
                self.remaining = response.headers.get("X-RateLimit-Remaining")
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429):
                delay = 300
                try:
                    delay = max(delay, int(exc.headers.get("Retry-After", "0")))
                    if exc.headers.get("X-RateLimit-Remaining") == "0":
                        delay = max(delay, int(exc.headers["X-RateLimit-Reset"]) - int(time.time()) + 5)
                except (ValueError, KeyError, TypeError):
                    pass
                atomic_write(self.state / "backoff", str(time.time() + delay))
            raise

def execute(kind, api, base):
    if kind == "capabilities-demo":
        from integration_demo import run_demo
        return run_demo()
    if kind == "healthcheck":
        return healthcheck_report()
    if kind == "dashboard-refresh":
        return health()
    if kind == "inventory":
        return {"health": health(), "python": platform.python_version(),
                "system": platform.system(), "release": platform.release(),
                "tools": {name: bool(shutil.which(name)) for name in
                          ("git", "docker", "oci", "aws", "gcloud", "az", "tofu", "ansible")}}
    if kind == "drive-inventory":
        from drive_inventory import CONFIG, inventory, publish
        import uuid
        target = ROOT / "private" / "manifests" / ("drive-job-" + uuid.uuid4().hex + ".json")
        summary = publish(inventory(CONFIG), target)
        return {"local_manifest_written": True, "summary": summary}
    if kind == "oci-discovery":
        python = ROOT / "venvs" / "oci" / "bin" / "python"
        adapter = ROOT / "runtime" / "oci_discovery.py"
        proc = subprocess.run([str(python), str(adapter)], capture_output=True,
                              text=True, timeout=150, check=True)
        result = json.loads(proc.stdout)
        checks = result.get("checks", {})
        required = {"compartments", "region_subscriptions", "current_compartment_instances",
                    "limit_services", "limits:compute", "limits:block-storage", "limits:object-storage"}
        if (result.get("provider") != "oci" or not result.get("local_report_written") or
                not required.issubset(checks) or any(v.get("status") != "passed" for v in checks.values())):
            raise RuntimeError("OCI discovery incomplete")
        return {"provider": "oci", "checks": checks, "local_report_written": True}
    if kind == "connectivity":
        meta = api.call(base)
        return {"github_api": bool(meta.get("id"))}
    raise ValueError("Unknown job")

def installed_revision(root):
    """Local HQ evidence only; a missing/invalid marker is explicitly unknown."""
    try:
        value = (root / "runtime" / "installed-commit").read_text().strip()
    except (OSError, UnicodeError):
        return None
    return value if re.fullmatch(r"[0-9a-f]{40}", value) else None


def _safe_text(value):
    if not isinstance(value, str) or not value:
        return "unknown"
    cleaned = "".join(ch for ch in value if ch.isalnum() or ch in " ._-/")
    cleaned = " ".join(cleaned.split())
    return cleaned[:80] or "unknown"


def _num(value):
    if type(value) is bool:
        return "unknown"
    if type(value) is int and value >= 0:
        return str(value)
    if type(value) is float and value >= 0 and math.isfinite(value):
        return f"{value:.2f}"
    return "unknown"


def os_pretty():
    try:
        text = Path("/etc/os-release").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return platform.system() or "unknown"
    name = ""
    for line in text.splitlines():
        if line.startswith("PRETTY_NAME="):
            name = line.split("=", 1)[1].strip().strip('"')
            break
    cleaned = _safe_text(name)
    return cleaned if cleaned != "unknown" else (platform.system() or "unknown")


def unit_properties(unit):
    proc = subprocess.run(["systemctl", "--user", "show", "--all",
                           "--property=" + ",".join(UNIT_PROPERTIES), "--", unit],
                          capture_output=True, text=True, timeout=2)
    values = {}
    for line in proc.stdout.splitlines():
        name, _, value = line.partition("=")
        if name in UNIT_PROPERTIES:
            values[name] = value
    return values if proc.returncode == 0 or values.get("LoadState") == "not-found" else None


def unit_observation(unit, values, now_us):
    if values is None:
        return {"active": "unavailable", "health": "unavailable"}
    if isinstance(values, str):
        values = {"ActiveState": values}
    load = values.get("LoadState")
    active = values.get("ActiveState")
    active = active if active in UNIT_STATES else "unknown"
    result = values.get("Result")
    if (
        load in {"not-found", "masked", "error", "bad-setting"}
        or active == "failed"
        or (unit in HEALTH_SERVICES and load == "loaded" and result not in {None, "", "success"})
    ):
        status = "failed"
    elif load != "loaded":
        status = "unknown"
    elif unit in HEALTH_TIMERS:
        status = "inactive"
        if active == "active" and values.get("SubState") in {"waiting", "running"}:
            enabled = values.get("UnitFileState")
            status = "scheduled" if enabled == "enabled" else "unpersisted" if enabled else "unknown"
    elif active in {"active", "activating", "deactivating", "reloading"}:
        status = "running"
    else:
        status = "unknown"
        finished = values.get("ExecMainExitTimestampMonotonic", "")
        if (
            active == "inactive" and values.get("SubState") == "dead" and result == "success"
            and values.get("ExecMainCode") == "1" and values.get("ExecMainStatus") == "0"
            and isinstance(finished, str) and re.fullmatch(r"[1-9][0-9]{0,19}", finished)
        ):
            elapsed_us = now_us - int(finished)
            if elapsed_us >= 0:
                status = "succeeded" if elapsed_us <= SERVICE_RESULT_MAX_AGE[unit] * 1_000_000 else "stale"
    return {"active": active, "health": status}


def systemd_health(runner=None):
    """Observe scheduling and last oneshot result without changing user units."""
    details = {}
    for unit in HEALTH_UNITS:
        try:
            values = (runner or unit_properties)(unit)
        except (OSError, subprocess.TimeoutExpired):
            values = None
        details[unit] = unit_observation(unit, values, time.monotonic_ns() // 1000)
    return details


def worker_snapshot_health(root, revision):
    """Use the worker's existing private status evidence without exposing its contents."""
    if revision == "unknown":
        return "unknown"
    try:
        with (root / "state" / "status.json").open(encoding="utf-8") as source:
            snapshot = json.loads(source.read(65_537))
        if not isinstance(snapshot, dict) or snapshot.get("installed_commit") != revision:
            return "unknown"
        observed = dt.datetime.fromisoformat(snapshot.get("updated_at"))
        age = (dt.datetime.now(dt.timezone.utc) - observed).total_seconds()
    except (OSError, UnicodeError, TypeError, ValueError):
        return "unknown"
    if age < 0:
        return "unknown"
    if age > SERVICE_RESULT_MAX_AGE["commandos-nexus.service"]:
        return "stale"
    state = snapshot.get("worker_status")
    if state == "online":
        return "online"
    if state == "rate-limit backoff":
        return "rate-limit-backoff"
    return "failed" if isinstance(state, str) and state.startswith("error: ") else "unknown"


def operational_health(revision, units, worker_status):
    results = {item["health"] for item in units.values()}
    if results & {"failed", "inactive", "unpersisted", "stale"} or worker_status in {"failed", "rate-limit-backoff", "stale"}:
        return "degraded"
    if revision == "unknown" or results & {"unknown", "unavailable"} or worker_status != "online":
        return "unknown"
    return "in-progress" if "running" in results else "healthy"


def healthcheck_report(root=None, runner=None):
    """Host metrics for the public healthcheck reply. No names, tokens, or paths."""
    root = ROOT if root is None else Path(root)
    snap = health(root)
    revision = installed_revision(root) or "unknown"
    units = systemd_health(runner)
    worker_status = worker_snapshot_health(root, revision)
    return {"cpu_count": snap["cpus"], "load_1m": snap["load_1m"],
            "ram_total_bytes": snap["memory_total"], "ram_available_bytes": snap["memory_available"],
            "disk_total_bytes": snap["disk_total"], "disk_free_bytes": snap["disk_free"],
            "uptime_seconds": snap["uptime_seconds"], "os": os_pretty(),
            "systemd": {unit: data["active"] for unit, data in units.items()},
            "systemd_health": {unit: data["health"] for unit, data in units.items()},
            "worker_snapshot_health": worker_status,
            "operational_health": operational_health(revision, units, worker_status),
            "revision": revision, "observed_at": stamp(), "spend_usd": None}


def public_reply(kind, status, result=None):
    lines = [MARKER, "Task: " + kind, "Result: " + status]
    if kind != "healthcheck":
        return "\n".join(lines)
    data = result if isinstance(result, dict) else {}
    metrics = (
        ("CPU", "cpu_count", "cpus"),
        ("Load_1m", "load_1m", "load_1m"),
        ("RAM_total_bytes", "ram_total_bytes", "memory_total"),
        ("RAM_available_bytes", "ram_available_bytes", "memory_available"),
        ("Disk_total_bytes", "disk_total_bytes", "disk_total"),
        ("Disk_free_bytes", "disk_free_bytes", "disk_free"),
        ("Uptime_seconds", "uptime_seconds", "uptime_seconds"),
    )
    lines.extend(label + ": " + _num(data.get(field, data.get(previous_field)))
                 for label, field, previous_field in metrics)
    lines.append("OS: " + _safe_text(data.get("os")))
    systemd = data.get("systemd") if isinstance(data.get("systemd"), dict) else {}
    parts = [unit + "=" + (systemd[unit] if systemd[unit] in UNIT_STATES | {"unknown", "unavailable"} else "unknown")
             for unit in HEALTH_UNITS if unit in systemd and isinstance(systemd[unit], str)]
    lines.append("Systemd: " + (" ".join(parts) if parts else "unknown"))
    revision = data.get("revision")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        revision = "unknown"
    lines.append("Revision: " + revision)
    health_states = data.get("systemd_health") if isinstance(data.get("systemd_health"), dict) else {}
    units = [unit + "=" + health_states[unit] for unit in HEALTH_UNITS
             if unit in health_states and isinstance(health_states[unit], str) and health_states[unit] in UNIT_HEALTH]
    lines.append("Unit_health: " + (" ".join(units) if units else "unknown"))
    overall = data.get("operational_health")
    lines.append("Operational_health: " + (overall if overall in ("healthy", "in-progress", "degraded", "unknown") else "unknown"))
    snapshot = data.get("worker_snapshot_health")
    lines.append("Worker_snapshot: " + (snapshot if snapshot in ("online", "rate-limit-backoff", "failed", "stale") else "unknown"))
    lines.append("Spend_usd: unknown")
    return "\n".join(lines)


def has_reported_reply(comment, author, reply, kind, result):
    if comment.get("user", {}).get("id") != author:
        return False
    body = comment.get("body")
    if body == reply:
        return True
    if kind != "healthcheck" or (isinstance(result, dict) and "systemd_health" in result):
        return False
    header = "\n".join(reply.splitlines()[:3])
    if body == header:
        return True
    if not isinstance(result, dict):
        return False
    # Match older receipts already posted for this persisted job during an upgrade.
    legacy = [line for line in reply.splitlines()
              if not line.startswith(("Unit_health:", "Operational_health:", "Worker_snapshot:", "Spend_usd:"))]
    legacy.append("Spend_usd: " + ("0" if result.get("spend_usd") == 0 else "unknown"))
    return body == "\n".join(legacy)


def dashboard(db, state, status, remaining=None):
    counts = dict(db.execute("SELECT status, count(*) FROM task_results GROUP BY status"))
    recent = [dict(zip(("number", "job", "status", "finished", "reported"), row))
              for row in db.execute("SELECT number, kind, status, finished, reported FROM task_results ORDER BY finished DESC LIMIT 20")]
    snapshot = {"version": 2, "updated_at": stamp(), "worker_status": status,
                "installed_commit": installed_revision(ROOT),
                "github_rate_remaining": remaining, "capacity": health(), "counts": counts,
                "recent_jobs": recent, "supported_jobs": sorted(JOBS)}
    atomic_write(state / "status.json", json.dumps(snapshot, indent=2))
    h = snapshot["capacity"]
    gib = lambda n: f"{n / 2**30:.1f} GiB" if n is not None else "unknown"
    metrics = [("CPU", h["cpus"]), ("Memory available", gib(h["memory_available"])),
               ("Disk free", gib(h["disk_free"])), ("Worker", status),
               ("Runtime revision", (snapshot["installed_commit"] or "unknown")[:12]),
               ("Completed jobs", counts.get("passed", 0)), ("Failed jobs", counts.get("failed", 0))]
    esc = lambda x: html.escape(str(x))
    cards = "".join(f"<section><small>{esc(k)}</small><strong>{esc(v)}</strong></section>" for k,v in metrics)
    rows = "".join("<tr>" + "".join(f"<td>{esc(j[k])}</td>" for k in ("number","job","status","finished","reported")) + "</tr>" for j in recent)
    page = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CommandOS HQ</title><style>body{font:15px system-ui;background:#111827;color:#e5e7eb;margin:32px auto;max-width:1100px;padding:0 18px}
h1{font-size:32px;margin-bottom:4px}small,p{color:#aab6c7}main{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin:24px 0}section{background:#1f2937;border:1px solid #374151;border-radius:12px;padding:18px}strong{display:block;font-size:22px;margin-top:10px}table{border-collapse:collapse;width:100%}td,th{padding:10px;text-align:left;border-bottom:1px solid #374151}article{overflow-x:auto}</style>
<h1>CommandOS HQ</h1><p>Local worker snapshot · """ + esc(snapshot["updated_at"]) + "</p><main>" + cards + "</main><h2>Recent execution jobs</h2><article><table><thead><tr><th>Job #</th><th>Type</th><th>Result</th><th>Finished UTC</th><th>Reported</th></tr></thead><tbody>" + rows + "</tbody></table></article><p>Local data only. Snapshot freshness must be checked before interpreting status.</p></html>"
    atomic_write(state / "index.html", page)

def run(db, state):
    cfg = json.loads((ROOT / "config" / "bridge.json").read_text())
    repo = cfg["repo"]
    author = int(cfg["author_id"])
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Invalid repo")
    backoff = state / "backoff"
    if backoff.exists() and float(backoff.read_text()) > time.time():
        dashboard(db, state, "rate-limit backoff")
        return
    token = (ROOT / "config" / "github-bridge.token").read_text().strip()
    if not token:
        raise ValueError("Missing token")
    api = GitHub(token, state)
    base = "/repos/" + repo
    meta = api.call(base)
    if meta.get("full_name", "").lower() != repo.lower() or meta.get("private") not in (True, False):
        raise ValueError("Repository mismatch")
    actor = api.call("/user")
    if actor.get("id") != author:
        raise ValueError("Credential identity mismatch")
    query = urllib.parse.urlencode({"state": "open", "creator": actor["login"],
                                   "sort": "created", "direction": "desc", "per_page": 100})
    for page in range(1, 6):
        issues = api.call(base + "/issues?" + query + "&page=" + str(page))
        for issue in issues:
            kind = job_type(issue, author, dt.datetime.now(dt.timezone.utc))
            if kind is None:
                continue
            number = issue["number"]
            key = str(meta["id"]) + ":" + str(issue["id"])
            row = db.execute("SELECT kind,status,result FROM task_results WHERE id=?", (key,)).fetchone()
            if row is None:
                try:
                    result = execute(kind, api, base)
                    status = "passed"
                except Exception as exc:
                    result = {"error_type": type(exc).__name__}
                    status = "failed"
                db.execute("INSERT INTO task_results VALUES (?,?,?,?,?,?,0)",
                           (key, number, kind, status, stamp(), json.dumps(result)))
                db.commit()
            else:
                if row[0] != kind:
                    continue
                status = row[1]
                try:
                    result = json.loads(row[2]) if row[2] else None
                except json.JSONDecodeError:
                    result = None
            reply = public_reply(kind, status, result)
            found = False
            for p in range(1, 11):
                comments = api.call(base + f"/issues/{number}/comments?per_page=100&page={p}")
                if any(has_reported_reply(c, author, reply, kind, result) for c in comments):
                    found = True
                    break
                if len(comments) < 100:
                    break
            else:
                raise RuntimeError("Comment pagination limit")
            if not found:
                api.call(base + f"/issues/{number}/comments", "POST", {"body": reply})
            api.call(base + f"/issues/{number}", "PATCH",
                     {"state": "closed", "state_reason": "completed" if status == "passed" else "not_planned"})
            db.execute("UPDATE task_results SET reported=1 WHERE id=?", (key,))
            db.commit()
            print(f"Job #{number}: {kind}: {status}", flush=True)
            dashboard(db, state, "online", api.remaining)
            return
        if len(issues) < 100:
            break
    dashboard(db, state, "online", api.remaining)

def main():
    os.umask(0o077)
    state = ROOT / "state"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with sqlite3.connect(state / "worker.sqlite3") as db:
            db.execute("CREATE TABLE IF NOT EXISTS task_results (id TEXT PRIMARY KEY, number INTEGER, kind TEXT, status TEXT, finished TEXT, result TEXT, reported INTEGER)")
            initialize_private_tasks(db)
            try:
                import private_task_ledger as tasks
                tasks.recover_expired_executions(db, tenant="nexus", employee="nexus-timer",
                                                 now=int(time.time()))
                db.commit()
            except Exception as exc:
                print("Recovery error: " + type(exc).__name__, file=sys.stderr)
            try:
                run(db, state)
            except Exception as exc:
                dashboard(db, state, "error: " + type(exc).__name__)
                print("Worker error: " + type(exc).__name__, file=sys.stderr)
                raise SystemExit(1) from None

if __name__ == "__main__":
    main()
