# Codex handover — CommandOS Layer 1 Phase 1A

Draft only. Do not merge this pull request. Do not set `desired-commit` from this document's examples until CI for the exact SHA is green and you have reviewed it. This change does not deploy itself, does not add secrets, and does not add paid resources.

Nothing in this file is a Layer 1 runtime PASS. The tests prove the code paths on the machine that runs them. PASS for L1-01, L1-05, L1-11, L1-12, L1-13, L1-14, L1-15, L1-16, and L1-18 still requires the same evidence on Nexus.

## What this revision adds

The private task ledger from draft PR #12 remains the only queue (`private_tasks`: leases, at most 5 attempts, backoff `30 * 2^(attempt-1)` seconds). `execution_records` stores observations of those attempts. It has no queued state and cannot exist without a task row.

The public healthcheck reply now adds CPU, RAM, disk, uptime, OS, systemd `is-active` for the Nexus timer, the Nexus service, and the heartbeat timer, the deployed revision, and `Spend_usd: 0`. Other jobs stay pass/fail only.

`systemd/commandos-heartbeat.timer` uses the same five-minute `OnCalendar=*:0/5` pattern as the release timer. Each tick runs `nexus_heartbeat.py`, which enqueues `nexus.heartbeat` on the ledger and writes one execution record. GitHub Actions cron is not the scheduler.

## Why `growth-daily.yml` has no scheduled runs

Checked against GitHub on 2026-12-06: workflow `growth-daily.yml` (id 441969597) is `active` on the default branch `main` since commit `32d5a06` (2026-12-05T12:16:03Z). Its cron is `17 3 * * *` (03:17 UTC). The only run is the push that added the file, run 47518732795, event `push`, success. A repository-wide query for `event=schedule` returned `total_count: 0`. The repo is not a fork, and the workflow is not `disabled_inactivity` or `disabled_manually`. The 2026-12-06 03:17 UTC slot therefore produced no run record. GitHub documents that `schedule` is best-effort and that a run delayed under load can be dropped without a run record. Keep that workflow as a public homepage watchdog only. Recurring Nexus work uses the systemd timers.

## Tests

From a checkout of this SHA, on a laptop or on Nexus:

```bash
python3 -m pip install --user --break-system-packages --disable-pip-version-check pytest
python3 -m pytest tests/acceptance_l1.py -q
python3 -m unittest discover -s tests -v
```

`pytest` runs the Phase 1A file. `unittest discover` runs that file and the existing suite. No token, network account, or paid API is required. `/proc` must be readable.

| Test | Covers | Not yet |
|---|---|---|
| Healthcheck reply metrics | L1-01, L1-14 | Nexus issue comment from the deployed worker |
| Execution create/read/update/search after a new SQLite connection | L1-05, L1-16 | Same checks on the Nexus `worker.sqlite3` |
| Five tasks, concurrency bound 2 | L1-12 | Five live Nexus jobs |
| Forced failure, then success on the next attempt | L1-12, L1-16 | A failed-then-retried Nexus job |
| Process close mid-lease, then queued work finishes | L1-15, L1-16 | Killing the Nexus worker process |
| Three heartbeat slots plus the 5-minute unit file | L1-11, L1-16 | Three timer firings on Nexus |
| Resource report: CPU, RAM, disk, queue depth, `Spend_usd: 0` | L1-14 | Host report posted from Nexus |
| New adapter file loaded by the registry | L1-13 | — |
| Tag dry-run and staging rollback | L1-18 | Controller activation and a real rollback on Nexus |

## Deploy on Nexus with the existing release controller

Run as the existing Nexus user, from a clean checkout of the reviewed SHA. Do not pass tokens on the command line. Do not post a release-approval comment.

1. Confirm the verification workflow is green for this full SHA on both `ubuntu-24.04` and `ubuntu-24.04-arm`, including `pytest tests/acceptance_l1.py`.
2. Dry-run the revision plan. `INSTALLED_SHA` is `~/commandos/runtime/installed-commit`. This command does not write `desired-commit` and does not call systemd.

