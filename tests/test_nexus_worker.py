import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import nexus_worker as w

class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime.now(dt.timezone.utc)
        self.issue = {"id": 123, "number": 2, "state": "open", "title": w.TITLE,
                      "user": {"id": 7}, "body": '{"job":"healthcheck","version":2}',
                      "created_at": self.now.isoformat()}
    def test_allowed(self):
        for job in w.JOBS:
            issue = dict(self.issue, body=json.dumps({"job": job, "version": 2}))
            self.assertEqual(w.job_type(issue, 7, self.now), job)
    def test_other_author(self):
        self.assertIsNone(w.job_type(self.issue, 8, self.now))
    def test_extra_arguments(self):
        issue = dict(self.issue, body='{"job":"healthcheck","version":2,"cmd":"anything"}')
        self.assertIsNone(w.job_type(issue, 7, self.now))
    def test_unknown(self):
        self.assertIsNone(w.job_type(dict(self.issue, body='{"job":"shell","version":2}'), 7, self.now))
    def test_expired(self):
        issue = dict(self.issue, created_at=(self.now-dt.timedelta(hours=25)).isoformat())
        self.assertIsNone(w.job_type(issue, 7, self.now))
    def test_pull_request(self):
        self.assertIsNone(w.job_type(dict(self.issue, pull_request={}), 7, self.now))
    def test_atomic_write(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)/"status.json"
            w.atomic_write(p, "first")
            w.atomic_write(p, "second")
            self.assertEqual(p.read_text(), "second")
            self.assertEqual(list(Path(d).iterdir()), [p])

if __name__ == "__main__":
    unittest.main()
