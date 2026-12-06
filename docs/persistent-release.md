# Persistent RELEASE controller candidate
Independent user timer, local owner-approved full SHA, five-minute reconciliation, durable transaction record, conservative recovery on interruption, quarantine and failed-revision suppression. No public issue can approve or run arbitrary code. No new cloud resources. Install once from a reviewed clean checkout after matching CI. Run bash scripts/install_release_controller.sh FULL_SHA as the existing Nexus user. This does not approve an upgrade; local desired-commit is intentionally absent by default. Set it atomically after reviewing CI and the SHA, then systemctl --user start commandos-release.service. Do not run the legacy manual activator concurrently. Controller binaries remain outside runtime and require separate reviewed maintenance. The initial local approval transport still requires owner/native administration; authenticated remote approval is not implemented. The existing activator refuses reuse of existing backup paths; repeated rollback/redeploy of historical versions requires explicit recovery handling. Tests mock systemd and Git fetch; real target upgrade, forced kill, reboot and independent backup restoration remain required. Durable journal reduces interruption risk but does not prove full filesystem power-loss durability of the legacy activation. References: https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html and https://docs.python.org/3/library/os.html.

## Controller compatibility attestation (read-only)
Before controller maintenance or activation of a candidate with a changed release allowlist, run from a reviewed local checkout: `python3 scripts/release_controller_attestation.py --repo . --commit FULL_REVIEWED_SHA`. This compares the four installed controller modules byte-for-byte with the pinned reference, reports the separate runtime marker and categorizes existing transaction/desired state without executing installed code. A mismatch or missing module is not an upgrade instruction; do not activate with an incompatible controller. Keep the report private. This is a point-in-time file attestation, not an authenticated remote execution path, service check, or proof of authorization. A pending transaction requires recovery before maintenance. An independent, reviewed controller upgrade with backup and restart verification remains required. No public issue shell or automatic controller replacement is introduced.

## Maintenance for an installed controller

After CI and operator review of both exact module revisions, run from the reviewed checkout as the existing Nexus user:

```bash
python3 scripts/maintain_release_controller.py --repo . \
  --previous FULL_INSTALLED_MODULE_SHA --candidate FULL_REVIEWED_MODULE_SHA
```

Attest the current modules first. Keep the existing runtime approval unchanged during the maintenance window. Maintenance requires the same reviewed systemd unit files in both revisions and on the host, no release job in progress, and no outstanding runtime approval or pending transaction. It changes just the module directory and keeps the previous directory in a private backup. The Linux filesystem must support atomic directory exchange.

The command attests the replacement, checks the service, restarts the timer and rolls back the module exchange if verification fails. It keeps the same runtime marker. For an operator-initiated rollback, reverse the two reviewed revisions and run the same command. Preserve the backup and result until the next independent recovery test.

If the maintenance process is killed before it can restart the timer, attest the live module directory against both reviewed revisions and check the transaction state. Confirm which complete revision is present, then run `systemctl --user start commandos-release.timer` and check its status. If neither revision attests, inspect the preserved exchange directory before starting the timer. The timer remains enabled through the maintenance window, including across a reboot.

## Release the archive intake runtime

The runtime package includes the owner-operated archive intake command and its transfer, inventory and Drive dependencies. Staging runs the archive tests from the packaged files. Activation imports the packaged command before stopping the current worker. The archive command uses a private source specification and working directory, and the public worker job interface stays fixed.

1. Review the candidate on the configured release branch. Record the exact CI run and full candidate SHA, then obtain the protected environment approval for that SHA. Verify both against the current installed revision using the release evidence procedure.
2. Confirm the release transaction is idle, the current runtime is healthy and its backup destination is available. Preserve a verified copy of the current runtime and private state using the existing backup policy before changing the target.
3. Use the controller maintenance command with the previously attested controller SHA and the approved candidate SHA. Attest the four installed controller modules again against the candidate. The runtime marker must still be the previous SHA during this step.
4. Apply the independently approved SHA through the existing local desired-revision mechanism and run the release service. Verify the installed marker, activated transaction, live timers, and fresh worker snapshot. Run `python3 ~/commandos/runtime/archive_ingest.py --help` to check the installed owner entry point. Use a separately authorized source for private archive verification.

If activation is interrupted, the release controller reconciles the pending transaction using the previous runtime backup. Verify the returned runtime marker and the worker health before restarting maintenance. Keep the verified external backup as the recovery route for storage or host failures.
