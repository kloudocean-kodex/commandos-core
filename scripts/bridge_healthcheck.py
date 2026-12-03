#!/usr/bin/env python3
"""First CommandOS bridge: a private GitHub issue -> fixed health check -> private result.
No arbitrary shell, third-party code, archive access or credential output.
Run manually with --once before enabling a scheduler.
"""
import argparse
import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path

TITLE = "CommandOS: healthcheck v1"
BODY = '{"job":"healthcheck","version":1}'
MARKER = "<!-- commandos-healthcheck-v1 -->"
ROOT = Path.home() / "commandos"

def api(token, path, method="GET", payload=None):
    request = urllib.request.Request(
        "https://api.github.com" + path,
        data=None if payload is None else json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json",
                 "User-Agent": "CommandOS-Bridge/1",
                 "X-GitHub-Api-Version": "2022-11-28"},
        method=method)
    with urllib.request.urlopen(request, timeout=25) as response:
        return json.load(response)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    cfg = json.loads((ROOT / "config" / "bridge.json").read_text())
    repo = cfg["repo"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise SystemExit("Invalid repository")
    author_id = int(cfg["author_id"])
    token = (ROOT / "config" / "github-bridge.token").read_text().strip()
    if not token:
        raise SystemExit("Missing credential")
    base = "/repos/" + repo
    meta = api(token, base)
    if meta.get("private") is not True:
        raise SystemExit("Refusing non-private execution repository")
    print("Private repository verified")
    with sqlite3.connect(ROOT / "jobs" / "bridge-v1.sqlite3", timeout=10) as db:
        db.execute("CREATE TABLE IF NOT EXISTS results (job TEXT PRIMARY KEY, output TEXT NOT NULL)")
        for issue in api(token, base + "/issues?state=open&per_page=100"):
            if "pull_request" in issue or issue.get("title") != TITLE:
                continue
            if (issue.get("body") or "").strip() != BODY:
                continue
            if issue.get("user", {}).get("id") != author_id:
                continue
            created = dt.datetime.fromisoformat(issue["created_at"].replace("Z", "+00:00"))
            if not dt.timedelta(0) <= dt.datetime.now(dt.timezone.utc) - created <= dt.timedelta(hours=24):
                continue
            number = int(issue["number"])
            job = str(meta["id"]) + ":" + str(issue["id"])
            row = db.execute("SELECT output FROM results WHERE job=?", (job,)).fetchone()
            if row is None:
                result = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve().with_name("healthcheck.py"))],
                    capture_output=True, text=True, timeout=20, check=True)
                output = json.dumps(json.loads(result.stdout), indent=2, sort_keys=True)
                db.execute("INSERT INTO results VALUES (?,?)", (job, output))
                db.commit()
            else:
                output = row[0]
            # Only fixed, non-sensitive healthcheck fields are returned.
            actor_id = api(token, "/user")["id"]
            page = 1
            found = False
            while True:
                comments = api(token, base + f"/issues/{number}/comments?per_page=100&page={page}")
                if any(c.get("user", {}).get("id") == actor_id and
                       c.get("body", "").startswith(MARKER) for c in comments):
                    found = True
                    break
                if len(comments) < 100:
                    break
                page += 1
            if not found:
                api(token, base + f"/issues/{number}/comments", "POST",
                    {"body": MARKER + "\nHealthcheck completed.\n```json\n" + output + "\n```"})
            api(token, base + f"/issues/{number}", "PATCH", {"state": "closed"})
            print(f"Completed job #{number}")
            return
    print("No eligible healthcheck job found")

if __name__ == "__main__":
    main()
