"""Live, read-only release rehearsal. Never consumes an approval or writes runtime state."""
import base64
import datetime as dt
import hashlib
import json

from approval_evidence import validate, PATH
from release_evidence import fetch, verify

CURRENT = "2823d1348c8d6be792f70e9fb5dfacd7e6b49b3e"
TARGET = "709dbc45e9955b556acfff21ebf228ddf608f12c"
APPROVAL_RUN = 47517991614
CI_RUN = 47517091525
TRUSTED_MARKER = b"""name: CommandOS release approval marker
on:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  approval:
    runs-on: ubuntu-24.04
    timeout-minutes: 5
    environment: commandos-release-approval
    steps:
      - run: echo "Approval marker only; no deployment or secrets."
"""


def inspect(fetch_json=fetch, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    run = fetch_json(f"/actions/runs/{APPROVAL_RUN}")
    reviews = fetch_json(f"/actions/runs/{APPROVAL_RUN}/approvals")
    blob = fetch_json(f"/contents/{PATH}?ref={TARGET}")
    if blob.get("encoding") != "base64" or blob.get("type") != "file":
        raise ValueError("unexpected workflow object")
    content = base64.b64decode("".join(blob["content"].split()), validate=True)
    if content != TRUSTED_MARKER:
        raise ValueError("marker content mismatch")
    ci = fetch_json(f"/actions/runs/{CI_RUN}")
    attempt = ci.get("run_attempt")
    if type(attempt) is not int or attempt < 1:
        raise ValueError("invalid CI attempt")
    jobs = fetch_json(f"/actions/runs/{CI_RUN}/attempts/{attempt}/jobs?per_page=100")
    result = verify(TARGET, CI_RUN, ci, jobs)
    policy = {"enabled": True, "workflow_id": 441961837,
              "environment_id": 29677274080, "last_consumed_run_id": 0,
              "workflow_sha256": hashlib.sha256(TRUSTED_MARKER).hexdigest()}
    try:
        validate(run, reviews, content, policy, CURRENT, TARGET, now)
    except ValueError as exc:
        if str(exc) != "explicit approval not established":
            raise
        # Demonstrate precisely the missing-comment case, not an unrelated rejection.
        if len(reviews) != 1 or reviews[0].get("state") != "approved" or reviews[0].get("comment") != "":
            raise
        # Check all other validation conditions on a synthetic copy; never call this authorization.
        fixture = dict(reviews[0], comment=f"APPROVE {CURRENT} -> {TARGET}")
        validate(run, [fixture], content, policy, CURRENT, TARGET, now)
        return {"ci_evidence": result["status"], "marker_content": "verified",
                "review_api": "verified", "actual_approval": "rejected_missing_binding",
                "synthetic_binding_check": "passed", "deployment_authorized": False}
    raise RuntimeError("Unexpected acceptance of historical missing-comment case")


if __name__ == "__main__":
    print(json.dumps(inspect(), sort_keys=True))
