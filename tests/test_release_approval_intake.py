"""Exercise real review/CI validators against isolated durable controller state."""
import base64
import copy
import datetime as dt
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import approval_evidence as approval
import release_evidence as release
import release_approval_intake as m
import release_controller as controller


class ArtifactPreparationTests(unittest.TestCase):
    def test_downloaded_archive_is_imported_using_existing_checkout(self):
        import activate_release
        import import_release_artifact as importer
        import reconcile_release
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "release-controller").mkdir()
            target = "b" * 40
            ci = {"run_id": 21, "run_attempt": 1}
            name = activate_release.artifact_subject_name(target, "X64", 21, 1)
            def download(_artifact_id, destination, **_kwargs):
                destination.write_bytes(b"isolated archive")
                return destination
            def import_archive(repo, archive, releases, commit, architecture, **kwargs):
                self.assertEqual(repo, root / "release-controller/checkout")
                self.assertEqual(archive.read_bytes(), b"isolated archive")
                self.assertEqual((commit, architecture, kwargs["artifact_id"]), (target, "X64", "31"))
            with patch("platform.machine", return_value="x86_64"), \
                    patch.object(controller, "checkout"), \
                    patch.object(m, "fetch", return_value={"total_count": 1, "artifacts": [
                        {"name": name, "id": 31, "expired": False}]}), \
                    patch.object(importer, "download_artifact_archive", side_effect=download) as downloaded, \
                    patch.object(importer, "import_artifact", side_effect=import_archive) as imported, \
                    patch.object(activate_release, "validate"), \
                    patch.object(reconcile_release, "verify_candidate_sources"), \
                    patch.object(activate_release, "verify_extracted_artifact"), \
                    patch.object(activate_release, "verify_artifact_attestation") as verified:
                m.prepare_artifact(root, target, ci)
                downloaded.assert_called_once()
                imported.assert_called_once()
                self.assertEqual(verified.call_args.kwargs, ci)


