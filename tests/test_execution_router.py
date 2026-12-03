from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from execution_router import eligible, next_step


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.r = dict(kind="api", capability="inspect", target="fixture",
                      authorized=True, verified=True, cost="verified_zero", healthy=True)

    def test_rank(self):
        routes = [dict(self.r, kind="managed_browser"), self.r, dict(self.r, kind="connector")]
        self.assertEqual([r["kind"] for r in eligible(routes, "inspect", {"fixture"})],
                         ["connector", "api", "managed_browser"])

    def test_exclude(self):
        for change in (dict(authorized=False), dict(verified=False), dict(cost="unknown"),
                       dict(healthy=False), dict(target="other"), dict(capability="write"),
                       dict(kind="arbitrary_shell")):
            self.assertEqual(eligible([dict(self.r, **change)], "inspect", {"fixture"}), [])

    def test_read_fallback(self):
        self.assertEqual(next_step("read", "transient_error"), "try_next_eligible")

    def test_mutation_reconcile(self):
        for outcome in ("unknown_outcome", "transient_error", "unavailable", "unsupported"):
            self.assertEqual(next_step("mutation", outcome), "reconcile_before_retry")

    def test_denial(self):
        for outcome in ("denied", "authentication_required", "challenge", "budget_exceeded"):
            for effect in ("read", "mutation"):
                self.assertEqual(next_step(effect, outcome), "stop")

    def test_verified(self):
        self.assertEqual(next_step("read", "verified_success"), "complete")

    def test_not_started(self):
        self.assertEqual(next_step("mutation", "not_started"), "try_next_eligible")

    def test_unknown(self):
        self.assertEqual(next_step("read", "other"), "stop_and_review")
        with self.assertRaises(ValueError):
            next_step("unknown", "not_started")
