"""Reconcile saved, authorized inventory evidence without opening source objects."""

from collections import Counter, defaultdict
import re


SHA256 = re.compile(r"[0-9a-f]{64}")


def _inventory_keys(rows):
    groups = defaultdict(Counter)
    unverified = 0
    for row in rows:
        key = tuple(row.get(field) for field in ("scope", "stable_id", "version"))
        digest = row.get("sha256")
        if (row.get("verified") is not True
                or not all(isinstance(value, str) and value.strip() for value in key)
                or not isinstance(digest, str) or not SHA256.fullmatch(digest)):
            unverified += 1
            continue
        groups[key][digest] += 1
    return groups, unverified


def reconcile_inventory(expected, observed):
    """Compare evidence rows whose scope, stable ID, version and SHA-256 have been verified upstream."""
    expected_keys, unverified_expected = _inventory_keys(expected)
    observed_keys, unverified_observed = _inventory_keys(observed)
    rows = []
    for key in sorted(expected_keys.keys() | observed_keys.keys()):
        left = expected_keys.get(key, {})
        right = observed_keys.get(key, {})
        if len(left.keys() | right.keys()) > 1:
            state = "digest_conflict"
        elif not left:
            state = "observed_only"
        elif not right:
            state = "expected_only"
        else:
            state = "metadata_match"
        rows.append({
            "scope": key[0], "stable_id": key[1], "version": key[2], "state": state,
            "expected": dict(left), "observed": dict(right),
        })
    counts = dict(Counter(row["state"] for row in rows))
    counts["unverified_expected"] = unverified_expected
    counts["unverified_observed"] = unverified_observed
    return {"counts": counts, "rows": rows}
