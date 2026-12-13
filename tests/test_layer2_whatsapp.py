from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile


project_root = Path(__file__).resolve().parents[1]
runtime_path = project_root / "runtime"
if runtime_path.is_dir():
    sys.path[:0] = [str(runtime_path), str(project_root / "tools")]
else:
    sys.path.insert(0, str(project_root / "scripts"))
import layer2_inventory as inventory
import layer2_whatsapp as whatsapp


class TranscriptTests(unittest.TestCase):
    def test_byte_ranges_preserve_preamble_normalization_and_multiline_records(self):
        pieces = [
            "\ufeffExported conversation\r\nSystem notice\r",
            "12/03/26, 09:15 - Example: cafe\u0301 📷\r\nlong reply line\n",
            "\u200e[13/03/26, 16:33:01] Example: end",
        ]
        raw = "".join(pieces).encode()
        records = list(whatsapp.iter_transcript(BytesIO(raw)))
        self.assertEqual([row["locator"] for row in records],
                         ["preamble:lines:1-2", "message:lines:3-4", "message:lines:5-5"])
        previous_end = 0
        for piece, record in zip(pieces, records):
            self.assertEqual(record["start"], previous_end)
            self.assertEqual(raw[record["start"]:record["end"]], piece.encode())
            self.assertEqual(record["sha256"], sha256(record["raw"]).hexdigest())
            self.assertEqual(record["body"], piece)
            json.dumps(record["details"])
            previous_end = record["end"]
        self.assertEqual(previous_end, len(raw))

    def test_lone_cr_and_crlf_cross_a_read_boundary(self):
        raw = b"preambl\r\n[13/03/26, 16:33] A: example\rcontinuation"
        with patch.object(whatsapp, "CHUNK", 8):
            records = list(whatsapp.iter_transcript(BytesIO(raw)))
        self.assertEqual([row["raw"] for row in records],
                         [b"preambl\r\n", b"[13/03/26, 16:33] A: example\rcontinuation"])
        self.assertEqual(records[1]["details"]["end_line"], 3)

    def test_unrecognized_transcript_and_lossy_decoding_keep_original_bytes(self):
        raw = b"\xff notice only\r\n"
        self.assertEqual(list(whatsapp.iter_transcript(BytesIO())), [])
        record, = whatsapp.iter_transcript(BytesIO(raw))
        self.assertEqual(record["locator"], "preamble:lines:1-1")
        self.assertEqual(record["details"]["kind"], "unmatched")
        self.assertEqual(record["details"]["decoding"], "utf8_replacement")
        self.assertEqual(record["raw"], raw)
        self.assertEqual(record["sha256"], sha256(raw).hexdigest())

    def test_duplicate_lines_keep_separate_record_identity(self):
        line = b"[13/03/26, 16:33] A: one\n"
        first, second = whatsapp.iter_transcript(BytesIO(line * 2))
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertNotEqual(first["locator"], second["locator"])
        self.assertEqual(first["end"], second["start"])

    def test_budget_errors_explicit_and_inputs_must_be_binary(self):
        for diagnostic, raw, limits in [
            ("TRANSCRIPT_LINE_LIMIT", b"x" * 12, {"max_line_bytes": 11}),
            ("TRANSCRIPT_RECORD_LIMIT", b"ab\ncd", {"max_record_bytes": 4}),
            ("TRANSCRIPT_TOTAL_LIMIT", b"ab\ncd", {"max_total_bytes": 4}),
        ]:
            with self.subTest(diagnostic=diagnostic):
                with self.assertRaisesRegex(whatsapp.TranscriptLimit, diagnostic):
                    list(whatsapp.iter_transcript(BytesIO(raw), **limits))
        with self.assertRaisesRegex(TypeError, "binary"):
            list(whatsapp.iter_transcript(StringIO("text")))

    def test_records_typed_attachment_markers_without_interpreting_prose(self):
        transcripts = [
            "\ufeff[13/03/26, 16:33] A: <attached: images/photo.JPG>\n",
            "13.03.26, 16:34 - A: \u200eimage omitted\n",
            "13/03/26, 16:35 - A: lesson.pdf (file attached)\n",
            "13/03/26, 16:36 - A: please check image omitted\n",
        ]
        rows = list(whatsapp.iter_transcript(BytesIO("".join(transcripts).encode())))
        self.assertEqual([row["details"]["attachments"] for row in rows], [
            [{"state": "referenced", "kind": "image", "name": "images/photo.JPG"}],
            [{"state": "omitted", "kind": "image"}],
            [{"state": "referenced", "kind": "document", "name": "lesson.pdf"}],
            [],
        ])


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        self.contents = b"original media bytes"
        self.zip_bytes = BytesIO()
        with ZipFile(self.zip_bytes, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("media/photo.jpg", self.contents)
            archive.writestr("other/photo.jpg", b"different bytes")
            archive.writestr("other/duplicate.jpg", self.contents)
        self.archive = ZipFile(self.zip_bytes)
        self.addCleanup(self.archive.close)

    def resolve(self, name, **options):
        return whatsapp.resolve_attachment(
            self.archive, {"state": "referenced", "name": name, "kind": "image"},
            **{"tenant_id": "tenant-a", **options},
        )

    def test_original_media_hash_ignores_zip_compression_and_storage_is_tenant_scoped(self):
        original = self.resolve("media/photo.jpg", max_attachment_bytes=len(self.contents))
        copy = self.resolve("other/duplicate.jpg")
        other_tenant = self.resolve("media/photo.jpg", tenant_id="tenant-b")
        different = self.resolve("other/photo.jpg")
        self.assertEqual(original["state"], "verified")
        self.assertEqual(original["sha256"], sha256(self.contents).hexdigest())
        self.assertEqual(original["bytes"], len(self.contents))
        self.assertEqual(original["storage_key"], copy["storage_key"])
        self.assertNotEqual(original["member_ordinal"], copy["member_ordinal"])
        self.assertNotEqual(original["storage_key"], other_tenant["storage_key"])
        self.assertNotEqual(original["storage_key"], different["storage_key"])

    def test_absent_ambiguous_omitted_and_over_budget_attachments_open_no_members(self):
        with patch.object(self.archive, "open") as archive_open:
            self.assertEqual(self.resolve("photo.jpg")["state"], "ambiguous")
            self.assertEqual(self.resolve("not-here.jpg")["state"], "missing")
            self.assertEqual(self.resolve("media/photo.jpg", max_attachment_bytes=1)["state"], "limit_exceeded")
            self.assertEqual(self.resolve("media/photo.jpg", max_members=2)["state"], "limit_exceeded")
            omitted = {"state": "omitted", "kind": "image"}
            self.assertEqual(whatsapp.resolve_attachment(self.archive, omitted, tenant_id="tenant-a"), omitted)
            archive_open.assert_not_called()


class InventoryTests(unittest.TestCase):
    def fixture(self, **changes):
        return {
            "scope": "tenant-a/archive-registry", "stable_id": "synthetic-file", "version": "1",
            "sha256": sha256(b"fixture").hexdigest(), "label": "same name", "bytes": 20,
            "verified": True, **changes,
        }

    def test_labels_and_sizes_do_not_match_different_scopes_ids_or_versions(self):
        expected = [self.fixture()]
        observed = [self.fixture(scope="tenant-b/archive-registry"), self.fixture(stable_id="different"),
                    self.fixture(version="2")]
        result = inventory.reconcile_inventory(expected, observed)
        self.assertEqual(result["counts"], {
            "expected_only": 1, "observed_only": 3, "unverified_expected": 0, "unverified_observed": 0,
        })

    def test_exact_verified_keys_match_and_changed_digest_is_a_conflict(self):
        expected = [self.fixture(), self.fixture(stable_id="second")]
        observed = [
            self.fixture(label="renamed", bytes=200), self.fixture(),
            self.fixture(stable_id="second", sha256=sha256(b"changed").hexdigest()),
            self.fixture(stable_id="third", verified=False),
            self.fixture(stable_id="third", sha256=None),
        ]
        result = inventory.reconcile_inventory(expected, observed)
        self.assertEqual(result["counts"], {
            "metadata_match": 1, "digest_conflict": 1, "unverified_expected": 0, "unverified_observed": 2,
        })
        match, = [row for row in result["rows"] if row["state"] == "metadata_match"]
        self.assertEqual(sum(match["expected"].values()), 1)
        self.assertEqual(sum(match["observed"].values()), 2)

    def test_same_side_contradictory_pins_are_conflicts(self):
        result = inventory.reconcile_inventory(
            [self.fixture(), self.fixture(sha256=sha256(b"changed").hexdigest())],
            [],
        )
        self.assertEqual(result["counts"]["digest_conflict"], 1)

    def test_exact_payload_replay_and_changed_variant_classification(self):
        first = whatsapp.classify_payload({"id": "wamid.synthetic", "text": {"body": "first"}}, recorded_digests=())
        replay = whatsapp.classify_payload({"text": {"body": "first"}, "id": "wamid.synthetic"},
                                            recorded_digests=[first["sha256"]])
        changed_payload = {"id": "wamid.synthetic", "text": {"body": "changed"}}
        changed = whatsapp.classify_payload(changed_payload, recorded_digests=[first["sha256"]])
        replay_changed = whatsapp.classify_payload(changed_payload,
                                                    recorded_digests=[first["sha256"], changed["sha256"]])
        self.assertEqual(first["state"], "new")
        self.assertEqual(replay, {**first, "state": "replay"})
        self.assertEqual(changed["state"], "conflict")
        self.assertNotEqual(first["sha256"], changed["sha256"])
        self.assertEqual(replay_changed, {**changed, "state": "replay"})


if __name__ == "__main__":
    unittest.main()
