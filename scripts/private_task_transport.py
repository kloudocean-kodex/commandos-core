#!/usr/bin/env python3
"""Verify one signed private task receipt from stdin without running a listener."""

import argparse
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

import private_task_broker as broker
import private_task_ledger as ledger


CALLER_SCOPE = ("issuer", "audience", "key_id", "provider", "tenant", "employee", "operation")
CALLER_FIELDS = {*CALLER_SCOPE, "version", "public_key", "expires_at"}
REQUEST_FIELDS = {*CALLER_SCOPE, *broker.SCOPE, "version", "evidence_sha256",
                  "issued_at", "expires_at", "nonce", "signature"}
DOMAIN = b"CommandOS private task receipt v1\n"
ED25519_SPKI = bytes.fromhex("302a300506032b6570032100")
NONCE = re.compile(r"[0-9a-f]{32}")
MAX_REQUEST_AGE = 300


def signed_bytes(request):
    data = {key: value for key, value in request.items() if key != "signature"}
    return DOMAIN + json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def decode_base64(text, size):
    if not isinstance(text, str) or len(text) != 4 * ((size + 2) // 3):
        raise ledger.TaskConflict("Invalid encoded key or signature")
    raw = base64.b64decode(text, validate=True)
    if len(raw) != size or base64.b64encode(raw).decode("ascii") != text:
        raise ledger.TaskConflict("Invalid encoded key or signature")
    return raw


def authorize(request, caller, handoff):
    if any(type(data["version"]) is not int or data["version"] != 1 for data in (caller, request)):
        raise ledger.TaskConflict("Unsupported receipt version")
    for key in CALLER_SCOPE:
        ledger.checked(ledger.IDENTIFIER, caller[key])
        if request[key] != caller[key]:
            raise ledger.TaskConflict("Signed request is outside the caller grant")
    if any(request[key] != handoff[key] for key in (*broker.SCOPE, "evidence_sha256")):
        raise ledger.TaskConflict("Signed request differs from owner-approved evidence")
    ledger.checked(NONCE, request["nonce"])
    ledger.check_utc_second(caller["expires_at"])
    ledger.check_utc_second(request["issued_at"])
    ledger.check_utc_second(request["expires_at"])


def require_fresh(request, caller, handoff):
    now = int(time.time())
    issued, expires = request["issued_at"], request["expires_at"]
    if (not issued <= now < expires <= min(caller["expires_at"], handoff["expires_at"])
            or expires - issued > MAX_REQUEST_AGE):
        raise ledger.TaskConflict("Signed request is stale or outside the owner grant window")


def verify_signature(request, caller):
    key = decode_base64(caller["public_key"], len(ED25519_SPKI) + 32)
    if not key.startswith(ED25519_SPKI) or not hmac.compare_digest(hashlib.sha256(key).hexdigest(), caller["key_id"]):
        raise ledger.TaskConflict("Caller public key does not match the grant")
    signature = decode_base64(request["signature"], 64)
    with tempfile.TemporaryDirectory(prefix="commandos-private-signature-") as name:
        folder = Path(name)
        (folder / "public.der").write_bytes(key)
        (folder / "signature").write_bytes(signature)
        (folder / "receipt").write_bytes(signed_bytes(request))
        checked = subprocess.run(
            ["/usr/bin/openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-keyform", "DER",
             "-inkey", "public.der", "-sigfile", "signature", "-in", "receipt"],
            cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
    if checked.returncode != 0:
        raise ledger.TaskConflict("Signed request verification failed")


def accept(database, caller_path, handoff_path, evidence_path, raw):
    request = broker.parse_metadata(raw, REQUEST_FIELDS)
    caller, _ = broker.read_metadata(caller_path, CALLER_FIELDS)
    handoff, result = broker.read_handoff(handoff_path, evidence_path)
    authorize(request, caller, handoff)
    require_fresh(request, caller, handoff)
    verify_signature(request, caller)
    nonce = hashlib.sha256((caller["key_id"] + "/" + request["nonce"]).encode("ascii")).hexdigest()
    with broker.connect_existing(database) as db, ledger.transaction(db):
        ledger.reserve_replay_guard(db, nonce, request["expires_at"])
        require_fresh(request, caller, handoff)
        receipt = broker.close_verified(db, handoff, result)
        require_fresh(request, caller, handoff)
        return receipt


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--caller-grant", type=Path, required=True)
    parser.add_argument("--grant", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    try:
        receipt = accept(args.database, args.caller_grant, args.grant, args.evidence,
                         sys.stdin.buffer.read(broker.METADATA_LIMIT + 1))
    except (OSError, sqlite3.Error, subprocess.TimeoutExpired, ValueError):
        print(json.dumps({"status": "rejected"}))
        return 1
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
