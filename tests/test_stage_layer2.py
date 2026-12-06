from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
from layer2_catalog import Catalog
import stage_layer2 as release


class IsolatedReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix="test-layer2-package-")
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name)
        cls.commit = release.git(REPO, "rev-parse", "HEAD").decode().strip()
        cls.package = release.stage(REPO, cls.commit, cls.root)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(temporary.cleanup)
        self.scratch = Path(temporary.name)

    def package_copy(self):
        return Path(shutil.copytree(self.package, self.scratch / "untrusted"))

    def staged_manifest(self):
        return release.verify(REPO, self.commit, self.package)

    def test_pinned_package_contains_only_opt_in_runtime_and_passes_smoke(self):
        result = self.staged_manifest()
        self.assertEqual(result["commit"], self.commit)
        self.assertIs(result["activated"], False)
        self.assertEqual(set(result["files"]), {*release.FILES, "registry.json"})
        self.assertGreater(result["checks"]["tests"]["passed"], 0)
        self.assertEqual(result["checks"]["smoke"]["canonical_occurrences"], 2)
        self.assertTrue(result["checks"]["smoke"]["unauthorized_denied"])
        registry = json.loads((self.package / "registry.json").read_bytes())
        self.assertEqual(registry, release.REGISTRY)
        self.assertFalse(registry["adapter"]["default_enabled"])
        self.assertNotIn(b"adapter_layer2", (self.package / "scripts" / "adapter_registry.py").read_bytes())
        self.assertFalse((self.package / "systemd").exists())
        self.assertFalse((self.package / "scripts" / "activate_release.py").exists())
        self.assertFalse((self.package / "scripts" / "layer2_dashboard.py").exists())
        self.assertFalse((self.package / "catalogue.sqlite").exists())
        with self.assertRaises(FileExistsError):
            release.stage(REPO, self.commit, self.root)
        with self.assertRaises(ValueError):
            release.stage(REPO, "HEAD", self.root)

    def test_verify_rejects_self_consistent_manifest_substitution_and_extra_files(self):
        copied = self.package_copy()
        registry_path = copied / "registry.json"
        registry = json.loads(registry_path.read_bytes())
        registry["adapter"]["default_enabled"] = True
        changed = json.dumps(registry).encode("utf-8")
        registry_path.write_bytes(changed)
        manifest_path = copied / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        manifest["files"]["registry.json"] = sha256(changed).hexdigest()
        manifest_path.write_bytes(release._wire(manifest))
        with self.assertRaisesRegex(ValueError, "pinned release"):
            release.verify(REPO, self.commit, copied)
        (copied / "surprise.py").write_bytes(b"# unexpected\n")
        with self.assertRaisesRegex(ValueError, "allowlist"):
            release.verify(REPO, self.commit, copied)

    def test_failed_package_checks_leave_no_candidate_or_publication_lock(self):
        with patch.object(release, "_run", side_effect=RuntimeError("fixture check stopped")):
            with self.assertRaisesRegex(RuntimeError, "fixture check stopped"):
                release.stage(REPO, self.commit, self.scratch)
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertIs(self.staged_manifest()["activated"], False)

    def test_verify_rejects_modified_source_and_linked_files(self):
        copied = self.package_copy()
        source = copied / "scripts" / "layer2_catalog.py"
        source.write_bytes(b"# substituted\n")
        with self.assertRaisesRegex(ValueError, "integrity check"):
            release.verify(REPO, self.commit, copied)
        source.unlink()
        try:
            os.link(self.package / "scripts" / "layer2_catalog.py", source)
        except OSError:
            self.addCleanup(source.unlink, missing_ok=True)
            self.skipTest("Hard links are unavailable on the scratch filesystem")
        try:
            with self.assertRaisesRegex(ValueError, "regular staged file"):
                release.verify(REPO, self.commit, copied)
        finally:
            source.unlink()

    def test_additive_migration_and_rollback_leave_the_old_catalogue_exact(self):
        source = self.scratch / "prior.sqlite"
        body = b"fixture orchard"
        with closing(sqlite3.connect(source)) as db:
            catalogue = Catalog(db)
            catalogue.ingest("fixture", "scope", "v1", "a" * 64, [{
                "body": body.decode(), "raw": body, "details": {}, "locator": "line:1",
                "start": 0, "end": len(body), "sha256": sha256(body).hexdigest(),
            }])
            db.execute("DROP TABLE layer2_alignments")
            db.execute("DROP TABLE layer2_alignment_sets")
        baseline = source.read_bytes()
        checksum = sha256(baseline).hexdigest()
        prepared = release.migrate(REPO, self.commit, self.package, self.scratch, "prepared", source)
        report = json.loads((prepared / "migration.json").read_bytes())
        self.assertEqual(report["previous_sha256"], checksum)
        self.assertEqual(report["verification"], {"snapshots": 1, "indexed_records": 1})
        self.assertEqual((prepared / "before.sqlite").read_bytes(), baseline)
        with closing(sqlite3.connect(prepared / "catalogue.sqlite")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM layer2_alignments").fetchone(), (0,))
            self.assertEqual(Catalog(db).search("fixture", "orchard")[0]["body"], "fixture orchard")
        destination = release.rollback(REPO, self.commit, self.package, prepared, checksum, self.scratch, "restored")
        self.assertEqual((destination / "catalogue.sqlite").read_bytes(), baseline)
        self.assertEqual(source.read_bytes(), baseline)
        self.assertTrue((prepared / "catalogue.sqlite").is_file())
        with self.assertRaises(FileExistsError):
            release.rollback(REPO, self.commit, self.package, prepared, checksum, self.scratch, "restored")
        (prepared / "before.sqlite").write_bytes(b"corrupted rollback baseline")
        with self.assertRaisesRegex(ValueError, "baseline SHA-256 mismatch"):
            release.rollback(REPO, self.commit, self.package, prepared, checksum, self.scratch, "tampered")
        self.assertFalse((self.scratch / "tampered").exists())

    def test_new_catalogue_and_failed_migrations_do_not_modify_inputs(self):
        new = release.migrate(REPO, self.commit, self.package, self.scratch, "new")
        report = json.loads((new / "migration.json").read_bytes())
        self.assertIsNone(report["previous_sha256"])
        self.assertEqual(report["verification"], {"indexed_records": 0, "snapshots": 0})
        unrelated = self.scratch / "unrelated.sqlite"
        with closing(sqlite3.connect(unrelated)) as db:
            db.execute("CREATE TABLE private_tasks (id INTEGER PRIMARY KEY)")
        before = unrelated.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "separate Layer 2"):
            release.migrate(REPO, self.commit, self.package, self.scratch, "unrelated", unrelated)
        self.assertEqual(unrelated.read_bytes(), before)
        self.assertFalse((self.scratch / "unrelated").exists())
        sidecar = unrelated.with_name("unrelated.sqlite-wal")
        sidecar.write_bytes(b"fixture-sidecar")
        with self.assertRaisesRegex(ValueError, "without SQLite sidecars"):
            release.migrate(REPO, self.commit, self.package, self.scratch, "with-sidecar", unrelated)
        self.assertEqual(sidecar.read_bytes(), b"fixture-sidecar")
        self.assertEqual(unrelated.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
