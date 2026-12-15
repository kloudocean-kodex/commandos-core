"""Private TASK ENGINE state stored alongside the existing Nexus worker ledger.

execution_records are observations of private_tasks attempts. They are not a queue.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import re
from uuid import uuid4


SCHEMA = """
CREATE TABLE IF NOT EXISTS private_tasks (
    task_id TEXT PRIMARY KEY,
    tenant TEXT NOT NULL,
    employee TEXT NOT NULL,
    operation TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    deadline INTEGER NOT NULL,
    max_attempts INTEGER NOT NULL CHECK(max_attempts BETWEEN 1 AND 5),
    status TEXT NOT NULL CHECK(status IN ('queued','leased','completed','failed','blocked')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts BETWEEN 0 AND max_attempts),
    available_at INTEGER NOT NULL,
    lease_token TEXT,
    lease_started_at INTEGER,
    lease_until INTEGER,
    result_sha256 TEXT,
    completed_at INTEGER,
    UNIQUE(tenant, task_id),
    UNIQUE(tenant, idempotency_key)
);
CREATE TABLE IF NOT EXISTS private_task_dependencies (
    tenant TEXT NOT NULL,
    task_id TEXT NOT NULL,
    depends_on TEXT NOT NULL CHECK(task_id <> depends_on),
    PRIMARY KEY(tenant, task_id, depends_on),
    FOREIGN KEY(tenant, task_id) REFERENCES private_tasks(tenant, task_id),
    FOREIGN KEY(tenant, depends_on) REFERENCES private_tasks(tenant, task_id)
);
CREATE INDEX IF NOT EXISTS private_task_claims
    ON private_tasks(tenant, employee, status, available_at, deadline);
