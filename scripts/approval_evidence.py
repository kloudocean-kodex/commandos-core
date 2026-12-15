"""Read-only GitHub protected-environment approval evidence; never writes desired state."""
import datetime as dt
import re
import hashlib

from release_evidence import REPO_ID, OWNER_ID, BRANCH

ENVIRONMENT = "commandos-release-approval"
PATH = ".github/workflows/release-approval.yml"


def validate(run, reviews, workflow_bytes, policy, current, target, now):
    for value in (current, target):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
            raise ValueError("full revision required")
    if current == target:
        raise ValueError("already installed")
    if policy.get("enabled") is not True:
        raise ValueError("local approval channel disabled")
    if hashlib.sha256(workflow_bytes).hexdigest() != policy["workflow_sha256"]:
        raise ValueError("untrusted workflow content")
    expected = dict(workflow_id=policy["workflow_id"], path=PATH, event="workflow_dispatch",
                    head_branch=BRANCH, head_sha=target, status="completed",
                    conclusion="success", run_attempt=1)
    if any(run.get(k) != v for k, v in expected.items()):
        raise ValueError("approval run mismatch")
    if any(run.get(k, {}).get("id") != REPO_ID for k in ("repository", "head_repository")):
        raise ValueError("repository mismatch")
    if run.get("actor", {}).get("id") != OWNER_ID:
        raise ValueError("request actor mismatch")
    rid = run.get("id")
    if type(rid) is not int or rid <= policy["last_consumed_run_id"]:
        raise ValueError("stale or replayed approval")
    created = dt.datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
    if not dt.timedelta(0) <= now - created <= dt.timedelta(hours=24):
        raise ValueError("approval run expired")
    expected_comment = f"APPROVE {current} -> {target}"
    relevant = [x for x in reviews if any(
        e.get("id") == policy["environment_id"] and e.get("name") == ENVIRONMENT
        for e in x.get("environments", []))]
    if len(relevant) != 1:
        raise ValueError("missing or ambiguous review")
    review = relevant[0]
    if (review.get("state") != "approved" or
        review.get("user", {}).get("id") != OWNER_ID or
        review.get("comment") != expected_comment):
        raise ValueError("explicit approval not established")
    return {"status": "approval-evidence-verified", "run_id": rid,
            "current": current, "target": target, "live_deployment_enabled": False}
