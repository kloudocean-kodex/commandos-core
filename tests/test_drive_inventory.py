import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

spec=importlib.util.spec_from_file_location("drive_inventory",Path(__file__).resolve().parents[1]/"scripts/drive_inventory.py")
m=importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

class DriveInventoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.config=self.root/"rclone.conf"
        self.config.write_text("[commandos-drive]\ntype=drive\nscope=drive.readonly\ntoken=synthetic\n")
        self.config.chmod(0o600)

    def runner(self,*a,**kw):
        self.assertIn("lsjson",a[0])
        return subprocess.CompletedProcess(a[0],0,json.dumps([{"Path":"private.zip","IsDir":False},{"Path":"folder","IsDir":True}]),"")

    def test_inventory_and_private_manifest(self):
        manifest=m.inventory(self.config,runner=self.runner)
        self.assertEqual(manifest["summary"],{"entries":2,"directories":1,"files":1})
        out=self.root/"private"/"manifest.json"
        self.assertEqual(m.publish(manifest,out)["entries"],2)
        self.assertEqual(out.stat().st_mode & 0o777,0o600)
        with self.assertRaises(FileExistsError):
            m.publish(manifest,out)

    def test_full_scope_still_lists_only(self):
        self.config.write_text("[commandos-drive]\ntype=drive\nscope=drive\ntoken=synthetic\n")
        def listing_only(*a,**kw):
            self.assertEqual(a[0][:3],["rclone","lsjson","commandos-drive:"])
            return self.runner(*a,**kw)
        result=m.inventory(self.config,runner=listing_only)
        self.assertEqual(result["configured_oauth_scope"],"drive")
        self.assertEqual(result["summary"]["entries"],2)

    def test_reject_unsupported_scope(self):
        self.config.write_text("[commandos-drive]\ntype=drive\nscope=drive.metadata.readonly\ntoken=synthetic\n")
        with self.assertRaises(ValueError):
            m.inventory(self.config,runner=self.runner)

    def test_recursive_metadata_coverage(self):
        def listing(*a,**kw):
            self.assertIn("--recursive",a[0])
            self.assertNotIn("--max-depth",a[0])
            self.assertEqual(kw["timeout"],600)
            rows=[{"Path":"nested","IsDir":True},
                  {"Path":"nested/a.zip","IsDir":False,"Size":100},
                  {"Path":"nested/a.zip","IsDir":False,"Size":200},
                  {"Path":"native-doc","IsDir":False,"Size":-1}]
            return subprocess.CompletedProcess(a[0],0,json.dumps(rows),"")
        result=m.inventory(self.config,runner=listing,recursive=True)
        self.assertEqual(result["summary"],{"entries":4,"directories":1,"files":3,"known_file_bytes":300,
            "unknown_size_files":1,"duplicate_path_groups":1,"zip_files":2})
        self.assertEqual(len(result["entries"]),4)

    def test_reject_open_config(self):
        self.config.chmod(0o644)
        with self.assertRaises(ValueError):
            m.inventory(self.config,runner=self.runner)

    def test_reject_bad_folder(self):
        with self.assertRaises(ValueError):
            m.inventory(self.config,"../other",runner=self.runner)

    def test_failure_redacted(self):
        def fail(*a,**kw):
            return subprocess.CompletedProcess(a[0],1,"","synthetic private error")
        with self.assertRaisesRegex(RuntimeError,"^listing failed$"):
            m.inventory(self.config,runner=fail)

    def test_diagnostic_codes_redact_untrusted_details(self):
        self.assertEqual(m.failure_code(ValueError("configured scope must be drive or drive.readonly"),"INVENTORY"),"CONFIG_SCOPE_OR_BACKEND")
        self.assertEqual(m.failure_code(RuntimeError("private synthetic token"),"INVENTORY"),"INVENTORY_UNCLASSIFIED")
        self.assertEqual(m.failure_code(subprocess.TimeoutExpired(["private"],180),"INVENTORY"),"LIST_TIMEOUT")
        self.assertEqual(m.failure_code(FileExistsError("private filename"),"PUBLISH"),"MANIFEST_ALREADY_EXISTS")

if __name__=="__main__":
    unittest.main()
