"""Owner-gated daily report outbox and natural heartbeat delivery."""

import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import stat
import time

import adapter_email
from adapter_email import PROVIDERS, normalize_recipient
from adapter_live import EMPLOYEE
from dashboard_snapshot import _commit, _read_private
from nexus_heartbeat import HEARTBEAT, NEXUS_EMPLOYEE, NEXUS_TENANT, _owner_path, slot_start
from private_task_broker import unique_fields
import private_task_ledger as ledger


IST = timezone(timedelta(hours=5, minutes=30))
REVISION = re.compile(r"[a-f0-9]{40}")
MESSAGE_ID = re.compile(r"[!-~]{1,200}")
TIMER_PROVIDER = re.compile(r"nexus-timer-heartbeat\.[a-f0-9]{32}")
CONFIG_FILENAME = "scheduled-report-mail.json"
CONFIG_FIELDS = {"revision", "enabled_at", "mailbox", "sender"}
REPORT_SUBJECT = "CommandOS Layer 1 operational report"
REPORT_FIELDS = {
    "status", "provider", "queue_analysis", "queue_depth", "report_date_ist", "revision",
    "generated_at", "observed_successful_slots", "inventory_sha256", "billing_sha256", "heartbeat_sha256",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduled_report_delivery (
    report_day TEXT PRIMARY KEY,
    report_id TEXT NOT NULL UNIQUE,
    report_sha256 TEXT NOT NULL,
    recipient_sha256 TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('ready','unknown','accepted','rejected','delivered')),
    created_at INTEGER NOT NULL,
    dispatch_at INTEGER,
    acceptance_at INTEGER,
    provider TEXT,
    provider_message_id TEXT,
    inbox_message_id TEXT,
    inbox_observed_at INTEGER
)
"""
PROVENANCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduled_report_provenance (
    report_day TEXT PRIMARY KEY REFERENCES scheduled_report_delivery(report_day),
    heartbeat_id TEXT NOT NULL UNIQUE,
    heartbeat_provider TEXT NOT NULL,
    trigger_timestamp_usec INTEGER NOT NULL,
    analysis_heartbeat_id TEXT NOT NULL,
    analysis_provider TEXT NOT NULL,
    report_sha256 TEXT NOT NULL,
    revision TEXT NOT NULL,
    sender_sha256 TEXT NOT NULL
)
"""


@dataclass(frozen=True)
class MailIntent:
    recipient: str
    body: str


@dataclass(frozen=True)
class DeliveryConfig:
    revision: str
    enabled_at: int
    mailbox: str
    sender: str


@dataclass(frozen=True)
class NaturalDelivery:
    heartbeat_id: str
    heartbeat_provider: str
    trigger_timestamp_usec: int
    analysis_heartbeat_id: str
    analysis_provider: str
    revision: str
    sender_sha256: str


@dataclass(frozen=True)
class DeliveryReceipt:
    report_day: str
    report_id: str
    report_sha256: str
    state: str
    dispatch_at: int | None
    acceptance_at: int | None
    provider: str | None
    provider_message_id: str | None
    inbox_message_id: str | None
    inbox_observed_at: int | None


def _durable_boundary(db):
    # Committing a nested savepoint would leave the send marker reversible.
    if db.in_transaction:
        raise ledger.TaskConflict("Use a dedicated connection with no open transaction")
    backed = any(name == "main" and path for _, name, path in db.execute("PRAGMA database_list"))
    synchronous = db.execute("PRAGMA main.synchronous").fetchone()[0]
    journal = db.execute("PRAGMA main.journal_mode").fetchone()[0]
    if not backed or synchronous < 2 or journal in {"off", "memory"}:
        raise ledger.TaskConflict("The delivery marker requires a durable SQLite file")


def initialize(db):
    """Create the additive opt-in tables without changing the core ledger schema."""
    _durable_boundary(db)
    with ledger.transaction(db):
        db.execute(SCHEMA)
        db.execute(PROVENANCE_SCHEMA)


