# CommandOS Layer 1 Phase 1A

PR #13 at `188bac5a8f185d70ea3ef355ec4b45a5022233d1` is the original engineering handover. The reviewed release is a descendant pinned by its own CI and protected approval. The production queue remains `private_tasks` in the existing Nexus SQLite ledger. Execution records observe its attempts. The systemd heartbeat uses five-minute calendar slots, and transient failures can use bounded retries.

## Release

1. Review the complete installed-to-target diff. Verify the successful x64 and ARM64 push CI for the exact target on `phase4/persistent-release`. Source and staged suites use the standard library. Run `python3 -B -m unittest discover -s tests -v`.
2. Verify database integrity and take an owner-only online SQLite backup. Read back a separate restore of that backup, record the previous runtime hashes and check that the current release is settled.
3. Use the existing protected GitHub approval marker. The designated owner must submit the exact `APPROVE OLD_SHA -> NEW_SHA` comment. Verify the marker and original CI evidence through the existing verifiers and record its one-use receipt through the established owner-local transition.
4. Attest the current controller, run its existing exact maintenance command if modules differ, then attest it against the reviewed candidate. Use the existing controller lock and exact desired commit path. The legacy in-place installer is outside this protected deployment path.
5. To request the controlled rollback verification, write an owner-only 0600 `release-controller/verify-rollback` containing one line `OLD_SHA NEW_SHA` in the same locked change as the verified receipt and desired commit. The controller starts and checks the candidate, restores and checks the exact predecessor and its unit files, then starts the same reviewed candidate again. The transaction stays pending until the final activation. On failure the controller restores the predecessor and suppresses the failed target.
6. Only the final activation enables the new heartbeat timer. The staged release contains the reviewed systemd pair. Activation installs it within the existing transaction and rollback restores its predecessor state. Start the existing release service and observe its result. Keep all preexisting automation and state.

## Runtime evidence

- Read installed and desired SHAs, the activated journal, the consumed approval, the recorded rollback evidence, exact runtime and unit hashes, the live worker snapshot, and actual user-unit state. A local read-only report from the installed modules can measure CPU, RAM, disk, uptime, OS and observed service health. A oneshot service can be idle after a successful invocation.
- Observe three consecutive automatic five-minute calendar slots after final activation. Do not start the heartbeat service manually for this evidence. Match the timer journal to distinct task IDs, successful execution records and the SHA-256 of each stored result.
- Use bounded owner-local host probes in the existing queue to verify five distinct tasks, maximum two overlapping probes, automatic retry and interrupted lease recovery. Identify any designed failure stimulus and separate it from the automatic reclaim that followed. Verify persistent records using a new SQLite connection and compare existing legacy receipts.
- Keep detailed logs and ledger evidence private. If the public technical channel is used, report only a sanitized summary. Host capacity is measured locally. Cloud billing and quota values remain unknown unless a live authorized provider query returns the relevant observation.
- Use the existing Nexus Drive authorization for an exact, approved metadata read. Avoid copying raw private content into evidence. Verify storage availability on the filesystem used for state and approved archive work.

`scripts/deploy_verify_rollback.py` reports a read-only plan. Its marker fixture can test decision logic. A live rollback claim requires the real release transaction and predecessor health observation.
