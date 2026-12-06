from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from resource_headroom import assess


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        common = dict(provider="fixture", resource="storage", scope="account-a",
                      unit="GB", period="current", verified=True, source="fixture",
                      observed_at=self.now.isoformat())
        self.a = dict(common, kind="free_allowance", amount=200)
        self.u = dict(common, kind="actual_usage", amount=100)

    def check(self, **changes):
        return assess(self.a, dict(self.u, **changes), self.now)

    def test_headroom(self):
        self.assertEqual(self.check()["remaining"], 100)
        self.assertEqual(self.check()["status"], "headroom")

    def test_near_limit(self):
        self.assertEqual(self.check(amount=160)["status"], "near_limit")

    def test_exhausted(self):
        self.assertEqual(self.check(amount=200)["status"], "exhausted")

    def test_over(self):
        self.assertEqual(self.check(amount=201)["overage"], 1)

    def test_missing(self):
        self.assertIsNone(assess(self.a, None, self.now)["remaining"])

    def test_incompatible(self):
        for key in ("provider", "resource", "scope", "unit", "period"):
            with self.subTest(key=key):
                self.assertEqual(self.check(**{key: "other"})["status"], "unknown")

    def test_wrong_kind(self):
        self.assertEqual(self.check(kind="service_limit")["status"], "unknown")

    def test_unverified(self):
        self.assertEqual(self.check(verified=False)["status"], "unknown")
        self.assertEqual(self.check(source="")["status"], "unknown")

    def test_bad_amount(self):
        for amount in (-1, True, 1.5, None):
            self.assertEqual(self.check(amount=amount)["status"], "unknown")

    def test_stale_future_invalid(self):
        for timestamp in ("2026-11-01T00:00:00Z", "2026-12-05T00:00:00Z", "bad", "2026-12-04"):
            self.assertEqual(self.check(observed_at=timestamp)["status"], "unknown")
