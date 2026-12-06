"""Read OCI usage when the owner-applied policy allows it. Unauthorized stays unknown."""
import json
import subprocess
from datetime import datetime, timedelta, timezone

from adapter_credentials import credential

POLICY = (
    "Allow group CommandOSUsageRead to read usage-reports in tenancy",
    "Allow group CommandOSUsageRead to read usage-budgets in tenancy",
)
REASON = "unknown: not authorized"
FRESHNESS = "OCI billing can lag up to 48 hours"


def describe():
    return {"name": "adapter_oci_usage", "kind": "oci-usage", "network": True, "applied": True}


def run(params=None):
    mode = (params or {}).get("mode", "offline")
    if mode != "live":
        return report(REASON)
    return query()


def report(reason, detail=None):
    item = {"status": "unknown", "reason": reason, "policy_applied_by_owner": True,
            "applied": False, "spend_usd": None, "currency": None, "amount": None,
            "period_start": None, "period_end": None, "freshness": FRESHNESS}
    if detail:
        item["detail"] = detail
    return item


def _stamp(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        return None
    text = value[:-1].split(".", 1)[0]
    try:
        parsed = datetime.fromisoformat(text).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_usage(payload, queried_at):
    items = payload.get("data", {}).get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return report(REASON, "empty-usage")
    currency = items[0].get("currency")
    start = _stamp(items[0].get("timeUsageStarted"))
    end = _stamp(items[0].get("timeUsageEnded"))
    if not isinstance(currency, str) or not currency.isalpha() or len(currency) != 3 or not start or not end:
        return report(REASON, "usage-shape")
    amount = 0
    for item in items:
        value = item.get("computedAmount") if isinstance(item, dict) else None
        if type(value) not in (int, float) or isinstance(value, bool):
            return report(REASON, "usage-shape")
        amount += value
    queried = _stamp(queried_at) or queried_at
    return {"status": "ok", "reason": None, "policy_applied_by_owner": True, "applied": True,
            "currency": currency.upper(), "period_start": start, "period_end": end,
            "amount": amount, "queried_at": queried, "freshness": FRESHNESS,
            "spend_usd": amount if currency.upper() == "USD" else None}


def query(runner=None, queried_at=None):
    if runner is None:
        runner = real_runner
    try:
        completed = runner()
    except FileNotFoundError:
        return report(REASON, "cli-unavailable")
    except (OSError, subprocess.TimeoutExpired):
        return report(REASON, "query-failed")
    if not isinstance(completed, subprocess.CompletedProcess):
        return report(REASON, "query-failed")
    text = ((completed.stderr or "") + "\n" + (completed.stdout or "")).lower()
    if completed.returncode != 0 or "not authorized" in text or "notauthorized" in text.replace(" ", "") or " 404" in text or text.startswith("404"):
        return report(REASON, "not-authorized")
    try:
        payload = json.loads(completed.stdout or "")
    except json.JSONDecodeError:
        return report(REASON, "usage-shape")
    if queried_at is None:
        queried_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return parse_usage(payload, queried_at)


def real_runner():
    tenancy = credential("oci-tenancy-ocid", "OCI_TENANCY_OCID")
    if not tenancy or tenancy == "DENIED":
        completed = subprocess.CompletedProcess([], 1, "", "NotAuthorizedOrNotFound")
        return completed
    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=1)
    return subprocess.run(
        ["oci", "usage-api", "usage-summary", "request-summarized-usages",
         "--tenant-id", tenancy, "--granularity", "DAILY", "--query-type", "COST",
         "--time-usage-started", start.strftime("%Y-%m-%dT%H:%M:%SZ"),
         "--time-usage-ended", end.strftime("%Y-%m-%dT%H:%M:%SZ")],
        capture_output=True, text=True, timeout=30, check=False)
