import base64
import hashlib
from pathlib import Path
import sys
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from layer2_dashboard import CSS, JS, RUNTIME_FIELDS, RUNTIME_JS, RUNTIME_ROUTE, csp, render_hq, safe_url, validate


def example():
    ids = [f"{letter}{index:02}" for letter in "ABCDEFGHIJ" for index in range(1, 7)]
    return {
        "evidence_date": "synthetic fixture",
        "overview_cards": [],
        "capabilities": [],
        "layer1": {"description": "", "cards": [], "readiness": [], "access": [],
                   "clock": [], "links": []},
        "layer2": {"description": "", "cards": [], "proofs": [], "links": [], "operations": []},
        "sources": [{
            "name": "synthetic source", "unit": "archives",
            "discovered": 1, "acquired": 0, "verified": None,
            "parsed": None, "indexed": None, "reconciled": None, "note": "",
        }],
        "controls": [
            {"id": control, "title": control, "status": "Open", "detail": ""} for control in ids
        ],
        "gates": [
            {"id": f"L2-{i + 1:02}", "title": "synthetic",
             "condition": "", "controls": ids[i * 5:(i + 1) * 5]} for i in range(12)
        ],
    }


class DashboardRenderingTests(unittest.TestCase):
    def test_uses_control_register_and_preserves_unknown_and_zero(self):
        view = render_hq(example(), initial="overview")
        self.assertEqual(view.count(" data-control="), 60)
        self.assertEqual(view.count(' aria-live="polite"'), 1)
        self.assertIn('data-status="Open" data-gates="L2-12"', view)
        self.assertIn('<td>1</td><td>0</td><td><span class="unknown">Unknown</span></td>', view)
        self.assertIn('data-initial="overview"', view)

    def test_fails_closed_on_invalid_counts_and_register(self):
        model = example()
        model["sources"][0]["reconciled"] = True
        with self.assertRaises(ValueError):
            validate(model)
        model["sources"][0]["reconciled"] = None
        model["gates"][0]["controls"].pop()
        with self.assertRaises(ValueError):
            validate(model)
        model = example()
        model["controls"][1]["id"] = "A01"
        with self.assertRaises(ValueError):
            validate(model)

    def test_escapes_evidence_and_only_allows_owned_navigation(self):
        model = example()
        model["controls"][0]["detail"] = '<img src=x onerror="alert(1)">'
        body = render_hq(model, owner_home="/owner-local_test/")
        self.assertIn('&lt;img src=x onerror=&quot;alert(1)&quot;&gt;', body)
        self.assertNotIn('<img', body)
        self.assertIn('href="/owner-local_test/"', body)
        with self.assertRaises(ValueError):
            render_hq(model, owner_home="/owner-local_test/../../")
        self.assertEqual(safe_url("http://127.0.0.1:8765/"), "http://127.0.0.1:8765/")
        for address in ("javascript:alert(1)", "https://github.com/elsewhere/project",
                        "http://127.0.0.1:8765/api/layer1", "https://github.com/kloudocean-kodex/commandos-core/../"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                safe_url(address)

    def test_content_policy_hashes_only_the_embedded_script_and_style(self):
        policy = csp()
        for source in (CSS, JS):
            digest = base64.b64encode(hashlib.sha256(source.encode()).digest()).decode()
            self.assertIn("'sha256-" + digest + "'", policy)
        self.assertIn("connect-src 'none'", policy)
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertNotIn("unsafe-inline", policy)

    def test_remote_runtime_panel_requires_the_fixed_same_origin_endpoint(self):
        runtime = {key: None for key, _ in RUNTIME_FIELDS}
        runtime.update(state="Fresh", queue=0)
        view = render_hq(example(), initial="layer1", runtime_snapshot=runtime,
                         runtime_endpoint="/" + RUNTIME_ROUTE)
        self.assertIn('data-runtime-snapshot="/' + RUNTIME_ROUTE + '"', view)
        self.assertIn("Private Layer 1 runtime snapshot", view)
        self.assertIn("setInterval(refresh, 60000)", RUNTIME_JS)
        self.assertIn("connect-src 'self'", csp(refresh_runtime=True))
        self.assertNotIn("Owner-local Layer 1 snapshot", view)
        with self.assertRaises(ValueError):
            render_hq(example(), runtime_snapshot=runtime, runtime_endpoint="https://elsewhere.test/data")
        with self.assertRaises(ValueError):
            render_hq(example(), runtime_endpoint="/" + RUNTIME_ROUTE)


if __name__ == "__main__":
    unittest.main()
