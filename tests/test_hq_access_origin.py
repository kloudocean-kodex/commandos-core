import base64
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from test_layer2_dashboard import example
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

        def view():
            loads.append(1)
            return example()

        with serve_origin(HOST, self.tokens, view) as server:
            self.assertEqual(server.server_address[0], "127.0.0.1")
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def request(method, path, host=HOST, token=None, duplicate=False):
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=2)) as client:
                        client.putrequest(method, path, skip_host=True)
                        client.putheader("Host", host)
                        if token:
                            client.putheader("Cf-Access-Jwt-Assertion", token)
                        if duplicate:
                            client.putheader("Cf-Access-Jwt-Assertion", token)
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
                self.assertEqual(request("GET", "/layer1/?extra=1", token=token)[0], 404)
                self.assertEqual(request("POST", "/", token=token)[0], 405)
                status, headers, body = request("GET", "/layer2/", token=token)
                self.assertEqual(status, 200)
                self.assertEqual(body.count(b" data-control="), 60)
                self.assertIn("no-store", headers["Cache-Control"])
                self.assertIn("connect-src 'none'", headers["Content-Security-Policy"])
                self.assertNotIn("Access-Control-Allow-Origin", headers)
                self.assertNotIn(token.encode(), body)
                self.assertEqual(request("HEAD", "/layer1/", token=token)[2], b"")
            finally:
                server.shutdown()
                thread.join(5)

    def test_projection_uses_only_owner_selected_metadata_and_marks_stale(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            evidence, snapshot = directory / "model.json", directory / "snapshot.json"
            model = example()
            model["layer1"]["links"] = [("Windows local", "http://127.0.0.1:8765/")]
            evidence.write_text(json.dumps(model), encoding="utf-8")
            snapshot.write_text(json.dumps({
                "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "installed_commit": "5" * 40, "queue_depth": 0,
                "provider_payload": "private-fields-do-not-propagate",
            }), encoding="utf-8")
            first = origin_projection(evidence, snapshot)["layer1"]
            self.assertEqual(first["links"], [])
            self.assertEqual(first["readiness"][1][-1], "0")
            self.assertNotIn("private-fields-do-not-propagate", json.dumps(first))
            snapshot.write_text('{"as_of":"2020-01-01T00:00:00Z","queue_depth":99}', encoding="utf-8")
            first = origin_projection(evidence, snapshot)["layer1"]
            self.assertEqual(first["readiness"][1][1:], ["Stale", "Unknown"])


if __name__ == "__main__":
    unittest.main()
