# Codex handover — CommandOS Layer 1 Phase 1B

Draft only. Do not merge this pull request and do not set `desired-commit` until the verification workflow is green for the exact SHA. Deployment uses the existing release controller described in `docs/CODEX-HANDOVER.md`. This revision does not change the task ledger, heartbeat retry behavior, execution lease fencing, rollback transaction, or the healthcheck default `spend_usd` of null.

No credential belongs in the repo, in a shell history note, or in the public evidence comment. A missing or group-readable credential returns `BLOCKED` and still writes an execution record.

## Deploy

1. Review CI for this SHA on `ubuntu-24.04` and `ubuntu-24.04-arm`. Run `python3 -B -m unittest discover -s tests -v` from a clean checkout.
2. Follow `docs/CODEX-HANDOVER.md` steps 1 through 6 for attestation, the existing approval marker, desired commit, and optional rollback verification. The new adapter modules are in the staged runtime list, so controller activation copies them with the rest of the runtime. Do not use the legacy in-place installer for this release.
3. Confirm `~/commandos/runtime/installed-commit` equals the SHA and `commandos-nexus.timer` plus `commandos-heartbeat.timer` are active. The heartbeat unit pair is unchanged.

## Credential files

Create these as the Nexus user. Mode `0600`, owner only, no group or world access. The directory is `~/commandos/config` unless `COMMANDOS_CONFIG` points somewhere else.

| Adapter | File | Env fallback | Required for a live call |
|---|---|---|---|
| Cloudflare | `cloudflare.token` (scoped API token, one line) | `CLOUDFLARE_API_TOKEN` | Yes |
| Gmail | `email-gmail-username`, `email-gmail-app-password` | `EMAIL_GMAIL_USERNAME`, `EMAIL_GMAIL_APP_PASSWORD` | Yes for IMAP or SMTP |
| Zoho | `email-zoho-username`, `email-zoho-app-password` | `EMAIL_ZOHO_USERNAME`, `EMAIL_ZOHO_APP_PASSWORD` | Yes for IMAP or SMTP |
| iCloud | `email-icloud-username`, `email-icloud-app-password` | `EMAIL_ICLOUD_USERNAME`, `EMAIL_ICLOUD_APP_PASSWORD` | Yes for IMAP or SMTP |
| Email allow-list | `email-allowlist` with one line, the owner's address | none | Yes before any send decision |
| Gemini free tier | `gemini.key` | `GEMINI_API_KEY` | No. Absent means that provider is skipped |
| OpenRouter free tier | `openrouter.key` | `OPENROUTER_API_KEY` | No. Absent means that provider is skipped |
| Pollinations | none | none | No key |
| Drive | existing `~/.config/rclone/rclone.conf` remote `commandos-drive` | none | Yes |
| OCI usage | instance principal already on the host, plus `oci-tenancy-ocid` | `OCI_TENANCY_OCID` | The owner has applied the read-only usage policy. A 404 or unauthorized response is still `unknown: not authorized` |
| Web render | none | none | Install Chromium separately; no secret |

The Cloudflare token only needs account read and Workers KV edit on one account. It must not be allowed to edit zones or DNS. This code never calls a zone or DNS write.

SMTP sends only to the single allow-listed address and defaults to dry-run. Do not put a second address in the file.

## OCI usage policy

The owner has applied this read-only policy. Do not edit it from this revision:

```
Allow group CommandOSUsageRead to read usage-reports in tenancy
Allow group CommandOSUsageRead to read usage-budgets in tenancy
```

A successful Cost and Usage response is parsed into currency, UTC period start and end, amount, query time, and the note that OCI billing can lag up to 48 hours. Nexus reported HTTP 200 for 5 Dec UTC as SGD 0.00. `spend_usd` stays null unless the currency is USD; the amount is stored with its own currency. A 404 or unauthorized response remains `unknown: not authorized`.

## Dashboard snapshot

`python3 -B scripts/dashboard_snapshot.py` writes `~/commandos/state/dashboard-snapshot.json` mode 0600. It reads the ledger with SQLite `mode=ro` and does not include secrets, message bodies, filenames, or archive contents. A heartbeat older than 15 minutes is marked `stale`.

The worker still refreshes `~/commandos/state/index.html`. Point the existing loopback static server at that same directory and request `/dashboard-snapshot.json`. If the server is already `python3 -m http.server` bound to `127.0.0.1` with its document root at `~/commandos/state`, the snapshot URL is `http://127.0.0.1:<port>/dashboard-snapshot.json`. Do not change the worker or the release controller to serve it.

