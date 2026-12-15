"""Isolated Layer 2 snapshot catalog, canonical receipts, and scoped lexical search."""

from contextlib import contextmanager
import hashlib
import json
import re
import sqlite3


SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS layer2_snapshots (
    id INTEGER PRIMARY KEY,
    tenant TEXT NOT NULL,
    source TEXT NOT NULL,
    version TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL,
    checkpoint TEXT NOT NULL,
    record_count INTEGER NOT NULL DEFAULT 0 CHECK (record_count >= 0),
    receipt_sha256 TEXT,
    UNIQUE (tenant, source, version),
    UNIQUE (id, receipt_sha256)
);
CREATE TABLE IF NOT EXISTS layer2_records (
    id INTEGER PRIMARY KEY,
    snapshot_id INTEGER NOT NULL REFERENCES layer2_snapshots (id),
    ordinal INTEGER NOT NULL CHECK (ordinal >= 1),
    locator TEXT NOT NULL,
    start_byte INTEGER NOT NULL CHECK (start_byte >= 0),
    end_byte INTEGER NOT NULL CHECK (end_byte >= start_byte),
    raw_sha256 TEXT NOT NULL,
    body TEXT NOT NULL,
    details TEXT NOT NULL,
    raw BLOB NOT NULL,
    UNIQUE (snapshot_id, ordinal),
    UNIQUE (snapshot_id, locator, start_byte, end_byte)
);
CREATE TABLE IF NOT EXISTS layer2_receipts (
    id INTEGER PRIMARY KEY,
    snapshot_id INTEGER NOT NULL UNIQUE,
    receipt_sha256 TEXT NOT NULL,
    FOREIGN KEY (snapshot_id, receipt_sha256) REFERENCES layer2_snapshots (id, receipt_sha256)
);
CREATE TABLE IF NOT EXISTS layer2_alignment_sets (
    id INTEGER PRIMARY KEY,
    earlier_snapshot INTEGER NOT NULL UNIQUE REFERENCES layer2_receipts (snapshot_id),
    later_snapshot INTEGER NOT NULL UNIQUE REFERENCES layer2_receipts (snapshot_id),
    earlier_receipt_sha256 TEXT NOT NULL,
    later_receipt_sha256 TEXT NOT NULL,
    evidence_ref TEXT NOT NULL,
    mapping_sha256 TEXT NOT NULL,
    CHECK (earlier_snapshot < later_snapshot),
    FOREIGN KEY (earlier_snapshot, earlier_receipt_sha256) REFERENCES layer2_snapshots (id, receipt_sha256),
    FOREIGN KEY (later_snapshot, later_receipt_sha256) REFERENCES layer2_snapshots (id, receipt_sha256)
);
CREATE TABLE IF NOT EXISTS layer2_alignments (
    mapping_id INTEGER NOT NULL REFERENCES layer2_alignment_sets (id),
    earlier_record INTEGER NOT NULL UNIQUE REFERENCES layer2_records (id),
    later_record INTEGER NOT NULL UNIQUE REFERENCES layer2_records (id),
    relation TEXT NOT NULL CHECK (relation IN ('same', 'edited')),
    PRIMARY KEY (mapping_id, earlier_record)
);
CREATE TABLE IF NOT EXISTS layer2_whatsapp_versions (
    tenant TEXT NOT NULL,
    account TEXT NOT NULL,
    sender_scope TEXT NOT NULL,
    message_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 1),
    payload_sha256 TEXT NOT NULL,
    raw_sha256 TEXT NOT NULL,
    raw BLOB NOT NULL,
    PRIMARY KEY (tenant, account, sender_scope, message_id, ordinal),
    UNIQUE (tenant, account, sender_scope, message_id, payload_sha256)
);
CREATE VIRTUAL TABLE IF NOT EXISTS layer2_search USING fts5(scope, body);
COMMIT;
"""

DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_OFFSET = (1 << 63) - 1
VERSION_FILTER = """(? IS NULL OR EXISTS (
    SELECT 1 FROM json_each(?) a
    WHERE json_extract(a.value, '$[0]')=s.source AND json_extract(a.value, '$[1]')=s.version
))"""
VISIBLE_SNAPSHOTS = f"""
    SELECT s.id, s.source, s.version, c.id AS receipt_order, c.receipt_sha256
    FROM layer2_snapshots s JOIN layer2_receipts c
        ON c.snapshot_id=s.id AND c.receipt_sha256=s.receipt_sha256
    WHERE s.tenant=? AND {VERSION_FILTER}