@unittest.skipUnless(sys.platform == "linux", "uses Linux permissions, fsync and controller locks")
class ApprovalIntakeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.control = self.root / "release-controller"
        self.control.mkdir(mode=0o700)
        (self.root / "runtime").mkdir(mode=0o700)
        self.old, self.new = "a" * 40, "b" * 40
        self.desired = self.control / "desired-commit"
        self.marker = self.root / "runtime/installed-commit"
        self.put(self.desired, self.old)
        self.put(self.marker, self.old)
        self.now = dt.datetime(2026, 12, 16, tzinfo=dt.timezone.utc)
        self.raw = b"trusted approval workflow"
        self.policy = dict(schema=1, enabled=True, workflow_id=11, environment_id=12,
                           workflow_sha256=hashlib.sha256(self.raw).hexdigest())
        self.save_policy()
        self.run = dict(id=13, workflow_id=11, path=approval.PATH, event="workflow_dispatch",
                        head_branch=release.BRANCH, head_sha=self.new, status="completed",
                        conclusion="success", run_attempt=1, created_at=self.now.isoformat(),
                        repository={"id": release.REPO_ID}, head_repository={"id": release.REPO_ID},
                        actor={"id": release.OWNER_ID})
        self.reviews = [dict(state="approved", user={"id": release.OWNER_ID},
                            comment=f"APPROVE {self.old} -> {self.new}",
                            environments=[{"id": 12, "name": approval.ENVIRONMENT}])]
        self.ci = dict(self.run, id=21, workflow_id=release.WORKFLOW_ID,
                       path=".github/workflows/verification.yml", event="push")
        self.jobs = {"total_count": 4, "jobs": [dict(
            name=name, run_id=21, run_attempt=1, head_sha=self.new,
            status="completed", conclusion="success", steps=[dict(name=step,
                status="completed", conclusion="success") for step in
                (release.TEST_STEPS if name in release.TEST_JOBS else release.PACKAGE_STEPS)])
            for name in sorted(release.JOBS)]}
        self.prepare = Mock()
        self.fetch = Mock(side_effect=self.response)

    def put(self, path, raw):
        path.write_text(raw)
        path.chmod(0o600)

    def save_policy(self):
        self.put(self.control / m.POLICY, json.dumps(self.policy))

    def response(self, path):
        if path.startswith("/actions/workflows/11/runs?"):
            result = {"workflow_runs": [self.run]}
        elif path in ("/actions/runs/13", "/actions/runs/13/attempts/1"):
            result = self.run
        elif path == "/actions/runs/13/approvals":
            result = self.reviews
        elif path.startswith("/contents/"):
            result = dict(type="file", encoding="base64", content=base64.b64encode(self.raw).decode())
        elif path.startswith(f"/actions/workflows/{release.WORKFLOW_ID}/runs?"):
            result = {"workflow_runs": [self.ci]}
        elif path.startswith("/actions/runs/21/attempts/") and "/jobs?" not in path:
            result = self.ci
        elif path.startswith("/actions/runs/21/attempts/") and path.endswith("/jobs?per_page=100"):
            result = self.jobs
        else:
            raise AssertionError(path)
        return copy.deepcopy(result)

    def poll(self, **kwargs):
        return m.poll(self.root, current=self.old, controller_state={}, fetch_json=self.fetch,
                      clock=lambda: self.now, prepare=self.prepare, **kwargs)

    def journal(self):
        return json.loads((self.control / m.JOURNAL).read_text())

    def assert_unarmed(self):
        self.assertEqual(self.desired.read_text(), self.old)

    def test_positive_and_replay_after_install(self):
        result = self.poll()
        self.assertEqual(result["status"], "approved-release-armed")
        self.assertEqual(self.desired.read_text().strip(), self.new)
        self.assertEqual(self.journal()["last_consumed_run_id"], 13)
        self.put(self.marker, self.new)
        self.assertEqual(m.poll(self.root, current=self.new, controller_state={},
            fetch_json=self.fetch, clock=lambda: self.now, prepare=self.prepare)["status"],
            "awaiting-explicit-owner-review")
        self.prepare.assert_called_once()
        self.assertEqual((self.control / m.JOURNAL).stat().st_mode & 0o777, 0o600)

    def test_missing_policy_and_disabled_policy_do_no_network(self):
        (self.control / m.POLICY).unlink()
        self.assertEqual(self.poll()["status"], "disabled")
        self.policy["enabled"] = False
        self.save_policy()
        self.assertEqual(self.poll()["status"], "disabled")
        self.fetch.assert_not_called()
        self.prepare.assert_not_called()

    def test_wrong_review_workflow_environment_sha_actor_and_rerun(self):
        changes = [(self.reviews[0], "state", "rejected"),
                   (self.reviews[0], "comment", "APPROVE anything"),
                   (self.reviews[0]["user"], "id", 999),
                   (self.reviews[0]["environments"][0], "id", 999),
                   (self.run, "workflow_id", 999), (self.run, "head_sha", "c" * 40),
                   (self.run, "head_branch", "main"), (self.run, "run_attempt", 2),
                   (self.run["actor"], "id", 999)]
        for obj, key, wrong in changes:
            with self.subTest(key=key, wrong=wrong):
                previous = obj[key]
                obj[key] = wrong
                with self.assertRaises(ValueError):
                    self.poll()
                obj[key] = previous
                self.assert_unarmed()
        self.prepare.assert_not_called()

    def test_untrusted_workflow_and_ambiguous_review(self):
        self.raw += b"changed"
        with self.assertRaisesRegex(ValueError, "untrusted workflow"):
            self.poll()
        self.raw = b"trusted approval workflow"
        self.reviews.append(copy.deepcopy(self.reviews[0]))
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.poll()
        self.assert_unarmed()

    def test_ci_branch_attempt_and_matrix_fail_before_staging(self):
        for obj, key, wrong in ((self.ci, "head_branch", "main"),
                                (self.jobs["jobs"][0], "run_attempt", 2),
                                (self.jobs["jobs"][0], "conclusion", "failure")):
            with self.subTest(key=key):
                previous, obj[key] = obj[key], wrong
                with self.assertRaises(ValueError):
                    self.poll()
                obj[key] = previous
        self.prepare.assert_not_called()
        self.assert_unarmed()

    def test_expiry_during_staging_is_held(self):
        self.prepare.side_effect = lambda *_: setattr(self, "now", self.now + dt.timedelta(days=2))
        with self.assertRaisesRegex(ValueError, "expired"):
            self.poll()
        self.assert_unarmed()
        self.assertEqual(self.journal()["phase"], "prepared")

    def test_review_revoked_or_rerun_during_staging_is_held(self):
        for obj, key, value in ((self.reviews[0], "state", "rejected"), (self.run, "run_attempt", 2)):
            with self.subTest(key=key):
                previous = obj[key]
                self.prepare.side_effect = lambda *_, obj=obj, key=key, value=value: obj.update({key: value})
                with self.assertRaises(ValueError):
                    self.poll()
                self.assert_unarmed()
                obj[key] = previous

    def test_policy_disabled_during_staging_is_held(self):
        def disable(*_):
            self.policy["enabled"] = False
            self.save_policy()
        self.prepare.side_effect = disable
        with self.assertRaisesRegex(ValueError, "authority changed"):
            self.poll()
        self.assert_unarmed()

    def test_clock_rollback_is_held(self):
        self.prepare.side_effect = lambda *_: setattr(self, "now", self.now - dt.timedelta(seconds=1))
        with self.assertRaisesRegex(ValueError, "clock moved backwards"):
            self.poll()
        self.assert_unarmed()

    def test_artifact_failure_stays_prepared_and_retries_safely(self):
        self.prepare.side_effect = ValueError("bad signature")
        with self.assertRaisesRegex(ValueError, "signature"):
            self.poll()
        self.assert_unarmed()
        self.assertEqual(self.journal()["phase"], "prepared")
        self.prepare.side_effect = None
        self.assertEqual(self.poll()["status"], "approved-release-armed")

    def test_interrupted_writes_revalidate_without_losing_replay_watermark(self):
        for phase in ("prepared", "desired", "consumed"):
            with self.subTest(phase=phase):
                journal = self.control / m.JOURNAL
                if journal.exists():
                    journal.unlink()
                self.put(self.desired, self.old)
                def crash(at):
                    if at == phase:
                        raise RuntimeError("interruption")
                with self.assertRaisesRegex(RuntimeError, "interruption"):
                    self.poll(fault=crash)
                self.assertEqual(self.poll()["status"], "approved-release-armed")
                self.assertEqual(self.journal()["last_consumed_run_id"], 13)

    def test_hard_kill_before_activation_cannot_bypass_expiry_or_disable(self):
        for phase in ("prepared", "desired", "consumed"):
            with self.subTest(phase=phase):
                journal = self.control / m.JOURNAL
                if journal.exists():
                    journal.unlink()
                self.put(self.desired, self.old)
                self.policy["enabled"] = True
                self.save_policy()
                self.now = dt.datetime(2026, 12, 16, tzinfo=dt.timezone.utc)
                def child():
                    self.poll(fault=lambda at: os._exit(86) if at == phase else None)
                process = multiprocessing.get_context("fork").Process(target=child)
                process.start()
                process.join(timeout=10)
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=5)
                    self.fail("did not reach crash boundary")
                self.assertEqual(process.exitcode, 86)
                self.now += dt.timedelta(days=2)
                with self.assertRaisesRegex(ValueError, "expired"):
                    self.poll()
                self.policy["enabled"] = False
                self.save_policy()
                with self.assertRaisesRegex(ValueError, "disabled"):
                    self.poll()

    def test_pending_exact_ci_cannot_change(self):
        self.prepare.side_effect = ValueError("interrupted")
        with self.assertRaises(ValueError):
            self.poll()
        self.ci["run_attempt"] = 2
        for row in self.jobs["jobs"]:
            row["run_attempt"] = 2
        with self.assertRaises(ValueError):
            self.poll()
        self.assert_unarmed()

    def test_unrelated_local_transition_is_preserved(self):
        self.put(self.desired, "c" * 40)
        self.assertEqual(self.poll()["status"], "existing-owner-transition-pending")
        self.fetch.assert_not_called()

    def test_failed_target_and_installed_drift_are_held(self):
        with self.assertRaisesRegex(ValueError, "separate owner recovery"):
            m.poll(self.root, current=self.old, controller_state={"status": "failed-recovered", "target": self.new},
                   fetch_json=self.fetch, clock=lambda: self.now, prepare=self.prepare)
        self.put(self.marker, "c" * 40)
        with self.assertRaisesRegex(ValueError, "Installed release changed"):
            self.poll()
        self.prepare.assert_not_called()

    def test_unsafe_policy_and_directory_are_held(self):
        path = self.control / m.POLICY
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "Owner-only approval file"):
            self.poll()
        path.chmod(0o600)
        self.control.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "Owner-only approval directory"):
            self.poll()
        self.control.chmod(0o700)
        path.unlink()
        path.symlink_to(self.marker)
        with self.assertRaisesRegex(ValueError, "Unsafe approval path"):
            self.poll()
        self.fetch.assert_not_called()

    def test_duplicate_or_malformed_journal_is_held(self):
        self.put(self.control / m.JOURNAL, '{"schema":1,"schema":1}')
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.poll()
        self.put(self.control / m.JOURNAL, '{"schema":1,"phase":"consumed"}')
        with self.assertRaisesRegex(ValueError, "Invalid approval journal"):
            self.poll()
        self.fetch.assert_not_called()

    def test_controller_holds_existing_lock_through_intake_and_activates_once(self):
        import fcntl
        real_poll = m.poll
        real_authorize = m.authorize_activation
        def intake(root, **kwargs):
            with (self.control / "lock").open("a") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return real_poll(root, **kwargs, fetch_json=self.fetch,
                             clock=lambda: self.now, prepare=self.prepare)
        with patch.object(m, "poll", side_effect=intake), patch.object(controller, "checkout"), \
                patch.object(controller, "ctl"), patch.object(controller, "reconcile") as reconcile, \
                patch.object(m, "authorize_activation", side_effect=lambda root, **kwargs:
                    real_authorize(root, **kwargs, fetch_json=self.fetch, clock=lambda: self.now)):
            def activate(*_args, **kwargs):
                kwargs["authorize"]()
                self.assertEqual(json.loads((self.control / "state.json").read_text())["status"], "pending")
                self.put(self.marker, self.new)
            reconcile.side_effect = activate
            self.assertEqual(controller.tick(self.root)["status"], "activated")
            self.assertEqual(controller.tick(self.root)["status"], "already-installed")
            reconcile.assert_called_once()

    def test_final_gate_binds_receipt_and_checks_expiry_after_preparation(self):
        receipt = self.poll()
        kwargs = dict(current=self.old, target=self.new, receipt=receipt,
                      fetch_json=self.fetch, clock=lambda: self.now)
        result = m.authorize_activation(self.root, **kwargs)
        self.assertEqual(result["run_id"], 13)
        receipt["ci_run_attempt"] = 2
        with self.assertRaisesRegex(ValueError, "binding changed"):
            m.authorize_activation(self.root, **kwargs)
        receipt["ci_run_attempt"] = 1
        self.now += dt.timedelta(days=2)
        with self.assertRaisesRegex(ValueError, "expired"):
            m.authorize_activation(self.root, **kwargs)
        self.assertEqual(self.marker.read_text(), self.old)

    def test_expiry_revocation_and_disable_during_checkout_do_not_touch_runtime(self):
        real_poll, real_authorize = m.poll, m.authorize_activation
        for change in ("expiry", "review", "policy"):
            with self.subTest(change=change):
                self.put(self.desired, self.old)
                journal = self.control / m.JOURNAL
                if journal.exists():
                    journal.unlink()
                self.now = dt.datetime(2026, 12, 16, tzinfo=dt.timezone.utc)
                self.reviews[0]["state"] = "approved"
                self.policy["enabled"] = True
                self.save_policy()
                def delay(*_):
                    if change == "expiry":
                        self.now += dt.timedelta(days=2)
                    elif change == "review":
                        self.reviews[0]["state"] = "rejected"
                    else:
                        self.policy["enabled"] = False
                        self.save_policy()
                with patch.object(m, "poll", side_effect=lambda root, **kwargs:
                        real_poll(root, **kwargs, fetch_json=self.fetch, clock=lambda: self.now, prepare=self.prepare)), \
                        patch.object(m, "authorize_activation", side_effect=lambda root, **kwargs:
                        real_authorize(root, **kwargs, fetch_json=self.fetch, clock=lambda: self.now)), \
                        patch.object(controller, "checkout", side_effect=delay), \
                        patch.object(controller, "reconcile", side_effect=lambda *args, **kwargs: kwargs["authorize"]()), \
                        patch.object(controller, "ctl") as ctl, patch.object(controller, "recover") as recover:
                    with self.assertRaises(ValueError):
                        controller.tick(self.root)
                    ctl.assert_not_called()
                    recover.assert_not_called()
                    self.assertEqual(self.marker.read_text(), self.old)
                    self.assertFalse((self.control / "state.json").exists())
