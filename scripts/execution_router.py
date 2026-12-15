"""Execution routing decisions, not an executor or permission issuer."""

from collections.abc import Iterable
import re

ORDER = ("connector", "api", "local_browser", "managed_browser", "desktop")
RETRYABLE_READ = {"unavailable", "transient_error", "unsupported", "unknown_outcome"}
STOP = {"denied", "authentication_required", "challenge", "budget_exceeded"}

PRIVATE_SCOPE = ("tenant", "employee", "operation", "data_class")
PRIVATE_ROUTE_FIELDS = (
    "route_id", *PRIVATE_SCOPE, "kind", "provider_id", "account_id", "worker_id",
    "host_id", "model_requested", "observed_at", "expires_at", "verified", "healthy",
    "cost", "capacity", "retry_after", "max_concurrency", "evidence_sha256", "rank",
)
PRIVATE_KINDS = ("native_agent", "model_api", "host")
PRIVATE_IDENTITIES = ("provider_id", "account_id", "worker_id")
PRIVATE_OPTIONAL_IDENTITIES = ("host_id", "model_requested")
SHA256 = re.compile(r"[0-9a-f]{64}")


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


def _private_text(value):
    return isinstance(value, str) and bool(value) and value == value.strip() and value.isprintable()


def _private_route_reason(route, now):
    if not all(field in route for field in PRIVATE_ROUTE_FIELDS):
        return "invalid_route"
    if route["kind"] not in PRIVATE_KINDS:
        return "unsupported_kind"

    observed, expires, retry_after = route["observed_at"], route["expires_at"], route["retry_after"]
    if (not all(_private_text(route[field]) for field in PRIVATE_IDENTITIES)
            or not all(route[field] is None or _private_text(route[field]) for field in PRIVATE_OPTIONAL_IDENTITIES)
            or (route["kind"] == "host" and route["host_id"] is None)
            or type(observed) is not int or type(expires) is not int or not 0 <= observed < expires
            or (retry_after is not None and (type(retry_after) is not int or retry_after < 0))
            or type(route["verified"]) is not bool or type(route["healthy"]) is not bool
            or type(route["rank"]) is not int or route["rank"] < 0
            or type(route["max_concurrency"]) is not int or route["max_concurrency"] <= 0
            or not isinstance(route["evidence_sha256"], str) or not SHA256.fullmatch(route["evidence_sha256"])
            or route["capacity"] not in ("available", "unknown", "exhausted")):
        return "invalid_route"
    if not route["verified"]:
        return "unverified"
    if observed > now:
        return "future_evidence"
    if expires <= now:
        return "stale"
    if not route["healthy"]:
        return "unhealthy"
    if route["cost"] != "verified_zero":
        return "cost_unverified"
    if route["capacity"] != "available":
        return "capacity_" + route["capacity"]
    if retry_after is not None and retry_after > now:
        return "retry_pending"
    return "eligible"


def select_private_route(routes, *, tenant, employee, operation, data_class, now, preferred=None, excluded=()):
    """Admit an owner-authorized route for one exact scope using recorded evidence.

    Dispositions reveal only identified routes in that scope. A preference
    requires that route to be eligible. The caller owns evidence verification,
    capacity accounting, and atomic reservations before dispatch.
    """
    scope = (tenant, employee, operation, data_class)
    if not all(_private_text(value) for value in scope) or type(now) is not int or now < 0:
        raise ValueError("Explicit private route scope and UTC integer clock required")
    if isinstance(routes, (dict, str, bytes)) or not isinstance(routes, Iterable):
        raise ValueError("Private routes must be an iterable of records")
    if preferred is not None and not _private_text(preferred):
        raise ValueError("Invalid preferred route ID")
    if isinstance(excluded, (str, bytes)) or not isinstance(excluded, Iterable):
        raise ValueError("Excluded route IDs must be iterable identifiers")
    excluded = tuple(excluded)
    if not all(_private_text(route_id) for route_id in excluded):
        raise ValueError("Invalid excluded route ID")
    excluded = set(excluded)

    visible = {}
    duplicates = set()
    for route in routes:
        if not isinstance(route, dict) or tuple(route.get(field) for field in PRIVATE_SCOPE) != scope:
            continue
        route_id = route.get("route_id")
        if not _private_text(route_id):
            continue
        if route_id in visible:
            duplicates.add(route_id)
        visible[route_id] = route

    dispositions = {}
    candidates = {}
    for route_id in sorted(visible):
        route = visible[route_id]
        if route_id in duplicates:
            reason = "duplicate_route"
        elif route_id in excluded:
            reason = "excluded"
        else:
            reason = _private_route_reason(route, now)
        dispositions[route_id] = reason
        if reason == "eligible":
            candidates[route_id] = route

    if preferred is None:
        preferred = min(candidates, key=lambda route_id: (candidates[route_id]["rank"], route_id), default=None)
    selected = candidates.get(preferred)
    if selected is not None:
        selected = {field: selected[field] for field in PRIVATE_ROUTE_FIELDS}
    return selected, dispositions
