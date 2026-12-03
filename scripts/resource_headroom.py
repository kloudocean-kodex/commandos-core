"""Compare verified, matching usage and entitlement measurements; never allocate."""
from datetime import datetime, timedelta, timezone


def assess(allowance, usage, now, max_age=timedelta(days=7)):
    """Inputs are normalized evidence records, not raw provider API responses."""
    if not isinstance(now, datetime) or now.tzinfo is None or max_age <= timedelta(0):
        raise ValueError("Timezone-aware clock and positive freshness window required")
    def unknown(reason):
        return {"status": "unknown", "reason": reason, "remaining": None}
    if not isinstance(allowance, dict) or not isinstance(usage, dict):
        return unknown("missing evidence")
    if allowance.get("kind") != "free_allowance" or usage.get("kind") != "actual_usage":
        return unknown("wrong evidence type")
    for key in ("provider", "resource", "scope", "unit", "period"):
        value = allowance.get(key)
        if not isinstance(value, str) or not value.strip() or value != usage.get(key):
            return unknown("incompatible " + key)
    for record in (allowance, usage):
        if record.get("verified") is not True or not isinstance(record.get("source"), str) or not record["source"].strip():
            return unknown("unverified evidence")
        if type(record.get("amount")) is not int or record["amount"] < 0:
            return unknown("invalid amount")
        try:
            date = datetime.fromisoformat(record["observed_at"].replace("Z", "+00:00"))
            if date.tzinfo is None or not timedelta(0) <= now - date <= max_age:
                return unknown("stale or future evidence")
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
            return unknown("invalid evidence timestamp")
    cap, used = allowance["amount"], usage["amount"]
    remaining = max(0, cap - used)
    status = "over" if used > cap else "exhausted" if used == cap else "near_limit" if used * 5 >= cap * 4 else "headroom"
    return {"status": status, "remaining": remaining, "unit": allowance["unit"],
            "allowance": cap, "usage": used, "overage": max(0, used - cap)}
