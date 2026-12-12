# Scheduled Layer 1 report delivery

The installed Layer 1 revision produces the daily report and records its analysis. Its handover describes email delivery as an owner-operated action. This candidate adds a gated Zoho send after daily analysis inside the existing five-minute heartbeat unit. The current timer interval and service timeout remain the same.

The outbox uses the existing private SQLite ledger and one-recipient validation. It accepts the original, completed daily-analysis receipt only when its SHA-256, idempotency key, revision, IST day and execution timing match. The fixed message body includes the execution ID, digest and validated analysis bytes. One intent per report day prevents a release change from opening a second automatic send. The table stores receipt bindings and outbox states. It does not copy report text or the recipient address.

The durable SQLite transaction commits the possible-dispatch state, report digest, current heartbeat execution and systemd invocation, observed trigger time, and original analysis heartbeat before calling Zoho. A process exit, timeout or unrecognized acknowledgment leaves the state unknown and blocks automatic replay. Recognized provider acceptance records the provider and its message ID when available. Confirmed rejection is terminal. An exact report message obtained from the approved owner inbox can reconcile an accepted or unknown attempt to delivered. The journal records status, report ID and SHA-256.

The release defaults to disabled. After approval, an owner-only `0600` file at `~/commandos/config/scheduled-report-mail.json` enables a reviewed revision. Config uses the full installed commit SHA, the approved UTC epoch second, the already authorized Zoho mailbox, and one permitted From identity on that mailbox. The existing owner allowlist supplies the only recipient. An activation or rollback to a different revision makes this gate unavailable until the approval is reviewed. A matching prior same-day analysis can be reused only if its natural heartbeat and report originated on that exact revision after the approved start. A previously completed analysis without that evidence remains in the ledger and cannot be promoted into a scheduled send.

The heartbeat verifies the running systemd InvocationID and the existing timer's LastTriggerUSec, then binds the trigger and report to completed private ledger entries and receipt files. Delivery has its own bounded budget and defers before dispatch when that budget is unavailable. The release stage includes the new runtime and both synthetic test modules. Tests use temporary SQLite databases, a synthetic systemd response, fake Zoho requests and synthetic inbox data. They cover a real child exit, observation from a competing connection, timeout and replay, revision and recipient boundaries, timer provenance, and the ordinary heartbeat entry point.

```powershell
python -I -S -B -m unittest discover -s tests -p 'test_scheduled*.py' -v
```

After an authorized natural send, obtain the original `.eml` from the one approved Gmail inbox using the existing trusted read-only inbox route and retain its provider evidence. Save it as an owner-only file on the instance holding the outbox before running the local reconciler. It validates the sender, recipient, subject, RFC message ID and exact original report body against the recorded natural dispatch. Only the bound execution and digest are printed. Exporting evidence from a message's Inbox location remains an operator step.

```sh
python3 -B "$HOME/commandos/runtime/scheduled_report_delivery.py" --day YYYY-MM-DD --inbox-eml /private/path/report.eml
```

Before rollout, run exact-revision Linux CI and stage the protected release. Confirm the approved mailbox, From identity, recipient route and whether the next natural report will require a fresh IST day. Verify one natural delivery against provider and inbox evidence. Reconcile unknown outcomes with the provider receipt and inbox evidence before deciding any manual follow-up. Preserve the cross-release continuity record and start a distinct exact-release record with the first natural heartbeat under the scheduler-changing revision. The release authority owns the governing certification clock.
