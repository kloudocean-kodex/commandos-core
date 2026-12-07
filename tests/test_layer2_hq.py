from base64 import b64encode
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import escape
from http.client import HTTPConnection
from io import StringIO
import json
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from layer2_hq import _SNAPSHOT_LIMIT, _checked_policy, _runtime_snapshot, create_server, load_hq, main


SOURCE = os.environ.get("COMMANDOS_HQ_SOURCE")
STYLE = "main{color:green}"
SCRIPT = "document.body.dataset.hq='ready';"


def content_hash(block):
    return "'sha256-" + b64encode(sha256(block.encode()).digest()).decode("ascii") + "'"


def policy():
    return (f"default-src 'none'; style-src {content_hash(STYLE)}; script-src {content_hash(SCRIPT)}; "
            "connect-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def dashboard_model():
    ids = [f"{domain}{number:02}" for domain in "ABCDEFGHIJ" for number in range(1, 7)]
    return {
        "evidence_date": "Synthetic CLI evidence",
        "capabilities": [],
        "overview_cards": [],
        "layer1": {"description": "Fixture", "links": [], "readiness": [], "access": [], "cards": [], "clock": []},
        "layer2": {"description": "Fixture", "cards": [], "proofs": [], "operations": [], "links": []},
        "sources": [],
        "gates": [
            {"id": f"L2-{index + 1:02}", "title": "Fixture gate", "condition": "Synthetic",
             "controls": ids[index * 5:(index + 1) * 5]} for index in range(12)
        ],
        "controls": [
            {"id": control, "title": "Fixture control", "detail": "Synthetic", "status": "Open"}
            for control in ids
        ],
    }


def runtime_data(now):
    stamp = now.isoformat().replace("+00:00", "Z")
    return {"as_of": stamp, "installed_commit": "a" * 40, "queue_depth": 0,
            "timers": {"commandos-heartbeat.timer": "active", "private-name": "active"},
            "heartbeat": {"last_heartbeat_at": stamp, "stale": False, "receipt": "private-receipt"},
            "inventory": {"status": "verified", "observed_at": stamp, "stale": False},
            "secret": "private-field"}


class LocalRuntimeSnapshotTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix="commandos-local-projection-")
        self.addCleanup(root.cleanup)
        self.snapshot = Path(root.name) / "snapshot.json"
        self.now = datetime(2026, 12, 7, 9, 30, tzinfo=timezone.utc)

    def write(self, data):
        self.snapshot.write_text(json.dumps(data), encoding="utf-8")

    def runtime(self):
        return _runtime_snapshot(self.snapshot, now=self.now)

    def test_only_current_allowlisted_fields_are_projected_and_offline_remains_separate(self):
        from layer2_dashboard import RUNTIME_JS, RUNTIME_ROUTE, csp, render_hq

        self.write(runtime_data(self.now))
        runtime = self.runtime()
        stamp = "2026-12-07T09:30:00Z"
        self.assertEqual(runtime, {"state": "Fresh", "as_of": stamp, "revision": "a" * 40,
                                   "queue": 0, "timer": "active", "heartbeat": stamp,
                                   "heartbeat_state": "Fresh", "inventory": "Verified at snapshot"})
        page = render_hq(dashboard_model(), owner_home="/owner-TestABC/", runtime_snapshot=runtime)
        self.assertIn("Owner-local Layer 1 snapshot", page)
        self.assertIn('<td data-runtime-field="queue">0</td>', page)
        self.assertIn(f'data-runtime-snapshot="/owner-TestABC/{RUNTIME_ROUTE}"', page)
        self.assertIn(RUNTIME_JS, page)
        self.assertIn("connect-src &#x27;self&#x27;", page)
        self.assertIn(content_hash(RUNTIME_JS), csp(refresh_runtime=True))
        self.assertNotIn("private-field", page)
        offline = render_hq(dashboard_model(), runtime_snapshot=runtime)
        for private_content in ("Owner-local Layer 1 snapshot", RUNTIME_ROUTE, RUNTIME_JS):
            self.assertNotIn(private_content, offline)
        self.assertIn("connect-src &#x27;none&#x27;", offline)

    def test_stale_and_future_snapshots_do_not_supply_current_fields(self):
        self.write(runtime_data(self.now - timedelta(minutes=16)))
        runtime = self.runtime()
        self.assertEqual(runtime["state"], "Stale")
        self.assertEqual(runtime["as_of"], "2026-12-07T09:14:00Z")
        self.assertIsNone(runtime["queue"])
        self.assertIsNone(runtime["revision"])
        self.assertIsNone(runtime["heartbeat"])
        self.write(runtime_data(self.now + timedelta(seconds=1)))
        self.assertEqual(self.runtime()["state"], "Unavailable")

    def test_fresh_snapshot_preserves_unknown_and_heartbeat_age(self):
        data = runtime_data(self.now)
        data["queue_depth"] = True
        data["installed_commit"] = "f" * 39
        data["timers"]["commandos-heartbeat.timer"] = "arbitrary"
        data["heartbeat"]["last_heartbeat_at"] = "2026-12-07T09:14:59Z"
        data["inventory"]["observed_at"] = "2026-12-07T09:32:00Z"
        self.write(data)
        runtime = self.runtime()
        self.assertEqual(runtime["state"], "Fresh")
        self.assertEqual(runtime["heartbeat_state"], "Stale")
        self.assertTrue(all(runtime[key] is None for key in ("queue", "revision", "timer", "inventory")))

    def test_missing_remote_invalid_and_oversized_snapshots_stay_unavailable(self):
        self.assertEqual(self.runtime()["state"], "Unavailable")
        self.assertEqual(_runtime_snapshot("//remote.invalid/copy/snapshot.json")["state"], "Unavailable")
        self.assertEqual(_runtime_snapshot(self.snapshot.parent)["state"], "Unavailable")
        for data in ("no JSON", "[]", '{"as_of": 0, "as_of": 1}', " " * (_SNAPSHOT_LIMIT + 1)):
            with self.subTest(length=len(data)):
                self.snapshot.write_text(data, encoding="utf-8")
                self.assertEqual(self.runtime()["state"], "Unavailable")


