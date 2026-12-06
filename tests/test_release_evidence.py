import copy
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release_evidence as e


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.run = dict(id=8, head_sha=self.sha, workflow_id=e.WORKFLOW_ID,
            path=".github/workflows/verification.yml", event="push", head_branch=e.BRANCH,
            status="completed", conclusion="success", run_attempt=1,
            repository={"id": e.REPO_ID}, head_repository={"id": e.REPO_ID},
            actor={"id": e.OWNER_ID})
        self.jobs = {"total_count": 2, "jobs": [
            dict(name=name, run_id=8, run_attempt=1, head_sha=self.sha, status="completed",
                 conclusion="success", steps=[dict(name=s, status="completed", conclusion="success")
                                              for s in e.STEPS]) for name in e.JOBS]}
    def test_positive_not_authorization(self):
        self.assertFalse(e.verify(self.sha, 8, self.run, self.jobs)["deployment_authorized"])
    def test_wrong_run_fields(self):
        for key, value in [("head_sha", "b"*40), ("workflow_id", 1), ("event", "pull_request"),
                           ("head_branch", "other"), ("conclusion", "failure"), ("run_attempt", 0),
                           ("actor", {"id": 1}), ("head_repository", {"id": 1}),
                           ("repository", {"id": 1}), ("status", "in_progress")]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                e.verify(self.sha, 8, dict(self.run, **{key: value}), self.jobs)
    def test_missing_architecture(self):
        self.jobs["jobs"].pop()
        with self.assertRaises(ValueError):
            e.verify(self.sha, 8, self.run, self.jobs)
    def test_wrong_job_attempt(self):
        self.jobs["jobs"][0]["run_attempt"] = 2
        with self.assertRaises(ValueError):
            e.verify(self.sha, 8, self.run, self.jobs)
    def test_skipped_required_step(self):
        self.jobs["jobs"][0]["steps"][0]["conclusion"] = "skipped"
        with self.assertRaises(ValueError):
            e.verify(self.sha, 8, self.run, self.jobs)
    def test_symbolic_revision(self):
        with self.assertRaises(ValueError):
            e.verify("main", 8, self.run, self.jobs)
