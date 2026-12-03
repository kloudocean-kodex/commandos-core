import json
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import capability_catalog as c


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.spec = {"openapi": "3.0.3", "paths": {"/repos": {
            "get": {"operationId": "listRepos", "summary": "List repositories"},
            "post": {"operationId": "createRepo", "summary": "Create repository"},
            "parameters": []}}}

    def rows(self):
        return c.catalog("fixture", self.spec)

    def test_discovery(self):
        rows = self.rows()
        self.assertEqual([r["operation"] for r in rows], ["createRepo", "listRepos"])
        self.assertTrue(all(r["state"] == "discovered" and r["execution_enabled"] is False for r in rows))
        self.assertEqual(rows[1]["method_class"], "read_candidate")
        self.assertEqual(rows[0]["method_class"], "mutation_or_other")

    def test_search(self):
        self.assertEqual(c.search(self.rows(), "list")[0]["operation"], "listRepos")
        self.assertEqual(c.search(self.rows(), "fixture", 1)[0]["operation"], "createRepo")
        self.assertEqual(c.search(self.rows(), "absent"), [])

    def test_bounds(self):
        for limit in (0, 26, True):
            with self.assertRaises(ValueError):
                c.search(self.rows(), "repo", limit)
        for query in ("", " " * 5, "x" * 201):
            with self.assertRaises(ValueError):
                c.search(self.rows(), query)

    def test_provider(self):
        with self.assertRaises(ValueError):
            c.catalog("../secret", self.spec)

    def test_version(self):
        self.spec["openapi"] = "2.0"
        with self.assertRaises(ValueError):
            self.rows()

    def test_duplicate_id(self):
        self.spec["paths"]["/other"] = {"get": {"operationId": "listRepos"}}
        with self.assertRaises(ValueError):
            self.rows()

    def test_refs_not_resolved(self):
        self.spec["paths"]["/other"] = {"$ref": "https://example.invalid/spec.json"}
        self.assertEqual(len(self.rows()), 2)

    def test_missing_id_skipped(self):
        self.spec["paths"]["/other"] = {"get": {"summary": "No ID"}}
        self.assertEqual(len(self.rows()), 2)

    def test_bad_path(self):
        self.spec["paths"]["//bad.example"] = {}
        with self.assertRaises(ValueError):
            self.rows()

    def test_summary_bounded(self):
        self.spec["paths"]["/repos"]["get"]["summary"] = "a" * 500
        self.assertEqual(len(self.rows()[1]["summary"]), 240)

    def test_local_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "api.json"
            p.write_text(json.dumps(self.spec))
            self.assertEqual(c.catalog("fixture", c.load_spec(p)), self.rows())
            p.write_text('{"paths": {}, "paths": {}}')
            with self.assertRaises(ValueError):
                c.load_spec(p)

    def test_no_execution_from_server_metadata(self):
        self.spec["servers"] = [{"url": "https://example.invalid"}]
        self.spec["paths"]["/repos"]["get"]["x-execute"] = True
        self.assertFalse(any(r["execution_enabled"] for r in self.rows()))
