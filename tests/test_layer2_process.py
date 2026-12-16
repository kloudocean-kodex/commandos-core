"""Terminate a real local worker process at the receipt-to-ledger boundary."""

from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

project_root = Path(__file__).resolve().parents[1]
runtime_path = project_root / "runtime"
if runtime_path.is_dir():
    sys.path[:0] = [str(runtime_path), str(project_root / "tools")]
else:
    sys.path.insert(0, str(project_root / "scripts"))

from layer2_catalog import Catalog
from layer2_demo import fixture
from layer2_sources import Grant, MemberPin, Resolver
from layer2_worker import LocalLayer2, OPERATION, WORKER
import nexus_heartbeat
import private_task_ledger


OWNER = "fixture-owner"
PHRASE = "exact orchard phrase"
START = 1000
LEASE_EXPIRY = 1060
RETRY_TIME = 1090
DEADLINE = 1300
TIMEOUT = 25


def _receipt_boundary(root, db, lease, exec_id, _now, *, status, result, result_sha256):
    """Confirm the real worker finished output I/O, then wait for process kill."""
    if status != "succeeded" or result != f"outputs/{exec_id}.json":
        raise AssertionError("Worker did not reach the successful receipt boundary")
    output = root / "outputs" / f"{exec_id}.json"
    if sha256(output.read_bytes()).hexdigest() != result_sha256:
        raise AssertionError("Receipt bytes do not match the ledger-bound hash")
    execution = private_task_ledger.get_execution(db, tenant=lease.tenant, exec_id=exec_id)
    if execution["status"] != "running":
        raise AssertionError("Execution was already finalized")
    pending = root / "boundary.pending"
    pending.write_text(json.dumps({
        "pid": os.getpid(), "task_id": lease.task_id, "exec_id": exec_id,
        "receipt_sha256": result_sha256,
    }), encoding="utf-8")
    os.replace(pending, root / "boundary.json")
    sys.stdin.buffer.read(1)
    raise AssertionError("Interruption child was released instead of terminated")


def _record_state(worker, pin, job):
    ledger = worker.ledger
    row = ledger.execute(
        "SELECT task_id FROM private_tasks WHERE tenant=? AND employee=? AND operation=? AND idempotency_key=?",
        (pin.tenant, WORKER, OPERATION, worker.task_key(pin)),
    ).fetchone()
    scope = dict(tenant=pin.tenant, employee=WORKER, operation=OPERATION, task_id=row[0])
    history = private_task_ledger.execution_history(ledger, **scope)
    return {
        "pid": os.getpid(),
        "job": job,
        "catalogue": worker.catalog.status(pin.tenant),
        "dashboard": worker.dashboard(OWNER, pin.tenant, snapshot=pin.snapshot),
        "search": [
            [row["start"], row["sha256"]]
            for row in worker.search(OWNER, pin.tenant, PHRASE, snapshot=pin.snapshot)
        ],
        "ledger_completed": private_task_ledger.completed_receipt(ledger, **scope) is not None,
        "history": [
            [item["attempt"], item["status"], item["error_type"]] for item in history
        ],
    }


def _child(root, action, now):
    if os.name == "posix":
        os.umask(0o077)
    pin = MemberPin(**json.loads((root / "source.json").read_text(encoding="utf-8")))
    grant = Grant(pin.tenant, frozenset({"ingest", "retrieve", "status"}), 2000, pin.snapshot)

    def clock():
        return now

    resolver = Resolver(
        source_root=root / "sources", scratch_root=root / "scratch",
        members={(pin.tenant, pin.snapshot): pin},
        grants=lambda principal: (grant,) if principal == OWNER else (),
        clock=clock,
    )
    with closing(sqlite3.connect(root / "catalog.sqlite")) as catalogue, closing(
        sqlite3.connect(root / "ledger.sqlite")
    ) as ledger:
        private_task_ledger.initialize(ledger)
        worker = LocalLayer2(catalog=Catalog(catalogue), ledger=ledger, resolver=resolver,
                             output_directory=root / "outputs")

        def run():
            return worker.run_ingest(OWNER, pin.tenant, pin.snapshot, now=now,
                                     deadline=DEADLINE, clock=clock)

        if action == "interrupt":
            def boundary(*args, **kwargs):
                _receipt_boundary(root, *args, **kwargs)

            with patch.object(nexus_heartbeat.ledger, "close_execution", side_effect=boundary):
                run()
            raise AssertionError("Worker was expected to block before ledger finalization")
        if action == "inspect":
            return _record_state(worker, pin, None)
        if action != "resume":
            raise AssertionError("Unknown test child action")

        def forbid_io(*_args, **_kwargs):
            raise AssertionError("A sealed synthetic source was opened or parsed again")

        with patch.object(resolver, "open_member", side_effect=forbid_io) as opened, patch.dict(
            worker.parsers, {pin.format: forbid_io}
        ):
            job = run()
            opened.assert_not_called()
        return _record_state(worker, pin, job)


