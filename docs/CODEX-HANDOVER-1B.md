# CommandOS Layer 1 Phase 1B handover

## Protected release

Promote a reviewed candidate through the exact-push verification and protected owner approval on `phase4/persistent-release`. Follow all six steps in [the Nexus release handover](CODEX-HANDOVER.md), including byte attestation, controller maintenance for the changed manifest allowlist, and the single-use approval receipt. Keep draft PR #15 open by using a corrected commit with the deployed Phase 1A revision as its parent. Verify the installed and desired revisions, the worker, and all three existing user timers after activation.

## Owner configuration

Place credentials in the existing owner config directory `~/commandos/config` with mode `0600`. Keep credentials and private result payloads out of GitHub and chat. Config file checks reject group-readable files and symlinks.

| Integration | Files or authorization |
| --- | --- |
| Cloudflare | `cloudflare.token` with Workers KV Storage Write and Zone Read for the approved account. Optional `cloudflare-account-id` pins the account. Without it, the token must see exactly one account. |
| Gmail, Zoho and iCloud | `email-<provider>-username` and `email-<provider>-app-password`. The optional `email-<provider>-sender` sets a single approved From and envelope sender. Provider authentication uses the username. |
| Mail recipient | `email-allowlist` contains exactly the owner's approved destination. |
| AI | Pollinations is the keyless first choice. The existing authorized `openrouter.key` can enable the free router. The Nexus CPU fallback uses a pinned local Qwen model. |
| Drive | The existing `commandos-drive` remote in `~/.config/rclone/rclone.conf`. |
| OCI | The existing Nexus instance principal and OCI SDK at `~/commandos/venvs/oci/bin/python`. Policy `commandos-nexus-usage-read` grants the existing dynamic group read access to `usage-report` in the tenancy. |

## Run checks

Run the installed `~/commandos/runtime/adapter_live.py` as the Nexus owner. Reuse the same inputs and optional `--run-id` to resume a due retry. The original deadline stays fixed, and a completed invocation returns its existing verified receipt. Use a distinct run ID for a deliberate new observation, such as a new billing day or an earlier check blocked by missing credentials. A queued or waiting attempt exits 75. A blocked, unknown, or failed result exits nonzero with a recorded reason.

```bash
cd "$HOME/commandos/runtime"
python3 -B adapter_live.py --adapter adapter_cloudflare --mode live
python3 -B adapter_live.py --adapter adapter_email --mode dry-run --provider gmail --to OWNER@example.com
python3 -B adapter_live.py --adapter adapter_email --mode live --action headers --provider gmail
python3 -B adapter_live.py --adapter adapter_email --mode live --action headers --provider zoho
python3 -B adapter_live.py --adapter adapter_email --mode live --action headers --provider icloud
python3 -B adapter_live.py --adapter adapter_ai --mode live
python3 -B adapter_live.py --adapter adapter_web --mode offline
python3 -B adapter_live.py --adapter adapter_drive --action quota
python3 -B adapter_live.py --adapter adapter_inventory --mode export-plan
python3 -B adapter_live.py --adapter adapter_oci_usage --mode live --run-id "$(date -u +%F)"
python3 -B dashboard_snapshot.py
```

Use the actual owner address in the mail dry run. Run the one separately approved SMTP test only after the dry run and corresponding IMAP check pass. Use `--mode live --action send --to OWNER@example.com` and the specified provider. TLS verifies the provider hostname and certificate. An SMTP acceptance receipt records server acceptance. Inbox delivery requires a separate readback. An interrupted or ambiguous send has no automatic replay. Check the mailbox before considering any further send.

Cloudflare writes one value only to its own disposable test namespace. A pass requires value readback, deletion acknowledgement and confirmation that the namespace is absent. Failure records preserve the namespace title and any known leftover ID for owner reconciliation.

The web renderer uses the owner-local Playwright Chromium installation under `~/commandos/venvs/web`. The reviewed staged `scripts/install_playwright_chromium.sh` prepares that environment and tests a local browser launch. Run `adapter_live.py --adapter adapter_web --mode live --kind render --url https://example.com/` after the browser launch check. The Drive action `read --file-id ID` resolves metadata and size for an exact authorized object. The inventory export-plan checks capacity only. The Phase 1B checks leave the nominated 5.34 GiB export at its source.

## Automatic private inventory