"""
VISIBLE_ALIGNMENT_SETS = """
    SELECT m.id, e.source, e.version, l.version, e.id, l.id, m.earlier_receipt_sha256,
           m.later_receipt_sha256, m.evidence_ref, m.mapping_sha256
    FROM layer2_alignment_sets m
    JOIN visible e ON e.id=m.earlier_snapshot AND e.receipt_sha256=m.earlier_receipt_sha256
    JOIN visible l ON l.id=m.later_snapshot AND l.receipt_sha256=m.later_receipt_sha256
    WHERE e.source=l.source
"""
CANONICAL_SEARCH = f"""
WITH RECURSIVE visible AS MATERIALIZED ({VISIBLE_SNAPSHOTS}),
links AS MATERIALIZED (
    SELECT p.id AS earlier, q.id AS later, a.relation
    FROM layer2_alignments a JOIN layer2_alignment_sets m ON m.id=a.mapping_id
    JOIN visible e ON e.id=m.earlier_snapshot AND e.receipt_sha256=m.earlier_receipt_sha256
    JOIN visible l ON l.id=m.later_snapshot AND l.receipt_sha256=m.later_receipt_sha256
    JOIN layer2_records p ON p.id=a.earlier_record AND p.snapshot_id=e.id
    JOIN layer2_records q ON q.id=a.later_record AND q.snapshot_id=l.id
    WHERE e.source=l.source AND p.ordinal=q.ordinal
),
matches AS MATERIALIZED (
    SELECT r.id, v.receipt_order, r.ordinal
    FROM layer2_search JOIN layer2_records r ON r.id=layer2_search.rowid
    JOIN visible v ON v.id=r.snapshot_id
    WHERE layer2_search MATCH ?
),
ancestors(record_id, ancestor, distance) AS (
    SELECT id, id, 0 FROM matches
    UNION ALL
    SELECT a.record_id, l.earlier, a.distance+1 FROM ancestors a JOIN links l ON l.later=a.ancestor
),
ranked AS (
    SELECT m.*, a.ancestor AS root, a.distance,
        ROW_NUMBER() OVER (PARTITION BY a.ancestor ORDER BY a.distance DESC) AS match_position
    FROM matches m JOIN ancestors a ON a.record_id=m.id
    WHERE NOT EXISTS (SELECT 1 FROM links l WHERE l.later=a.ancestor)
),
picked AS MATERIALIZED (
    SELECT id, root, receipt_order, ordinal FROM ranked WHERE match_position=1
    ORDER BY receipt_order DESC, ordinal LIMIT ?
),
provenance(root, record_id, depth, revision) AS (
    SELECT root, root, 0, 1 FROM picked
    UNION ALL
    SELECT p.root, l.later, p.depth+1, p.revision+(l.relation='edited')
    FROM provenance p JOIN links l ON l.earlier=p.record_id
)
SELECT k.id, c.record_id, c.revision, v.source, v.version, r.locator, r.start_byte, r.end_byte,
       r.raw_sha256, CASE WHEN c.record_id=k.id THEN r.body END,
       CASE WHEN c.record_id=k.id THEN r.details END
