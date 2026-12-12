import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import archive_ingest as ingest
import archive_transfer as download


class ArchiveProvider:
    def __init__(self, content):
        self.content = content
        self.requests = []
        self.version_id = "1"
        self.truncate = False

    def version(self):
        return self.version_id

    def open_range(self, first, last):
        self.requests.append((first, last))
        last_byte = last if self.truncate else last + 1
        result = io.BytesIO(self.content[first:last_byte])
        result.status = 206
        result.headers = {"Content-Range": f"bytes {first}-{last}/{len(self.content)}"}
        return result


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env_mask = os.umask(0o077)
        self.addCleanup(os.umask, env_mask)
        self.root = Path(temp.name)
        self.work = self.root / "work"
        self.backups = self.root / "backups"
        self.backups.mkdir(mode=0o700)
        self.contents = io.BytesIO()
        with ZipFile(self.contents, "w") as fixture:
            fixture.writestr("chat.txt", "System introduction\n"
                             "12/03/26, 09:15 - Example: bright orchard\nSecond line\n"
                             "[13/03/26, 16:33:01] Example: the orchard photos\n")
            fixture.writestr("image.jpg", b"synthetic attachment")
        self.content = self.contents.getvalue()
        self.source = download.Source("fixture_drive_id", len(self.content), hashlib.sha256(self.content).hexdigest())
        self.provider = ArchiveProvider(self.content)
        range_size = patch.object(download, "RANGE_BYTES", 32)
        range_size.start()
        self.addCleanup(range_size.stop)

    def transfer(self, max_ranges=None):
        with download.private_work(self.work):
            return download.transfer(self.source, self.provider, self.work, max_ranges)

    def test_resume_discards_incomplete_bytes_and_no_duplicate_transfer(self):
        self.assertEqual(self.transfer(1)["bytes"], 32)
        self.provider.truncate = True
        with self.assertRaisesRegex(download.ArchiveError, "PROVIDER_RANGE_TRUNCATED"):
            self.transfer(1)
        self.assertGreater((self.work / "archive.part").stat().st_size, 32)
        self.provider.truncate = False
        resumed = self.transfer()
        self.assertEqual(resumed["resumed_from_bytes"], 32)
        self.assertEqual(resumed["downloaded_bytes"], self.source.size - 32)
        self.assertEqual(self.provider.requests[:3], [(0, 31), (32, 63), (32, 63)])
        self.assertEqual((self.work / "archive.zip").read_bytes(), self.content)
        self.assertEqual(self.transfer()["downloaded_bytes"], 0)

    def test_modified_checkpoint_prefix_and_remote_version_are_refused(self):
        self.transfer(1)
        self.provider.version_id = "2"
        with self.assertRaisesRegex(download.ArchiveError, "CHECKPOINT_SOURCE_MISMATCH"):
            self.transfer(1)
        self.provider.version_id = "1"
        with (self.work / "archive.part").open("r+b") as partial:
            partial.write(b"changed")
        with self.assertRaisesRegex(download.ArchiveError, "CHECKPOINT_CHECKSUM"):
            self.transfer()

    def test_index_can_be_replayed_and_restored_from_snapshot(self):
        self.transfer()
        with download.private_work(self.work):
            totals = ingest.index_archive(self.source, self.work)
            self.assertEqual(ingest.index_archive(self.source, self.work), totals)
            self.assertEqual(totals["member_dispositions"], {"indexed_transcript": 1, "crc_verified_attachment": 1})
            self.assertEqual(totals["indexed_records"], 2)
            with sqlite3.connect(self.work / "index.sqlite") as database:
                lines = database.execute("SELECT start_line FROM messages ORDER BY ordinal").fetchall()
            self.assertEqual(lines, [(2,), (4,)])
            result = ingest.search_count(self.source, self.work, "orchard")
            self.assertEqual(result, {"matches": 2})
            backup = self.backups / "archive"
            self.assertEqual(ingest.copy_snapshot(self.source, self.work, backup), totals)
        (self.work / "index.sqlite").unlink()
        (self.work / "archive.zip").unlink()
        with download.private_work(backup):
            restored = self.root / "restored"
            self.assertEqual(ingest.copy_snapshot(self.source, backup, restored), totals)
            with self.assertRaisesRegex(download.ArchiveError, "SNAPSHOT_EXISTS"):
                ingest.copy_snapshot(self.source, backup, restored)
        self.assertEqual(ingest.search_count(self.source, restored, "orchard"), result)
        download.verify_archive(self.source, restored / "archive.zip")

    def test_source_spec_requires_private_file(self):
        spec = self.root / "source.json"
        spec.write_text(json.dumps({"file_id": self.source.file_id, "size": self.source.size, "sha256": self.source.sha256}))
        self.assertEqual(download.Source.read(spec), self.source)
        spec.chmod(0o644)
        with self.assertRaisesRegex(download.ArchiveError, "PRIVATE_PATH_REQUIRED"):
            download.Source.read(spec)

    def test_zip_traversal_member_refused(self):
        malicious = io.BytesIO()
        with ZipFile(malicious, "w") as fixture:
            fixture.writestr("../outside.txt", "synthetic")
        with ZipFile(malicious) as fixture:
            with self.assertRaisesRegex(download.ArchiveError, "ZIP_MEMBER_PATH"):
                ingest.validated_members(fixture)