class Layer2ProcessRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="commandos-layer2-process-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for folder in ("sources", "scratch", "outputs"):
            (self.root / folder).mkdir(mode=0o700)
        pin = fixture(self.root / "sources", "process-fixture", 2)
        (self.root / "source.json").write_text(json.dumps(asdict(pin)), encoding="utf-8")

    def command(self, action, now):
        return [sys.executable, "-I", "-S", "-B", str(Path(__file__).resolve()), "--child",
                str(self.root), action, str(now)]

    def run_child(self, action, now):
        completed = subprocess.run(self.command(action, now), cwd=self.root, capture_output=True,
                                   encoding="utf-8", timeout=TIMEOUT, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        state = json.loads(completed.stdout)
        self.assertNotEqual(state["pid"], os.getpid())
        return state

    def terminate_at_boundary(self):
        marker = self.root / "boundary.json"
        child = subprocess.Popen(self.command("interrupt", START), cwd=self.root,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + TIMEOUT
            while not marker.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            intercepted = marker.is_file() and child.poll() is None
        finally:
            if child.poll() is None:
                child.kill()
            stdout, stderr = child.communicate(timeout=TIMEOUT)
        self.assertTrue(intercepted, (child.returncode, stdout, stderr))
        if os.name == "posix":
            self.assertEqual(child.returncode, -signal.SIGKILL)
        else:
            self.assertNotEqual(child.returncode, 0)
        boundary = json.loads(marker.read_text(encoding="utf-8"))
        self.assertEqual(boundary["pid"], child.pid)
        self.assertNotEqual(boundary["pid"], os.getpid())
        return boundary

    def assert_visibility(self, state, *, visible):
        expected_versions = int(visible)
        self.assertEqual(state["catalogue"]["published"], 1)
        self.assertEqual(state["catalogue"]["staged"], 0)
        self.assertEqual(state["catalogue"]["records"], 2)
        self.assertEqual(state["dashboard"], {"visible_versions": expected_versions,
                                              "visible_records": 2 * expected_versions})
        self.assertEqual(len(state["search"]), 2 * expected_versions)

    def test_killed_worker_reopens_recovers_once_and_requires_trusted_receipt(self):
        boundary = self.terminate_at_boundary()
        orphan = self.root / "outputs" / f"{boundary['exec_id']}.json"
        self.assertEqual(sha256(orphan.read_bytes()).hexdigest(), boundary["receipt_sha256"])

        before = self.run_child("inspect", START + 1)
        self.assert_visibility(before, visible=False)
        self.assertFalse(before["ledger_completed"])
        self.assertEqual(before["history"], [[1, "running", None]])

        waiting = self.run_child("resume", LEASE_EXPIRY)
        self.assert_visibility(waiting, visible=False)
        self.assertEqual(waiting["job"]["status"], "waiting")
        self.assertFalse(waiting["ledger_completed"])
        self.assertEqual(waiting["history"], [[1, "failed", "LeaseExpired"]])

        recovered = self.run_child("resume", RETRY_TIME)
        self.assert_visibility(recovered, visible=True)
        self.assertTrue(recovered["ledger_completed"])
        job = recovered["job"]
        self.assertEqual((job["task_id"], job["status"], job["attempt"]),
                         (boundary["task_id"], "succeeded", 2))
        self.assertEqual(recovered["history"], [[1, "failed", "LeaseExpired"], [2, "succeeded", None]])
        self.assertNotEqual(recovered["search"][0][0], recovered["search"][1][0])
        self.assertEqual(recovered["search"][0][1], recovered["search"][1][1])

        active = self.root / "outputs" / f"{job['exec_id']}.json"
        self.assertNotEqual(active, orphan)
        self.assertEqual(active.read_bytes(), orphan.read_bytes())
        replay = self.run_child("resume", RETRY_TIME + 1)
        self.assert_visibility(replay, visible=True)
        self.assertTrue(replay["job"]["duplicate"])
        self.assertEqual(replay["job"]["exec_id"], job["exec_id"])
        self.assertEqual(replay["history"], recovered["history"])

        active.write_bytes(b'{"state":"corrupt"}')
        for damage in ("corrupt", "missing"):
            with self.subTest(damage=damage):
                if damage == "missing":
                    active.unlink()
                closed = self.run_child("resume", RETRY_TIME + 2)
                self.assert_visibility(closed, visible=False)
                self.assertTrue(closed["ledger_completed"])
                self.assertEqual(closed["job"]["status"], "evidence_missing")
                self.assertEqual(closed["history"], recovered["history"])
                self.assertEqual(sha256(orphan.read_bytes()).hexdigest(), boundary["receipt_sha256"])


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--child":
        print(json.dumps(_child(Path(sys.argv[2]), sys.argv[3], int(sys.argv[4])), sort_keys=True))
    else:
        unittest.main()
