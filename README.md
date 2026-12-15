# CommandOS Core

Provider-independent automation and execution software. Public source code and generic documentation only.

## Live milestones

- Initial GitHub-to-Linux smoke test passed; see [execution issue #1](https://github.com/kloudocean-kodex/commandos-execution/issues/1).
- Nexus worker v2, local SQLite job ledger, systemd timer installer, protocol tests, and local dashboard snapshot are implemented; live installation and verification pending.

## Install or update the worker

On the enrolled Ubuntu host, in this repository:
```sh
git pull --ff-only
bash scripts/install_nexus_worker.sh
```
The installer expects the already configured local bridge JSON and GitHub token under ~/commandos/config. It runs tests before installing a local copy of the worker and enables a user systemd timer with linger. No token is passed on the command line. To stop: `systemctl --user disable --now commandos-nexus.timer`; to stop an in-flight run too: `systemctl --user stop commandos-nexus.service`.

## Job protocol

Create an issue titled exactly `CommandOS: task v2` in the enrolled execution repository, with a JSON body such as:
```json
{"job":"healthcheck","version":2}
```
Supported jobs: healthcheck, connectivity, inventory, dashboard-refresh, oci-discovery. OCI discovery requires the OCI SDK installed in ~/commandos/venvs/oci and instance-principal IAM permissions. It runs the installed adapter with a bounded timeout and requires all seven discovery checks to pass. Detailed cloud inventory stays in ~/commandos/state/providers/oci-discovery.json; public issues receive only task status. The worker verifies the configured account identity and exact schema. It publishes only the operation and pass/fail status; detailed results remain in ~/commandos/state/worker.sqlite3. Local status.json and index.html are refreshed per poll. The current worker is not an arbitrary shell or an automatic source-code updater. Jobs expire after 24 hours. One worker per enrolled queue is supported in v2.

## Principles

Deterministic execution first; model inference only for intelligence. Keep operational state and credentials separate from public source. No paid upgrades without owner approval. Provider inventory, quota monitoring, rollback, backup, and revocable integrations are tracked in the [provider capability standard](docs/provider-capability-standard.md) and [control architecture](https://github.com/kloudocean-kodex/commandos-control).

## Private task state

The TASK ENGINE foundation adds private task and dependency tables to the existing Nexus SQLite worker ledger. Existing public technical receipts stay in their original table. A trusted local broker supplies tenant, employee and authorized operation, plus opaque deduplication and input digest fields. Claims, heartbeats and completion are bound to that identity, task and lease. Completion receipts store a digest of independently verified evidence kept in private storage.

An authenticated transport must derive tenant, employee and authorized operation from server-verified grants and supply UTC seconds from its own trusted clock. Treat request-supplied tenant or worker identifiers, task IDs, and timestamps as untrusted. A task ID is not an access grant. Verify private evidence through the same tenant scope before recording its digest.

The initial lease flow supports repeatable operations with bounded retries after worker interruption. A future caller must reconcile ambiguous side effects before retrying a mutation. The module performs no business actions and starts no network listener. Public GitHub issues remain restricted to existing allowlisted technical requests. Connecting a real employee requires an authenticated broker with tenant and capability enforcement and a private evidence route.

An owner can reconcile one already-verified Grok handoff with the local broker. The two input files must be owner-only JSON. Both carry exactly the same `provider` (`grok-bot`), opaque `native_ref`, `tenant`, `employee`, `operation` and `input_sha256`. The sanitized evidence additionally carries `result_sha256`. The grant additionally carries `evidence_sha256`, the SHA-256 of the exact evidence file bytes, and an `expires_at` UTC Unix second. Create the grant only after independently verifying the native handoff and result. Keep raw client content in the existing private evidence source.

~~~bash
python3 scripts/private_task_broker.py --database /private/state/worker.sqlite3 \
  --grant /private/grant.json --evidence /private/evidence.json
~~~

The command opens an existing initialized worker database, derives identity from the owner grant, and records the pinned handoff and receipt in one transaction using the local clock. Its output contains only the opaque task ID, attempt and status. Running it again with the same verified evidence does not claim or close the task again. The command reconciles an already-completed native handoff. It does not authenticate a remote provider, dispatch work or create a database.

### Authenticated local receipt intake

The stdin adapter adds an Ed25519 caller check around the same owner-verified receipt path. It accepts already-verified handoffs only. Use the existing owner grant and evidence files above and a separate owner-only caller grant with exactly the following fields.

| Input | Fields |
| --- | --- |
| Caller grant | `version` is integer 1. Supply opaque `issuer`, `audience`, `tenant`, `employee`, `operation`, `provider`, an `expires_at` UTC Unix second, `public_key` as padded standard base64 Ed25519 SPKI DER, and `key_id` as the lowercase SHA-256 of those DER bytes. |
| Signed request | Carry `version`, `issuer`, `audience`, `key_id`, `provider`, `tenant`, `employee` and `operation` identical to the caller grant. Carry `native_ref`, `input_sha256` and `evidence_sha256` identical to the owner handoff grant. Include `issued_at` and `expires_at` UTC Unix seconds and a fresh random 32-character lowercase hexadecimal `nonce`. Sign the ASCII bytes of `CommandOS private task receipt v1\n` (literal newline), then the compact, ASCII-escaped JSON object excluding `signature` with keys sorted lexically and separators comma and colon. Add the Ed25519 signature as padded standard base64 in `signature`. |

~~~bash
python3 scripts/private_task_transport.py --database /private/state/worker.sqlite3 \
  --caller-grant /private/caller.json --grant /private/grant.json --evidence /private/evidence.json \
  < /private/signed-receipt.json
~~~

Keep the signing key with the authorized bridge caller. The verifier uses the existing system OpenSSL and stores only a hashed nonce and expiry next to the ledger's opaque task evidence. Requests may live for at most 300 seconds and cannot outlive either owner grant. Reuse of a nonce with the same public key is rejected. A fresh authenticated delivery of a matching receipt returns the existing task without another closure. The adapter starts no listener and installs no provider credentials. An authorized bridge and owner-managed caller grants are required before a real sender can use it. [OpenSSL Ed25519 verification](https://docs.openssl.org/3.3/man1/openssl-pkeyutl/#ed25519-and-ed448-algorithms)
