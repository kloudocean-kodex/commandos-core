"""Synthetic, deterministic cross-component acceptance job; no network or real data."""
from datetime import datetime, timezone
from capability_catalog import catalog, search
from resource_headroom import assess
from execution_router import eligible, next_step


def run_demo():
    now = datetime.now(timezone.utc)
    spec = {"openapi": "3.0.3", "paths": {"/fixture": {"get": {
        "operationId": "readFixture", "summary": "Read fixture"}}}}
    rows = search(catalog("fixture", spec), "read")
    common = dict(provider="fixture", resource="requests", scope="demo", unit="count",
                  period="fixture", source="synthetic", verified=True, observed_at=now.isoformat())
    quota = assess(dict(common, kind="free_allowance", amount=100),
                   dict(common, kind="actual_usage", amount=20), now)
    routes = [dict(kind=k, capability="readFixture", target="fixture",
                   authorized=True, verified=True, cost="verified_zero", healthy=True)
              for k in ("local_browser", "api")]
    ranked = eligible(routes, "readFixture", {"fixture"})
    checks = {"catalog": len(rows) == 1 and rows[0]["execution_enabled"] is False,
              "headroom": quota["status"] == "headroom" and quota["remaining"] == 80,
              "router": [r["kind"] for r in ranked] == ["api", "local_browser"],
              "read_fallback": next_step("read", "transient_error") == "try_next_eligible",
              "mutation_reconciliation": next_step("mutation", "unknown_outcome") == "reconcile_before_retry"}
    if not all(checks.values()):
        raise RuntimeError("Synthetic integration acceptance failed")
    return {"fixture": True, "checks": checks, "network_executed": False}