## Playwright on Nexus

From the reviewed checkout, as the Nexus user:

```bash
sh scripts/install_playwright_chromium.sh
```

The script uses `pip install --user playwright` and `python3 -m playwright install --with-deps chromium`. If Chromium or its libraries cannot be installed, it exits with `BLOCKED: playwright chromium is not installed`. The web adapter then returns that same reason instead of crashing. Use the Chromium build for the host architecture, including ARM64. This install is not part of the release transaction and does not change `desired-commit`.

## Live checks

Each command writes an execution record under `~/commandos/state/outputs`. A `BLOCKED` or failed adapter result is a failed record: the reason is in `error_detail` and in the output JSON, not a successful row. The same idempotency key does not open another attempt after a terminal result. A retryable failure stays queued and the next run uses the next attempt number.

SMTP still defaults to dry-run. A live send must pass `--to` equal to the single allow-listed address. Missing, extra, or header-injected recipients are rejected.

```bash
python3 -B scripts/adapter_live.py --adapter adapter_cloudflare --mode live
python3 -B scripts/adapter_live.py --adapter adapter_email --mode dry-run --provider gmail --to OWNER@example.com
python3 -B scripts/adapter_live.py --adapter adapter_email --mode live --action headers --provider gmail
python3 -B scripts/adapter_live.py --adapter adapter_ai --mode live
python3 -B scripts/adapter_live.py --adapter adapter_web --mode offline
python3 -B scripts/adapter_live.py --adapter adapter_drive --action quota
python3 -B scripts/adapter_live.py --adapter adapter_drive --action read --file-id 1a1CMMbU5e1Fxtk0bWbTtW55qxZbfea-O
python3 -B scripts/adapter_live.py --adapter adapter_inventory --mode export-plan
python3 -B scripts/adapter_live.py --adapter adapter_oci_usage --mode live
python3 -B scripts/dashboard_snapshot.py
```

Drive `read` needs a file id. For the export, the id is `1a1CMMbU5e1Fxtk0bWbTtW55qxZbfea-O`. The inventory export plan is dry-run: it checks that free disk is at least 2.5 times the stated 5.34 GiB size, keeps the original read-only, and does not copy. A member sha256 manifest is computed only for a local zip the tests already have. Do not start the 5.34 GiB copy from this revision.

Email SMTP live send is `adapter_live.py --adapter adapter_email --mode live --provider gmail --to OWNER@example.com` and only when that address is the single allow-list entry. Leave the evidence run on dry-run. Replace `OWNER@example.com` with the real address locally; do not commit it.

Web rendering, after Chromium installs:

```bash
python3 -B - <<'PY'
import sys
sys.path.insert(0, "scripts")
import adapter_web as web
print(web.render("https://example.com", 15)["status"])
PY
```

The AI live check sends only the fixed prompt `Reply with the single word pong.`

## Evidence comment

On a normal `commandos-execution` healthcheck issue, post the execution ids and the status or BLOCKED reason for each adapter. Include the OCI reason `unknown: not authorized` if that is what the host returned. Do not attach tokens, app passwords, message bodies, Drive filenames, or archive contents. Do not post a release-approval comment; that stays in the existing handover.

```bash
python3 -B - <<'PY'
import json, sqlite3
from pathlib import Path
root = Path.home() / "commandos"
db = sqlite3.connect(root / "state" / "worker.sqlite3")
rows = db.execute(
    """SELECT operation, exec_id, status, error_type
       FROM execution_records WHERE operation LIKE 'adapter_%'
       ORDER BY started_at DESC LIMIT 20"""
).fetchall()
text = "Phase 1B adapter evidence\n" + "\n".join(str(row) for row in rows) + "\n"
out = root / "state" / "phase1b-evidence.txt"
out.write_text(text, encoding="utf-8")
out.chmod(0o600)
print(out)
PY
gh issue comment ISSUE_NUMBER --repo kloudocean-kodex/commandos-execution \
  --body-file "$HOME/commandos/state/phase1b-evidence.txt"
```

Offline unit tests do not make any adapter PASS on Nexus. A live PASS needs the matching credential above and a succeeded execution record whose saved JSON shows `ok` rather than `BLOCKED`.
