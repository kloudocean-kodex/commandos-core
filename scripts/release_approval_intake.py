"""Opt-in protected-review intake for the existing RELEASE timer.

Called only while the controller lock is held. A local owner policy is required;
there is no public task route, new scheduler, credential store or activation API.
"""
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from approval_evidence import validate as validate_approval, PATH
from release_evidence import fetch, verify, WORKFLOW_ID, BRANCH

POLICY = "approval-policy.json"
JOURNAL = "approval-consumption.json"
MAX_BYTES = 32000


class ApprovalHold(ValueError):
    """An incomplete privileged transaction needs reconciliation before release."""


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ApprovalHold("Duplicate approval field")
        result[key] = value
    return result


def _read(path, *, optional=False):
    try:
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise ApprovalHold("Unsafe approval path")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if optional:
            return None
        raise ApprovalHold("Missing approval evidence")
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ApprovalHold("Owner-only approval file required")
        raw = stream.read(MAX_BYTES + 1)
    if not raw or len(raw) > MAX_BYTES:
        raise ApprovalHold("Approval file exceeds bounds")
    return raw


def _document(path, *, optional=False):
    raw = _read(path, optional=optional)
    if raw is None:
        return None
    result = json.loads(raw, object_pairs_hook=_object)
    if not isinstance(result, dict):
        raise ApprovalHold("Approval object required")
    return result


def _write(path, raw):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".approval-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _record(path, value):
    _write(path, (json.dumps(value, sort_keys=True) + "\n").encode())