The existing heartbeat refreshes the private dashboard on its regular cadence. It records one inventory observation per UTC hour and installed revision in the same private task ledger. Retries expire at the end of that hour. Optional reporting is bounded so the existing heartbeat and probe outcomes still get recorded. The owner can optionally create `~/commandos/config/inventory-registry.json` as a regular mode-0600 file with this shape:

~~~json
{"schema":1,"repositories":["approved-repository-label"],"sources":["approved-source-label"]}
~~~

Use at most 16 unique labels per list. The inventory records owner declarations, the registered and installed adapter set, actual user timer states, free disk on the state filesystem, and verified cached adapter receipts. Missing registry or quota evidence stays unknown. Cached provider observations carry an age and live claims require separate evidence. Dry runs and offline receipts leave provider availability unknown. Collection uses no network calls and reads no source content. The owner-only `state/inventory.json` includes the receipt digest. The private dashboard projects inventory age and counts without including the owner labels.

After a current verified heartbeat and dashboard refresh, the same timer saves one owner-only `state/layer1-report-YYYY-MM-DD.json` per India calendar day. It includes the actual heartbeat coverage in the trailing 288 slots, failed timer attempts, queue depth, latest verified inventory and OCI observation, and the recorded adapter attempts. With current inventory, the timer records one bounded local model analysis per day and revision. The private ledger receipt includes the measured queue depth, the verified classification, and the hashes of the underlying heartbeat, inventory and available billing evidence. Email delivery is a separate owner-operated action.

Nexus reserves each live AI attempt in an owner-only local quota history before calling a model. The ceilings are five attempts per minute and 30 per rolling day per provider. These count failed attempts and are separate from provider quotas. The live route uses unauthenticated Pollinations, the exact OpenRouter free router when authorized, and finally the local CPU model. Gemini stays disabled in this route until its billing configuration can be verified. The local path is `~/commandos/venvs/local-inference` and runs without a listener. Use `adapter_live.py --adapter adapter_ai --mode live --probe arithmetic --run-id phase1c-arithmetic` for live arithmetic. Use `--probe fallback` with a separate run ID to record a simulated primary timeout followed by actual local inference.

The Zoho alternative uses the India REST endpoints through `adapter_live.py --adapter adapter_email --provider zoho --action oauth-read --mode live --run-id zoho-oauth-first`. It requires the existing mailbox username and a separate, owner-approved OAuth grant for `ZohoMail.accounts.READ,ZohoMail.folders.READ,ZohoMail.messages.READ`. The owner-only `~/commandos/config/email-zoho-oauth.json` contains exactly `client_id`, `client_secret` and `refresh_token`. The adapter refreshes in memory, binds the authorized account to the configured username, and reads metadata for at most one Inbox item. The receipt excludes all fields from that item. The IMAP and SMTP entry points remain available for their existing callers.

For a separately authorized Zoho mailbox, add `--mailbox ADDRESS`. The same owner-only `config/zoho-mail/client.json` holds the registered India OAuth application's client ID and secret. Each separate mailbox has a mode-0600 JSON grant named by the SHA-256 of its normalized address, with the bound `mailbox` and `refresh_token` fields. The mail adapter checks that Zoho returns the matching primary account each time. The original Self Client remains the default when no mailbox is selected.

Use `--action oauth-senders --mode live` with the same mailbox selection to list that account's enabled From addresses. For the controlled owner check, use `--action oauth-send --from-email ADDRESS --to OWNER_ADDRESS --mode dry-run` and a stable run ID before a deliberate approved live send. The live request needs `ZohoMail.messages.CREATE`, rechecks the chosen From address against Zoho, and records a single attempt so a retry cannot duplicate delivery. Inbox verification is separate from the provider's acceptance.

## Private evidence

The OCI adapter asks the provider for the prior complete UTC day. Its receipt records query timestamps, period, currency, amount and ingestion status. Non-USD amounts stay in the provider currency. The dashboard reads a verified saved billing receipt and labels its age separately from the provider reporting period. It also checks the stored heartbeat against the installed revision and the current boot.

The snapshot is an owner-only file at `~/commandos/state/dashboard-snapshot.json`. An owner dashboard should consume this file via an authenticated, allowlisted route or import only the sanitized snapshot. The SQLite database, raw outputs, and the rest of the state directory stay private.

A public execution receipt may include the approved revision, aggregate statuses and safe execution IDs. Keep provider identities, credentials, mailbox headers, Drive names and raw artifacts in the owner evidence. Treat test suite results and live receipt results as separate evidence.
