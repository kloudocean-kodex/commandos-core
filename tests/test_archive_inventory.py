import json
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import archive_inventory as a

class InventoryTests(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.base=Path(d.name)
        self.root=self.base/"source"
        self.root.mkdir()
    def test_duplicates_and_preserved_originals(self):
        (self.root/"a").write_bytes(b"same")
        (self.root/"b").write_bytes(b"same")
        (self.root/"c").write_bytes(b"different")
        result=a.inventory(self.root)
        self.assertEqual(result["summary"]["files"],3)
        self.assertEqual(result["summary"]["distinct_hashes"],2)
        self.assertEqual(result["summary"]["potential_duplicate_bytes"],4)
        self.assertEqual((self.root/"b").read_bytes(),b"same")
    def test_skip_symlinks(self):
        outside=self.base/"outside"
        outside.mkdir()
        (outside/"private").write_text("not scanned")
        (self.root/"link").symlink_to(outside,target_is_directory=True)
        (self.root/"filelink").symlink_to(outside/"private")
        result=a.inventory(self.root)
        self.assertEqual(result["summary"]["files"],0)
        self.assertEqual(result["summary"]["skipped_count"],2)
    def test_manifest_private_and_no_overwrite(self):
        (self.root/"file").write_text("example")
        target=self.base/"manifest.json"
        self.assertEqual(a.write_manifest(self.root,target)["files"],1)
        self.assertEqual(target.stat().st_mode&0o777,0o600)
        self.assertEqual(json.loads(target.read_text())["files"][0]["path"],"file")
        with self.assertRaises(FileExistsError):
            a.write_manifest(self.root,target)
    def test_reject_manifest_inside_source(self):
        with self.assertRaises(ValueError):
            a.write_manifest(self.root,self.root/"manifest.json")
    def test_streaming_large_file(self):
        data=b"x"*(a.CHUNK+19)
        p=self.root/"large"
        p.write_bytes(data)
        self.assertEqual(a.fingerprint(p)["bytes"],len(data))
