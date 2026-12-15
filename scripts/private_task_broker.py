#!/usr/bin/env python3
"""Record an owner-verified Grok handoff in the existing local task ledger."""

import argparse
from contextlib import closing
import hashlib
import hmac
import json
import os
from pathlib import Path
import sqlite3
import stat
import time

import private_task_ledger as ledger


SCOPE = ("provider", "native_ref", "tenant", "employee", "operation", "input_sha256")
GRANT_FIELDS = {*SCOPE, "expires_at", "evidence_sha256"}
EVIDENCE_FIELDS = {*SCOPE, "result_sha256"}
METADATA_LIMIT = 8192


def private(info, kind):
    if not kind(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ledger.TaskConflict("Owner-only broker files and database are required")
    if kind is stat.S_ISREG and info.st_nlink != 1:
        raise ledger.TaskConflict("Hard-linked broker files are not supported")


def unique_fields(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ledger.TaskConflict("Duplicate broker metadata field")
    return values


def parse_metadata(raw, expected_fields):
    if len(raw) > METADATA_LIMIT:
        raise ledger.TaskConflict("Broker metadata exceeds its size limit")
    data = json.loads(raw, object_pairs_hook=unique_fields)
    if not isinstance(data, dict) or data.keys() != expected_fields:
        raise ledger.TaskConflict("Broker metadata schema mismatch")
    return data


def read_metadata(path, expected_fields):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        private(os.fstat(stream.fileno()), stat.S_ISREG)
        raw = stream.read(METADATA_LIMIT + 1)
    return parse_metadata(raw, expected_fields), hashlib.sha256(raw).hexdigest()


def read_handoff(grant_path, evidence_path):
    grant, _ = read_metadata(grant_path, GRANT_FIELDS)
    evidence, fingerprint = read_metadata(evidence_path, EVIDENCE_FIELDS)
    ledger.checked(ledger.DIGEST, grant["evidence_sha256"])
    if not hmac.compare_digest(fingerprint, grant["evidence_sha256"]):
        raise ledger.TaskConflict("Evidence differs from the owner grant")
    if grant["provider"] != "grok-bot" or any(grant[key] != evidence[key] for key in SCOPE):
        raise ledger.TaskConflict("Native handoff is outside the owner grant")
    for key in ("native_ref", "tenant", "employee", "operation"):
        ledger.checked(ledger.IDENTIFIER, grant[key])
    ledger.checked(ledger.DIGEST, grant["input_sha256"])
    ledger.checked(ledger.DIGEST, evidence["result_sha256"])
    ledger.check_utc_second(grant["expires_at"])
    return grant, evidence["result_sha256"]


def connect_existing(database):
    private(database.parent.lstat(), stat.S_ISDIR)
    private(database.lstat(), stat.S_ISREG)
    db = sqlite3.connect(database.absolute().as_uri() + "?mode=rw", uri=True)
    try:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"task_results", "private_tasks", "private_task_dependencies"}.issubset(tables):
            raise ledger.TaskConflict("Existing Nexus worker and private task tables are required")
        db.execute("PRAGMA foreign_keys=ON")
    except BaseException:
        db.close()
        raise
    return closing(db)


def close_verified(db, grant, result):
    """Close previously verified evidence in an existing ledger transaction."""
    identity = {key: grant[key] for key in ("tenant", "employee", "operation")}
    native = hashlib.sha256((grant["provider"] + "/" + grant["native_ref"]).encode("ascii")).hexdigest()
    now = int(time.time())
    if now >= grant["expires_at"]:
        raise ledger.TaskConflict("Owner grant expired")

    task_id = ledger.submit(db, **identity, idempotency_key="native:" + native,
                            input_sha256=grant["input_sha256"], now=now, deadline=grant["expires_at"])
    receipt = ledger.completed_receipt(db, **identity, task_id=task_id)
    if receipt:
        # An identical result can appear in different evidence. A retry must
        # reconcile the exact native attempt, including its original byte pin.
        digest, attempt, completed_at = receipt
        history = ledger.attempt_history(db, **identity, task_id=task_id)
        observed_at = int(time.time())
        if observed_at >= grant["expires_at"]:
            raise ledger.TaskConflict("Owner grant expired")
        linked = any(
            number == attempt and state == "completed" and closed_at == completed_at
            and provider == grant["provider"] and evidence == grant["evidence_sha256"]
            for number, _, closed_at, state, provider, evidence in history
        )
        if not linked or observed_at < completed_at or not hmac.compare_digest(digest, result):
            raise ledger.TaskConflict("Native handoff receipt mismatch")
        return {"task_id": task_id, "status": "already_completed", "attempt": attempt}

    lease = ledger.claim(db, **identity, task_id=task_id, now=now)
    if lease is None:
        raise ledger.TaskConflict("Native task is currently unavailable")
    status = ledger.complete(db, lease, result, int(time.time()),
                             execution_provider=grant["provider"],
                             evidence_sha256=grant["evidence_sha256"])
    return {"task_id": task_id, "status": status, "attempt": lease.attempt}


def submit_verified(database, grant_path, evidence_path):
    grant, result = read_handoff(grant_path, evidence_path)
    with connect_existing(database) as db, ledger.transaction(db):
        return close_verified(db, grant, result)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--grant", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    try:
        receipt = submit_verified(args.database, args.grant, args.evidence)
    except (OSError, sqlite3.Error, ValueError) as exc:
        error = str(exc) if isinstance(exc, ledger.TaskConflict) else type(exc).__name__
        print(json.dumps({"status": "rejected", "reason": error}))
        return 1
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