CREATE TABLE IF NOT EXISTS private_task_replay_guards (
    nonce_sha256 TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS private_task_attempts (
    tenant TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt INTEGER NOT NULL CHECK(attempt BETWEEN 1 AND 5),
    claimed_at INTEGER NOT NULL,
    observed_closed_at INTEGER,
    state TEXT NOT NULL CHECK(state IN ('leased','expired','retry_queued','failed','completed')),
    execution_provider TEXT,
    evidence_sha256 TEXT,
    PRIMARY KEY(tenant, task_id, attempt),
    FOREIGN KEY(tenant, task_id) REFERENCES private_tasks(tenant, task_id)
);
CREATE TABLE IF NOT EXISTS execution_records (
    exec_id TEXT PRIMARY KEY,
    tenant TEXT NOT NULL,
    task_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    attempt INTEGER NOT NULL CHECK(attempt BETWEEN 1 AND 5),
    status TEXT NOT NULL CHECK(status IN ('running','succeeded','failed')),
    started_at INTEGER NOT NULL,
    ended_at INTEGER,
    result TEXT,
    error_type TEXT,
    error_detail TEXT,
    UNIQUE(tenant, task_id, attempt),
    FOREIGN KEY(tenant, task_id) REFERENCES private_tasks(tenant, task_id)
);
CREATE INDEX IF NOT EXISTS execution_record_search
    ON execution_records(tenant, operation, status, started_at);
"""
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,100}")
EXEC_ID = re.compile(r"[0-9a-f]{32}")
DIGEST = re.compile(r"[0-9a-f]{64}")
LEASE_SECONDS = 900
# Leave room for the maximum lease extension and retry backoff in SQLite integers.
MAX_UTC_SECOND = (1 << 63) - 1 - LEASE_SECONDS


class TaskConflict(ValueError):
    """A colliding request, unexpected dependency, or stale lease."""


@dataclass(frozen=True)
class Lease:
    task_id: str
    tenant: str
    employee: str
    operation: str
    input_sha256: str
    token: str
    expires_at: int
    attempt: int
    idempotency_key: str | None = None


def initialize(db):
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    db.execute("PRAGMA busy_timeout=5000")


@contextmanager
def transaction(db):
    """Allow a broker to commit several ledger actions as one transaction."""
    db.execute("SAVEPOINT private_task_ledger")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK TO SAVEPOINT private_task_ledger")
        raise
    finally:
        db.execute("RELEASE SAVEPOINT private_task_ledger")


def checked(pattern, value):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError("Invalid task identifier or digest")
    return value


def check_utc_second(value):
    if type(value) is not int or not 0 <= value <= MAX_UTC_SECOND:
        raise ValueError("Use bounded nonnegative integer UTC seconds")


def lease_end(now, seconds):
    check_utc_second(now)
    if type(seconds) is not int or not 1 <= seconds <= LEASE_SECONDS:
        raise ValueError("Lease duration out of bounds")
    return now + seconds


def submit(db, *, tenant, employee, operation, idempotency_key, input_sha256,
           now, deadline, max_attempts=3, dependencies=(), reuse_deadline=False):
    for value in (tenant, employee, operation, idempotency_key):
        checked(IDENTIFIER, value)
    checked(DIGEST, input_sha256)
    check_utc_second(now)
    check_utc_second(deadline)
    if now >= deadline:
        raise ValueError("Task deadline must be in the future")
    if type(reuse_deadline) is not bool:
        raise ValueError("Invalid deadline reuse choice")
    if type(max_attempts) is not int or not 1 <= max_attempts <= 5:
        raise ValueError("Use at most five attempts per task")
    dependencies = tuple(sorted(set(checked(IDENTIFIER, value) for value in dependencies)))
    binding = (employee, operation, input_sha256, deadline, max_attempts)
    with transaction(db):
        inserted = db.execute(
            """INSERT INTO private_tasks
               (task_id, tenant, idempotency_key, employee, operation, input_sha256, deadline,
                max_attempts, status, available_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)
               ON CONFLICT(tenant, idempotency_key) DO NOTHING RETURNING task_id""",
            (uuid4().hex, tenant, idempotency_key, *binding, now),
        ).fetchone()
        if inserted:
            task_id = inserted[0]
            for dependency in dependencies:
                if not db.execute("SELECT 1 FROM private_tasks WHERE tenant=? AND task_id=?",
                                  (tenant, dependency)).fetchone():
                    raise TaskConflict("Dependency is unavailable in this tenant")
                db.execute("INSERT INTO private_task_dependencies VALUES (?, ?, ?)", (tenant, task_id, dependency))
            return task_id
        existing = db.execute(
            """SELECT task_id, employee, operation, input_sha256, deadline, max_attempts
               FROM private_tasks WHERE tenant=? AND idempotency_key=?""",
            (tenant, idempotency_key),
        ).fetchone()
        prior = tuple(row[0] for row in db.execute(
            """SELECT depends_on FROM private_task_dependencies WHERE tenant=? AND task_id=?
               ORDER BY depends_on""", (tenant, existing[0]),
        ))
        # The owner CLI derives the initial deadline from its invocation time.
        # Keep that deadline on replay alongside the other immutable bindings.
        if reuse_deadline:
            binding = (employee, operation, input_sha256, existing[4], max_attempts)
        if existing[1:] != binding or prior != dependencies:
            raise TaskConflict("Idempotency key already binds different task input")
        return existing[0]


def claim(db, *, tenant, employee, operation, now, lease_seconds=60, task_id=None, max_leased=None):
    for value in (tenant, employee, operation):
        checked(IDENTIFIER, value)
    expires = lease_end(now, lease_seconds)
    if task_id is not None:
        checked(IDENTIFIER, task_id)
    if max_leased is not None and (type(max_leased) is not int or not 1 <= max_leased <= 5):
        raise ValueError("Concurrency bound must be from 1 to 5")
    selector = (tenant, employee, operation, task_id, task_id)
    with transaction(db):
        # Sweep the whole claim scope, even when a caller requested one task.
        _recover(db, tenant, employee, now, operation)
        db.execute(
            """UPDATE private_tasks SET status='blocked'
               WHERE tenant=? AND employee=? AND operation=? AND (? IS NULL OR task_id=?)
                 AND status='queued' AND EXISTS (
                 SELECT 1 FROM private_task_dependencies d JOIN private_tasks p
                   ON p.tenant=d.tenant AND p.task_id=d.depends_on
                 WHERE d.tenant=private_tasks.tenant AND d.task_id=private_tasks.task_id
                   AND p.status IN ('failed','blocked')
               )""",
            selector,
        )
        if max_leased is not None:
            active = db.execute(
                """SELECT count(*) FROM private_tasks
                   WHERE tenant=? AND employee=? AND operation=? AND status='leased'""",
                (tenant, employee, operation),
            ).fetchone()[0]
            if active >= max_leased:
                return None
        item = db.execute(
            """UPDATE private_tasks SET status='leased', attempts=attempts+1,
                  lease_token=?, lease_started_at=?, lease_until=min(?, deadline)
               WHERE task_id=(
                 SELECT t.task_id FROM private_tasks t
                 WHERE t.tenant=? AND t.employee=? AND t.operation=? AND (? IS NULL OR t.task_id=?)
                   AND t.status='queued'
                   AND t.available_at<=? AND t.deadline>? AND t.attempts<t.max_attempts
                   AND NOT EXISTS (
                     SELECT 1 FROM private_task_dependencies d JOIN private_tasks p
                       ON p.tenant=d.tenant AND p.task_id=d.depends_on
                     WHERE d.tenant=t.tenant AND d.task_id=t.task_id AND p.status<>'completed'
                   )
                 ORDER BY t.available_at, t.deadline, t.task_id LIMIT 1
               )
               RETURNING task_id, tenant, employee, operation, input_sha256, lease_token, lease_until, attempts,
                         idempotency_key""",
            (uuid4().hex, now, expires, *selector, now, now),
        ).fetchone()
        if item is None:
            return None
        lease = Lease(*item)
        db.execute(
            """INSERT INTO private_task_attempts(tenant, task_id, attempt, claimed_at, state)
               VALUES (?, ?, ?, ?, 'leased')""",
            (lease.tenant, lease.task_id, lease.attempt, now),
        )
        return lease


def lease_binding(lease):
    return (lease.tenant, lease.employee, lease.operation, lease.task_id, lease.input_sha256,
            lease.token, lease.attempt)


def heartbeat(db, lease, now, lease_seconds=60):
    expires = lease_end(now, lease_seconds)
    with transaction(db):
        updated = db.execute(
            """UPDATE private_tasks SET lease_until=max(lease_until, min(deadline, ?))
               WHERE tenant=? AND employee=? AND operation=? AND task_id=? AND input_sha256=? AND lease_token=?
                 AND attempts=?
                 AND status='leased' AND lease_started_at<=? AND lease_until>?
               RETURNING lease_until""",
            (expires, *lease_binding(lease), now, now),
        ).fetchone()
        if updated:
            return updated[0]
        raise TaskConflict("Lease is no longer current")


def complete(db, lease, result_sha256, now, *, execution_provider=None, evidence_sha256=None):
    checked(DIGEST, result_sha256)
    check_utc_second(now)
    if execution_provider is not None:
        checked(IDENTIFIER, execution_provider)
    if evidence_sha256 is not None:
        checked(DIGEST, evidence_sha256)
    with transaction(db):
        updated = db.execute(
            """UPDATE private_tasks SET status='completed', result_sha256=?, completed_at=?, lease_until=NULL
               WHERE tenant=? AND employee=? AND operation=? AND task_id=? AND input_sha256=? AND lease_token=?
                 AND attempts=?
                 AND status='leased' AND lease_started_at<=? AND lease_until>?
                 AND NOT EXISTS (
                   SELECT 1 FROM execution_records e
                   WHERE e.tenant=private_tasks.tenant AND e.task_id=private_tasks.task_id
                     AND e.attempt=private_tasks.attempts AND e.status='running'
                 )""",
            (result_sha256, now, *lease_binding(lease), now, now),
        )
        if updated.rowcount == 1:
            db.execute(
                 """UPDATE private_task_attempts SET state='completed', observed_closed_at=?,
                        execution_provider=COALESCE(?, execution_provider), evidence_sha256=?
                   WHERE tenant=? AND task_id=? AND attempt=? AND state='leased'""",
                (now, execution_provider, evidence_sha256, lease.tenant, lease.task_id, lease.attempt),
            )
            return "completed"
        duplicate = db.execute(
            """SELECT result_sha256 FROM private_tasks
               WHERE tenant=? AND employee=? AND operation=? AND task_id=? AND input_sha256=? AND lease_token=?
                 AND attempts=?
                 AND status='completed' AND completed_at<=?""",
            (*lease_binding(lease), now),
        ).fetchone()
        if duplicate and duplicate[0] == result_sha256:
            return "already_completed"
        raise TaskConflict("Receipt conflicts or lease is no longer current")


def fail(db, lease, now, *, retry=False):
    check_utc_second(now)
    if type(retry) is not bool:
        raise ValueError("Explicit retry decision required")
    with transaction(db):
        updated = db.execute(
            """UPDATE private_tasks SET
                 status=CASE WHEN ? AND attempts<max_attempts AND ?+30*(1 << (attempts-1))<deadline
                        THEN 'queued' ELSE 'failed' END,
                 available_at=?+30*(1 << (attempts-1)), lease_token=NULL,
                 lease_started_at=NULL, lease_until=NULL
               WHERE tenant=? AND employee=? AND operation=? AND task_id=? AND input_sha256=? AND lease_token=?
                 AND attempts=?
                 AND status='leased' AND lease_started_at<=? AND lease_until>?
                 AND NOT EXISTS (
                   SELECT 1 FROM execution_records e
                   WHERE e.tenant=private_tasks.tenant AND e.task_id=private_tasks.task_id
                     AND e.attempt=private_tasks.attempts AND e.status='running'
                 )
               RETURNING status""",
            (retry, now, now, *lease_binding(lease), now, now),
        ).fetchone()
        if updated:
            db.execute(
                """UPDATE private_task_attempts SET state=?, observed_closed_at=?
                   WHERE tenant=? AND task_id=? AND attempt=? AND state='leased'""",
                ("retry_queued" if updated[0] == "queued" else "failed", now,
                 lease.tenant, lease.task_id, lease.attempt),
            )
            return updated[0]
        raise TaskConflict("Lease is no longer current")


def completed_receipt(db, *, tenant, employee, operation, task_id):
    return db.execute(
        """SELECT result_sha256, attempts, completed_at FROM private_tasks
           WHERE tenant=? AND employee=? AND operation=? AND task_id=? AND status='completed'""",
        (tenant, employee, operation, task_id),
    ).fetchone()


def attempt_history(db, *, tenant, employee, operation, task_id):
    """Read the scoped ledger observations without inventing provider runtime telemetry."""
    return db.execute(
        """SELECT a.attempt, a.claimed_at, a.observed_closed_at, a.state,
                  a.execution_provider, a.evidence_sha256
           FROM private_task_attempts a JOIN private_tasks t
             ON t.tenant=a.tenant AND t.task_id=a.task_id
           WHERE t.tenant=? AND t.employee=? AND t.operation=? AND t.task_id=?
           ORDER BY a.attempt""",
        (tenant, employee, operation, task_id),
    ).fetchall()


def reserve_replay_guard(db, nonce_sha256, expires_at):
    """Reserve a verified request in the caller's receipt transaction."""
    checked(DIGEST, nonce_sha256)
    check_utc_second(expires_at)
    result = db.execute(
        """INSERT INTO private_task_replay_guards VALUES (?, ?)
           ON CONFLICT(nonce_sha256) DO NOTHING""",
        (nonce_sha256, expires_at),
    )
    if result.rowcount != 1:
        raise TaskConflict("Signed request was already used")


def _execution_dict(row):
    keys = ("exec_id", "task_id", "operation", "attempt", "status", "started_at",
            "ended_at", "result", "error_type", "error_detail")
    return dict(zip(keys, row))


def _plain(value, limit=240):
    if not isinstance(value, str):
        raise ValueError("Execution text must be a string")
    cleaned = " ".join("".join(ch for ch in value if ch.isprintable() and ch not in "\r\n\t").split())
    if not cleaned or len(cleaned) > limit:
        raise ValueError("Execution text out of bounds")
    return cleaned


def queue_depth(db, *, tenant, employee):
    """Count queued and leased tasks. This is the only queue."""
    checked(IDENTIFIER, tenant)
    checked(IDENTIFIER, employee)
    return db.execute(
        """SELECT count(*) FROM private_tasks
           WHERE tenant=? AND employee=? AND status IN ('queued','leased')""",
        (tenant, employee),
    ).fetchone()[0]


def task_state(db, *, tenant, employee, operation, task_id):
    for value in (tenant, employee, operation, task_id):
        checked(IDENTIFIER, value)
    row = db.execute(
        """SELECT status FROM private_tasks WHERE tenant=? AND employee=? AND operation=? AND task_id=?""",
        (tenant, employee, operation, task_id),
    ).fetchone()
    return row[0] if row else None


def open_execution(db, lease, now, *, execution_provider=None):
    """Attach one running observation to the current leased attempt."""
    check_utc_second(now)
    if execution_provider is not None:
        checked(IDENTIFIER, execution_provider)
    with transaction(db):
        row = db.execute(
            """INSERT INTO execution_records
                 (exec_id, tenant, task_id, operation, attempt, status, started_at)
               SELECT ?, tenant, task_id, operation, attempts, 'running', ? FROM private_tasks
               WHERE tenant=? AND employee=? AND operation=? AND task_id=? AND input_sha256=?
                 AND lease_token=? AND attempts=? AND status='leased'
                 AND lease_started_at<=? AND lease_until>?
               ON CONFLICT(tenant, task_id, attempt) DO NOTHING RETURNING exec_id""",
            (uuid4().hex, now, *lease_binding(lease), now, now),
        ).fetchone()
        if not row:
            raise TaskConflict("Lease is no longer current or already has an execution")
        if execution_provider is not None:
            bound = db.execute(
                """UPDATE private_task_attempts SET execution_provider=?
                   WHERE tenant=? AND task_id=? AND attempt=? AND state='leased'""",
                (execution_provider, lease.tenant, lease.task_id, lease.attempt),
            )
            if bound.rowcount != 1:
                raise TaskConflict("Execution attempt is unavailable")
        return row[0]


def close_execution(db, lease, exec_id, now, *, status, result=None, result_sha256=None,
                    error_type=None, error_detail=None, retry=False):
    """Close the execution and transition the canonical leased task atomically."""
    checked(EXEC_ID, exec_id)
    check_utc_second(now)
    if status not in ("succeeded", "failed") or type(retry) is not bool:
        raise ValueError("Terminal execution status required")
    if status == "succeeded":
        if error_type is not None or error_detail is not None or retry:
            raise ValueError("Successful execution cannot store an error or retry")
        checked(DIGEST, result_sha256)
        if result != f"outputs/{exec_id}.json":
            raise ValueError("Result path must match the execution")
    else:
        if result is not None or result_sha256 is not None:
            raise ValueError("Failed execution stores the error, not a result path")
        error_type = checked(IDENTIFIER, error_type)
        error_detail = _plain(error_detail)
    with transaction(db):
        updated = db.execute(
            """UPDATE execution_records
               SET status=?, ended_at=?, result=?, error_type=?, error_detail=?
               WHERE exec_id=? AND tenant=? AND task_id=? AND attempt=? AND operation=?
                 AND status='running' AND started_at<=?
                 AND EXISTS (
                   SELECT 1 FROM private_tasks
                   WHERE tenant=? AND employee=? AND operation=? AND task_id=? AND input_sha256=?
                     AND lease_token=? AND attempts=? AND status='leased'
                     AND lease_started_at<=? AND lease_until>?
                 )""",
            (status, now, result, error_type, error_detail, exec_id, lease.tenant,
             lease.task_id, lease.attempt, lease.operation, now, *lease_binding(lease), now, now),
        )
        if updated.rowcount != 1:
            raise TaskConflict("Execution is no longer running")
        if status == "succeeded":
            return complete(db, lease, result_sha256, now)
        return fail(db, lease, now, retry=retry)


def get_execution(db, *, tenant, exec_id):
    checked(IDENTIFIER, tenant)
    checked(EXEC_ID, exec_id)
    row = db.execute(
        """SELECT exec_id, task_id, operation, attempt, status, started_at, ended_at,
                  result, error_type, error_detail
           FROM execution_records WHERE tenant=? AND exec_id=?""",
        (tenant, exec_id),
    ).fetchone()
    return None if row is None else _execution_dict(row)


def execution_history(db, *, tenant, employee, operation, task_id):
    for value in (tenant, employee, operation, task_id):
        checked(IDENTIFIER, value)
    rows = db.execute(
        """SELECT e.exec_id, e.task_id, e.operation, e.attempt, e.status, e.started_at,
                  e.ended_at, e.result, e.error_type, e.error_detail
           FROM execution_records e
           JOIN private_tasks t ON t.tenant=e.tenant AND t.task_id=e.task_id
           WHERE t.tenant=? AND t.employee=? AND t.operation=? AND t.task_id=?
           ORDER BY e.attempt""",
        (tenant, employee, operation, task_id),
    ).fetchall()
    return [_execution_dict(row) for row in rows]


def search_executions(db, *, tenant, employee, operation=None, status=None, error_type=None, limit=20):
    checked(IDENTIFIER, tenant)
    checked(IDENTIFIER, employee)
    if operation is not None:
        checked(IDENTIFIER, operation)
    if status is not None and status not in ("running", "succeeded", "failed"):
        raise ValueError("Unknown execution status")
    if error_type is not None:
        checked(IDENTIFIER, error_type)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Search limit out of bounds")
    rows = db.execute(
        """SELECT e.exec_id, e.task_id, e.operation, e.attempt, e.status, e.started_at,
                  e.ended_at, e.result, e.error_type, e.error_detail
           FROM execution_records e
           JOIN private_tasks t ON t.tenant=e.tenant AND t.task_id=e.task_id
           WHERE t.tenant=? AND t.employee=?
             AND (? IS NULL OR e.operation=?)
             AND (? IS NULL OR e.status=?)
             AND (? IS NULL OR e.error_type=?)
           ORDER BY e.started_at, e.attempt
           LIMIT ?""",
        (tenant, employee, operation, operation, status, status, error_type, error_type, limit),
    ).fetchall()
    return [_execution_dict(row) for row in rows]


def _recover(db, tenant, employee, now, operation=None):
    scope = (tenant, employee, operation, operation)
    db.execute(
        """UPDATE private_task_attempts SET state='expired', observed_closed_at=?
           WHERE state='leased' AND (tenant, task_id, attempt) IN (
             SELECT tenant, task_id, attempts FROM private_tasks
             WHERE tenant=? AND employee=? AND (? IS NULL OR operation=?)
               AND status='leased' AND lease_until<=?
           )""",
        (now, *scope, now),
    )
    db.execute(
        """UPDATE private_tasks SET status=CASE
                 WHEN deadline<=? OR attempts>=max_attempts
                   OR lease_until+30*(1 << (attempts-1))>=deadline THEN 'failed' ELSE 'queued' END,
               available_at=lease_until+30*(1 << (attempts-1)), lease_token=NULL,
               lease_started_at=NULL, lease_until=NULL
           WHERE tenant=? AND employee=? AND (? IS NULL OR operation=?)
             AND status='leased' AND lease_until<=?""",
        (now, *scope, now),
    )
    db.execute(
        """UPDATE private_tasks SET status='failed'
           WHERE tenant=? AND employee=? AND (? IS NULL OR operation=?)
             AND status='queued' AND deadline<=?""",
        (*scope, now),
    )
    # Match the expired attempt rather than whichever lease the task now holds.
    return db.execute(
        """UPDATE execution_records AS e
           SET status='failed', ended_at=max(e.started_at, ?), error_type='LeaseExpired',
               error_detail='Lease expired before a terminal receipt'
           WHERE e.status='running' AND EXISTS (
             SELECT 1 FROM private_tasks t
             JOIN private_task_attempts a ON a.tenant=t.tenant AND a.task_id=t.task_id
             WHERE t.tenant=? AND t.employee=? AND (? IS NULL OR t.operation=?)
               AND t.tenant=e.tenant AND t.task_id=e.task_id AND a.attempt=e.attempt
               AND a.state='expired' AND a.observed_closed_at<=?
           )""",
        (now, *scope, now),
    ).rowcount


def recover_expired_executions(db, *, tenant, employee, now):
    """Recover expired queue tasks and their execution observations together."""
    checked(IDENTIFIER, tenant)
    checked(IDENTIFIER, employee)
    check_utc_second(now)
    with transaction(db):
        return _recover(db, tenant, employee, now)
