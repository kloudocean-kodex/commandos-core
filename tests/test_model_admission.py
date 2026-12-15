"""Offline model planning. No credentials, remote calls or local inference."""
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from adapter_ai import PROMPT, generate, plan_inference


class ModelAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.at = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
        now = int(self.at.timestamp())
        self.scope = dict(tenant="tenant-a", employee="worker", operation="extract", data_class="public")
        self.task = dict(self.scope, now=now, input_tokens=128, output_tokens=32, min_quality=90,
                         timeout_ms=1000)
        counter = dict(provider="fixture", resource="model-v1", scope="acct", unit="tokens",
                       period="2026-12-15", observed_at=self.at.isoformat(), source="fixture", verified=True)
        self.row = dict(self.scope, route_id="remote", kind="model_api", provider_id="fixture",
                        account_id="acct", worker_id="worker", host_id=None, model_requested="model-v1",
                        observed_at=now - 1, expires_at=now + 60, verified=True, healthy=True, rank=0,
                        cost="verified_zero", capacity="available", retry_after=None, max_concurrency=2,
                        evidence_sha256="a" * 64, entitled=True, evaluated_model="model-v1",
                        evaluated_operation="extract", quality_pct=90, context_tokens=160,
                        output_limit=32, latency_ms=1000, in_flight=1, reserved_tokens=40,
                        allowance=dict(counter, kind="free_allowance", amount=1000),
                        usage=dict(counter, kind="actual_usage", amount=800))
        self.host = dict(self.row, kind="host", host_id="local", route_id="local", rank=2)

    def test_queue_uses_no_model_or_route_inventory(self):
        task = dict(self.scope, operation="classify_queue", now=self.task["now"])
        for depth, label in [(0, "EMPTY"), (1, "PENDING"), (250, "PENDING")]:
            self.assertEqual(plan_inference(None, **task, queue_depth=depth),
                             {"status": "deterministic", "queue_analysis": label})
        for depth in (True, -1, None, "0"):
            with self.assertRaises(ValueError):
                plan_inference(None, **task, queue_depth=depth)

    def test_invalid_budgets_and_unsupported_class(self):
        for k, v in (("min_quality", 101), ("output_tokens", True), ("timeout_ms", 0),
                     ("input_tokens", -1), ("data_class", "secret"), ("queue_depth", 1)):
            with self.subTest(k=k), self.assertRaises(ValueError):
                plan_inference([self.row], **dict(self.task, **{k: v}))

    def test_exact_limits_and_minimal_receipt(self):
        result = plan_inference([dict(self.row, extra="do-not-echo")], **self.task)
        self.assertEqual(result["status"], "candidate")
        self.assertEqual(result["tokens_to_reserve"], 160)
        self.assertEqual(result["route"]["model_requested"], "model-v1")
        self.assertNotIn("do-not-echo", str(result))
        self.assertNotIn("usage", result["route"])

    def test_eligible_local_first_and_public_fallback(self):
        for rows in ([self.host, self.row], [self.row, self.host]):
            self.assertEqual(plan_inference(iter(rows), **self.task)["route"]["route_id"], "local")
        result = plan_inference([dict(self.host, quality_pct=89), self.row], **self.task)
        self.assertEqual(result["route"]["route_id"], "remote")
        self.assertEqual(result["dispositions"]["local"], "quality_unproven")

    def test_unsupported_inference_fails_closed(self):
        for key, value, reason in (
                ("cost", "unknown", "cost_unverified"), ("verified", False, "unverified"),
                ("expires_at", self.task["now"], "stale"), ("healthy", False, "unhealthy"),
                ("retry_after", self.task["now"] + 1, "retry_pending"), ("capacity", "unknown", "capacity_unknown"),
                ("entitled", 1, "entitlement_unverified"), ("evaluated_model", "old", "quality_unproven"),
                ("evaluated_operation", "summarize", "quality_unproven"), ("quality_pct", True, "quality_unproven"),
                ("latency_ms", 1001, "deadline"), ("reserved_tokens", -1, "resource_unknown"),
                ("in_flight", 2, "busy"), ("in_flight", None, "resource_unknown"),
                ("context_tokens", 159, "model_limit"), ("output_limit", 31, "model_limit"),
                ("reserved_tokens", 41, "quota_insufficient"), ("usage", None, "quota_unknown"),
                ("model_requested", None, "unsupported_model")):
            with self.subTest(key=key):
                result = plan_inference([dict(self.row, **{key: value})], **self.task)
                self.assertEqual(result, {"status": "defer", "dispositions": {"remote": reason}})

    def test_verified_counters_must_match_exact_identity_day_and_unit(self):
        for key, value in (("provider", "other"), ("resource", "model-v2"), ("scope", "other"),
                           ("period", "2026-12-14"), ("unit", "requests"), ("verified", False),
                           ("observed_at", "2026-12-15T11:54:59Z")):
            with self.subTest(key=key):
                counters = {k: dict(self.row[k], **{key: value}) for k in ("allowance", "usage")}
                self.assertEqual(plan_inference([dict(self.row, **counters)], **self.task)["status"], "defer")

    def test_private_fallback_preserves_scope_and_no_duplicates(self):
        task = dict(self.task, data_class="client-private")
        host = dict(self.host, data_class="client-private")
        foreign = dict(host, tenant="other", route_id="hidden")
        external = dict(self.row, data_class="client-private", route_id="external")
        rows = [self.row, foreign, external, dict(host, healthy=False)]
        result = plan_inference(rows, **task)
        self.assertEqual(result, {"status": "defer", "dispositions": {"external": "local_only", "local": "unhealthy"}})
        self.assertEqual(plan_inference([host, foreign], **task)["status"], "candidate")
        self.assertEqual(plan_inference([host, host], **task)["dispositions"], {"local": "duplicate_route"})

    def test_higher_measured_quality_breaks_rank_tie(self):
        best = dict(self.row, route_id="z", quality_pct=93)
        self.assertEqual(plan_inference([self.row, best], **self.task)["route"]["route_id"], "z")

    def test_route_must_remain_valid_for_entire_budget(self):
        route = dict(self.row, expires_at=self.task["now"] + 1)
        self.assertEqual(plan_inference([route], **self.task)["dispositions"], {"remote": "deadline"})

    def test_probes_still_reject_general_prompts_and_support_offline_fallback(self):
        self.assertEqual(generate("unapproved", keys={}, transports={})["status"], "rejected")
        transports = {"pollinations": lambda *_: ("bad", None), "nexus-local": lambda *_: ("pong", 1)}
        result = generate(PROMPT, keys={}, transports=transports, now=self.task["now"])
        self.assertEqual((result["provider"], result["fallback_used"]), ("nexus-local", True))
