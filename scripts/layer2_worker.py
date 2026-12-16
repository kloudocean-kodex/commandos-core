"""Opt-in local Layer 2 adapter and read model over the existing named task runner."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

import adapter_dispatch
import nexus_heartbeat
import private_task_ledger

from layer2_sources import SourceUnavailable, open_private_file
from layer2_whatsapp import resolve_attachment


NAME = "adapter_layer2"
OPERATION = "layer2.ingest"
WORKER = "layer2-local"
MAX_RECEIPT_BYTES = 8000


class ReconciliationError(ValueError):
    """The member did not match the independently recorded denominator."""


def describe():
    return {"name": NAME, "network": False, "default_enabled": False}


def receipt_payload(receipt):
    return {
        "state": "ready", "manifest_sha256": receipt["manifest_sha256"],
        "receipt_sha256": receipt["receipt_sha256"], "record_count": receipt["record_count"],
    }


@dataclass(frozen=True)
class BoundAdapter:
    worker: object
    principal: str
    pin: object

    def describe(self):
        return describe()

    def run(self, params):
        expected = {"snapshot": self.pin.snapshot, "manifest": self.pin.manifest_sha256}
        if params != expected:
            raise SourceUnavailable()
        return self.worker.ingest(self.principal, self.pin)


class LocalLayer2:
    def __init__(self, *, catalog, ledger, resolver, output_directory, parsers=None):
        self.catalog = catalog
        self.ledger = ledger
        self.resolver = resolver
        self.output_directory = Path(output_directory)
        if parsers is None:
            from layer2_chatgpt import iter_conversations
            from layer2_whatsapp import iter_transcript

            parsers = {"chatgpt": iter_conversations, "whatsapp": iter_transcript}
        self.parsers = parsers

    def run_ingest(self, principal, tenant, snapshot, *, now, deadline, clock=nexus_heartbeat.utc_now):
        pin = self.resolver.resolve(principal, tenant, snapshot)
        expected = {"snapshot": pin.snapshot, "manifest": pin.manifest_sha256}
        adapter = BoundAdapter(self, principal, pin)
        return nexus_heartbeat.run_named(
            self.ledger, tenant=tenant, employee=WORKER, operation=OPERATION,
            idempotency_key=self.task_key(pin), params=expected, now=now, deadline=deadline,
            invoke=lambda values: adapter_dispatch.run({NAME: adapter}, NAME, values),
            output_dir=self.output_directory, clock=clock,
        )

    @staticmethod
    def task_key(pin):
        return "layer2." + pin.manifest_sha256

    def records(self, principal, pin):
        with self.resolver.open_member(principal, pin, include_archive=True) as (stream, archive):
            yield from self.reconcile(principal, pin, stream, archive)

    def reconcile(self, principal, pin, stream, archive):
        count = 0
        attachment_cache = {}
        remaining = self.resolver.max_member_bytes - pin.member_bytes
        for record in self.parsers[pin.format](stream):
            self.resolver.require(principal, pin.tenant, "ingest", pin.snapshot)
            count += 1
            if count > pin.expected_records:
                raise ReconciliationError("Record count differs from the member manifest")
            disposition = record["details"].get("disposition")
            if pin.format == "chatgpt" and disposition == "malformed":
                raise ReconciliationError("Malformed conversation frame prevents sealing the member")
            if (pin.format == "chatgpt" and disposition != "parsed") or (
                pin.format == "whatsapp" and record["details"].get("kind") == "unmatched"
            ):
                record = {**record, "body": ""}
            if pin.format == "whatsapp" and record["details"].get("attachments"):
                attachments = []
                for marker in record["details"]["attachments"]:
                    if marker["state"] == "omitted":
                        attachments.append(marker)
                        continue
                    name = marker["name"]
                    if name not in attachment_cache:
                        evidence = resolve_attachment(
                            archive, marker, tenant_id=pin.tenant, max_attachment_bytes=remaining,
                            max_members=self.resolver.max_members,
                        ) if remaining else {**marker, "state": "limit_exceeded"}
                        if evidence["state"] == "verified":
                            remaining -= evidence["bytes"]
                        attachment_cache[name] = evidence
                    attachments.append(attachment_cache[name])
                record = {**record, "details": {**record["details"], "attachments": attachments}}
            yield record
        if count != pin.expected_records:
            raise ReconciliationError("Record count differs from the member manifest")

    def ingest(self, principal, pin):
        def check_grant(_phase):
            if self.resolver.resolve(principal, pin.tenant, pin.snapshot) != pin:
                raise SourceUnavailable()

        check_grant("start")
        existing = self.catalog.receipt(pin.tenant, pin.source, pin.version)
        if existing is not None:
            if existing["manifest_sha256"] != pin.manifest_sha256:
                raise ReconciliationError("Version is already sealed to a different manifest")
            return receipt_payload(existing)
        result = self.catalog.ingest(
            pin.tenant, pin.source, pin.version, pin.manifest_sha256,
            self.records(principal, pin), fault=check_grant,
        )
        check_grant("finish")
        return receipt_payload(result)

    def completed_job(self, pin):
        row = self.ledger.execute(
            "SELECT task_id FROM private_tasks WHERE tenant=? AND employee=? AND operation=? AND idempotency_key=?",
            (pin.tenant, WORKER, OPERATION, self.task_key(pin)),
        ).fetchone()
        if row is None:
            return None
        scope = {"tenant": pin.tenant, "employee": WORKER, "operation": OPERATION, "task_id": row[0]}
        binding = private_task_ledger.completed_receipt(self.ledger, **scope)
        if binding is None:
            return None
        history = private_task_ledger.execution_history(self.ledger, **scope)
        if not history or history[-1]["status"] != "succeeded" or history[-1]["attempt"] != binding[1]:
            return None
        execution = history[-1]
        exec_id = execution["exec_id"]
        if (not private_task_ledger.EXEC_ID.fullmatch(exec_id)
                or execution["result"] != f"outputs/{exec_id}.json"):
            return None
        try:
            with open_private_file(self.output_directory, exec_id + ".json", MAX_RECEIPT_BYTES) as stream:
                raw = stream.read(MAX_RECEIPT_BYTES + 1)
        except (OSError, SourceUnavailable):
            return None
        if len(raw) > MAX_RECEIPT_BYTES or hashlib.sha256(raw).hexdigest() != binding[0]:
            return None
        sealed = self.catalog.receipt(pin.tenant, pin.source, pin.version)
        if sealed is None or sealed["manifest_sha256"] != pin.manifest_sha256:
            return None
        expected = json.dumps(receipt_payload(sealed), sort_keys=True, allow_nan=False) + "\n"
        return sealed if raw == expected.encode() else None

    def completed(self, principal, tenant, operation, snapshot=None):
        if snapshot is not None:
            pin = self.resolver.resolve(principal, tenant, snapshot, operation=operation)
            receipt = self.completed_job(pin)
            if self.resolver.resolve(principal, tenant, snapshot, operation=operation) != pin:
                raise SourceUnavailable()
            return {(pin.source, pin.version): receipt} if receipt is not None else {}
        self.resolver.require(principal, tenant, operation)
        visible = {}
        for (registered_tenant, snapshot), pin in self.resolver.members.items():
            if registered_tenant == tenant and (pin.tenant, pin.snapshot) == (tenant, snapshot):
                receipt = self.completed_job(pin)
                if receipt is not None:
                    visible[(pin.source, pin.version)] = receipt
        self.resolver.require(principal, tenant, operation)
        return visible

    def dashboard(self, principal, tenant, *, snapshot=None):
        visible = self.completed(principal, tenant, "status", snapshot)
        return {"visible_versions": len(visible),
                "visible_records": sum(receipt["record_count"] for receipt in visible.values())}

    def search(self, principal, tenant, phrase, limit=20, *, snapshot=None, view="source"):
        if view not in ("source", "canonical"):
            raise ValueError("Unknown retrieval view")
        visible = self.completed(principal, tenant, "retrieve", snapshot)
        query = self.catalog.search if view == "source" else self.catalog.search_canonical
        records = query(tenant, phrase, limit, versions=visible)
        current = self.completed(principal, tenant, "retrieve", snapshot)
        if current != visible:
            raise SourceUnavailable()
        return records

    def link_versions(self, principal, tenant, earlier_snapshot, later_snapshot, *, alignments, evidence_ref):
        earlier = self.resolver.resolve(principal, tenant, earlier_snapshot, operation="reconcile")
        later = self.resolver.resolve(principal, tenant, later_snapshot, operation="reconcile")
        if earlier.source != later.source or earlier.version == later.version:
            raise ReconciliationError("Review must reference distinct versions of one source")
        first_receipt, next_receipt = self.completed_job(earlier), self.completed_job(later)
        if first_receipt is None or next_receipt is None:
            raise ReconciliationError("Both versions need verified job receipts before review")
        if (self.resolver.resolve(principal, tenant, earlier_snapshot, operation="reconcile") != earlier
                or self.resolver.resolve(principal, tenant, later_snapshot, operation="reconcile") != later):
            raise SourceUnavailable()
        return self.catalog.link_versions(
            tenant, earlier.source, earlier.version, later.version,
            earlier_receipt_sha256=first_receipt["receipt_sha256"], later_receipt_sha256=next_receipt["receipt_sha256"],
            alignments=alignments, evidence_ref=evidence_ref,
        )
