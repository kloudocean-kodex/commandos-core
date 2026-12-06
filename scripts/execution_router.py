"""Execution routing decisions, not an executor or permission issuer."""

ORDER = ("connector", "api", "local_browser", "managed_browser", "desktop")
RETRYABLE_READ = {"unavailable", "transient_error", "unsupported", "unknown_outcome"}
STOP = {"denied", "authentication_required", "challenge", "budget_exceeded"}


def eligible(routes, capability, allowed_targets):
    """Return ranked pre-authorized, proven, zero-incremental-cost candidates."""
    return sorted((r for r in routes if r.get("kind") in ORDER
                   and r.get("capability") == capability
                   and r.get("target") in allowed_targets
                   and r.get("authorized") is True
                   and r.get("verified") is True
                   and r.get("cost") == "verified_zero"
                   and r.get("healthy") is True),
                  key=lambda r: (ORDER.index(r["kind"]), r["target"]))


def next_step(effect, outcome):
    """No retries or fallback after ambiguous mutations; verify first."""
    if effect not in {"read", "mutation"}:
        raise ValueError("Explicit effect required")
    if outcome == "verified_success":
        return "complete"
    if outcome in STOP:
        return "stop"
    if outcome == "not_started":
        return "try_next_eligible"
    if outcome in RETRYABLE_READ:
        return "try_next_eligible" if effect == "read" else "reconcile_before_retry"
    return "stop_and_review"
