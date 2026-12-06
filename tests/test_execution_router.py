from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from execution_router import eligible, next_step, select_private_route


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


class PrivateRouteTests(unittest.TestCase):
    scope = {
        "tenant": "tenant-a", "employee": "employee-a",
        "operation": "inspect", "data_class": "client-private",
    }

    def route(self, route_id, **overrides):
        return {
            **self.scope,
            "route_id": route_id, "kind": "native_agent",
            "provider_id": "provider-a", "account_id": "account-a", "worker_id": "worker-a",
            "host_id": None, "model_requested": None, "observed_at": 10, "expires_at": 30,
            "verified": True, "healthy": True, "cost": "verified_zero", "capacity": "available",
            "retry_after": None, "max_concurrency": 1, "evidence_sha256": "a" * 64, "rank": 0,
            **overrides,
        }

    def select(self, routes, **options):
        return select_private_route(routes, **{**self.scope, "now": 20, **options})

    def test_stable_ranking_keeps_native_api_and_host_identity_distinct(self):
        native = self.route("native", rank=2)
        api = self.route("api", kind="model_api", model_requested="authorized-model", rank=1)
        host = self.route("host", kind="host", host_id="host-a", rank=1)
        for routes in ([native, host, api], [api, native, host], [host, api, native]):
            with self.subTest(order=[route["route_id"] for route in routes]):
                selected, dispositions = self.select(iter(routes))
                self.assertEqual(selected, api)
                self.assertEqual(list(dispositions), ["api", "host", "native"])
                self.assertEqual(set(dispositions.values()), {"eligible"})
        self.assertEqual(self.select([host], preferred="host")[0]["host_id"], "host-a")

    def test_only_exact_scope_visible_and_foreign_preference_stops(self):
        own = self.route("own")
        foreign_routes = [
            self.route("foreign-tenant", tenant="tenant-b"),
            self.route("foreign-employee", employee="employee-b"),
            self.route("foreign-operation", operation="modify"),
            self.route("foreign-class", data_class="public"),
            self.route("own", tenant="tenant-b"),
        ]
        self.assertEqual(self.select([*foreign_routes, own]), (own, {"own": "eligible"}))
        self.assertEqual(self.select([*foreign_routes, own], preferred="foreign-tenant"),
                         (None, {"own": "eligible"}))

    def test_bad_rows_fail_closed_without_unidentified_keys(self):
        rows = [None, {}, self.route([]), self.route(" bad-id ")]
        missing = self.route("missing")
        del missing["retry_after"]
        rows.append(missing)
        for index, overrides in enumerate((
            {"kind": "host"}, {"host_id": ""}, {"model_requested": " model "},
            {"observed_at": True}, {"expires_at": 10}, {"retry_after": -1},
            {"verified": 1}, {"healthy": "true"}, {"rank": -1}, {"rank": True},
            {"max_concurrency": 0}, {"max_concurrency": True}, {"worker_id": ""},
            {"provider_id": "bad\nprovider"}, {"account_id": None}, {"capacity": "guess"},
            {"evidence_sha256": "A" * 64}, {"evidence_sha256": "a" * 63},
        )):
            rows.append(self.route(f"invalid-{index}", **overrides))
        rows.append(self.route("unsupported", kind="shell"))
        selected, dispositions = self.select(rows)
        self.assertIsNone(selected)
        expected = {f"invalid-{i}": "invalid_route" for i in range(18)}
        expected.update(missing="invalid_route", unsupported="unsupported_kind")
        self.assertEqual(dispositions, expected)

    def test_gate_blocks_unknown_exhausted_offline_and_unverified_cost(self):
        rows = [
            self.route("unknown-native", capacity="unknown"),
            self.route("exhausted", capacity="exhausted", retry_after=15),
            self.route("offline", healthy=False),
            self.route("cost", cost="unknown"),
            self.route("evidence", verified=False),
            self.route("cooldown", retry_after=21),
            self.route("ready", rank=10, retry_after=20),
        ]
        selected, dispositions = self.select(rows)
        self.assertEqual(selected["route_id"], "ready")
        self.assertEqual(dispositions, {
            "unknown-native": "capacity_unknown", "exhausted": "capacity_exhausted",
            "offline": "unhealthy", "cost": "cost_unverified", "evidence": "unverified",
            "cooldown": "retry_pending", "ready": "eligible",
        })

    def test_utc_observation_and_expiry_boundaries_fail_closed(self):
        rows = [
            self.route("future", observed_at=21),
            self.route("exact-expiry", expires_at=20),
            self.route("current-observation", observed_at=20),
        ]
        selected, dispositions = self.select(rows)
        self.assertEqual(selected["route_id"], "current-observation")
        self.assertEqual(dispositions["future"], "future_evidence")
        self.assertEqual(dispositions["exact-expiry"], "stale")

    def test_preference_does_not_fall_back_on_failure_or_exclusion(self):
        first = self.route("first")
        second = self.route("second", rank=1)
        self.assertEqual(self.select([first, second], preferred="second")[0], second)
        self.assertIsNone(self.select([first, second], preferred="unknown")[0])
        self.assertIsNone(self.select([first, self.route("second", healthy=False)], preferred="second")[0])
        selected, dispositions = self.select([first, second], preferred="first", excluded=["first"])
        self.assertIsNone(selected)
        self.assertEqual(dispositions, {"first": "excluded", "second": "eligible"})
        self.assertEqual(self.select([first, second], excluded=["first"])[0], second)

    def test_duplicate_visible_ids_are_never_selected(self):
        rows = [self.route("duplicate"), self.route("duplicate", rank=4), self.route("other", rank=8)]
        selected, dispositions = self.select(rows)
        self.assertEqual(selected["route_id"], "other")
        self.assertEqual(dispositions, {"duplicate": "duplicate_route", "other": "eligible"})
        self.assertIsNone(self.select(rows, preferred="duplicate")[0])

    def test_selected_result_is_a_copy_and_omits_unregistered_fields(self):
        route = self.route("fixture", arbitrary_payload={"local": "owner-only"})
        selected, _ = self.select([route])
        self.assertEqual(selected, self.route("fixture"))
        selected["rank"] = 9
        self.assertEqual(route["rank"], 0)

    def test_invalid_request_arguments_are_rejected(self):
        for arguments in (
            {"now": True}, {"now": -1}, {"tenant": ""}, {"employee": " employee-a"},
            {"preferred": ""}, {"excluded": "fixture"}, {"excluded": [None]}, {"excluded": None},
        ):
            with self.subTest(arguments=arguments):
                with self.assertRaises(ValueError):
                    self.select([self.route("fixture")], **arguments)
        with self.assertRaises(ValueError):
            self.select(None)