```bash
python3 scripts/deploy_verify_rollback.py --repo . --commit FULL_SHA \
  --previous INSTALLED_SHA --root "$HOME/commandos" --dry-run
```

3. Attest the installed controller before changing the runtime. A mismatch is not an instruction to upgrade the controller.

```bash
python3 scripts/release_controller_attestation.py --repo . --commit FULL_SHA
```

4. After you accept the CI result, set the local desired revision the way `docs/persistent-release.md` already describes: write the full SHA atomically to `~/commandos/release-controller/desired-commit`, then start the existing release service. This handover does not do that step.

```bash
systemctl --user start commandos-release.service
```

5. Confirm `~/commandos/runtime/installed-commit` is `FULL_SHA` and the release transaction status is activated. The controller copies the runtime Python files. It does not install the new unit files. Install only those units:

```bash
install -m 600 systemd/commandos-heartbeat.service "$HOME/.config/systemd/user/commandos-heartbeat.service"
install -m 600 systemd/commandos-heartbeat.timer "$HOME/.config/systemd/user/commandos-heartbeat.timer"
systemctl --user daemon-reload
systemctl --user enable --now commandos-heartbeat.timer
systemctl --user start --wait commandos-heartbeat.service
systemctl --user is-active commandos-nexus.timer commandos-heartbeat.timer
```

`bash scripts/install_nexus_worker.sh` remains the full reinstall path. It runs the unit tests, copies the worker, heartbeat, and adapters, and enables both timers. Use it only when you intend to replace the installed worker from this checkout. It expects the existing bridge config and token files already on the host. It does not print the token.

## Evidence to post

Run the acceptance command above on Nexus and keep the pytest summary. Then collect non-sensitive fields only:

```bash
python3 - <<'PY'
import json, sqlite3, sys
from pathlib import Path
sys.path.insert(0, "scripts")
import nexus_heartbeat as hb
import nexus_worker as w
root = Path.home() / "commandos"
db = sqlite3.connect(root / "state" / "worker.sqlite3")
report = hb.resource_report(db, tenant="nexus", employee="nexus-timer", root=root)
rows = db.execute(
    """SELECT exec_id, attempt, status, started_at, ended_at, error_type
       FROM execution_records WHERE operation='nexus.heartbeat'
       ORDER BY started_at DESC LIMIT 5"""
).fetchall()
text = w.public_reply("healthcheck", "passed", report)
text += "\nQueue_depth: " + str(report["queue_depth"])
text += "\nHeartbeats:\n" + "\n".join(str(row) for row in rows)
out = root / "state" / "phase1a-evidence.txt"
out.write_text("Phase 1A Nexus evidence\n" + text + "\n", encoding="utf-8")
out.chmod(0o600)
print(out)
PY
```

Wait until at least three `nexus.heartbeat` rows exist (about 10 minutes after the timer is enabled, or run `systemctl --user start --wait commandos-heartbeat.service` three times across slots). Also keep the pytest lines for the retry test and the mid-lease recovery test, and the JSON from the dry-run (rollback action, no desired-commit write).

Create or reuse a normal healthcheck issue in `kloudocean-kodex/commandos-execution` with title `CommandOS: task v2` and body `{"job":"healthcheck","version":2}`. After the new worker is installed, its comment should contain the metric lines. Post the evidence file as an ordinary comment. Do not use an approval sentence.

```bash
gh issue comment ISSUE_NUMBER --repo kloudocean-kodex/commandos-execution \
  --body-file "$HOME/commandos/state/phase1a-evidence.txt"
```

If activation fails, the existing release controller restores the previous runtime. Verify `installed-commit` is the previous SHA and that `commandos-nexus.timer` is active before trying again. `deploy_verify_rollback.py --apply-staging` is a local marker rehearsal for a temporary directory. It refuses `~/commandos` and any root that already contains `release-controller`.

## Out of scope

Cloudflare, sending email, the 5.34 GiB Drive ingest, AI provider keys, IAM changes, SSH keys, forced-command changes, paid resources, and merging this draft.
