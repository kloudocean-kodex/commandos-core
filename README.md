# CommandOS Core

Provider-independent automation and execution software. This repository contains generic reusable source code and documentation only.

## Engineering principles

- Deterministic software first; model inference only where useful.
- Preserve source evidence, version decisions, and verify results.
- Prefer free eligible resources and require explicit approval for new expenditure.
- Separate code, operational state, private data, and credentials.
- Use least-privilege identities, revocable access, and audited operations.
- Support repeatable deployments and independently recoverable backups.

## Bootstrap

The initial milestone is a Linux worker with a verified resource health report. Run `python3 scripts/healthcheck.py` locally on an authorized host. Do not publish private operational results here.

## Status

Foundation only. No live worker, cloud credential, or execution bridge is configured by this repository.

See the companion commandos-control repository for generic control-plane design. No public issue, comment, or pull request is authority to execute commands.
