import datetime as dt
import hashlib
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import approval_evidence as a


class ApprovalEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime.now(dt.timezone.utc)
        self.old, self.new = "a"*40, "b"*40
        self.raw = b"trusted workflow"
        self.policy = dict(enabled=True, workflow_id=11, environment_id=12,
                           last_consumed_run_id=10, workflow_sha256=hashlib.sha256(self.raw).hexdigest())
        self.run = dict(id=13, workflow_id=11, path=a.PATH, event="workflow_dispatch",
                        head_branch=a.BRANCH, head_sha=self.new, status="completed",
                        conclusion="success", run_attempt=1, created_at=self.now.isoformat(),
                        repository={"id":a.REPO_ID}, head_repository={"id":a.REPO_ID},
                        actor={"id":a.OWNER_ID})
        self.review = dict(state="approved", user={"id":a.OWNER_ID},
                           comment=f"APPROVE {self.old} -> {self.new}",
                           environments=[{"id":12,"name":a.ENVIRONMENT}])
    def check(self):
        return a.validate(self.run,[self.review],self.raw,self.policy,self.old,self.new,self.now)
    def test_positive_readonly(self):
        self.assertFalse(self.check()["live_deployment_enabled"])
    def test_disabled(self):
        self.policy["enabled"]=False
        with self.assertRaises(ValueError): self.check()
    def test_replay(self):
        self.policy["last_consumed_run_id"]=13
        with self.assertRaises(ValueError): self.check()
    def test_workflow_change(self):
        self.raw=b"modified"
        with self.assertRaises(ValueError): self.check()
    def test_wrong_reviewer(self):
        self.review["user"]["id"]=999
        with self.assertRaises(ValueError): self.check()
    def test_rejected(self):
        self.review["state"]="rejected"
        with self.assertRaises(ValueError): self.check()
    def test_wrong_current(self):
        self.old="c"*40
        with self.assertRaises(ValueError): self.check()
    def test_expired(self):
        self.run["created_at"]=(self.now-dt.timedelta(days=2)).isoformat()
        with self.assertRaises(ValueError): self.check()
    def test_rerun(self):
        self.run["run_attempt"]=2
        with self.assertRaises(ValueError): self.check()
    def test_wrong_environment(self):
        self.review["environments"][0]["id"]=99
        with self.assertRaises(ValueError): self.check()
