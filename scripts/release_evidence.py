"""Read-only exact-revision CI evidence. Eligibility is NOT deployment authorization."""
import argparse
import json
import re
import urllib.request

REPO = "kloudocean-kodex/commandos-core"
REPO_ID = 1482647033
WORKFLOW_ID = 440221406
OWNER_ID = 298832678
BRANCH = "phase4/persistent-release"
TEST_JOBS = {"tests (ubuntu-24.04)", "tests (ubuntu-24.04-arm)"}
PACKAGE_JOBS = {"package (ubuntu-24.04)", "package (ubuntu-24.04-arm)"}
JOBS = TEST_JOBS | PACKAGE_JOBS
CHECKOUT_STEP = "Run actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683"
TEST_STEPS = {CHECKOUT_STEP, "Run python3 -m unittest discover -s tests -v"}
PACKAGE_STEPS = {CHECKOUT_STEP, "Stage and test exact CI commit",
                 "Retain immutable tested runtime package", "Attest exact uploaded package digest"}


def verify(target, run_id, run, jobs, *, expected_attempt=None):
    if not isinstance(target, str) or not re.fullmatch(r"[0-9a-f]{40}", target):
        raise ValueError("full revision required")
    if type(run_id) is not int or run_id <= 0:
        raise ValueError("positive run ID required")
    if expected_attempt is not None and (type(expected_attempt) is not int or expected_attempt < 1):
        raise ValueError("positive expected run attempt required")
    expected = {"id": run_id, "head_sha": target, "workflow_id": WORKFLOW_ID,
                "path": ".github/workflows/verification.yml", "event": "push",
                "head_branch": BRANCH, "status": "completed", "conclusion": "success"}
    if any(run.get(k) != v for k, v in expected.items()):
        raise ValueError("run mismatch")
    if (run.get("head_repository", {}).get("id") != REPO_ID or
            run.get("repository", {}).get("id") != REPO_ID or
            run.get("actor", {}).get("id") != OWNER_ID):
        raise ValueError("repository or actor mismatch")
    attempt = run.get("run_attempt")
    if (type(attempt) is not int or attempt < 1 or
            (expected_attempt is not None and attempt != expected_attempt)):
        raise ValueError("invalid attempt")
    if not isinstance(jobs, dict):
        raise ValueError("matrix mismatch")
    rows = jobs.get("jobs")
    if (type(jobs.get("total_count")) is not int or jobs["total_count"] != len(JOBS) or
            not isinstance(rows, list) or len(rows) != len(JOBS) or
            any(not isinstance(j, dict) for j in rows)):
        raise ValueError("matrix mismatch")
    names = [j.get("name") for j in rows]
    if any(not isinstance(name, str) for name in names) or set(names) != JOBS:
        raise ValueError("matrix mismatch")
    for j in rows:
        if not isinstance(j, dict):
            raise ValueError("job mismatch")
        if (j.get("run_id") != run_id or j.get("run_attempt") != attempt or
                j.get("head_sha") != target or j.get("status") != "completed" or
                j.get("conclusion") != "success"):
            raise ValueError("job mismatch")
        steps = j.get("steps")
        if not isinstance(steps, list):
            raise ValueError("required step not successful")
        required_steps = TEST_STEPS if j.get("name") in TEST_JOBS else PACKAGE_STEPS
        for name in required_steps:
            matches = [s for s in steps if isinstance(s, dict) and s.get("name") == name]
            if len(matches) != 1 or matches[0].get("status") != "completed" or matches[0].get("conclusion") != "success":
                raise ValueError("required step not successful")
    return {"revision": target, "run_id": run_id, "run_attempt": attempt,
            "status": "ci-evidence-verified", "deployment_authorized": False}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(path):
    req = urllib.request.Request("https://api.github.com/repos/" + REPO + path,
        headers={"Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "User-Agent": "CommandOS-release-evidence/1"})
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=15) as response:
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("response too large")
    return json.loads(raw)


def verify_run(target, run_id, run_attempt=None):
    if type(run_id) is not int or run_id <= 0:
        raise ValueError("positive run ID required")
    if run_attempt is not None and (type(run_attempt) is not int or run_attempt < 1):
        raise ValueError("positive run attempt required")
    run_path = (f"/actions/runs/{run_id}" if run_attempt is None else
                f"/actions/runs/{run_id}/attempts/{run_attempt}")
    run = fetch(run_path)
    attempt = run.get("run_attempt")
    if type(attempt) is not int or attempt < 1 or (run_attempt is not None and attempt != run_attempt):
        raise ValueError("run attempt mismatch")
    jobs = fetch(f"/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    return verify(target, run_id, run, jobs, expected_attempt=attempt)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("revision")
    p.add_argument("run_id", type=int)
    p.add_argument("run_attempt", type=int, nargs="?", help="Optional exact run attempt; defaults to the latest")
    a = p.parse_args()
    if a.run_id <= 0:
        p.error("positive run ID required")
    print(json.dumps(verify_run(a.revision, a.run_id, a.run_attempt), sort_keys=True))


if __name__ == "__main__":
    main()
