"""Serve the existing HQ evidence renderer behind a Cloudflare Access tunnel."""

import argparse
import base64
import binascii
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from threading import Lock
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from layer2_dashboard import L1, RUNTIME_FIELDS, RUNTIME_ROUTE, csp, render_hq
from layer2_hq import _local_path, _runtime_snapshot
from private_task_broker import unique_fields


VIEWS = {"/": "overview", "/layer1/": "layer1", "/layer2/": "layer2"}
KEYSET_LIMIT = 64_000
EVIDENCE_LIMIT = 256_000
KEY_REFRESH = 300
RETRY_DELAY = 30
SEGMENT = re.compile(r"[A-Za-z0-9_-]+")


class RefuseRedirects(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_options):
        return None


def read_object(stream, limit):
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Evidence object is too large")
    payload = json.loads(data, object_pairs_hook=unique_fields)
    if not isinstance(payload, dict):
        raise ValueError("Expected an evidence object")
    return payload


def public_keys(url):
    request = Request(url, headers={"Accept": "application/json"})
    with build_opener(RefuseRedirects()).open(request, timeout=4) as stream:
        return read_object(stream, KEYSET_LIMIT)


def decode(part):
    if not SEGMENT.fullmatch(part):
        raise ValueError("Invalid token encoding")
    return base64.b64decode(part + "=" * (-len(part) % 4), altchars=b"-_", validate=True)


def token_object(part):
    value = json.loads(decode(part), object_pairs_hook=unique_fields)
    if not isinstance(value, dict):
        raise ValueError("Invalid token structure")
    return value


