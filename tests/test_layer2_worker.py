import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile


project_root = Path(__file__).resolve().parents[1]
runtime_path = project_root / "runtime"
if runtime_path.is_dir():
    sys.path[:0] = [str(runtime_path), str(project_root / "tools")]
else:
    sys.path.insert(0, str(project_root / "scripts"))

from layer2_catalog import Catalog, CatalogConflict
from layer2_sources import Grant, MemberPin, Resolver, SourceUnavailable
from layer2_worker import LocalLayer2
import nexus_heartbeat
import private_task_ledger


class Interruption(BaseException):
    pass


class TracedRegistry(dict):
    reads = 0

    def __getitem__(self, key):
        self.reads += 1
        return super().__getitem__(key)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def graph(label):
    return [{
        "title": "Synthetic conversation",
        "id": label,
        "current_node": "reply",
        "mapping": {
            "root": {
                "id": "root", "parent": None, "children": ["reply"],
                "message": {"id": "q", "author": {"role": "user"},
                            "content": {"content_type": "text", "parts": ["rare orchard seed"]}},
            },
            "reply": {
                "id": "reply", "parent": "root", "children": [],
                "message": {"id": "a", "author": {"role": "assistant"},
                            "content": {"content_type": "text", "parts": ["café – 注文"]}},
            },
        },
    }]


