from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest


project_root = Path(__file__).resolve().parents[1]
runtime_path = project_root / "runtime"
if runtime_path.is_dir():
    sys.path[:0] = [str(runtime_path), str(project_root / "tools")]
else:
    sys.path.insert(0, str(project_root / "scripts"))
from layer2_catalog import Catalog, CatalogConflict


TENANT = "test-east"
SOURCE = "synthetic-export"
MANIFEST = hashlib.sha256(b"synthetic manifest").hexdigest()


class Interrupted(BaseException):
    pass


def interrupt_at(boundary):
    def fault(phase):
        if phase == boundary:
            raise Interrupted(phase)
    return fault


def occurrence(body="bright orchard", *, start=0, locator="conversations.json[0]", details=None):
    raw = body.encode("utf-8")
    return {
        "body": body, "locator": locator, "start": start, "end": start + len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(), "raw": raw, "details": details or {},
    }


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.catalog = Catalog(self.db)

    def ingest(self, records=None, *, version="v1", **options):
        if records is None:
            records = [occurrence()]
        return self.catalog.ingest(TENANT, SOURCE, version, MANIFEST, iter(records), **options)

    def align(self, earlier, later, alignments, *, evidence_ref="fixture-review-1"):
        return self.catalog.link_versions(
            TENANT, SOURCE, earlier["version"], later["version"],
            earlier_receipt_sha256=earlier["receipt_sha256"], later_receipt_sha256=later["receipt_sha256"],
            alignments=alignments, evidence_ref=evidence_ref,
        )

    def test_occurrences_and_replay_preserve_exact_bytes_and_positions(self):
        first = occurrence("bright orchard 🍊", details={"unknown": [False, {"future": "value"}]})
        second = {**first, "start": 100, "end": 100 + len(first["raw"])}
        expected = [first, second]
        original = self.ingest(expected, checkpoint={"next": 3})
        replay = self.ingest(expected, checkpoint={"next": 3})
        self.assertFalse(original["duplicate"])
        self.assertEqual(replay, {**original, "duplicate": True})
        self.assertEqual(self.catalog.receipt(TENANT, SOURCE, "v1"), replay)
        self.assertEqual(self.catalog.search(TENANT, "bright orchard"), [
            {**{name: row[name] for name in ("locator", "start", "end", "sha256", "body", "details")},
             "source": SOURCE, "version": "v1"} for row in expected
        ])
        self.assertEqual(self.db.execute(
            "SELECT raw FROM layer2_records ORDER BY ordinal",
        ).fetchall(), [(first["raw"],), (first["raw"],)])
        self.assertEqual(self.catalog.status(TENANT), {
            "sources": 1, "published": 1, "staged": 0, "records": 2, "checkpoints": {SOURCE: {"next": 3}},
        })

    def test_reused_binding_fails_closed_for_manifest_cursor_and_record_changes(self):
        original = self.ingest(checkpoint="original")
        with self.assertRaises(CatalogConflict):
            self.catalog.ingest(TENANT, SOURCE, "v1", "8" * 64, [occurrence()], checkpoint="original")
        with self.assertRaises(CatalogConflict):
            self.ingest(checkpoint="different")
        with self.assertRaises(CatalogConflict):
            self.ingest([occurrence("changed orchard")], checkpoint="original")
        with self.assertRaises(CatalogConflict):
            self.ingest([occurrence(details={"edited_metadata": 1})], checkpoint="original")
        with self.assertRaises(CatalogConflict):
            self.ingest([occurrence(), occurrence(start=20)], checkpoint="original")
        self.assertEqual(self.catalog.receipt(TENANT, SOURCE, "v1")["receipt_sha256"], original["receipt_sha256"])
        self.assertEqual(self.catalog.status(TENANT)["records"], 1)

    def test_late_parser_failure_and_bad_sha_discard_entire_stage(self):
        def records():
            yield occurrence()
            raise ValueError("late parse fault")

        with self.assertRaisesRegex(ValueError, "late parse fault"):
            self.ingest(records(), checkpoint="should not move")
        bad = {**occurrence(start=20), "sha256": "9" * 64}
        with self.assertRaisesRegex(ValueError, "raw bytes"):
            self.ingest([occurrence(), bad], checkpoint="should not move")
        with self.assertRaises(CatalogConflict):
            self.ingest([occurrence(), occurrence()], checkpoint="should not move")
        self.assertIsNone(self.catalog.recover(TENANT, SOURCE, "v1"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM layer2_records").fetchone(), (0,))
        self.assertEqual(self.catalog.status(TENANT)["checkpoints"], {})
        self.assertEqual(self.ingest(checkpoint="ready")["record_count"], 1)

    def test_stage_and_publication_interruptions_recover_from_durable_state(self):
        with TemporaryDirectory() as directory:
            for index, (phase, staged, published) in enumerate((
                ("before_stage_commit", 0, 0), ("after_stage_commit", 1, 0),
                ("before_publish_commit", 1, 0), ("after_publish_commit", 0, 1),
            )):
                with self.subTest(phase=phase):
                    database = Path(directory) / f"catalog-{index}.sqlite3"
                    with closing(sqlite3.connect(database)) as db:
                        catalog = Catalog(db)
                        with self.assertRaises(Interrupted):
                            catalog.ingest(TENANT, SOURCE, "v1", MANIFEST, [occurrence()],
                                           checkpoint="advanced", fault=interrupt_at(phase))
                    with closing(sqlite3.connect(database)) as db:
                        catalog = Catalog(db)
                        status = catalog.status(TENANT)
                        self.assertEqual((status["staged"], status["published"]), (staged, published))
                        self.assertEqual(status["checkpoints"], {SOURCE: "advanced"} if published else {})
                        self.assertEqual(catalog.receipt(TENANT, SOURCE, "v1") is not None, bool(published))
                        self.assertEqual(len(catalog.search(TENANT, "orchard")), published)
                        recovered = catalog.recover(TENANT, SOURCE, "v1")
                        if not (staged or published):
                            self.assertIsNone(recovered)
                            continue
                        self.assertEqual(recovered["duplicate"], bool(published))
                        self.assertEqual(catalog.receipt(TENANT, SOURCE, "v1")["receipt_sha256"],
                                         recovered["receipt_sha256"])
                        self.assertEqual(len(catalog.search(TENANT, "orchard")), 1)
                        self.assertEqual(catalog.status(TENANT)["checkpoints"], {SOURCE: "advanced"})

    def test_tenant_and_version_filters_apply_before_limit_or_aggregate(self):
        self.ingest([occurrence("bright orchard east-first")])
        self.ingest([occurrence("bright orchard east-latest")], version="v2")
        self.catalog.ingest("test-west", SOURCE, "v1", MANIFEST, [occurrence("bright orchard west")])
        self.assertEqual([row["body"] for row in self.catalog.search(TENANT, "bright orchard")],
                         ["bright orchard east-latest", "bright orchard east-first"])
        self.assertEqual([row["body"] for row in self.catalog.search("test-west", "orchard")],
                         ["bright orchard west"])
        rows = self.catalog.search(TENANT, "orchard", limit=1, versions={(SOURCE, "v1")})
        self.assertEqual([row["version"] for row in rows], ["v1"])
        self.assertEqual(self.catalog.search(TENANT, "orchard", versions=()), [])
        self.assertEqual(self.catalog.search(TENANT, 'missing" OR orchard'), [])
        self.assertEqual(self.catalog.status(TENANT, versions=[(SOURCE, "v1")])["records"], 1)
        self.assertEqual(self.catalog.status(TENANT, versions=[])["published"], 0)
        self.assertIsNone(self.catalog.receipt("unknown", SOURCE, "v1"))

    def test_unbound_search_row_and_tampered_intent_have_no_authority(self):
        with self.assertRaises(Interrupted):
            self.ingest(fault=interrupt_at("after_stage_commit"))
        self.db.execute("INSERT INTO layer2_search(rowid, scope, body) VALUES (1, 'orphan', 'bright orchard')")
        self.db.execute("UPDATE layer2_records SET raw=? WHERE id=1", (b"tampered bytes",))
        self.db.commit()
        self.assertIsNone(self.catalog.receipt(TENANT, SOURCE, "v1"))
        self.assertEqual(self.catalog.search(TENANT, "bright"), [])
        self.assertEqual(self.catalog.status(TENANT)["published"], 0)
        with self.assertRaises(CatalogConflict):
            self.catalog.recover(TENANT, SOURCE, "v1")

    def test_late_recovery_does_not_regress_published_checkpoint(self):
        with self.assertRaises(Interrupted):
            self.ingest(checkpoint="old", fault=interrupt_at("after_stage_commit"))
        self.ingest(version="v2", checkpoint="current")
        self.catalog.recover(TENANT, SOURCE, "v1")
        self.assertEqual(self.catalog.status(TENANT)["checkpoints"], {SOURCE: "current"})

    def test_backup_readback_verifies_bytes_and_can_recover_pending_snapshot(self):
        first = self.ingest(checkpoint="current")
        with self.assertRaises(Interrupted):
            self.ingest(version="v2", checkpoint="next", fault=interrupt_at("before_publish_commit"))
        with closing(sqlite3.connect(":memory:")) as restored:
            self.assertEqual(self.catalog.backup(restored), {"snapshots": 2, "indexed_records": 1})
            backup_catalog = Catalog(restored)
            self.assertEqual(backup_catalog.receipt(TENANT, SOURCE, "v1")["receipt_sha256"], first["receipt_sha256"])
            self.assertEqual(backup_catalog.search(TENANT, "bright"), self.catalog.search(TENANT, "bright"))
            self.assertIsNone(backup_catalog.receipt(TENANT, SOURCE, "v2"))
            backup_catalog.recover(TENANT, SOURCE, "v2")
            self.assertEqual(backup_catalog.verify()["indexed_records"], 2)
            self.assertEqual(self.catalog.status(TENANT)["published"], 1)
            with self.assertRaises(ValueError):
                self.catalog.backup(restored)
            restored.execute("DELETE FROM layer2_search WHERE rowid=1")
            restored.commit()
            with self.assertRaises(CatalogConflict):
                backup_catalog.verify()

    def test_concurrent_same_key_commits_one_canonical_receipt(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "catalog.sqlite3"
            with closing(sqlite3.connect(database)) as db:
                Catalog(db)
            barrier = Barrier(2, timeout=10)

            def run(_index):
                with closing(sqlite3.connect(database)) as db:
                    catalog = Catalog(db)
                    barrier.wait()
                    return catalog.ingest(TENANT, SOURCE, "v1", MANIFEST, [occurrence()])

            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = pool.map(run, range(2))
            self.assertEqual(first["receipt_sha256"], second["receipt_sha256"])
            self.assertCountEqual([first["duplicate"], second["duplicate"]], [True, False])
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(Catalog(db).status(TENANT)["records"], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM layer2_receipts").fetchone(), (1,))

    def test_existing_non_catalog_database_is_rejected_without_mutation(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE private_tasks (id INTEGER PRIMARY KEY)")
            with self.assertRaisesRegex(ValueError, "separate Layer 2"):
                Catalog(db)
            self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [("private_tasks",)])

    def test_canonical_append_links_occurrences_by_position_without_collapsing_repetitions(self):
        prior = self.ingest([occurrence(), occurrence(start=20)])
        current = self.ingest([occurrence(start=10), occurrence(start=30), occurrence(start=50)], version="v2")
        self.assertEqual(len(self.catalog.search_canonical(TENANT, "orchard")), 5)
        mapping = self.align(prior, current, [(1, 1, "same"), (2, 2, "same")])
        self.assertEqual((mapping["linked_records"], mapping["edited_records"], mapping["duplicate"]), (2, 0, False))
        self.assertEqual(self.align(prior, current, [(1, 1, "same"), (2, 2, "same")]),
                         {**mapping, "duplicate": True})
        canonical = self.catalog.search_canonical(TENANT, "orchard")
        self.assertEqual([hit["identity_status"] for hit in canonical], ["linked", "linked", "unresolved"])
        self.assertEqual([[entry["start"] for entry in hit["provenance"]] for hit in canonical],
                         [[0, 10], [20, 30], [50]])
        self.assertEqual([hit["revision_count"] for hit in canonical], [1, 1, 1])
        self.assertEqual(len(self.catalog.search(TENANT, "orchard")), 5)

    def test_canonical_revisions_keep_old_matches_and_select_latest_matching_citation(self):
        prior = self.ingest([occurrence("orange orchard")])
        current = self.ingest([occurrence("lemon orchard")], version="v2")
        latest = self.ingest([occurrence("lemon orchard", start=12)], version="v3")
        self.align(prior, current, [(1, 1, "edited")])
        self.align(current, latest, [(1, 1, "same")])
        historical, = self.catalog.search_canonical(TENANT, "orange")
        present, = self.catalog.search_canonical(TENANT, "orchard")
        self.assertEqual((historical["version"], historical["revision"], historical["body"]),
                         ("v1", 1, "orange orchard"))
        self.assertEqual((present["version"], present["revision"], present["body"]),
                         ("v3", 2, "lemon orchard"))
        self.assertEqual([(citation["version"], citation["revision"]) for citation in present["provenance"]],
                         [("v1", 1), ("v2", 2), ("v3", 2)])
        self.assertEqual(historical["revision_count"], 2)
        self.assertEqual([hit["body"] for hit in self.catalog.search(TENANT, "orchard")],
                         ["lemon orchard", "lemon orchard", "orange orchard"])

    def test_canonical_alignment_rejects_incomplete_reordered_or_unsealed_evidence(self):
        earlier = self.ingest([occurrence(), occurrence(start=20)])
        later = self.ingest([occurrence(start=10), occurrence("dark orchard", start=30)], version="v2")
        for evidence in ([(1, 1, "same")], [(1, 2, "same"), (2, 1, "edited")],
                         [(1, 1, "edited"), (2, 2, "same")], [(True, 1, "same"), (2, 2, "edited")]):
            with self.subTest(evidence=evidence), self.assertRaises(CatalogConflict):
                self.align(earlier, later, evidence)
        evidence = [(1, 1, "same"), (2, 2, "edited")]
        with self.assertRaises(CatalogConflict):
            self.align(earlier, {**later, "receipt_sha256": earlier["receipt_sha256"]}, evidence)
        with self.assertRaises(CatalogConflict):
            self.align(later, earlier, evidence)
        with self.assertRaises(CatalogConflict):
            self.align(earlier, {**later, "version": "not-staged"}, evidence)
        with self.assertRaises(ValueError):
            self.align(earlier, later, evidence, evidence_ref="   ")
        self.assertEqual(self.catalog.verify(), {"snapshots": 2, "indexed_records": 4})
        self.assertEqual(len(self.catalog.search_canonical(TENANT, "orchard")), 4)
        self.align(earlier, later, evidence)
        with self.assertRaises(CatalogConflict):
            self.align(earlier, later, evidence, evidence_ref="changed-review")
        third = self.ingest([occurrence(), occurrence(start=20)], version="v3")
        with self.assertRaises(CatalogConflict):
            self.align(earlier, third, [(1, 1, "same"), (2, 2, "same")])
        unrelated = self.catalog.ingest(TENANT, "another-source", "v4", MANIFEST,
                                        [occurrence(), occurrence(start=20)])
        with self.assertRaises(CatalogConflict):
            self.align(third, unrelated, [(1, 1, "same"), (2, 2, "same")])

    def test_canonical_visibility_precedes_link_traversal_grouping_and_limit(self):
        earlier = self.ingest([occurrence(), occurrence("second orchard", start=30)])
        newer = [occurrence(), occurrence("tall pine", start=30)]
        hidden = self.ingest(newer, version="v2")
        later = self.ingest(newer, version="v3")
        mapping = self.align(earlier, hidden, [(1, 1, "same"), (2, 2, "edited")])
        self.assertEqual(mapping["edited_records"], 1)
        self.align(hidden, later, [(1, 1, "same"), (2, 2, "same")])
        self.catalog.ingest("test-west", SOURCE, "v1", MANIFEST, [occurrence("west orchard")])
        self.assertEqual([result["body"] for result in self.catalog.search(TENANT, "orchard", limit=2)],
                         ["bright orchard", "bright orchard"])
        all_visible = self.catalog.search_canonical(TENANT, "orchard", limit=2)
        self.assertEqual([result["body"] for result in all_visible], ["bright orchard", "second orchard"])
        scoped = self.catalog.search_canonical(TENANT, "bright", versions={(SOURCE, "v1"), (SOURCE, "v3")})
        self.assertEqual([result["identity_status"] for result in scoped], ["unresolved", "unresolved"])
        self.assertEqual([[row["version"] for row in result["provenance"]] for result in scoped], [["v3"], ["v1"]])
        own = self.catalog.search_canonical(TENANT, "bright", limit=1, versions={(SOURCE, "v1")})
        self.assertEqual([result["version"] for result in own], ["v1"])
        self.assertEqual(self.catalog.search_canonical(TENANT, "orchard", versions=()), [])
        self.assertEqual([hit["body"] for hit in self.catalog.search_canonical("test-west", "orchard")], ["west orchard"])

    def test_backup_verifies_alignment_evidence_and_tampered_link_is_never_projected(self):
        prior = self.ingest()
        current = self.ingest(version="v2")
        self.align(prior, current, [(1, 1, "same")])
        with closing(sqlite3.connect(":memory:")) as destination:
            self.assertEqual(self.catalog.backup(destination), {"snapshots": 2, "indexed_records": 2})
            restored = Catalog(destination)
            self.assertEqual(restored.search_canonical(TENANT, "orchard"),
                             self.catalog.search_canonical(TENANT, "orchard"))
            destination.execute("UPDATE layer2_alignments SET relation='edited'")
            destination.commit()
            self.assertEqual(len(restored.search(TENANT, "orchard")), 2)
            with self.assertRaises(CatalogConflict):
                restored.search_canonical(TENANT, "orchard")
            with self.assertRaises(CatalogConflict):
                restored.verify()


if __name__ == "__main__":
    unittest.main()