def load_delivery_config(root, *, require_installed=True):
    """Read private, explicitly revision-pinned scheduler configuration."""
    root = Path(root)
    try:
        raw = _read_private(root / "config" / CONFIG_FILENAME, 1024)
    except FileNotFoundError:
        return None
    _owner_path(root / "config", stat.S_ISDIR)
    config = json.loads(raw, object_pairs_hook=unique_fields)
    if not isinstance(config, dict) or config.keys() != CONFIG_FIELDS:
        raise ValueError("Invalid scheduled report configuration")
    revision = ledger.checked(REVISION, config["revision"])
    enabled = config["enabled_at"]
    ledger.check_utc_second(enabled)
    mailbox = normalize_recipient(config["mailbox"])
    sender = normalize_recipient(config["sender"])
    if not mailbox or not sender or (require_installed and _commit(root) != revision):
        raise ValueError("Scheduled report configuration is not valid for this revision")
    return DeliveryConfig(revision, enabled, mailbox, sender)


def _target(recipient, owner_recipient):
    target = normalize_recipient(recipient)
    if target is None or target != normalize_recipient(owner_recipient):
        raise ledger.TaskConflict("A single currently approved owner recipient is required")
    return target


def _normalized_body_digest(body):
    if not isinstance(body, str) or len(body) > 9000:
        raise ValueError("Expected bounded report message text")
    return sha256(body.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _verified_report(db, report_id, report_bytes, now):
    ledger.checked(ledger.EXEC_ID, report_id)
    if not isinstance(report_bytes, bytes) or not 0 < len(report_bytes) <= 8000:
        raise ValueError("Expected the bounded original report receipt")
    report = json.loads(report_bytes.decode("utf-8"), object_pairs_hook=unique_fields)
    if (not isinstance(report, dict) or report.keys() != REPORT_FIELDS
            or report["status"] != "ok" or report["provider"] != "nexus-local"):
        raise ledger.TaskConflict("A successful daily analysis receipt is required")
    revision = ledger.checked(REVISION, report["revision"])
    generated = datetime.fromisoformat(report["generated_at"])
    if (generated.utcoffset() != timedelta(0)
            or generated.astimezone(IST).date().isoformat() != report["report_date_ist"]):
        raise ledger.TaskConflict("Report timestamp and IST date differ")
    depth = report["queue_depth"]
    slots = report["observed_successful_slots"]
    if (type(depth) is not int or depth < 0 or type(slots) is not int or not 0 < slots <= 288
            or report["queue_analysis"] != ("EMPTY" if depth == 0 else "PENDING")):
        raise ledger.TaskConflict("Report requires verified queue and heartbeat coverage")
    for name in ("inventory_sha256", "heartbeat_sha256", "billing_sha256"):
        if name != "billing_sha256" or report[name] is not None:
            ledger.checked(ledger.DIGEST, report[name])

    execution = ledger.get_execution(db, tenant=NEXUS_TENANT, exec_id=report_id)
    digest = sha256(report_bytes).hexdigest()
    if (execution is None or execution["operation"] != "adapter_ai" or execution["status"] != "succeeded"
            or execution["result"] != f"outputs/{report_id}.json"):
        raise ledger.TaskConflict("Daily analysis execution is unverified")
    task = execution["task_id"]
    receipt = ledger.completed_receipt(db, tenant=NEXUS_TENANT, employee=EMPLOYEE,
                                       operation="adapter_ai", task_id=task)
    key = db.execute("SELECT idempotency_key FROM private_tasks WHERE tenant=? AND task_id=?",
                     (NEXUS_TENANT, task)).fetchone()
    day = report["report_date_ist"]
    if (receipt is None or tuple(receipt) != (digest, execution["attempt"], execution["ended_at"])
            or key is None or key[0] != f"l1-report:{day}:{revision}"
            or not execution["started_at"] <= generated.timestamp() <= execution["ended_at"] <= now):
        raise ledger.TaskConflict("Daily analysis digest, date, or ledger binding differs")
    return day, digest


def _message(report_id, digest, body):
    return f"Report execution ID: {report_id}\nReport SHA-256: {digest}\n\n" + body.decode("utf-8")


def _receipt(db, day):
    row = db.execute("""SELECT report_day, report_id, report_sha256, state, dispatch_at, acceptance_at,
                                provider, provider_message_id, inbox_message_id, inbox_observed_at
                         FROM scheduled_report_delivery WHERE report_day=?""", (day,)).fetchone()
    if row is None:
        raise ledger.TaskConflict("No recorded delivery intent for this report day")
    return DeliveryReceipt(*row)


def prepare(db, *, report_id, report_bytes, recipient, owner_recipient, now):
    """Bind one completed daily analysis to one private delivery intent per IST day."""
    ledger.check_utc_second(now)
    _durable_boundary(db)
    target = _target(recipient, owner_recipient)
    target_sha = sha256(target.encode("utf-8")).hexdigest()
    with ledger.transaction(db):
        day, digest = _verified_report(db, report_id, report_bytes, now)
        body_sha = _normalized_body_digest(_message(report_id, digest, report_bytes))
        db.execute("""INSERT INTO scheduled_report_delivery
                      (report_day, report_id, report_sha256, recipient_sha256, body_sha256, state, created_at)
                      VALUES (?, ?, ?, ?, ?, 'ready', ?) ON CONFLICT(report_day) DO NOTHING""",
                   (day, report_id, digest, target_sha, body_sha, now))
        row = db.execute("""SELECT report_id, report_sha256, recipient_sha256, body_sha256
                            FROM scheduled_report_delivery WHERE report_day=?""", (day,)).fetchone()
        if tuple(row) != (report_id, digest, target_sha, body_sha):
            raise ledger.TaskConflict("This report day already has a different delivery intent")
        return _receipt(db, day)


def _adapter_observation(result, target):
    if (not isinstance(result, dict) or normalize_recipient(result.get("to")) != target
            or not isinstance(result.get("provider"), str) or result["provider"] not in PROVIDERS):
        return None
    message_id = result.get("message_id")
    if message_id is not None:
        message_id = ledger.checked(MESSAGE_ID, message_id)
    if (result.get("status") == "ok" and result.get("sent") is True
            and result.get("delivery_state") == "accepted_by_server"):
        return "accepted", result["provider"], message_id
    if (result.get("status") == "failed" and result.get("sent") is False
            and result.get("delivery_state") == "rejected_by_server"):
        return "rejected", result["provider"], message_id
    return None


def dispatch(db, *, report_id, report_bytes, recipient, owner_recipient, send, clock=lambda: int(time.time()),
             provenance=None):
    """Invoke an injected adapter at most once for this day's durable intent."""
    if not callable(send):
        raise TypeError("An explicitly supplied mail adapter is required")
    started = clock()
    receipt = prepare(db, report_id=report_id, report_bytes=report_bytes, recipient=recipient,
                      owner_recipient=owner_recipient, now=started)
    day = receipt.report_day
    with ledger.transaction(db):
        claimed = db.execute("""UPDATE scheduled_report_delivery SET state='unknown', dispatch_at=?
                                WHERE report_day=? AND state='ready'""", (started, day))
        if claimed.rowcount == 1 and provenance is not None:
            db.execute("""INSERT INTO scheduled_report_provenance
                          (report_day, heartbeat_id, heartbeat_provider, trigger_timestamp_usec,
                           analysis_heartbeat_id, analysis_provider, report_sha256, revision, sender_sha256)
                          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                       (day, provenance.heartbeat_id, provenance.heartbeat_provider,
                        provenance.trigger_timestamp_usec, provenance.analysis_heartbeat_id,
                        provenance.analysis_provider, receipt.report_sha256, provenance.revision,
                        provenance.sender_sha256))
    if claimed.rowcount != 1:
        return _receipt(db, day)
    target = _target(recipient, owner_recipient)
    intent = MailIntent(target, _message(report_id, receipt.report_sha256, report_bytes))
    try:
        result = _adapter_observation(send(intent), target)
    except Exception:
        # A transport failure cannot distinguish an unsent message from an accepted message.
        return _receipt(db, day)
    if result is not None:
        status, provider, message_id = result
        observed = clock()
        ledger.check_utc_second(observed)
        if observed < started:
            raise ledger.TaskConflict("Provider observation predates dispatch")
        with ledger.transaction(db):
            db.execute("""UPDATE scheduled_report_delivery
                          SET state=CASE WHEN state='delivered' THEN state ELSE ? END,
                              acceptance_at=?, provider=?, provider_message_id=?
                          WHERE report_day=? AND (state='unknown' OR (state='delivered' AND ?='accepted'))""",
                       (status, observed if status == "accepted" else None, provider, message_id, day, status))
    return _receipt(db, day)


def _provider(db, execution):
    return db.execute("""SELECT execution_provider FROM private_task_attempts
                         WHERE tenant=? AND task_id=? AND attempt=? AND state='completed'""",
                      (NEXUS_TENANT, execution["task_id"], execution["attempt"])).fetchone()


def _natural_heartbeat(db, output, heartbeat_id, provider, config, now):
    ledger.checked(TIMER_PROVIDER, provider)
    ledger.checked(ledger.EXEC_ID, heartbeat_id)
    execution = ledger.get_execution(db, tenant=NEXUS_TENANT, exec_id=heartbeat_id)
    if (execution is None or execution["operation"] != HEARTBEAT or execution["status"] != "succeeded"
            or execution["result"] != f"outputs/{heartbeat_id}.json"
            or not config.enabled_at <= execution["started_at"] <= execution["ended_at"] <= now
            or _provider(db, execution) != (provider,)):
        raise ledger.TaskConflict("Natural scheduled heartbeat is unverified")
    task = execution["task_id"]
    receipt = ledger.completed_receipt(db, tenant=NEXUS_TENANT, employee=NEXUS_EMPLOYEE,
                                       operation=HEARTBEAT, task_id=task)
    key = db.execute("SELECT idempotency_key FROM private_tasks WHERE tenant=? AND task_id=?",
                     (NEXUS_TENANT, task)).fetchone()
    raw = _read_private(Path(output) / f"{heartbeat_id}.json", 8000)
    slot = slot_start(execution["started_at"])
    if (receipt is None or tuple(receipt) != (sha256(raw).hexdigest(), execution["attempt"], execution["ended_at"])
            or key != (f"{HEARTBEAT}:{slot}",) or slot_start(execution["ended_at"]) != slot):
        raise ledger.TaskConflict("Natural scheduled heartbeat receipt differs")
    payload = json.loads(raw, object_pairs_hook=unique_fields)
    if (not isinstance(payload, dict) or payload.get("slot") != slot or not isinstance(payload.get("report"), dict)
            or payload["report"].get("revision") != config.revision):
        raise ledger.TaskConflict("Natural scheduled heartbeat revision differs")
    return execution


def _analysis_heartbeat_id(db, provider):
    rows = db.execute("""SELECT e.exec_id FROM execution_records e
                         JOIN private_task_attempts a ON (a.tenant,a.task_id,a.attempt)=(e.tenant,e.task_id,e.attempt)
                         WHERE e.tenant=? AND e.operation=? AND e.status='succeeded' AND a.execution_provider=?
                         LIMIT 2""", (NEXUS_TENANT, HEARTBEAT, provider)).fetchall()
    if len(rows) != 1:
        raise ledger.TaskConflict("Daily analysis lacks a unique natural heartbeat")
    return rows[0][0]


def send_scheduled_report(db, output, config, *, heartbeat_id, report_id, execution_provider, timer_trigger_usec,
                          clock=lambda: int(time.time())):
    """Send once through existing Zoho policy after recording exact natural provenance."""
    now = clock()
    heartbeat = _natural_heartbeat(db, output, heartbeat_id, execution_provider, config, now)
    if (type(timer_trigger_usec) is not int or timer_trigger_usec < 0
            or timer_trigger_usec // 1000000 > heartbeat["started_at"]
            or slot_start(timer_trigger_usec // 1000000) != slot_start(heartbeat["started_at"])):
        raise ledger.TaskConflict("Current timer trigger does not match the heartbeat")
    report_id = ledger.checked(ledger.EXEC_ID, report_id)
    raw = _read_private(Path(output) / f"{report_id}.json", 8000)
    day, _ = _verified_report(db, report_id, raw, now)
    if day != datetime.fromtimestamp(now, IST).date().isoformat() or not (
        slot_start(now) == slot_start(heartbeat["started_at"])
    ):
        raise ledger.TaskConflict("Scheduled report must use the current report day and heartbeat slot")
    analysis = ledger.get_execution(db, tenant=NEXUS_TENANT, exec_id=report_id)
    analysis_provider = _provider(db, analysis)
    if not analysis_provider or not isinstance(analysis_provider[0], str):
        raise ledger.TaskConflict("Daily analysis was not recorded by a natural timer")
    provider = ledger.checked(TIMER_PROVIDER, analysis_provider[0])
    analysis_id = _analysis_heartbeat_id(db, provider)
    origin = heartbeat if analysis_id == heartbeat_id else _natural_heartbeat(db, output, analysis_id, provider,
                                                                                config, now)
    if not origin["ended_at"] <= analysis["started_at"] <= analysis["ended_at"] <= now:
        raise ledger.TaskConflict("Daily analysis timing does not bind to its heartbeat")
    # Binding the analysed heartbeat SHA prevents using another run's inputs with this report.
    analysis_payload = json.loads(raw, object_pairs_hook=unique_fields)
    digest = db.execute("SELECT result_sha256 FROM private_tasks WHERE tenant=? AND task_id=?",
                        (NEXUS_TENANT, origin["task_id"])).fetchone()[0]
    if analysis_payload["revision"] != config.revision or analysis_payload["heartbeat_sha256"] != digest:
        raise ledger.TaskConflict("Daily analysis does not bind the approved heartbeat receipt")
    recipient = normalize_recipient(adapter_email.allow_list())
    if recipient is None:
        return {"state": "awaiting-owner-recipient"}
    initialize(db)

    def send(intent):
        return adapter_email.zoho_sender_action("live", "oauth-send", mailbox=config.mailbox, sender=config.sender,
                                               recipient=intent.recipient, body=intent.body)

    context = NaturalDelivery(heartbeat_id, execution_provider, timer_trigger_usec, analysis_id, provider,
                              config.revision, sha256(config.sender.encode("utf-8")).hexdigest())
    receipt = dispatch(db, report_id=report_id, report_bytes=raw, recipient=recipient, owner_recipient=recipient,
                       send=send, clock=clock, provenance=context)
    # The service journal retains only stable evidence references, never the message or identities.
    return {"state": receipt.state, "report_id": receipt.report_id, "report_sha256": receipt.report_sha256}


def reconcile_inbox(db, *, day, recipient, owner_recipient, body, message_id, now, natural_config=None):
    """Record an exact-body match supplied by a trusted read-only owner inbox integration."""
    ledger.check_utc_second(now)
    ledger.checked(MESSAGE_ID, message_id)
    _durable_boundary(db)
    target = _target(recipient, owner_recipient)
    target_sha = sha256(target.encode("utf-8")).hexdigest()
    body_sha = _normalized_body_digest(body)
    with ledger.transaction(db):
        if natural_config is not None:
            # Check the send and its provenance in the same transaction as the state change.
            context = db.execute("""SELECT p.revision, p.sender_sha256
                                    FROM scheduled_report_provenance AS p
                                    JOIN scheduled_report_delivery AS d
                                      ON d.report_day=p.report_day AND d.report_sha256=p.report_sha256
                                    WHERE p.report_day=?""", (day,)).fetchone()
            if context != (natural_config.revision, sha256(natural_config.sender.encode("utf-8")).hexdigest()):
                raise ledger.TaskConflict("Inbox message requires matching natural dispatch provenance")
        row = db.execute("""SELECT state, recipient_sha256, body_sha256, dispatch_at, inbox_message_id
                            FROM scheduled_report_delivery WHERE report_day=?""", (day,)).fetchone()
        if (row is None or row[0] not in ("unknown", "accepted", "delivered")
                or tuple(row[1:3]) != (target_sha, body_sha) or now < row[3]):
            raise ledger.TaskConflict("Inbox evidence does not match an attempted report")
        if row[0] == "delivered":
            if row[4] != message_id:
                raise ledger.TaskConflict("Another inbox message already matched this intent")
        else:
            db.execute("""UPDATE scheduled_report_delivery SET state='delivered',
                          inbox_message_id=?, inbox_observed_at=? WHERE report_day=?""",
                       (message_id, now, day))
        return _receipt(db, day)


def reconcile_inbox_export(db, *, day, message_bytes, config, now):
    """Reconcile the exact original RFC 822 bytes from the authorized owner inbox."""
    if not isinstance(message_bytes, bytes) or not 0 < len(message_bytes) <= 128 * 1024:
        raise ValueError("Bounded owner inbox message export required")
    if datetime.fromisoformat(day).date().isoformat() != day:
        raise ValueError("Expected an exact IST date")
    recipient = normalize_recipient(adapter_email.allow_list())
    if recipient is None:
        raise ledger.TaskConflict("Approved owner recipient is unavailable")
    message = BytesParser(policy=policy.default).parsebytes(message_bytes)
    for name, expected in (("From", config.sender), ("To", recipient)):
        headers = message.get_all(name, [])
        if len(headers) != 1 or len(headers[0].addresses) != 1 or (
            normalize_recipient(headers[0].addresses[0].addr_spec) != expected
        ):
            raise ledger.TaskConflict("Inbox message sender or recipient differs")
    # The RFC parser records a malformed Message-ID on the header, not the message.
    identifiers = message.get_all("Message-ID", [])
    if (message.get_all("Subject", []) != [REPORT_SUBJECT]
            or len(identifiers) != 1 or identifiers[0].defects):
        raise ledger.TaskConflict("Inbox message subject or ID differs")
    body = message.get_body(preferencelist=("plain",))
    if message.defects or body is None or body.defects:
        raise ledger.TaskConflict("Inbox message has no verified plain report body")
    return reconcile_inbox(db, day=day, recipient=recipient, owner_recipient=recipient,
                           body=body.get_content(), message_id=str(identifiers[0]), now=now, natural_config=config)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Reconcile an original report exported from the owner inbox.")
    parser.add_argument("--day", required=True, help="Report date in IST (YYYY-MM-DD)")
    parser.add_argument("--inbox-eml", type=Path, required=True, help="Owner-only exact original inbox export")
    args = parser.parse_args(argv)
    root = Path.home() / "commandos"
    try:
        config = load_delivery_config(root, require_installed=False)
        if config is None:
            raise ledger.TaskConflict("Scheduled report configuration is disabled")
        state = root / "state"
        database = state / "worker.sqlite3"
        _owner_path(state, stat.S_ISDIR)
        _owner_path(database, stat.S_ISREG)
        raw = _read_private(args.inbox_eml, 128 * 1024)
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=3)) as db:
            receipt = reconcile_inbox_export(db, day=args.day, message_bytes=raw, config=config, now=int(time.time()))
    except (OSError, ValueError, TypeError, LookupError, sqlite3.Error):
        parser.exit(1, "The owner inbox evidence could not be reconciled.\n")
    print(json.dumps({"state": receipt.state, "report_id": receipt.report_id, "report_sha256": receipt.report_sha256}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
