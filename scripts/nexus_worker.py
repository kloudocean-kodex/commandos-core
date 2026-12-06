#!/usr/bin/env python3
"""CommandOS Nexus worker v2: fixed typed jobs, local ledger and dashboard.
No dependencies beyond Python 3 on Linux. Public replies contain only job status.
"""
import datetime as dt
import fcntl
import html
import json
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

def stamp():
    return dt.datetime.now(dt.timezone.utc).isoformat()

def health():
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        if key in ("MemTotal", "MemAvailable"):
            mem[key] = int(value.split()[0]) * 1024
    disk = shutil.disk_usage("/")
    return {"architecture": platform.machine(), "cpus": os.cpu_count(),
            "memory_total": mem["MemTotal"], "memory_available": mem["MemAvailable"],
            "disk_total": disk.total, "disk_free": disk.free,
            "uptime_seconds": int(float(Path("/proc/uptime").read_text().split()[0])),
            "load_1m": os.getloadavg()[0]}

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
    if type(value) is float and value >= 0 and value == value:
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


def systemd_states(runner=None):
    """Read-only active state. A missing user bus is reported, not fatal."""
    units = ("commandos-nexus.service", "commandos-nexus.timer", "commandos-heartbeat.timer")
    states = {}
    for unit in units:
        if runner is not None:
            state = runner(unit)
        else:
            try:
                proc = subprocess.run(["systemctl", "--user", "is-active", unit],
                                      capture_output=True, text=True, timeout=2)
                state = (proc.stdout or "").strip().split()[:1]
                state = state[0] if state else "unknown"
            except (OSError, subprocess.TimeoutExpired):
                state = "unavailable"
        states[unit] = state if isinstance(state, str) and re.fullmatch(r"[a-z0-9-]{1,32}", state) else "unknown"
    return states


def healthcheck_report(root=None, runner=None):
    """Host metrics for the public healthcheck reply. No names, tokens, or paths."""
    root = ROOT if root is None else Path(root)
    snap = health()
    revision = installed_revision(root) or "unknown"
    return {"cpu_count": snap["cpus"], "load_1m": snap["load_1m"],
            "ram_total_bytes": snap["memory_total"], "ram_available_bytes": snap["memory_available"],
            "disk_total_bytes": snap["disk_total"], "disk_free_bytes": snap["disk_free"],
            "uptime_seconds": snap["uptime_seconds"], "os": os_pretty(),
            "systemd": systemd_states(runner), "revision": revision, "spend_usd": 0}


def public_reply(kind, status, result=None):
    lines = [MARKER, "Task: " + kind, "Result: " + status]
    if kind != "healthcheck":
        return "\n".join(lines)
    data = result if isinstance(result, dict) else {}
    lines.append("CPU: " + _num(data.get("cpu_count")))
    lines.append("Load_1m: " + _num(data.get("load_1m")))
    lines.append("RAM_total_bytes: " + _num(data.get("ram_total_bytes")))
    lines.append("RAM_available_bytes: " + _num(data.get("ram_available_bytes")))
    lines.append("Disk_total_bytes: " + _num(data.get("disk_total_bytes")))
    lines.append("Disk_free_bytes: " + _num(data.get("disk_free_bytes")))
    lines.append("Uptime_seconds: " + _num(data.get("uptime_seconds")))
    lines.append("OS: " + _safe_text(data.get("os")))
    systemd = data.get("systemd") if isinstance(data.get("systemd"), dict) else {}
    parts = [_safe_text(name) + "=" + _safe_text(systemd[name]) for name in sorted(systemd)]
    lines.append("Systemd: " + (" ".join(parts) if parts else "unknown"))
    revision = data.get("revision")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        revision = "unknown"
    lines.append("Revision: " + revision)
    lines.append("Spend_usd: " + ("0" if data.get("spend_usd") == 0 else "unknown"))
    return "\n".join(lines)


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
    gib = lambda n: f"{n / 2**30:.1f} GiB"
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
                if any(c.get("user", {}).get("id") == author and c.get("body") == reply for c in comments):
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
