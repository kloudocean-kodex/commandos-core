"""Cloudflare read plus a reversible KV rehearsal. Zones and DNS are never written."""
import json
import re
import time
import urllib.error
import urllib.request

from adapter_credentials import blocked, credential

API = "https://api.cloudflare.com/client/v4"
ACCOUNT_ID = re.compile(r"[A-Za-z0-9]{32}")
NS_ID = re.compile(r"[A-Za-z0-9]{32}")


def describe():
    return {"name": "adapter_cloudflare", "kind": "cloudflare-kv", "network": True,
            "zone_writes": False, "dns_writes": False}


def run(params=None):
    mode = (params or {}).get("mode", "offline")
    if mode != "live":
        return {"status": "offline", "zone_writes": False, "dns_writes": False,
                "kv_rehearsal": "commandos-l1-04-test-<ts>"}
    token = credential("cloudflare.token", "CLOUDFLARE_API_TOKEN")
    if token == "DENIED":
        return blocked("cloudflare token file permissions")
    if not token:
        return blocked("cloudflare token file is missing")
    try:
        return rehearse(token, urllib_transport, int(time.time()))
    except (OSError, urllib.error.URLError):
        return {"status": "failed", "reason": "cloudflare kv rehearsal failed"}


def rehearse(token, transport, stamp):
    if type(stamp) is not int or stamp < 0:
        return {"status": "failed", "reason": "invalid rehearsal stamp"}
    title = "commandos-l1-04-test-" + str(stamp)
    calls = []

    def call(method, path, body=None, accept=None):
        if "dns" in path or path.startswith("/zones/") or (method != "GET" and path.startswith("/zones")):
            raise RuntimeError("zone or dns write refused")
        calls.append((method, path))
        status, payload = transport(method, path, body, token)
        if accept and status not in accept:
            raise RuntimeError("unexpected status")
        return status, payload

    try:
        _, accounts = call("GET", "/accounts", accept={200})
        _, zones = call("GET", "/zones", accept={200})
        result = accounts.get("result") if isinstance(accounts, dict) else None
        if not isinstance(result, list) or not result or not ACCOUNT_ID.fullmatch(str(result[0].get("id", ""))):
            return {"status": "failed", "reason": "cloudflare account list unavailable"}
        account = result[0]["id"]
        _, created = call("POST", f"/accounts/{account}/storage/kv/namespaces",
                          {"title": title}, accept={200})
        namespace = (created.get("result") or {}).get("id", "") if isinstance(created, dict) else ""
        if not NS_ID.fullmatch(str(namespace)):
            return {"status": "failed", "reason": "kv namespace was not created"}
        base = f"/accounts/{account}/storage/kv/namespaces/{namespace}"
        call("PUT", base + "/values/l1-04", b"ok", accept={200})
        _, stored = call("GET", base + "/values/l1-04", accept={200})
        if stored != b"ok":
            call("DELETE", base, accept={200, 404})
            return {"status": "failed", "reason": "kv value mismatch"}
        call("DELETE", base, accept={200})
        status, _ = call("GET", base, accept={404, 200})
    except RuntimeError:
        return {"status": "failed", "reason": "cloudflare kv rehearsal failed"}
    zone_rows = zones.get("result") if isinstance(zones, dict) else None
    return {"status": "ok", "accounts": len(result), "zones": len(zone_rows) if isinstance(zone_rows, list) else 0,
            "kv_deleted": status == 404, "zone_writes": 0, "dns_writes": 0,
            "calls": [method + " " + path for method, path in calls]}


def urllib_transport(method, path, body, token):
    if not path.startswith("/") or path.startswith("//"):
        raise RuntimeError("invalid path")
    data = None
    headers = {"Authorization": "Bearer " + token, "User-Agent": "CommandOS-Nexus/1b"}
    if isinstance(body, dict):
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    elif isinstance(body, bytes):
        data = body
    request = urllib.request.Request(API + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read(100000)
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read(100000)
        status = exc.code
    if path.endswith("/values/l1-04") and method == "GET":
        return status, raw
    try:
        payload = json.loads(raw.decode()) if raw else {}
    except (UnicodeError, json.JSONDecodeError):
        payload = {}
    return status, payload
