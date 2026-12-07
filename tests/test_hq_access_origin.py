import base64
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from test_layer2_dashboard import example
from layer2_dashboard import RUNTIME_FIELDS, RUNTIME_ROUTE, csp
from hq_access_origin import AccessTokens, origin_projection, serve_origin


HOST = "hq.example.test"
EMAIL = "owner@example.test"
AUDIENCE = "a" * 64
ISSUER = "https://owner-fixture.cloudflareaccess.com"
NOW = 2_000_000_000


def b64(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def segment(value):
    return b64(json.dumps(value, separators=(",", ":")).encode())


def number(value):
    return b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


class AccessHQTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.signer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pub = cls.signer.public_key().public_numbers()
        cls.jwk = {"kid": "first", "alg": "RS256", "kty": "RSA", "use": "sig",
                   "n": number(pub.n), "e": number(pub.e)}

    def setUp(self):
        self.elapsed = 1000
        self.key_calls = []
        self.available = True
        self.tokens = AccessTokens(team="owner-fixture", audience=AUDIENCE, owner_email=EMAIL,
                                   fetch=self.keys, clock=lambda: NOW, tick=lambda: self.elapsed)

    def keys(self, url):
        self.key_calls.append(url)
        if not self.available:
            raise OSError("Test key endpoint unavailable")
        return {"keys": [self.jwk]}

    def issue(self, claims=None, header=None, signer=None):
        fields = {"sub": "fixture", "exp": NOW + 60, "iat": NOW - 30, "nbf": NOW - 30,
                  "email": EMAIL, "iss": ISSUER, "aud": [AUDIENCE], "type": "app"}
        fields.update(claims or {})
        header = {"alg": "RS256", "kid": "first", **(header or {})}
        message = f"{segment(header)}.{segment(fields)}"
        signature = (signer or self.signer).sign(message.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{message}.{b64(signature)}"

    def test_checks_signed_identity_audience_and_dates(self):
        self.assertTrue(self.tokens.permits(self.issue()))
        self.assertTrue(self.tokens.permits(self.issue({"exp": NOW + 1, "nbf": NOW, "iat": NOW})))
        for change in ({"email": "other@example.test"}, {"iss": "https://other.invalid"}, {"type": "org"},
                       {"sub": ""}, {"exp": NOW}, {"nbf": NOW + 1}, {"iat": NOW + 1},
                       {"aud": ["b" * 64]}, {"aud": AUDIENCE}, {"exp": True}):
            with self.subTest(change=change):
                self.assertFalse(self.tokens.permits(self.issue(change)))
        self.assertFalse(self.tokens.permits(self.issue(signer=self.other)))
        self.assertFalse(self.tokens.permits(self.issue(header={"alg": "none"})))
        self.assertFalse(self.tokens.permits(self.issue(header={"jku": "https://fixture.invalid"})))
        self.assertFalse(self.tokens.permits("x" * 17_000))
        self.assertEqual(self.key_calls, [ISSUER + "/cdn-cgi/access/certs"])

    def test_unknown_keys_rate_limited_and_expired_cache_fails_closed(self):
        self.assertTrue(self.tokens.permits(self.issue()))
        self.assertFalse(self.tokens.permits(self.issue(header={"kid": "second"})))
        self.assertEqual(len(self.key_calls), 1)
        self.elapsed += 31
        self.available = False
        self.assertFalse(self.tokens.permits(self.issue(header={"kid": "second"})))
        self.assertTrue(self.tokens.permits(self.issue()))
        self.elapsed += 300
        self.assertFalse(self.tokens.permits(self.issue()))
        self.available = True
        self.elapsed += 31
        self.assertTrue(self.tokens.permits(self.issue()))

    def test_loopback_requires_valid_exact_host_and_token_and_omits_cache(self):
        loads = []
        runtime_loads = []
        runtime = {key: ("Fresh" if key == "state" else None) for key, _ in RUNTIME_FIELDS}
        runtime.update(as_of="2026-12-07T00:00:00Z", revision="a" * 40, queue=0,
                       timer="active", heartbeat_state="Fresh", heartbeat="2026-12-07T00:00:00Z",
                       inventory=3, provider_payload="must-not-leak")

        def view():
            loads.append(1)
            return example()

        def snapshot():
            runtime_loads.append(1)
            return runtime

        with serve_origin(HOST, self.tokens, view, load_runtime=snapshot) as server:
            self.assertEqual(server.server_address[0], "127.0.0.1")
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def request(method, path, host=HOST, token=None, duplicate=False,
                            origin=None, site=None):
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=2)) as client:
                        client.putrequest(method, path, skip_host=True)
                        client.putheader("Host", host)
                        if token:
                            client.putheader("Cf-Access-Jwt-Assertion", token)
                        if duplicate:
                            client.putheader("Cf-Access-Jwt-Assertion", token)
                        if origin is not None:
                            client.putheader("Origin", origin)
                        if site is not None:
                            client.putheader("Sec-Fetch-Site", site)
                        client.endheaders()
                        result = client.getresponse()
                        return result.status, result.headers, result.read()

                token = self.issue()
                for status, headers, body in (
                    request("GET", "/"), request("GET", "/", host="127.0.0.1", token=token),
                    request("GET", "/", token=token, duplicate=True), request("GET", "/", token="bogus"),
                ):
                    self.assertEqual((status, body), (403, b"Access denied."))
                    self.assertIn("no-store", headers["Cache-Control"])
                self.assertEqual(loads, [])
                self.assertEqual(runtime_loads, [])
                self.assertEqual(request("GET", "/" + RUNTIME_ROUTE)[0], 403)
                self.assertEqual(runtime_loads, [])
                for path, initial in (
                    ("/", "overview"), ("/?utm_source=chatgpt.com", "overview"),
                    ("/?utm_source=google", "overview"),
                    ("/layer1/?utm_source=google", "layer1"),
                    ("/layer2/?utm_source=chatgpt.com", "layer2"),
                ):
                    with self.subTest(path=path):
                        status, headers, body = request("GET", path, token=token)
                        self.assertEqual(status, 200)
                        self.assertIn(f'data-initial="{initial}"'.encode(), body)
                        self.assertIn("no-store", headers["Cache-Control"])
                status, _, body = request("GET", "/?utm_source=chatgpt.com")
                self.assertEqual((status, body), (403, b"Access denied."))
                status, _, body = request("GET", "/unknown/?utm_source=google", token=token)
                self.assertEqual((status, body), (404, b"Address not found."))
                status, _, body = request("GET", "/", host="other.example.test", token=token)
                self.assertEqual((status, body), (403, b"Access denied."))
                status, _, body = request("GET", "/", token=self.issue({"email": "other@example.test"}))
                self.assertEqual((status, body), (403, b"Access denied."))
                status, _, body = request("GET", "/", token=token)
                self.assertEqual(status, 200)
                self.assertIn(b'href="#layer1" data-tab="layer1"', body)
                self.assertIn(b'id="layer1"', body)
                self.assertIn(b'href="#layer2" data-tab="layer2"', body)
                self.assertIn(b'id="layer2"', body)
                self.assertEqual(request("POST", "/", token=token)[0], 405)
                status, headers, body = request("GET", "/layer2/", token=token)
                self.assertEqual(status, 200)
                self.assertEqual(body.count(b" data-control="), 60)
                self.assertIn("no-store", headers["Cache-Control"])
                self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
                self.assertEqual(len(headers.get_all("Content-Security-Policy")), 1)
                self.assertEqual(headers["Content-Security-Policy"], csp(refresh_runtime=True))
                self.assertNotIn("Access-Control-Allow-Origin", headers)
                self.assertNotIn(token.encode(), body)
                self.assertEqual(request("HEAD", "/layer1/", token=token)[2], b"")
                status, headers, body = request(
                    "GET", "/" + RUNTIME_ROUTE + "?utm_source=chatgpt.com", token=token,
                    origin="https://" + HOST, site="same-origin",
                )
                self.assertEqual(status, 200)
                self.assertEqual(set(json.loads(body)), {key for key, _ in RUNTIME_FIELDS})
                self.assertNotIn(b"provider_payload", body)
                self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
                self.assertIn("no-store", headers["Cache-Control"])
                self.assertEqual(headers["Content-Security-Policy"], "default-src 'none'; frame-ancestors 'none'")
                self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
                self.assertNotIn("Access-Control-Allow-Origin", headers)
                before = len(runtime_loads)
                for kwargs in (
                    {"origin": "https://other.example.test", "site": "same-origin"},
                    {"origin": "https://" + HOST, "site": "cross-site"},
                ):
                    status, _, _ = request("GET", "/" + RUNTIME_ROUTE, token=token, **kwargs)
                    self.assertEqual(status, 403)
                self.assertEqual(len(runtime_loads), before)
                status, headers, body = request("GET", "/", token=token)
                self.assertEqual(status, 200)
                self.assertIn(f'data-runtime-snapshot="/{RUNTIME_ROUTE}"'.encode(), body)
                self.assertIn(b"setInterval(refresh, 60000)", body)
                self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
            finally:
                server.shutdown()
                thread.join(5)

    def test_projection_removes_owner_local_link_and_marks_access_session(self):
        with tempfile.TemporaryDirectory() as temp:
            evidence = Path(temp) / "model.json"
            model = example()
            model["layer1"]["links"] = [("Windows local", "http://127.0.0.1:8765/")]
            evidence.write_text(json.dumps(model), encoding="utf-8")
            first = origin_projection(evidence)["layer1"]
            self.assertEqual(first["links"], [])
            self.assertEqual(first["access"], [[
                "Current session", "Cloudflare Access", "Owner identity and audience checked at the origin."
            ]])


if __name__ == "__main__":
    unittest.main()
