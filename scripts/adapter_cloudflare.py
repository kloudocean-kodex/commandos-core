"""Cloudflare read plus a reversible KV rehearsal. Zones and DNS are never written."""
import json
import re
import time
from uuid import uuid4
import urllib.error
import urllib.request

from adapter_credentials import blocked, config_dir, credential, read_owner_file

API = "https://api.cloudflare.com/client/v4"
IDENTIFIER = re.compile(r"[a-f0-9]{32}")
NAMESPACE_PAGE_SIZE = 100
RECONCILIATION_PAGES = 2
REQUEST_TIMEOUT = 5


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
    account_id = read_owner_file(config_dir() / "cloudflare-account-id")
    if account_id == "DENIED" or (account_id and not _identifier(account_id)):
        return blocked("cloudflare account ID file permissions or format")
    return rehearse(token, urllib_transport, int(time.time()), account_id=account_id)


def _identifier(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def _success(status, payload):
    return status == 200 and isinstance(payload, dict) and payload.get("success") is True and not payload.get("errors")


def _result(status, payload):
    return payload.get("result") if _success(status, payload) else None


def _not_found(status, payload):
    return (status == 404 and isinstance(payload, dict) and payload.get("success") is False
            and isinstance(payload.get("errors"), list) and bool(payload["errors"]))


def _has_more(payload, page, page_size, rows):
    info = payload.get("result_info") or {}
    if isinstance(info, dict):
        total_pages = info.get("total_pages")
        total_count = info.get("total_count")
        observed_size = info.get("per_page")
        if type(observed_size) is int and 1 <= observed_size <= page_size:
            page_size = observed_size
        if type(total_pages) is int and type(total_count) is int:
            return total_pages > page or total_count > page * page_size
        if type(total_pages) is int:
            return total_pages > page
        if type(total_count) is int:
            return total_count > page * page_size
    return len(rows) >= page_size


def _find_namespace(call, path, title):
    matches = set()
    for page in range(1, RECONCILIATION_PAGES + 1):
        status, payload = call("GET", f"{path}?page={page}&per_page={NAMESPACE_PAGE_SIZE}")
        rows = _result(status, payload)
        if not isinstance(rows, list):
            return None
        for row in rows:
            if not isinstance(row, dict):
                return None
            if row.get("title") == title:
                if not _identifier(row.get("id")):
                    return None
                matches.add(row["id"])
        if not _has_more(payload, page, NAMESPACE_PAGE_SIZE, rows):
            return next(iter(matches)) if len(matches) == 1 else None
    return None


def _delete_namespace(call, path):
    delete_status, deleted = call("DELETE", path)
    status, observed = call("GET", path)
    acknowledged = _success(delete_status, deleted) or _not_found(delete_status, deleted)
    return _not_found(status, observed), acknowledged


def rehearse(token, transport, stamp, *, account_id=None):
    calls = []
    outcome = {"status": "failed", "cleanup": "not-created", "leftover_id": None, "kv_deleted": False,
               "zone_writes": 0, "dns_writes": 0, "calls": calls}

    def call(method, path, body=None):
        calls.append(method + " " + path)
        try:
            return transport(method, path, body, token)
        except (OSError, RuntimeError):
            return None, None

    if type(stamp) is not int or stamp < 0:
        return {**outcome, "reason": "invalid rehearsal stamp"}
    if account_id is None:
        status, payload = call("GET", "/accounts")
        accounts = _result(status, payload)
        if (not isinstance(accounts, list) or len(accounts) != 1 or
                not isinstance(accounts[0], dict) or _has_more(payload, 1, 20, accounts)):
            return {**outcome, "reason": "cloudflare account scope is not uniquely verified"}
        page_info = payload.get("result_info") or {}
        if not isinstance(page_info, dict) or page_info.get("total_count", 1) != 1:
            return {**outcome, "reason": "cloudflare account scope is not uniquely verified"}
        account_id = accounts[0].get("id")
    if not _identifier(account_id):
        return {**outcome, "reason": "cloudflare account ID is invalid"}

    account = _result(*call("GET", f"/accounts/{account_id}"))
    if not isinstance(account, dict) or account.get("id") != account_id:
        return {**outcome, "reason": "cloudflare account verification failed"}
    zones = _result(*call("GET", f"/zones?account.id={account_id}"))
    if not isinstance(zones, list) or any(
        not isinstance(zone, dict) or not isinstance(zone.get("account"), dict) or
        zone["account"].get("id") != account_id for zone in zones
    ):
        return {**outcome, "reason": "cloudflare scoped zone verification failed"}

    title = f"commandos-l1-04-test-{stamp}-{uuid4().hex}"
    namespaces = f"/accounts/{account_id}/storage/kv/namespaces"
    outcome["namespace_title"] = title
    created = _result(*call("POST", namespaces, {"title": title}))
    creation_confirmed = (isinstance(created, dict) and created.get("title") == title and
                          _identifier(created.get("id")))
    namespace = created["id"] if creation_confirmed else _find_namespace(call, namespaces, title)
    if namespace is None:
        return {**outcome, "reason": "kv namespace creation or cleanup could not be verified",
                "cleanup": "unverified"}

    base = f"{namespaces}/{namespace}"
    try:
        if not creation_confirmed:
            outcome["reason"] = "kv namespace creation acknowledgement unavailable"
        elif not _success(*call("PUT", base + "/values/l1-04", b"ok")):
            outcome["reason"] = "kv value write was not acknowledged"
        elif call("GET", base + "/values/l1-04") != (200, b"ok"):
            outcome["reason"] = "kv value readback mismatch"
        else:
            outcome.update(status="ok", accounts=1, zones=len(zones))
    finally:
        absent, acknowledged = _delete_namespace(call, base)
        outcome.update(cleanup="ok" if absent else "failed", kv_deleted=absent,
                       leftover_id=None if absent else namespace, delete_acknowledged=acknowledged)
        if not absent:
            outcome.update(status="failed", reason="kv namespace cleanup could not be verified")
        elif not acknowledged and outcome["status"] == "ok":
            outcome.update(status="failed", reason="kv namespace deletion acknowledgement unavailable")
    return outcome


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_RefuseRedirects())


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
        headers["Content-Type"] = "application/octet-stream"
    request = urllib.request.Request(API + path, data=data, method=method, headers=headers)
    try:
        with _OPENER.open(request, timeout=REQUEST_TIMEOUT) as response:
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