class Layer2WorkerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.sources = self.root / "sources"
        self.scratch = self.root / "scratch"
        self.output = self.root / "outputs"
        for folder in (self.sources, self.scratch, self.output):
            folder.mkdir(mode=0o700)
        self.catalog_db = sqlite3.connect(self.root / "catalog.sqlite")
        self.addCleanup(self.catalog_db.close)
        self.catalog = Catalog(self.catalog_db)
        self.ledger = sqlite3.connect(self.root / "ledger.sqlite")
        self.addCleanup(self.ledger.close)
        private_task_ledger.initialize(self.ledger)
        self.now = 1000
        self.grants = {
            "owner": [Grant("alpha", frozenset({"ingest", "retrieve", "status", "reconcile"}), 2000)],
            "other": [Grant("beta", frozenset({"ingest", "retrieve", "status"}), 2000)],
            "ingest-only": [Grant("alpha", frozenset({"ingest"}), 2000, "one")],
            "view-one": [Grant("alpha", frozenset({"retrieve", "status"}), 2000, "one")],
        }
        self.members = TracedRegistry()
        self.resolver = Resolver(
            source_root=self.sources, scratch_root=self.scratch, members=self.members,
            grants=lambda principal: self.grants.get(principal, ()), clock=lambda: self.now,
        )
        self.worker = LocalLayer2(
            catalog=self.catalog, ledger=self.ledger, resolver=self.resolver, output_directory=self.output,
        )

    def add_member(self, *, tenant="alpha", snapshot="one", version="v1", data=None, count=1,
                   format="chatgpt", member_name=None, attachments=()):
        if data is None:
            data = json.dumps(graph(snapshot), ensure_ascii=False).encode()
        member_name = member_name or ("conversations.json" if format == "chatgpt" else "chat.txt")
        filename = tenant + "-" + snapshot + ".zip"
        path = self.sources / filename
        with ZipFile(path, "w") as archive:
            archive.writestr(member_name, data)
            for name, blob in attachments:
                archive.writestr(name, blob)
        path.chmod(0o600)
        self.members[(tenant, snapshot)] = MemberPin(
            snapshot=snapshot, tenant=tenant, source="fixture", version=version,
            archive_name=filename, archive_sha256=digest(path.read_bytes()), member_ordinal=1,
            member_sha256=digest(data), member_bytes=len(data), format=format, expected_records=count,
            parser_revision="fixture-parser-1",
        )
        return path

    def run_job(self, principal="owner", tenant="alpha", snapshot="one"):
        return self.worker.run_ingest(principal, tenant, snapshot, now=self.now, deadline=1400,
                                      clock=lambda: self.now)

    def test_denial_happens_before_registry_lookup_and_source_open(self):
        self.add_member()
        with patch("layer2_sources.open_private_file") as opening:
            for principal in ("unknown", "other"):
                with self.assertRaises(SourceUnavailable):
                    self.run_job(principal)
            self.assertEqual(self.members.reads, 0)
            opening.assert_not_called()
        with self.assertRaises(SourceUnavailable):
            self.worker.search("ingest-only", "alpha", "orchard")
        self.assertEqual(self.worker.search("other", "beta", "orchard"), [])

    def test_named_replay_has_one_catalog_receipt_and_scoped_visibility(self):
        self.add_member()
        first = self.run_job()
        self.assertEqual(first["status"], "succeeded")
        self.ledger.commit()
        result = self.run_job()
        self.assertTrue(result["duplicate"])
        self.assertEqual(first["exec_id"], result["exec_id"])
        self.assertEqual(self.worker.dashboard("owner", "alpha"), {"visible_versions": 1, "visible_records": 1})
        self.assertEqual(self.worker.dashboard("other", "beta"), {"visible_versions": 0, "visible_records": 0})
        self.assertEqual(len(self.worker.search("owner", "alpha", "rare orchard seed")), 1)
        self.assertEqual(len(self.worker.search("owner", "alpha", "注文")), 1)
        self.assertEqual(self.worker.search("owner", "alpha", "absent seed"), [])
        artifact = self.output / (first["exec_id"] + ".json")
        self.assertEqual(
            set(json.loads(artifact.read_bytes())), {"state", "manifest_sha256", "receipt_sha256", "record_count"},
        )
        self.grants["owner"] = []
        with self.assertRaises(SourceUnavailable):
            self.worker.dashboard("owner", "alpha")

    def test_parse_or_denominator_failure_has_no_publication(self):
        formatted = json.dumps(graph("one")).encode()
        cases = ((b"[" + formatted[1:-1] + b",", 1), (formatted, 2), (b'[{"mapping" {}}]', 1))
        for i, (data, count) in enumerate(cases):
            with self.subTest(i=i):
                snapshot = f"case-{i}"
                self.add_member(snapshot=snapshot, version=f"v{i}", data=data, count=count)
                self.assertNotEqual(self.run_job(snapshot=snapshot)["status"], "succeeded")
                self.assertIsNone(self.catalog.receipt("alpha", "fixture", f"v{i}"))
        self.assertEqual(self.worker.dashboard("owner", "alpha")["visible_versions"], 0)

    def test_snapshot_view_cannot_search_other_sources_or_use_tenant_view(self):
        self.add_member()
        self.add_member(snapshot="two", version="v2")
        self.assertEqual(self.run_job()["status"], "succeeded")
        self.assertEqual(self.run_job(snapshot="two")["status"], "succeeded")
        self.assertEqual(len(self.worker.search("view-one", "alpha", "orchard", snapshot="one")), 1)
        self.assertEqual(self.worker.dashboard("view-one", "alpha", snapshot="one")["visible_versions"], 1)
        self.members.reads = 0
        with self.assertRaises(SourceUnavailable):
            self.worker.search("view-one", "alpha", "orchard", snapshot="two")
        with self.assertRaises(SourceUnavailable):
            self.worker.dashboard("view-one", "alpha")
        self.assertEqual(self.members.reads, 0)

    def test_revocation_during_retrieval_discards_result(self):
        self.add_member()
        self.assertEqual(self.run_job()["status"], "succeeded")
        search = self.catalog.search

        def revoke(*args, **kwargs):
            records = search(*args, **kwargs)
            self.grants["owner"] = []
            return records

        with patch.object(self.catalog, "search", side_effect=revoke):
            with self.assertRaises(SourceUnavailable):
                self.worker.search("owner", "alpha", "orchard")

    def test_published_search_drift_fails_closed_only_for_affected_snapshots(self):
        self.add_member()
        self.add_member(snapshot="two", version="v2")
        self.assertEqual(self.run_job()["status"], "succeeded")
        self.assertEqual(self.run_job(snapshot="two")["status"], "succeeded")
        row = self.catalog_db.execute(
            "SELECT rowid, scope, body FROM layer2_search ORDER BY rowid LIMIT 1"
        ).fetchone()
        for change in ("body", "scope", "missing"):
            with self.subTest(change=change):
                with self.catalog_db:
                    if change == "body":
                        self.catalog_db.execute("UPDATE layer2_search SET body='ghost' WHERE rowid=?", (row[0],))
                    elif change == "scope":
                        self.catalog_db.execute("UPDATE layer2_search SET scope='other' WHERE rowid=?", (row[0],))
                    else:
                        self.catalog_db.execute("DELETE FROM layer2_search WHERE rowid=?", (row[0],))
                try:
                    for view in ("source", "canonical"):
                        with self.assertRaises(CatalogConflict):
                            self.worker.search("view-one", "alpha", "ghost", snapshot="one", view=view)
                    with self.assertRaises(CatalogConflict):
                        self.worker.dashboard("owner", "alpha")
                    with self.assertRaises(CatalogConflict):
                        self.catalog.recover("alpha", "fixture", "v1")
                    self.assertEqual(len(self.worker.search("owner", "alpha", "orchard", snapshot="two")), 1)
                finally:
                    with self.catalog_db:
                        self.catalog_db.execute(
                            "INSERT OR REPLACE INTO layer2_search(rowid, scope, body) VALUES(?, ?, ?)", row,
                        )
        self.assertEqual(len(self.worker.search("owner", "alpha", "orchard")), 2)

    def test_changed_delivery_is_durable_private_and_deduplicated(self):
        first_raw = b'{"id":"fixture-one","body":"first delivery"}'
        same_payload = b'{"body":"first delivery", "id":"fixture-one"}'
        changed_raw = b'{"id":"fixture-one","body":"changed delivery"}'
        key = ("alpha", "account", "number", "fixture-one")
        self.assertEqual(self.catalog.record_whatsapp_version(*key, first_raw)["state"], "new")
        self.assertEqual(self.catalog.record_whatsapp_version(*key, same_payload)["state"], "replay")
        changed = self.catalog.record_whatsapp_version(*key, changed_raw)
        self.assertEqual((changed["state"], changed["ordinal"], changed["quarantined"]), ("conflict", 2, True))
        self.assertTrue(self.catalog.record_whatsapp_version(*key, changed_raw)["quarantined"])
        self.assertEqual(self.catalog.record_whatsapp_version("beta", *key[1:], changed_raw)["state"], "new")
        with self.assertRaises(ValueError):
            self.catalog.record_whatsapp_version(*key, b'{"id":"wrong identity"}')
        restored_db = sqlite3.connect(":memory:")
        self.addCleanup(restored_db.close)
        self.catalog.backup(restored_db)
        self.assertEqual(restored_db.execute(
            "SELECT raw FROM layer2_whatsapp_versions WHERE tenant='alpha' ORDER BY ordinal",
        ).fetchall(), [(first_raw,), (changed_raw,)])
        self.assertEqual(Catalog(restored_db).record_whatsapp_version(*key, changed_raw)["state"], "replay")
        self.assertEqual(self.worker.search("owner", "alpha", "changed delivery"), [])

    def test_archive_and_member_digest_mismatches_fail_closed(self):
        path = self.add_member()
        pin = self.members[("alpha", "one")]
        self.members[("alpha", "one")] = replace(pin, member_sha256="1" * 64)
        self.assertNotEqual(self.run_job()["status"], "succeeded")
        self.assertIsNone(self.catalog.receipt("alpha", "fixture", "v1"))
        self.members[("alpha", "one")] = pin
        with path.open("ab") as changed:
            changed.write(b"outside the original")
        self.assertNotEqual(self.run_job()["status"], "succeeded")
        self.assertIsNone(self.catalog.receipt("alpha", "fixture", "v1"))

    def test_orphan_never_unlocks_search_and_retry_does_not_reingest(self):
        self.add_member()
        with patch.object(nexus_heartbeat.ledger, "close_execution", side_effect=Interruption):
            with self.assertRaises(Interruption):
                self.run_job()
        orphan, = self.output.glob("*.json")
        self.assertIsNotNone(self.catalog.receipt("alpha", "fixture", "v1"))
        self.assertEqual(self.worker.search("owner", "alpha", "orchard"), [])
        self.assertEqual(self.worker.dashboard("owner", "alpha")["visible_records"], 0)
        self.ledger.commit()
        self.now = 1060
        self.assertEqual(self.run_job()["status"], "waiting")
        self.now = 1090
        with patch.object(self.resolver, "open_member") as reopened:
            result = self.run_job()
            reopened.assert_not_called()
        self.assertEqual(result["status"], "succeeded")
        active = self.output / (result["exec_id"] + ".json")
        self.assertNotEqual(active, orphan)
        self.assertEqual(active.read_bytes(), orphan.read_bytes())
        self.assertEqual(len(self.worker.search("owner", "alpha", "orchard")), 1)
        active.unlink()
        self.assertEqual(self.worker.search("owner", "alpha", "orchard"), [])
        self.assertEqual(self.worker.dashboard("owner", "alpha")["visible_records"], 0)
        self.assertEqual(self.run_job()["status"], "evidence_missing")

    def test_whatsapp_preamble_keeps_original_but_stays_out_of_search(self):
        raw = b"Export header only\n12/6/26, 10:01 - Fixture: citrus phrase\nSecond line\n"
        self.add_member(format="whatsapp", data=raw, count=2)
        self.assertEqual(self.run_job()["status"], "succeeded")
        self.assertEqual(self.worker.dashboard("owner", "alpha")["visible_records"], 2)
        self.assertEqual(self.worker.search("owner", "alpha", "Export header"), [])
        rows = self.worker.search("owner", "alpha", "citrus phrase")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["start"], len(b"Export header only\n"))

    def test_whatsapp_attachment_hash_binds_expanded_bytes_before_publication(self):
        raw = b"12/6/26, 10:01 - Fixture: <attached: IMG-fixture.jpg>\n"
        media = b"synthetic supplied media bytes"
        self.add_member(format="whatsapp", data=raw, attachments=(("media/IMG-fixture.jpg", media),))
        self.assertEqual(self.run_job()["status"], "succeeded")
        row, = self.worker.search("owner", "alpha", "IMG")
        evidence, = row["details"]["attachments"]
        self.assertEqual(evidence["state"], "verified")
        self.assertEqual(evidence["sha256"], digest(media))
        self.assertEqual(evidence["storage_key"], ["alpha", digest(media)])

    def test_canonical_view_requires_scoped_review_and_preserves_repeated_occurrences(self):
        message = b"12/6/26, 10:01 - Fixture: repeated orchard phrase\n"
        self.add_member(format="whatsapp", data=message)
        self.add_member(snapshot="two", version="v2", format="whatsapp", data=message * 2, count=2)
        self.assertEqual(self.run_job()["status"], "succeeded")
        with self.assertRaisesRegex(ValueError, "verified job receipts"):
            self.worker.link_versions("owner", "alpha", "one", "two",
                                      alignments=[(1, 1, "same")], evidence_ref="fixture-review")
        second = self.run_job(snapshot="two")
        self.assertEqual(second["status"], "succeeded")
        self.assertEqual(len(self.worker.search("owner", "alpha", "orchard", view="canonical")), 3)
        with self.assertRaises(SourceUnavailable):
            self.worker.link_versions("ingest-only", "alpha", "one", "two",
                                      alignments=[(1, 1, "same")], evidence_ref="fixture-review")
        mapping = self.worker.link_versions("owner", "alpha", "one", "two",
                                            alignments=[(1, 1, "same")], evidence_ref="fixture-review")
        self.assertEqual(mapping["linked_records"], 1)
        default_view = self.worker.search("owner", "alpha", "orchard")
        canonical = self.worker.search("owner", "alpha", "orchard", view="canonical")
        self.assertEqual(len(default_view), 3)
        self.assertEqual(len(canonical), 2)
        self.assertCountEqual([row["identity_status"] for row in canonical], ["linked", "unresolved"])
        single, = self.worker.search("view-one", "alpha", "orchard", snapshot="one", view="canonical")
        self.assertEqual(single["version"], "v1")
        self.assertTrue(all(item["version"] == "v1" for item in single["provenance"]))

    @unittest.skipUnless(os.name == "posix", "POSIX ownership and mode assertions")
    def test_rejects_world_readable_archive(self):
        path = self.add_member()
        path.chmod(0o644)
        with self.assertRaises(SourceUnavailable):
            with self.resolver.open_member("owner", self.members[("alpha", "one")]):
                self.fail("readable archive was admitted")


if __name__ == "__main__":
    unittest.main()