class LayerPolicyTests(unittest.TestCase):
    def test_policy_rejects_http_header_injection(self):
        for value in ("", None, "default-src 'none'\r\nX-Extra: unsafe", "script-src\n 'none'"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _checked_policy(value)
        self.assertEqual(_checked_policy(policy()), policy())


@unittest.skipUnless(SOURCE, "Set COMMANDOS_HQ_SOURCE to the existing native HQ source directory")
class NativeHQViewsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hq = load_hq(SOURCE)
        cls.native_frame = staticmethod(cls.hq.render.__globals__["frame"])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="commandos-hq-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.model_file = self.root / "synthetic-model.txt"
        self.model_file.write_text("First fixture", encoding="utf-8")
        self.model_calls = 0
        self.renderer_calls = []
        patched_snapshot = patch.object(self.hq, "load_snapshot", return_value={"stale": False})
        patched_snapshot.start()
        self.addCleanup(patched_snapshot.stop)
        patched_render = patch.object(
            self.hq, "render", return_value=self.native_frame('<h1 id="native-hq">Native HQ fixture</h1>'),
        )
        patched_render.start()
        self.addCleanup(patched_render.stop)
        self.server = create_server(self.hq, load_model=self.load_model, renderer=self.render,
                                    policy=policy, evidence_root=self.root)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def load_model(self):
        self.model_calls += 1
        return self.model_file.read_text(encoding="utf-8")

    def render(self, model, *, initial, owner_home):
        self.renderer_calls.append((initial, owner_home))
        return (
            "<!doctype html><title>Layer fixture</title>"
            f"<style>{STYLE}</style><script>{SCRIPT}</script><main>"
            f'<a href="{escape(owner_home, quote=True)}">Back to HQ</a>'
            f"<h1>{escape(initial)}</h1><p>{escape(model)}</p></main>"
        )

    def request(self, method, path, headers=(), body=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        try:
            connection.putrequest(method, path, skip_host=True)
            pairs = list(headers)
            if not any(key.lower() == "host" for key, _ in pairs):
                pairs.insert(0, ("Host", self.server.authority))
            if body is not None:
                pairs.append(("Content-Length", str(len(body))))
            for key, value in pairs:
                connection.putheader(key, value)
            connection.endheaders(body)
            response = connection.getresponse()
            return response.status, response.headers, response.read().decode("utf-8")
        finally:
            connection.close()

    def unlock(self):
        original_key = self.server.bootstrap_key.encode("ascii")
        headers = (("Origin", self.server.origin), ("Content-Type", "text/plain"))
        status, response, content = self.request("POST", "/session", headers, original_key)
        self.assertEqual((status, content), (204, ""))
        cookie = response["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Path=" + self.server.dashboard_path, cookie)
        self.assertEqual(response["Location"], self.server.dashboard_path)
        self.assertEqual(self.request("POST", "/session", headers, original_key)[0], 403)
        return (("Cookie", cookie.split(";", 1)[0]),)

    def test_anonymous_and_invalid_cookie_use_native_unlock(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertIsInstance(self.server, self.hq.HQServer)
        self.assertTrue(issubclass(self.server.RequestHandlerClass, self.hq.HQHandler))
        for headers in ((), (("Cookie", "CommandOSHQ=" + "q" * 43),)):
            for path in (self.server.dashboard_path, self.server.layers_path, self.server.layers_path + "layer1/"):
                with self.subTest(path=path, headers=len(headers)):
                    status, response, content = self.request("GET", path, headers)
                    self.assertEqual((status, response["Location"]), (303, "/unlock"))
                    self.assertEqual(response["Cache-Control"], "no-store")
                    self.assertNotIn("First fixture", content)
                    self.assertNotIn("Layer views", content)
        self.assertEqual(self.model_calls, 0)
        self.assertEqual(self.request("GET", "/unlock")[0], 200)
        self.assertEqual(self.request("GET", "/acceptance.json")[0], 404)

    def test_host_denial_and_unsafe_or_nonexact_routes(self):
        auth = self.unlock()
        for hosts in (("evil.example",), (self.server.authority, self.server.authority),
                      ("localhost:" + str(self.server.server_port),)):
            status, headers, _ = self.request(
                "GET", self.server.layers_path, (*auth, *(("Host", host) for host in hosts)),
            )
            self.assertEqual(status, 403)
            self.assertEqual(headers["Cache-Control"], "no-store")
        base = self.server.layers_path
        for route in ("/layers/", base[:-1], base + "?view=layer1", "/" + base,
                      base + "layer1", base + "layer1//", base + "%6cayer1/",
                      base + "../", base + "unlisted/", base + "snapshot.json"):
            with self.subTest(route=route):
                self.assertEqual(self.request("GET", route, auth)[0], 404)
        self.assertEqual(self.request("POST", base, auth, b"{}")[0], 405)
        self.assertEqual(self.model_calls, 0)

    def test_native_home_navigation_and_layer_specific_csp(self):
        auth = self.unlock()
        status, home_headers, home = self.request("GET", self.server.dashboard_path, auth)
        self.assertEqual(status, 200)
        self.assertIn('id="native-hq"', home)
        self.assertIn('href="#overview"', home)
        self.assertIn('href="layers/"', home)
        self.assertEqual(home_headers.get_all("Content-Security-Policy"),
                         [self.hq.SECURITY_HEADERS["Content-Security-Policy"]])
        self.assertEqual(self.model_calls, 0)

        cases = (("", "layer2"), ("overview/", "overview"), ("layer1/", "layer1"), ("layer2/", "layer2"))
        for suffix, view in cases:
            status, headers, content = self.request("GET", self.server.layers_path + suffix, auth)
            self.assertEqual(status, 200)
            self.assertIn(f"<h1>{view}</h1>", content)
            self.assertIn(f'href="{self.server.dashboard_path}"', content)
            self.assertNotIn(self.server.session_key, content)
            self.assertEqual(headers.get_all("Content-Security-Policy"), [policy()])
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["X-Frame-Options"], "DENY")
            self.assertIsNone(headers.get("Set-Cookie"))
        self.assertEqual(self.renderer_calls, [(view, self.server.dashboard_path) for _, view in cases])

    def test_head_refresh_and_model_error_are_read_only(self):
        auth = self.unlock()
        self.model_file.write_text("Refreshed fixture", encoding="utf-8")
        status, headers, content = self.request("GET", self.server.layers_path, auth)
        self.assertEqual(status, 200)
        self.assertIn("Refreshed fixture", content)
        status, head, body = self.request("HEAD", self.server.layers_path, auth)
        self.assertEqual((status, body), (200, ""))
        self.assertEqual(head["Content-Length"], headers["Content-Length"])
        self.assertEqual(head.get_all("Content-Security-Policy"), [policy()])
        self.assertEqual(self.model_file.read_text(encoding="utf-8"), "Refreshed fixture")

        self.model_file.unlink()
        status, headers, content = self.request("GET", self.server.layers_path, auth)
        self.assertEqual((status, content), (503, "Local layer evidence is unavailable."))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn(str(self.root), content)


    def test_browser_launch_keeps_key_out_of_console(self):
        evidence = self.root / "fixture.json"
        evidence.write_text(json.dumps(dashboard_model()), encoding="utf-8")
        console_out, console_err = StringIO(), StringIO()
        with patch("layer2_hq.load_hq", return_value=self.hq), patch.object(
            self.hq.webbrowser, "open", return_value=False
        ) as browser, redirect_stdout(console_out), redirect_stderr(console_err):
            with self.assertRaises(SystemExit) as exit_context:
                main(["--hq-source", str(SOURCE), "--evidence", str(evidence)])
        self.assertEqual(exit_context.exception.code, 1)
        browser.assert_called_once()
        launch = urlsplit(browser.call_args[0][0])
        self.assertEqual(launch.hostname, "127.0.0.1")
        self.assertRegex(launch.fragment, r"^[A-Za-z0-9_-]{43}$")
        self.assertFalse(launch.fragment in console_out.getvalue() + console_err.getvalue())

    def test_headless_cli_bootstraps_real_renderer_with_local_json(self):
        from layer2_dashboard import RUNTIME_FIELDS, RUNTIME_ROUTE, csp

        evidence = self.root / "fixture.json"
        evidence.write_text(json.dumps(dashboard_model()), encoding="utf-8")
        latest = self.root / "dashboard-snapshot.json"
        latest.write_text(json.dumps(runtime_data(datetime.now(timezone.utc))), encoding="utf-8")
        script = Path(__file__).resolve().parents[1] / "scripts" / "layer2_hq.py"
        arguments = [sys.executable, "-E", "-S", "-B", str(script), "--hq-source", str(SOURCE),
                     "--evidence", str(evidence), "--layer1-snapshot", str(latest), "--print-launch-url"]
        child = subprocess.Popen(arguments, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 encoding="utf-8")
        lines = Queue()

        def first_lines():
            lines.put(child.stdout.readline())
            lines.put(child.stdout.readline())

        reader = Thread(target=first_lines, daemon=True)
        reader.start()
        try:
            listening = lines.get(timeout=10)
            launch = urlsplit(lines.get(timeout=10).strip())
            self.assertTrue(listening.startswith("CommandOS HQ is listening at "))
            self.assertEqual((launch.hostname, launch.path), ("127.0.0.1", "/unlock"))
            self.assertRegex(launch.fragment, r"^[A-Za-z0-9_-]{43}$")
            self.assertFalse(launch.fragment in listening)

            def request(method, path, headers=None, body=None):
                connection = HTTPConnection(launch.hostname, launch.port, timeout=4)
                try:
                    connection.request(method, path, headers=headers or {}, body=body)
                    response = connection.getresponse()
                    return response.status, response.headers, response.read().decode("utf-8")
                finally:
                    connection.close()

            status, headers, _ = request("POST", "/session", {
                "Origin": f"http://127.0.0.1:{launch.port}", "Content-Type": "text/plain",
            }, launch.fragment.encode("ascii"))
            self.assertEqual(status, 204)
            auth = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
            owner = headers["Location"]
            path = owner + "layers/layer1/"
            snapshot_path = owner + RUNTIME_ROUTE
            status, _, public = request("GET", path)
            self.assertEqual(status, 303)
            self.assertNotIn("Owner-local Layer 1 snapshot", public)
            status, headers, content = request("GET", path, auth)
            self.assertEqual(status, 200)
            self.assertEqual(headers.get_all("Content-Security-Policy"), [csp(refresh_runtime=True)])
            self.assertIn('data-initial="layer1"', content)
            self.assertIn("Synthetic CLI evidence", content)
            self.assertIn("60 of 60 controls", content)
            self.assertIn('<td data-runtime-field="queue">0</td>', content)
            self.assertIn(f'data-runtime-snapshot="{snapshot_path}"', content)
            self.assertFalse(launch.fragment in content)
            self.assertFalse(auth["Cookie"].split("=", 1)[1] in content)

            for denied in ({}, {"Cookie": "CommandOSHQ=" + "q" * 43},
                           {**auth, "Host": "example.invalid"},
                           {**auth, "Origin": "http://example.invalid"},
                           {**auth, "Sec-Fetch-Site": "same-site"}):
                status, headers, body = request("GET", snapshot_path, denied)
                self.assertEqual(status, 403)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertNotIn("Fresh", body)
            self.assertEqual(request("GET", snapshot_path + "?revision=anything", auth)[0], 404)
            self.assertEqual(request("POST", snapshot_path, auth, b"{}")[0], 405)

            same_origin = {**auth, "Sec-Fetch-Site": "same-origin"}
            status, headers, body = request("GET", snapshot_path, same_origin)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
            self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
            self.assertEqual(headers["Content-Security-Policy"], "default-src 'none'; frame-ancestors 'none'")
            self.assertIsNone(headers.get("Access-Control-Allow-Origin"))
            self.assertTrue(all(secret not in body for secret in ("private-field", "private-receipt", "private-name")))
            snapshot = json.loads(body)
            self.assertEqual(set(snapshot), {key for key, _ in RUNTIME_FIELDS})
            self.assertEqual((snapshot["state"], snapshot["queue"]), ("Fresh", 0))
            status, headers, body = request("HEAD", snapshot_path, same_origin)
            self.assertEqual((status, body), (200, ""))
            self.assertEqual(headers["Cache-Control"], "no-store")

            data = runtime_data(datetime.now(timezone.utc))
            data["queue_depth"] = 7
            latest.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(json.loads(request("GET", snapshot_path, same_origin)[2])["queue"], 7)
            latest.write_text(json.dumps(runtime_data(datetime.now(timezone.utc) - timedelta(minutes=16))),
                              encoding="utf-8")
            stale = json.loads(request("GET", snapshot_path, same_origin)[2])
            self.assertEqual(stale["state"], "Stale")
            self.assertIsNone(stale["queue"])
            self.assertIsNone(stale["revision"])

            model = dashboard_model()
            model["evidence_date"] = "Changed synthetic CLI evidence"
            evidence.write_text(json.dumps(model), encoding="utf-8")
            latest.unlink()
            missing = json.loads(request("GET", snapshot_path, same_origin)[2])
            self.assertEqual(missing["state"], "Unavailable")
            self.assertIsNone(missing["as_of"])
            status, _, content = request("GET", path, auth)
            self.assertEqual(status, 200)
            self.assertIn("Changed synthetic CLI evidence", content)
            self.assertIn('<td data-runtime-field="state">Unavailable</td>', content)
        finally:
            if child.poll() is None:
                child.terminate()
            reader.join(timeout=5)
            child.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
