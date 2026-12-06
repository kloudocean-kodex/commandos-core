"""Optional OCI usage read. Missing authorization is a result, not an error, and no policy is applied."""
import subprocess

POLICY = (
    "Allow group CommandOSUsageRead to read usage-reports in tenancy",
    "Allow group CommandOSUsageRead to read usage-budgets in tenancy",
)
REASON = "unknown: not authorized"


def describe():
    return {"name": "adapter_oci_usage", "kind": "oci-usage", "network": True, "applied": False}


def run(params=None):
    mode = (params or {}).get("mode", "offline")
    if mode != "live":
        return report(REASON)
    return query()


def report(reason, detail=None):
    item = {"status": "unknown", "reason": reason, "policy": list(POLICY), "applied": False, "spend_usd": None}
    if detail:
        item["detail"] = detail
    return item


def query(runner=None):
    if runner is None:
        runner = real_runner
    try:
        completed = runner()
    except FileNotFoundError:
        return report(REASON, "cli-unavailable")
    except (OSError, subprocess.TimeoutExpired):
        return report(REASON, "query-failed")
    text = ""
    if isinstance(completed, subprocess.CompletedProcess):
        text = (completed.stderr or "") + (completed.stdout or "")
        code = completed.returncode
    else:
        code = 1
    lowered = text.lower()
    if code == 0:
        return {"status": "ok", "reason": None, "policy": list(POLICY), "applied": False, "spend_usd": None}
    if "notauthorized" in lowered.replace(" ", "") or "not authorized" in lowered or code != 0:
        return report(REASON, "not-authorized")
    return report(REASON, "query-failed")


def real_runner():
    return subprocess.run(
        ["oci", "iam", "region", "list", "--query", "data[0].name"],
        capture_output=True, text=True, timeout=20, check=False)
