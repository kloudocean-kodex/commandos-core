import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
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
        self.jobs = {"total_count": 4, "jobs": [self.make_job(name) for name in sorted(e.JOBS)]}

    def make_job(self, name):
        required_steps = e.TEST_STEPS if name in e.TEST_JOBS else e.PACKAGE_STEPS
        return dict(name=name, run_id=8, run_attempt=1, head_sha=self.sha, status="completed",
                    conclusion="success", steps=[dict(name=s, status="completed", conclusion="success")
                                                 for s in sorted(required_steps)])

    def test_positive_not_authorization(self):
        result = e.verify(self.sha, 8, self.run, self.jobs)
        self.assertFalse(result["deployment_authorized"])
        self.assertEqual(result["run_attempt"], 1)

    def test_requested_attempt_is_bound_to_run_and_jobs(self):
        self.assertEqual(e.verify(self.sha, 8, self.run, self.jobs,
                                  expected_attempt=1)["run_attempt"], 1)
        with self.assertRaises(ValueError):
            e.verify(self.sha, 8, self.run, self.jobs, expected_attempt=2)

    def test_exact_attempt_endpoint_is_used(self):
        with patch.object(e, "fetch", side_effect=(self.run, self.jobs)) as fetch:
            result = e.verify_run(self.sha, 8, 1)
        self.assertEqual(result["run_attempt"], 1)
        self.assertEqual(fetch.call_args_list[0].args[0], "/actions/runs/8/attempts/1")
        self.assertEqual(fetch.call_args_list[1].args[0], "/actions/runs/8/attempts/1/jobs?per_page=100")
    def test_wrong_run_fields(self):
        for key, value in [("head_sha", "b"*40), ("workflow_id", 1), ("event", "pull_request"),
                           ("head_branch", "other"), ("conclusion", "failure"), ("run_attempt", 0),
                           ("actor", {"id": 1}), ("head_repository", {"id": 1}),
                           ("repository", {"id": 1}), ("status", "in_progress")]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                e.verify(self.sha, 8, dict(self.run, **{key: value}), self.jobs)
    def test_missing_architecture(self):
        self.jobs["jobs"].remove(next(j for j in self.jobs["jobs"] if j["name"] == "tests (ubuntu-24.04-arm)"))
        with self.assertRaises(ValueError):
            e.verify(self.sha, 8, self.run, self.jobs)

    def test_missing_package_job(self):
        self.jobs["jobs"].remove(next(j for j in self.jobs["jobs"] if j["name"] == "package (ubuntu-24.04-arm)"))
        with self.assertRaises(ValueError):
            e.verify(self.sha, 8, self.run, self.jobs)

    def test_wrong_job_attempt(self):
        self.jobs["jobs"][0]["run_attempt"] = 2
        with self.assertRaises(ValueError):
            e.verify(self.sha, 8, self.run, self.jobs)

    def test_job_from_another_run_is_rejected(self):
        self.jobs["jobs"][0]["run_id"] = 9
        with self.assertRaises(ValueError):
            e.verify(self.sha, 8, self.run, self.jobs)

    def test_job_from_another_revision_is_rejected(self):
        self.jobs["jobs"][0]["head_sha"] = "c" * 40
        with self.assertRaises(ValueError):
            e.verify(self.sha, 8, self.run, self.jobs)

    def test_failed_workflow_run(self):
        self.run["conclusion"] = "failure"
        with self.assertRaises(ValueError):
            e.verify(self.sha, 8, self.run, self.jobs)

    def test_skipped_required_step(self):
        test_job = next(j for j in self.jobs["jobs"] if j["name"] == "tests (ubuntu-24.04)")
        test_job["steps"][0]["conclusion"] = "skipped"
        with self.assertRaises(ValueError):
            e.verify(self.sha, 8, self.run, self.jobs)

    def test_failed_package_attestation(self):
        package_job = next(j for j in self.jobs["jobs"] if j["name"] == "package (ubuntu-24.04)")
        attestation = next(s for s in package_job["steps"] if s["name"] == "Attest exact uploaded package digest")
        attestation["conclusion"] = "failure"
        with self.assertRaises(ValueError):
            e.verify(self.sha, 8, self.run, self.jobs)

    def test_legacy_two_job_run_is_rejected(self):
        self.jobs = {"total_count": 2, "jobs": [j for j in self.jobs["jobs"] if j["name"] in e.TEST_JOBS]}
        with self.assertRaises(ValueError):
            e.verify(self.sha, 8, self.run, self.jobs)

    def test_symbolic_revision(self):
        with self.assertRaises(ValueError):
            e.verify("main", 8, self.run, self.jobs)