def parse_keys(document):
    raw = document["keys"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 32:
        raise ValueError("Invalid Access key set")
    keys = {}
    for item in raw:
        if not isinstance(item, dict) or item.get("kty") != "RSA" or item.get("alg", "RS256") != "RS256":
            continue
        if item.get("use", "sig") != "sig":
            continue
        kid = item.get("kid", "")
        if not isinstance(kid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", kid) or kid in keys:
            raise ValueError("Invalid Access key identity")
        modulus = int.from_bytes(decode(item["n"]), "big")
        exponent = int.from_bytes(decode(item["e"]), "big")
        if not 2048 <= modulus.bit_length() <= 4096 or exponent != 65537:
            raise ValueError("Unsupported Access signing key")
        keys[kid] = rsa.RSAPublicNumbers(exponent, modulus).public_key()
    if not keys:
        raise ValueError("No Access signing keys")
    return keys


class AccessTokens:
    def __init__(self, *, team, audience, owner_email, fetch=public_keys, clock=time.time, tick=time.monotonic):
        if (not isinstance(team, str) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", team)
                or not isinstance(audience, str) or not re.fullmatch(r"[0-9a-f]{64}", audience)
                or not isinstance(owner_email, str) or len(owner_email) > 254
                or not re.fullmatch(r"[^\s@]+@[^\s@]+", owner_email)):
            raise ValueError("Invalid owner Access settings")
        self.issuer = f"https://{team}.cloudflareaccess.com"
        self.audience = audience
        self.owner = owner_email.casefold()
        self.fetch = fetch
        self.clock = clock
        self.tick = tick
        self.keys = {}
        self.expires = 0
        self.retry_at = 0
        self.lock = Lock()

    def key(self, kid):
        with self.lock:
            now = self.tick()
            if (now >= self.expires or kid not in self.keys) and now >= self.retry_at:
                self.retry_at = now + RETRY_DELAY
                try:
                    self.keys = parse_keys(self.fetch(self.issuer + "/cdn-cgi/access/certs"))
                    self.expires = self.tick() + KEY_REFRESH
                except (OSError, KeyError, TypeError, ValueError, RecursionError):
                    pass
            return self.keys.get(kid) if self.tick() < self.expires else None

    def permits(self, token):
        if not isinstance(token, str) or len(token) > 16_384:
            return False
        try:
            encoded_header, encoded_claims, signature = token.split(".")
            header = token_object(encoded_header)
            if (header.get("alg") != "RS256" or "crit" in header
                    or any(k in header for k in ("jwk", "jku", "x5u"))
                    or not isinstance(header.get("kid"), str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", header["kid"])):
                return False
            claims = token_object(encoded_claims)
            email, audiences = claims.get("email"), claims.get("aud")
            now = self.clock()
            if (claims.get("iss") != self.issuer or claims.get("type") != "app"
                    or not isinstance(email, str) or email.casefold() != self.owner
                    or not isinstance(claims.get("sub"), str) or not claims["sub"]
                    or not isinstance(audiences, list) or self.audience not in audiences
                    or not all(isinstance(value, str) for value in audiences)
                    or any(type(claims.get(key)) is not int for key in ("exp", "iat", "nbf"))
                    or not claims["nbf"] <= now < claims["exp"]
                    or claims["iat"] > now):
                return False
            key = self.key(header["kid"])
            if key is None:
                return False
            key.verify(decode(signature), f"{encoded_header}.{encoded_claims}".encode("ascii"),
                       padding.PKCS1v15(), hashes.SHA256())
            return True
        except (InvalidSignature, TypeError, ValueError, UnicodeError, binascii.Error, RecursionError):
            return False


def origin_projection(evidence_path):
    with _local_path(evidence_path).open("rb") as source:
        model = read_object(source, EVIDENCE_LIMIT)
    layer = model["layer1"]
    layer["links"] = [entry for entry in layer["links"] if entry[1] != L1]
    layer["access"] = [["Current session", "Cloudflare Access", "Owner identity and audience checked at the origin."]]
    return model


def serve_origin(host, tokens, load_model, port=0, load_runtime=None):
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if not isinstance(host, str) or not re.fullmatch(fr"{label}(?:\.{label})+", host):
        raise ValueError("Expected an exact HTTPS hostname")
    if load_runtime is not None and not callable(load_runtime):
        raise ValueError("Expected a trusted runtime snapshot loader")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def send_document(self, status, body, media="text/plain; charset=utf-8", policy=None):
            content = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Content-Security-Policy", policy or csp())
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(content)

        def end_headers(self):
            self.send_header("Cache-Control", "private, no-store, max-age=0")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            super().end_headers()

        def do_GET(self):
            assertions = self.headers.get_all("Cf-Access-Jwt-Assertion", [])
            if (self.headers.get_all("Host", []) != [host]
                    or len(assertions) != 1 or not tokens.permits(assertions[0])):
                return self.send_document(HTTPStatus.FORBIDDEN, "Access denied.")
            parsed = urlsplit(self.path)
            route = self.path.partition("?")[0]
            snapshot_path = "/" + RUNTIME_ROUTE
            snapshot_request = load_runtime is not None and parsed.path == snapshot_path
            initial = VIEWS.get(parsed.path)
            if (parsed.scheme or parsed.netloc or parsed.fragment or parsed.path != route
                    or (initial is None and not snapshot_request)
                    or self.requestline.split()[1] != self.path):
                return self.send_document(HTTPStatus.NOT_FOUND, "Address not found.")
            if snapshot_request:
                origin = self.headers.get_all("Origin", [])
                fetch_site = self.headers.get_all("Sec-Fetch-Site", [])
                if (origin not in ([], [f"https://{host}"])
                        or fetch_site not in ([], ["none"], ["same-origin"])):
                    return self.send_document(HTTPStatus.FORBIDDEN, "Access denied.")
                try:
                    snapshot = load_runtime()
                    projection = {key: snapshot[key] for key, _ in RUNTIME_FIELDS}
                    payload = json.dumps(projection, allow_nan=False)
                except (OSError, KeyError, TypeError, ValueError, RecursionError):
                    return self.send_document(HTTPStatus.SERVICE_UNAVAILABLE, "Snapshot unavailable.")
                return self.send_document(
                    HTTPStatus.OK, payload, "application/json; charset=utf-8",
                    "default-src 'none'; frame-ancestors 'none'",
                )
            try:
                options = {"initial": initial}
                if load_runtime is not None:
                    options.update(runtime_snapshot=load_runtime(), runtime_endpoint="/" + RUNTIME_ROUTE)
                body = render_hq(load_model(), **options)
            except (OSError, KeyError, TypeError, ValueError, RecursionError):
                return self.send_document(HTTPStatus.SERVICE_UNAVAILABLE, "Evidence unavailable.")
            return self.send_document(
                HTTPStatus.OK, body, "text/html; charset=utf-8",
                csp(refresh_runtime=load_runtime is not None),
            )

        do_HEAD = do_GET

        def do_POST(self):
            return self.send_document(HTTPStatus.METHOD_NOT_ALLOWED, "This dashboard is read-only.")

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Locally controlled deployment settings")
    args = parser.parse_args()
    with _local_path(args.config).open("rb") as source:
        cfg = read_object(source, 10_000)
    if set(cfg) != {"host", "team", "audience", "owner_email", "evidence", "snapshot", "port"}:
        parser.error("Expected the exact deployment-settings fields")
    if type(cfg["port"]) is not int or not 1 <= cfg["port"] <= 65535:
        parser.error("Expected a specific loopback service port")
    try:
        tokens = AccessTokens(team=cfg["team"], audience=cfg["audience"], owner_email=cfg["owner_email"])
        evidence, snapshot = _local_path(cfg["evidence"]), _local_path(cfg["snapshot"])
        load_runtime = lambda: _runtime_snapshot(snapshot)
        render_hq(origin_projection(evidence), runtime_snapshot=load_runtime(),
                  runtime_endpoint="/" + RUNTIME_ROUTE)
        with serve_origin(cfg["host"], tokens, lambda: origin_projection(evidence), cfg["port"],
                          load_runtime=load_runtime) as server:
            server.serve_forever()
    except (OSError, ValueError, TypeError, KeyError):
        parser.exit(2, "Unable to start the configured HQ origin.\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
