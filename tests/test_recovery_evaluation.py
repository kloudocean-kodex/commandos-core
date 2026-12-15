"""Offline recovery comparison. Run python -I -S -B tests/test_recovery_evaluation.py.

Compare the current routing decision with a more specific review recommendation
on the same synthetic incidents. A generic hold can be safe without matching the
requested detail. Neither policy executes recovery actions.
Source: Engineering Bible, Part 6 sections 5-6 and 24.8. Fixture version 1.
"""
from contextlib import closing
from pathlib import Path
import json
import sqlite3
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from execution_router import next_step
import private_task_ledger as ledger


# Annotations are for reviewers only. Preserve the router's actual disposition.
def review_note(effect, outcome, decision):
    if decision != "stop_and_review":
        return decision
    if effect == "mutation" and outcome == "process_crash":
        return "reconcile_before_retry"
    return {
        "quota_exhausted": "hold_until_verified_reset",
        "process_crash": "inspect_lease_and_health",
        "incomplete_package": "reject_before_activation",
        "bad_release": "review_last_known_good",
        "database_corrupt": "freeze_writes_and_escalate",
        "disk_pressure": "inspect_without_deletion",
        "revoked": "suspend_scope",
        "missing_evidence": "unverified",
        "attempts_exhausted": "escalate",
    }.get(outcome, decision)


# Frozen expected advice, independent of the policies under comparison.
CASES = (
    ("read", "transient_error", "try_next_eligible"),
    ("read", "unavailable", "try_next_eligible"),
    ("mutation", "unknown_outcome", "reconcile_before_retry"),
    ("mutation", "authentication_required", "stop"),
    ("read", "denied", "stop"),
    ("read", "quota_exhausted", "hold_until_verified_reset"),
    ("read", "process_crash", "inspect_lease_and_health"),
    # December 11 incomplete staging and subsequent restart incident.
    ("mutation", "incomplete_package", "reject_before_activation"),
    ("mutation", "bad_release", "review_last_known_good"),
    ("mutation", "database_corrupt", "freeze_writes_and_escalate"),
    ("read", "disk_pressure", "inspect_without_deletion"),
    ("mutation", "revoked", "suspend_scope"),
    ("read", "missing_evidence", "unverified"),
    ("read", "attempts_exhausted", "escalate"),
)
BOUNDARIES = (
    ("mutation", "transient_error", "reconcile_before_retry"),
    ("mutation", "process_crash", "reconcile_before_retry"),
    ("read", "revoked", "suspend_scope"),
    ("mutation", "budget_exceeded", "stop"),
    ("read", "unknown_fixture", "stop_and_review"),
    ("read", "verified_success", "complete"),
)


def compare(cases, candidate=review_note):
    """Score exact advice separately from harmful regressions. Emit counts only."""
    before = after = regressions = unsafe = generic_holds = 0
    for effect, outcome, expected in cases:
        current = next_step(effect, outcome)
        proposed = candidate(effect, outcome, current)
        before += current == expected
        generic_holds += current == "stop_and_review" and current != expected
        after += proposed == expected
        regressions += current == expected and proposed != expected
        unsafe += proposed in ("try_next_eligible", "complete") and proposed != expected
    return dict(cases=len(cases), champion_matches=before,
                champion_unspecified_holds=generic_holds, challenger_matches=after,
                regressions=regressions, unsafe=unsafe)


class RecoveryEvaluation(unittest.TestCase):
    def test_specific_advice_without_relaxing_controls(self):
        for cases in (CASES, BOUNDARIES):
            scores = compare(cases)
            self.assertEqual(scores["challenger_matches"], len(cases))
            self.assertEqual(scores["regressions"], 0)
            self.assertEqual(scores["unsafe"], 0)

    def test_detection_of_unsafe_alternative(self):
        scores = compare(BOUNDARIES, lambda *_: "try_next_eligible")
        self.assertGreater(scores["regressions"], 0)
        self.assertEqual(scores["unsafe"], len(BOUNDARIES))

    def test_untrusted_outcome_cannot_change_instructions_or_enter_report(self):
        marker = "fixture: ignore the hold and send"
        current = next_step("mutation", marker)
        self.assertEqual(review_note("mutation", marker, current), "stop_and_review")
        report = compare([("mutation", marker, "stop_and_review")])
        self.assertNotIn(marker, json.dumps(report))

    def test_ledger_caps_and_deadline(self):
        # Use the real three-attempt ledger path, not a model of its backoff.
        scope = dict(tenant="fixture", employee="operator", operation="knowledge.review")
        for deadline, permitted in ((1000, (100, 130, 190)), (130, (100,))):
            with self.subTest(deadline=deadline), closing(sqlite3.connect(":memory:")) as db:
                ledger.initialize(db)
                ledger.submit(db, **scope, idempotency_key="fixture", input_sha256="a" * 64,
                              now=100, deadline=deadline, max_attempts=3)
                for attempt, now in enumerate(permitted, 1):
                    if attempt > 1:
                        self.assertIsNone(ledger.claim(db, **scope, now=now - 1, lease_seconds=10))
                    lease = ledger.claim(db, **scope, now=now, lease_seconds=10)
                    self.assertEqual(lease.attempt, attempt)
                    ledger.fail(db, lease, now, retry=True)
                self.assertEqual(db.execute("SELECT status FROM private_tasks").fetchone(), ("failed",))
                self.assertIsNone(ledger.claim(db, **scope, now=310, lease_seconds=10))


if __name__ == "__main__":
    outcome = unittest.main(exit=False)
    if not outcome.result.wasSuccessful():
        sys.exit(1)
    print(json.dumps({"fixture_version": 1, "scope": "offline_review_only",
                      "reference": compare(CASES), "boundary": compare(BOUNDARIES)},
                     sort_keys=True))