FROM picked k JOIN provenance c ON c.root=k.root
JOIN layer2_records r ON r.id=c.record_id JOIN visible v ON v.id=r.snapshot_id
ORDER BY k.receipt_order DESC, k.ordinal, c.depth
"""


class CatalogConflict(ValueError):
    """An existing binding or its stored evidence conflicts with the input."""


def _text(value, name, *, max_length=1024):
    if not isinstance(value, str) or not value or len(value) > max_length or "\0" in value:
        raise ValueError(f"Invalid {name}")
    return value


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _frame(hasher, value):
    hasher.update(_json(value).encode("ascii") + b"\n")


def _scope(tenant):
    return "tenant" + hashlib.sha256(tenant.encode("utf-8")).hexdigest()


def _key(tenant, source, version):
    return (_text(tenant, "tenant", max_length=256), _text(source, "source"), _text(version, "version"))


def _version_filter(versions):
    if versions is None:
        return None, None
    keys = set()
    for key in versions:
        if not isinstance(key, (tuple, list)) or len(key) != 2:
            raise ValueError("Invalid version filter")
        keys.add((_text(key[0], "source"), _text(key[1], "version")))
    return True, _json(sorted(keys))


def _hasher(key, manifest_sha256, checkpoint):
    digest = hashlib.sha256()
    _frame(digest, ("commandos-layer2-snapshot-v1", key, manifest_sha256, checkpoint))
    return digest


def _alignment_hasher(tenant, source, earlier_version, later_version, earlier_digest, later_digest, evidence_ref):
    digest = hashlib.sha256()
    _frame(digest, ("commandos-layer2-ordered-overlap-v1", tenant, source, earlier_version, later_version,
                    earlier_digest, later_digest, evidence_ref))
    return digest


def _search_query(tenant, phrase, limit):
    _text(tenant, "tenant", max_length=256)
    _text(phrase, "search phrase", max_length=256)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Invalid search limit")
    literal = phrase.replace('"', '""')
    return f'scope : "{_scope(tenant)}" AND body : "{literal}"'


def _record(locator, start, end, digest, body, details, raw):
    _text(locator, "record locator")
    if type(start) is not int or type(end) is not int or not 0 <= start <= end <= MAX_OFFSET:
        raise ValueError("Invalid record span")
    if not isinstance(raw, bytes) or end - start != len(raw):
        raise ValueError("Record span does not match its raw bytes")
    if digest != hashlib.sha256(raw).hexdigest():
        raise ValueError("Record SHA-256 does not match its raw bytes")
    if not isinstance(body, str) or "\0" in body:
        raise ValueError("Invalid record body")
    return locator, start, end, digest, body, details, raw


def _signal(fault, phase):
    if fault is not None:
        fault(phase)


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate fields in delivery evidence")
    return result


def _decode_message(raw, message_id):
    if not isinstance(raw, bytes) or not 1 <= len(raw) <= 3 * 1024 * 1024:
        raise ValueError("Invalid delivery evidence size")
    payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    if not isinstance(payload, dict) or payload.get("id") != message_id:
        raise ValueError("Delivery does not match the bound message ID")
    return payload


def _receipt(key, snapshot, duplicate):
    _, manifest, checkpoint, count, digest = snapshot
    return {
        "tenant": key[0], "source": key[1], "version": key[2], "manifest_sha256": manifest,
        "record_count": count, "receipt_sha256": digest, "checkpoint": json.loads(checkpoint),
        "state": "published", "duplicate": duplicate,
    }


@contextmanager
def _transaction(db, *, write=True):
    if db.in_transaction:
        raise ValueError("Catalog requires its own transaction boundary")
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


class Catalog:
    """Operate on a dedicated, trusted SQLite connection with no pending transaction."""

    def __init__(self, connection):
        if connection.in_transaction:
            raise ValueError("Catalog requires a dedicated connection")
        self.db = connection
        foreign_schema = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name NOT GLOB 'layer2_*' AND name NOT GLOB 'sqlite_*' LIMIT 1",
        ).fetchone()
        if foreign_schema is not None:
            raise ValueError("Use a separate Layer 2 catalog database")
        self.db.execute("PRAGMA foreign_keys=ON")
        if self.db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise ValueError("Catalog requires SQLite foreign keys")
        try:
            self.db.executescript(SCHEMA)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def _snapshot(self, key):
        return self.db.execute(
            "SELECT id, manifest_sha256, checkpoint, record_count, receipt_sha256 "
            "FROM layer2_snapshots WHERE tenant=? AND source=? AND version=?", key,
        ).fetchone()

    def _verify(self, key, snapshot):
        snapshot_id, manifest, checkpoint, count, stored_digest = snapshot
        hasher = _hasher(key, manifest, checkpoint)
        actual_count = 0
        # Staged records have no index yet. Once published, a receipt must
        # also bind each searchable row to its original tenant and text.
        rows = self.db.execute(
            "SELECT c.id IS NULL OR (f.scope IS ? AND f.body IS r.body), "
            "r.ordinal, r.locator, r.start_byte, r.end_byte, r.raw_sha256, r.body, r.details, r.raw "
            "FROM layer2_records r LEFT JOIN layer2_receipts c ON c.snapshot_id=r.snapshot_id "
            "LEFT JOIN layer2_search f ON f.rowid=r.id WHERE r.snapshot_id=? ORDER BY r.ordinal",
            (_scope(key[0]), snapshot_id),
        )
        for actual_count, row in enumerate(rows, 1):
            projection_matches, ordinal, *record = row
            if not projection_matches:
                raise CatalogConflict("Search projection does not match publish authority")
            try:
                if ordinal != actual_count:
                    raise ValueError("Missing or out-of-order record")
                _frame(hasher, (ordinal, *_record(*record)[:-1]))
            except (ValueError, TypeError) as exc:
                raise CatalogConflict("Stored record evidence changed") from exc
        if (actual_count, hasher.hexdigest()) != (count, stored_digest):
            raise CatalogConflict("Stored snapshot evidence changed")

    def _publish(self, key, fault):
        with _transaction(self.db):
            snapshot = self._snapshot(key)
            if snapshot is None:
                return None
            self._verify(key, snapshot)
            snapshot_id, _, _, _, digest = snapshot
            receipt = self.db.execute(
                "SELECT receipt_sha256 FROM layer2_receipts WHERE snapshot_id=?", (snapshot_id,),
            ).fetchone()
            duplicate = receipt is not None
            if duplicate and receipt[0] != digest:
                raise CatalogConflict("Canonical receipt does not match stored snapshot")
            if not duplicate:
                self.db.execute(
                    "INSERT INTO layer2_search (rowid, scope, body) "
                    "SELECT id, ?, body FROM layer2_records WHERE snapshot_id=?", (_scope(key[0]), snapshot_id),
                )
                self.db.execute(
                    "INSERT INTO layer2_receipts (snapshot_id, receipt_sha256) VALUES (?, ?)", (snapshot_id, digest),
                )
                _signal(fault, "before_publish_commit")
        if not duplicate:
            _signal(fault, "after_publish_commit")
        return _receipt(key, snapshot, duplicate)

    def ingest(self, tenant, source, version, manifest_sha256, records, *, checkpoint=None, fault=None):
        """Stage a streamed snapshot, then publish its verified receipt and search view."""
        key = _key(tenant, source, version)
        if not isinstance(manifest_sha256, str) or not DIGEST.fullmatch(manifest_sha256):
            raise ValueError("Invalid manifest SHA-256")
        checkpoint = _json(checkpoint)
        hasher = _hasher(key, manifest_sha256, checkpoint)
        with _transaction(self.db):
            previous = self._snapshot(key)
            if previous is not None and (manifest_sha256, checkpoint) != (previous[1], previous[2]):
                raise CatalogConflict("Snapshot identity already binds a different manifest or checkpoint")
            snapshot_id = previous[0] if previous is not None else self.db.execute(
                "INSERT INTO layer2_snapshots (tenant, source, version, manifest_sha256, checkpoint) "
                "VALUES (?, ?, ?, ?, ?) RETURNING id", (*key, manifest_sha256, checkpoint),
            ).fetchone()[0]
            count = 0
            for count, item in enumerate(records, 1):
                record = _record(
                    item["locator"], item["start"], item["end"], item["sha256"],
                    item["body"], _json(item["details"]), item["raw"],
                )
                _frame(hasher, (count, *record[:-1]))
                if previous is None:
                    try:
                        self.db.execute(
                            "INSERT INTO layer2_records "
                            "(snapshot_id, ordinal, locator, start_byte, end_byte, raw_sha256, body, details, raw) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (snapshot_id, count, *record),
                        )
                    except sqlite3.IntegrityError as exc:
                        raise CatalogConflict("Record occurrence conflicts with its snapshot") from exc
            binding = (count, hasher.hexdigest())
            if previous is None:
                self.db.execute(
                    "UPDATE layer2_snapshots SET record_count=?, receipt_sha256=? WHERE id=?",
                    (*binding, snapshot_id),
                )
                _signal(fault, "before_stage_commit")
            elif binding != (previous[3], previous[4]):
                raise CatalogConflict("Snapshot identity already binds different record evidence")
        if previous is None:
            _signal(fault, "after_stage_commit")
        return self._publish(key, fault)

    def recover(self, tenant, source, version, *, fault=None):
        """Revalidate a stored intent and finish publication without reopening source bytes."""
        return self._publish(_key(tenant, source, version), fault)

    def receipt(self, tenant, source, version):
        """Read and verify an existing canonical receipt without publishing a pending intent."""
        key = _key(tenant, source, version)
        with _transaction(self.db, write=False):
            snapshot = self.db.execute(
                "SELECT s.id, s.manifest_sha256, s.checkpoint, s.record_count, s.receipt_sha256 "
                "FROM layer2_snapshots s JOIN layer2_receipts c "
                "ON c.snapshot_id=s.id AND c.receipt_sha256=s.receipt_sha256 "
                "WHERE s.tenant=? AND s.source=? AND s.version=?", key,
            ).fetchone()
            if snapshot is None:
                return None
            self._verify(key, snapshot)
            return _receipt(key, snapshot, duplicate=True)

    def _sealed_alignment_snapshot(self, key, expected_digest):
        snapshot = self._snapshot(key)
        if snapshot is None or snapshot[4] != expected_digest:
            raise CatalogConflict("Alignment requires both exact sealed receipts")
        sealed = self.db.execute(
            "SELECT 1 FROM layer2_receipts WHERE snapshot_id=? AND receipt_sha256=?",
            (snapshot[0], expected_digest),
        ).fetchone()
        if sealed is None:
            raise CatalogConflict("Alignment requires both exact sealed receipts")
        self._verify(key, snapshot)
        return snapshot

    def link_versions(self, tenant, source, earlier_version, later_version, *, earlier_receipt_sha256,
                      later_receipt_sha256, alignments, evidence_ref):
        """Register a reviewed, exact-receipt-bound ordered prefix within one source stream.

        The trusted caller checks reconciliation grants and external execution receipts first.
        Each alignment is (earlier ordinal, later ordinal, 'same' or 'edited').
        """
        earlier = _key(tenant, source, earlier_version)
        later = _key(tenant, source, later_version)
        digests = (earlier_receipt_sha256, later_receipt_sha256)
        if any(not isinstance(digest, str) or not DIGEST.fullmatch(digest) for digest in digests):
            raise ValueError("Invalid alignment receipt digest")
        _text(evidence_ref, "review evidence reference", max_length=256)
        if evidence_ref != evidence_ref.strip() or any(ord(char) < 32 for char in evidence_ref):
            raise ValueError("Invalid review evidence reference")
        hasher = _alignment_hasher(tenant, source, earlier_version, later_version, *digests, evidence_ref)
        with _transaction(self.db):
            first, _, _, earlier_count, _ = self._sealed_alignment_snapshot(earlier, digests[0])
            second, _, _, later_count, _ = self._sealed_alignment_snapshot(later, digests[1])
            if first >= second or not 1 <= earlier_count <= later_count:
                raise CatalogConflict("Alignment requires earlier staged version and a complete nonempty prefix")
            rows = self.db.execute(
                "SELECT e.id, l.id, e.ordinal, l.ordinal, e.raw_sha256, l.raw_sha256 "
                "FROM layer2_records e JOIN layer2_records l ON l.ordinal=e.ordinal "
                "WHERE e.snapshot_id=? AND l.snapshot_id=? ORDER BY e.ordinal", (first, second),
            )
            records = []
            edited_count = 0
            try:
                for row, aligned in zip(rows, alignments, strict=True):
                    earlier_id, later_id, left, right, earlier_raw, later_raw = row
                    earlier_ordinal, later_ordinal, relation = aligned
                    expected = "same" if earlier_raw == later_raw else "edited"
                    if (type(earlier_ordinal) is not int or type(later_ordinal) is not int
                            or (earlier_ordinal, later_ordinal, relation) != (left, right, expected)):
                        raise ValueError("Alignment does not match the exact ordered prefix")
                    _frame(hasher, (left, right, relation))
                    records.append((earlier_id, later_id, relation))
                    edited_count += relation == "edited"
            except (TypeError, ValueError) as exc:
                raise CatalogConflict("Alignment does not match the exact ordered prefix") from exc
            if len(records) != earlier_count:
                raise CatalogConflict("Alignment does not cover every earlier occurrence")
            mapping = hasher.hexdigest()
            existing = self.db.execute(
                "SELECT id, earlier_snapshot, later_snapshot, mapping_sha256 FROM layer2_alignment_sets "
                "WHERE earlier_snapshot=? OR later_snapshot=?", (first, second),
            ).fetchall()
            if existing:
                if len(existing) != 1 or tuple(existing[0][1:]) != (first, second, mapping):
                    raise CatalogConflict("Alignment conflicts with an existing version lineage")
                stored = self.db.execute(
                    "SELECT earlier_record, later_record, relation FROM layer2_alignments "
                    "WHERE mapping_id=? ORDER BY earlier_record", (existing[0][0],),
                )
                if [tuple(row) for row in stored] != records:
                    raise CatalogConflict("Stored alignment evidence changed")
            else:
                mapping_id = self.db.execute(
                    "INSERT INTO layer2_alignment_sets "
                    "(earlier_snapshot, later_snapshot, earlier_receipt_sha256, later_receipt_sha256, "
                    "evidence_ref, mapping_sha256) VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
                    (first, second, *digests, evidence_ref, mapping),
                ).fetchone()[0]
                self.db.executemany(
                    "INSERT INTO layer2_alignments (mapping_id, earlier_record, later_record, relation) VALUES (?, ?, ?, ?)",
                    ((mapping_id, *record) for record in records),
                )
            return {"mapping_sha256": mapping, "linked_records": earlier_count,
                    "edited_records": edited_count, "duplicate": bool(existing)}

    def search(self, tenant, phrase, limit=20, *, versions=None):
        """Find a literal phrase in the requested tenant's published records."""
        query = _search_query(tenant, phrase, limit)
        rows = self.db.execute(
            "SELECT s.source, s.version, r.locator, r.start_byte, r.end_byte, r.raw_sha256, r.body, r.details "
            "FROM layer2_search JOIN layer2_records r ON r.id=layer2_search.rowid "
            "JOIN layer2_snapshots s ON s.id=r.snapshot_id "
            "JOIN layer2_receipts c ON c.snapshot_id=s.id AND c.receipt_sha256=s.receipt_sha256 "
            f"WHERE layer2_search MATCH ? AND s.tenant=? AND {VERSION_FILTER} "
            "ORDER BY c.id DESC, r.ordinal LIMIT ?", (query, tenant, *_version_filter(versions), limit),
        )
        return [{
            "source": source, "version": version, "locator": locator, "start": start, "end": end,
            "sha256": digest, "body": body, "details": json.loads(details),
        } for source, version, locator, start, end, digest, body, details in rows]

    def _verify_visible_alignments(self, tenant, filter_args):
        mappings = self.db.execute(
            f"WITH visible AS ({VISIBLE_SNAPSHOTS}) {VISIBLE_ALIGNMENT_SETS}", (tenant, *filter_args),
        )
        mapping_count = 0
        for mapping_count, row in enumerate(mappings, 1):
            mapping_id, source, prior, version, first, second, prior_digest, digest, evidence_ref, expected = row
            hasher = _alignment_hasher(tenant, source, prior, version, prior_digest, digest, evidence_ref)
            count = self.db.execute("SELECT record_count FROM layer2_snapshots WHERE id=?", (first,)).fetchone()[0]
            edges = self.db.execute(
                "SELECT e.ordinal, l.ordinal, a.relation, e.raw_sha256, l.raw_sha256 "
                "FROM layer2_alignments a JOIN layer2_records e ON e.id=a.earlier_record "
                "JOIN layer2_records l ON l.id=a.later_record "
                "WHERE a.mapping_id=? AND e.snapshot_id=? AND l.snapshot_id=? ORDER BY e.ordinal",
                (mapping_id, first, second),
            )
            observed = 0
            for observed, (left, right, relation, earlier_raw, later_raw) in enumerate(edges, 1):
                if not left == right == observed or relation != ("same" if earlier_raw == later_raw else "edited"):
                    raise CatalogConflict("Stored alignment evidence changed")
                _frame(hasher, (left, right, relation))
            if not 0 < observed == count or hasher.hexdigest() != expected:
                raise CatalogConflict("Stored alignment evidence changed")
        return mapping_count

    def search_canonical(self, tenant, phrase, limit=20, *, versions=None):
        """Return one result per verified visible lineage, including visible source citations."""
        query = _search_query(tenant, phrase, limit)
        filter_args = _version_filter(versions)
        with _transaction(self.db, write=False):
            self._verify_visible_alignments(tenant, filter_args)
            rows = self.db.execute(CANONICAL_SEARCH, (tenant, *filter_args, query, limit))
            matches = {}
            for match, occurrence, revision, source, version, locator, start, end, digest, body, details in rows:
                result = matches.setdefault(match, {"provenance": []})
                citation = {"source": source, "version": version, "locator": locator,
                            "start": start, "end": end, "sha256": digest, "revision": revision}
                result["provenance"].append(citation)
                if match == occurrence:
                    result.update(citation, body=body, details=json.loads(details))
                result["revision_count"] = revision
                result["identity_status"] = "linked" if len(result["provenance"]) > 1 else "unresolved"
            return list(matches.values())

    def status(self, tenant, *, versions=None):
        """Project counts and latest committed checkpoint per source for a single tenant."""
        _text(tenant, "tenant", max_length=256)
        selector = (tenant, *_version_filter(versions))
        with _transaction(self.db, write=False):
            sources, published, staged, records = self.db.execute(
                "SELECT COUNT(DISTINCT CASE WHEN c.id IS NOT NULL THEN s.source END), COUNT(c.id), "
                "COUNT(*)-COUNT(c.id), COALESCE(SUM(CASE WHEN c.id IS NOT NULL THEN s.record_count END), 0) "
                "FROM layer2_snapshots s LEFT JOIN layer2_receipts c "
                "ON c.snapshot_id=s.id AND c.receipt_sha256=s.receipt_sha256 "
                f"WHERE s.tenant=? AND {VERSION_FILTER}", selector,
            ).fetchone()
            checkpoints = self.db.execute(
                "SELECT s.source, s.checkpoint FROM layer2_snapshots s JOIN layer2_receipts c "
                "ON c.snapshot_id=s.id AND c.receipt_sha256=s.receipt_sha256 "
                f"WHERE s.tenant=? AND {VERSION_FILTER} ORDER BY s.id", selector,
            )
            return {"sources": sources, "published": published, "staged": staged, "records": records,
                    "checkpoints": {source: json.loads(checkpoint) for source, checkpoint in checkpoints}}

    def record_whatsapp_version(self, tenant, account, sender_scope, message_id, raw):
        """Preserve an already authorized delivery. Conflicts remain outside search."""
        from layer2_whatsapp import classify_payload

        key = (_text(tenant, "tenant"), _text(account, "account"), _text(sender_scope, "sender scope"),
               _text(message_id, "message ID"))
        payload = _decode_message(raw, message_id)
        payload_sha256 = classify_payload(payload, recorded_digests=())["sha256"]
        with _transaction(self.db):
            row = self.db.execute(
                "SELECT ordinal FROM layer2_whatsapp_versions "
                "WHERE tenant=? AND account=? AND sender_scope=? AND message_id=? AND payload_sha256=?",
                (*key, payload_sha256),
            ).fetchone()
            if row is not None:
                ordinal, = row
                state = "replay"
            else:
                ordinal, = self.db.execute(
                    "SELECT COALESCE(MAX(ordinal), 0) + 1 FROM layer2_whatsapp_versions "
                    "WHERE tenant=? AND account=? AND sender_scope=? AND message_id=?", key,
                ).fetchone()
                state = "new" if ordinal == 1 else "conflict"
                self.db.execute(
                    "INSERT INTO layer2_whatsapp_versions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (*key, ordinal, payload_sha256, hashlib.sha256(raw).hexdigest(), raw),
                )
        return {"state": state, "sha256": payload_sha256, "ordinal": ordinal, "quarantined": ordinal > 1}

    def _verify_whatsapp_versions(self):
        from layer2_whatsapp import classify_payload

        rows = self.db.execute(
            "SELECT tenant, account, sender_scope, message_id, ordinal, payload_sha256, raw_sha256, raw "
            "FROM layer2_whatsapp_versions ORDER BY tenant, account, sender_scope, message_id, ordinal",
        )
        prior_key, expected = None, 1
        for tenant, account, sender, message_id, ordinal, payload_sha256, raw_sha256, raw in rows:
            key = (tenant, account, sender, message_id)
            if key != prior_key:
                prior_key, expected = key, 1
            try:
                actual = classify_payload(_decode_message(raw, message_id), recorded_digests=())["sha256"]
            except (ValueError, TypeError) as exc:
                raise CatalogConflict("Stored delivery evidence changed") from exc
            if ordinal != expected or actual != payload_sha256 or hashlib.sha256(raw).hexdigest() != raw_sha256:
                raise CatalogConflict("Stored delivery evidence changed")
            expected += 1

    def verify(self):
        """Verify stored bytes, receipts, foreign keys, and the published FTS projection."""
        with _transaction(self.db):
            if (tuple(self.db.execute("PRAGMA quick_check").fetchone()) != ("ok",)
                    or self.db.execute("PRAGMA foreign_key_check").fetchone() is not None):
                raise CatalogConflict("Catalog integrity check failed")
            self._verify_whatsapp_versions()
            snapshots = self.db.execute(
                "SELECT tenant, source, version, id, manifest_sha256, checkpoint, record_count, receipt_sha256 "
                "FROM layer2_snapshots ORDER BY id",
            )
            count = 0
            for count, row in enumerate(snapshots, 1):
                self._verify(row[:3], row[3:])
            self.db.execute("INSERT INTO layer2_search(layer2_search) VALUES ('integrity-check')")
            projected = self.db.execute(
                "SELECT f.scope, f.body, r.body, s.tenant, c.id "
                "FROM layer2_search f LEFT JOIN layer2_records r ON r.id=f.rowid "
                "LEFT JOIN layer2_snapshots s ON s.id=r.snapshot_id "
                "LEFT JOIN layer2_receipts c ON c.snapshot_id=s.id AND c.receipt_sha256=s.receipt_sha256",
            )
            indexed = 0
            for indexed, (scope, indexed_body, body, tenant, receipt_id) in enumerate(projected, 1):
                if receipt_id is None or body != indexed_body or scope != _scope(tenant):
                    raise CatalogConflict("Search projection does not match publish authority")
            expected = self.db.execute(
                "SELECT COUNT(*) FROM layer2_records r JOIN layer2_receipts c ON c.snapshot_id=r.snapshot_id",
            ).fetchone()[0]
            if indexed != expected:
                raise CatalogConflict("Published search projection is incomplete")
            tenants = self.db.execute("SELECT DISTINCT tenant FROM layer2_snapshots")
            verified_mappings = sum(self._verify_visible_alignments(tenant, (None, None)) for (tenant,) in tenants)
            expected_mappings = self.db.execute("SELECT COUNT(*) FROM layer2_alignment_sets").fetchone()[0]
            if verified_mappings != expected_mappings:
                raise CatalogConflict("Stored alignment scope does not match publish authority")
            return {"snapshots": count, "indexed_records": indexed}

    def backup(self, destination):
        """Copy a consistent SQLite snapshot to a separate empty connection and verify it."""
        if (self.db.in_transaction or destination is self.db or destination.in_transaction
                or destination.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is not None):
            raise ValueError("Use a separate, empty backup destination")
        self.db.backup(destination)
        return Catalog(destination).verify()