def _revision(raw):
    value = raw.decode("ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ApprovalHold("Invalid release revision")
    return value


def _runs(document):
    rows = document.get("workflow_runs") if isinstance(document, dict) else None
    if not isinstance(rows, list) or len(rows) > 5 or any(not isinstance(row, dict) for row in rows):
        raise ApprovalHold("Invalid bounded workflow response")
    if any(type(row.get("id")) is not int or row["id"] <= 0 for row in rows):
        raise ApprovalHold("Invalid workflow identity")
    if len({row["id"] for row in rows}) != len(rows):
        raise ApprovalHold("Duplicate workflow identity")
    return sorted(rows, key=lambda row: row["id"], reverse=True)


def _ci(target, fetch_json):
    rows = _runs(fetch_json(f"/actions/workflows/{WORKFLOW_ID}/runs?event=push&branch={BRANCH}&head_sha={target}&per_page=5"))
    for row in rows:
        if row.get("head_sha") != target or row.get("status") != "completed" or row.get("conclusion") != "success":
            continue
        run_id, attempt = row["id"], row.get("run_attempt")
        if type(attempt) is not int or attempt < 1:
            raise ApprovalHold("Invalid CI attempt")
        run = fetch_json(f"/actions/runs/{run_id}/attempts/{attempt}")
        jobs = fetch_json(f"/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
        return verify(target, run_id, run, jobs, expected_attempt=attempt)
    raise ApprovalHold("No eligible exact release push")


def prepare_artifact(root, target, ci):
    """Import only after review authorization, using the existing pinned verifier."""
    import platform
    from activate_release import validate, verify_artifact_attestation, verify_extracted_artifact, ARTIFACT_ARCHIVE
    from import_release_artifact import import_artifact, download_artifact_archive
    from reconcile_release import verify_candidate_sources
    from release_controller import checkout

    architecture = {"aarch64": "ARM64", "arm64": "ARM64", "x86_64": "X64", "amd64": "X64"}.get(platform.machine().lower())
    if architecture is None:
        raise ApprovalHold("Unsupported release architecture")
    repo = root / "release-controller" / "checkout"
    checkout(repo, target)
    candidate = root / "releases" / target
    if not candidate.exists() and not candidate.is_symlink():
        artifacts = fetch(f"/actions/runs/{ci['run_id']}/artifacts?per_page=100")
        from activate_release import artifact_subject_name
        name = artifact_subject_name(target, architecture, ci["run_id"], ci["run_attempt"])
        rows = artifacts.get("artifacts") if isinstance(artifacts, dict) else None
        if not isinstance(rows, list) or artifacts.get("total_count") != len(rows) or len(rows) > 100:
            raise ApprovalHold("Incomplete artifact inventory")
        matches = [row for row in rows if isinstance(row, dict) and row.get("name") == name and row.get("expired") is False]
        if len(matches) != 1 or type(matches[0].get("id")) is not int:
            raise ApprovalHold("Missing exact architecture artifact")
        artifact_id = str(matches[0]["id"])
        with tempfile.TemporaryDirectory(prefix=".approved-artifact-", dir=repo.parent) as temporary:
            archive = download_artifact_archive(artifact_id, Path(temporary) / "artifact.zip",
                        repo=repo, commit=target, architecture=architecture,
                        run_id=ci["run_id"], run_attempt=ci["run_attempt"])
            import_artifact(repo, archive, root / "releases", target, architecture,
                            run_id=ci["run_id"], run_attempt=ci["run_attempt"], artifact_id=artifact_id)
    validate(candidate, target)
    verify_candidate_sources(repo, candidate, target)
    archive = candidate / ARTIFACT_ARCHIVE
    verify_extracted_artifact(candidate, archive, target, architecture)
    verify_artifact_attestation(archive, target, architecture,
                                run_id=ci["run_id"], run_attempt=ci["run_attempt"])


def _journal(document):
    if document is None:
        return
    keys = {"schema", "phase", "current", "target", "run_id", "last_consumed_run_id",
            "previous_consumed_run_id", "workflow_sha256", "ci_run_id", "ci_run_attempt"}
    if (set(document) != keys or type(document["schema"]) is not int or document["schema"] != 1
            or document["phase"] not in ("prepared", "consumed")
            or any(type(document[k]) is not int or document[k] < 1
                   for k in ("run_id", "ci_run_id", "ci_run_attempt"))
            or any(type(document[k]) is not int or document[k] < 0
                   for k in ("last_consumed_run_id", "previous_consumed_run_id"))
            or document["run_id"] <= document["previous_consumed_run_id"]
            or document["last_consumed_run_id"] != (document["run_id"] if document["phase"] == "consumed"
                                                    else document["previous_consumed_run_id"])):
        raise ApprovalHold("Invalid approval journal")
    for field, size in (("current", 40), ("target", 40), ("workflow_sha256", 64)):
        if not isinstance(document[field], str) or not re.fullmatch(r"[0-9a-f]{%d}" % size, document[field]):
            raise ApprovalHold("Invalid approval journal binding")
    if document["current"] == document["target"]:
        raise ApprovalHold("Invalid approval transition")


def _clock(clock):
    value = clock()
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ApprovalHold("Trusted UTC clock required")
    return value


def authorize_activation(root, *, current, target, receipt, fetch_json=fetch,
                         clock=lambda: datetime.now(timezone.utc)):
    """Final gate after checkout, artifact verification and runtime smoke tests.

    Called under the controller/coordinator/activation locks immediately before
    recording the runtime transaction and stopping services. Failure leaves the
    current runtime and services untouched. Validity is required when the runtime
    transaction begins; recovery of an already-started transaction is separate.
    """
    root = Path(root)
    control = root / "release-controller"
    policy = _document(control / POLICY)
    journal = _document(control / JOURNAL)
    _journal(journal)
    if policy.get("enabled") is not True:
        raise ApprovalHold("Activation approval disabled")
    if (journal["phase"] != "consumed" or journal["current"] != current
            or journal["target"] != target or journal["workflow_sha256"] != policy.get("workflow_sha256")
            or receipt.get("status") != "approved-release-armed"
            or any(receipt.get(k) != journal[k] for k in ("run_id", "target", "ci_run_id", "ci_run_attempt"))):
        raise ApprovalHold("Activation approval binding changed")
    before = _clock(clock)
    run = fetch_json(f"/actions/runs/{journal['run_id']}")
    reviews = fetch_json(f"/actions/runs/{journal['run_id']}/approvals")
    if not isinstance(run, dict) or run.get("id") != journal["run_id"]:
        raise ApprovalHold("Activation approval identity changed")
    blob = fetch_json(f"/contents/{PATH}?ref={target}")
    if (not isinstance(blob, dict) or blob.get("encoding") != "base64" or blob.get("type") != "file"
            or not isinstance(blob.get("content"), str) or len(blob["content"]) > 12000):
        raise ApprovalHold("Invalid activation workflow content")
    raw = base64.b64decode("".join(blob["content"].split()), validate=True)
    ci = _ci(target, fetch_json)
    if (ci["run_id"], ci["run_attempt"]) != (journal["ci_run_id"], journal["ci_run_attempt"]):
        raise ApprovalHold("Activation CI binding changed")
    now = _clock(clock)
    if now < before:
        raise ApprovalHold("Approval clock moved backwards")
    validate_approval(run, reviews, raw,
                     {**policy, "last_consumed_run_id": journal["previous_consumed_run_id"]},
                     current, target, now)
    info = control.stat()
    if (info.st_uid != os.geteuid() or info.st_mode & 0o077
            or _document(control / POLICY) != policy or _document(control / JOURNAL) != journal
            or _revision(_read(root / "runtime/installed-commit")) != current
            or _revision(_read(control / "desired-commit")) != target):
        raise ApprovalHold("Release authority changed before activation")
    return {"run_id": journal["run_id"], "authorized_at": now.isoformat(),
            "ci_run_id": ci["run_id"], "ci_run_attempt": ci["run_attempt"]}


def poll(root, *, current, controller_state, fetch_json=fetch,
         clock=lambda: datetime.now(timezone.utc),
         prepare=prepare_artifact, fault=lambda _phase: None):
    """Authorize and stage one transition; the existing controller activates it.

    The caller must hold release-controller/lock throughout this operation.
    Journal prepared -> desired pointer -> consumed is fsynced in that order.
    A crash after either write is revalidated on the next tick; an expired or
    disabled pending grant holds the release instead of silently authorizing it.
    """
    root = Path(root)
    control = root / "release-controller"
    policy = _document(control / POLICY, optional=True)
    journal = _document(control / JOURNAL, optional=True)
    _journal(journal)
    pending = journal is not None and journal.get("phase") == "prepared"
    if policy is None and journal is None:
        return {"status": "disabled"}
    info = control.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ApprovalHold("Owner-only approval directory required")
    actual = _revision(_read(root / "runtime" / "installed-commit"))
    desired = _revision(_read(control / "desired-commit"))
    # Consumption prevents replay; it does not allow a crash before activation
    # to bypass expiry, revocation or an exact current/target review.
    armed = (journal is not None and journal["phase"] == "consumed"
             and journal["current"] == current and desired == journal["target"])
    pending = pending or armed
    if policy is None or policy.get("enabled") is False:
        if pending:
            raise ApprovalHold("Pending approval disabled; owner reconciliation required")
        return {"status": "disabled"}
    if (set(policy) != {"schema", "enabled", "workflow_id", "environment_id", "workflow_sha256"}
            or type(policy["schema"]) is not int or policy["schema"] != 1 or policy["enabled"] is not True
            or any(type(policy[k]) is not int or policy[k] <= 0 for k in ("workflow_id", "environment_id"))
            or not isinstance(policy["workflow_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", policy["workflow_sha256"])):
        raise ApprovalHold("Invalid local approval policy")
    high_water = (journal["previous_consumed_run_id"] if pending else journal["last_consumed_run_id"]) if journal else 0
    if actual != current:
        raise ApprovalHold("Installed release changed")
    if controller_state.get("status") == "pending":
        raise ApprovalHold("Runtime recovery must complete first")
    if not pending and desired != current:
        return {"status": "existing-owner-transition-pending"}
    now = _clock(clock)
    if pending:
        if (journal.get("current") != current or journal.get("workflow_sha256") != policy["workflow_sha256"]
                or desired not in (current, journal.get("target"))
                or type(journal.get("run_id")) is not int or journal["run_id"] <= high_water):
            raise ApprovalHold("Pending approval context changed")
        rows = [fetch_json(f"/actions/runs/{journal['run_id']}/attempts/1")]
    else:
        rows = _runs(fetch_json(f"/actions/workflows/{policy['workflow_id']}/runs?event=workflow_dispatch&branch={BRANCH}&per_page=5"))
    for run in rows:
        run_id, target = run.get("id"), run.get("head_sha")
        if type(run_id) is not int or run_id <= high_water:
            continue
        if pending and run_id != journal["run_id"]:
            raise ApprovalHold("Pending approval identity changed")
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            continue
        if target == current:
            continue
        if not isinstance(target, str) or not re.fullmatch(r"[0-9a-f]{40}", target):
            raise ApprovalHold("Invalid approval target")
        if pending and target != journal.get("target"):
            raise ApprovalHold("Pending approval target changed")
        if controller_state.get("status") == "failed-recovered" and controller_state.get("target") == target:
            raise ApprovalHold("Failed target requires separate owner recovery")
        reviews = fetch_json(f"/actions/runs/{run_id}/approvals")
        if not isinstance(reviews, list) or len(reviews) > 100:
            raise ApprovalHold("Invalid approval reviews")
        blob = fetch_json(f"/contents/{PATH}?ref={target}")
        if not isinstance(blob, dict) or blob.get("encoding") != "base64" or blob.get("type") != "file" or not isinstance(blob.get("content"), str) or len(blob["content"]) > 12000:
            raise ApprovalHold("Invalid workflow content")
        raw = base64.b64decode("".join(blob["content"].split()), validate=True)
        validate_approval(run, reviews, raw, {**policy, "last_consumed_run_id": high_water}, current, target, now)
        ci = _ci(target, fetch_json)
        transaction = {"schema": 1, "phase": "prepared", "current": current, "target": target,
                       "run_id": run_id, "last_consumed_run_id": high_water,
                       "previous_consumed_run_id": high_water,
                       "workflow_sha256": policy["workflow_sha256"], "ci_run_id": ci["run_id"],
                       "ci_run_attempt": ci["run_attempt"]}
        if pending and (journal.get("ci_run_id"), journal.get("ci_run_attempt")) != (ci["run_id"], ci["run_attempt"]):
            raise ApprovalHold("Pending CI binding changed")
        _record(control / JOURNAL, transaction)
        fault("prepared")
        prepare(root, target, ci)
        # Recheck local authority and revision after network/artifact work.
        if _document(control / POLICY) != policy or _revision(_read(root / "runtime" / "installed-commit")) != current:
            raise ApprovalHold("Release authority changed during preparation")
        if _revision(_read(control / "desired-commit")) not in (current, target):
            raise ApprovalHold("Desired release changed during preparation")
        fresh_run = fetch_json(f"/actions/runs/{run_id}")
        fresh_reviews = fetch_json(f"/actions/runs/{run_id}/approvals")
        fresh_now = _clock(clock)
        if fresh_now < now:
            raise ApprovalHold("Approval clock moved backwards")
        if not isinstance(fresh_run, dict) or fresh_run.get("id") != run_id:
            raise ApprovalHold("Approval identity changed during preparation")
        validate_approval(fresh_run, fresh_reviews, raw,
                          {**policy, "last_consumed_run_id": high_water}, current, target, fresh_now)
        if _ci(target, fetch_json) != ci:
            raise ApprovalHold("CI evidence changed during preparation")
        final_now = _clock(clock)
        if final_now < fresh_now:
            raise ApprovalHold("Approval clock moved backwards")
        validate_approval(fresh_run, fresh_reviews, raw,
                          {**policy, "last_consumed_run_id": high_water}, current, target, final_now)
        if (_document(control / POLICY) != policy
                or _revision(_read(root / "runtime" / "installed-commit")) != current
                or _revision(_read(control / "desired-commit")) not in (current, target)):
            raise ApprovalHold("Release authority changed before arming")
        _write(control / "desired-commit", (target + "\n").encode("ascii"))
        fault("desired")
        transaction.update(phase="consumed", last_consumed_run_id=run_id)
        _record(control / JOURNAL, transaction)
        fault("consumed")
        return {"status": "approved-release-armed", "run_id": run_id, "target": target,
                "ci_run_id": ci["run_id"], "ci_run_attempt": ci["run_attempt"]}
    if pending:
        raise ApprovalHold("Pending approval no longer eligible")
    return {"status": "awaiting-explicit-owner-review"}
