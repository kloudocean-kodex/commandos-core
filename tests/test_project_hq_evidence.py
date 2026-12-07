import unittest

from test_layer2_dashboard import example
from project_hq_evidence import project, slot_counts


def window(first, expected, verified):
    return {"first": first, "through": "2026-12-07T16:20:00+05:30", "expected": expected,
            "verified": verified, "missing": expected - verified, "failed_attempts": 0}


def releases():
    ci = "https://github.com/kloudocean-kodex/commandos-core/actions/runs/1234"
    return {"schema": 1, "baseline": {"revision": "a" * 40, "ci": ci},
            "latest_validated": {"revision": "b" * 40, "ci": ci,
                                 "passed_per_architecture": 303, "skipped_per_architecture": 6},
            "latest_local": {"revision": "c" * 40}}


class ProjectHQEvidenceTests(unittest.TestCase):
    def test_fresh_receipt_drives_display_and_control_once(self):
        receipt = {"status": "verified_readback", "installed": "d" * 40,
                   "observed_at": "2026-12-07T16:22:00+05:30",
                   "cross_release": window("2026-12-07T16:10:00+05:30", 3, 2),
                   "final_revision_from_first_natural_slot": window("2026-12-07T16:15:00+05:30", 2, 2)}
        model = project(example(), receipt, releases())
        cards = {label: value for label, value, _ in model["layer1"]["cards"]}
        self.assertEqual(cards["Latest installed revision in evidence"], "dddddddd")
        self.assertIsNone(cards["Desired Nexus revision"])
        self.assertEqual(cards["Natural heartbeat slots"], "2 / 3")
        stability = next(row for row in model["layer1"]["readiness"] if row[0] == "72-hour stability evidence")
        self.assertIn("Cross-release misses: 1", stability[2])
        self.assertIn(stability[2].removesuffix(" Sign-off remains open."), model["controls"][1]["detail"])
        twice = project(model, receipt, releases())
        self.assertEqual(twice, model)
        self.assertEqual(len(model["layer1"]["cards"]), 3)

    def test_invalid_count_or_cutoff_fails(self):
        with self.assertRaises(ValueError):
            slot_counts(window("2026-12-07T16:10:00+05:30", 3, 4))
        with self.assertRaises(ValueError):
            slot_counts(window("2026-12-07T16:15:00+05:30", 3, 3))
        with self.assertRaises(ValueError):
            slot_counts(window("2026-12-07T16:10:00", 3, 3))


if __name__ == "__main__":
    unittest.main()
