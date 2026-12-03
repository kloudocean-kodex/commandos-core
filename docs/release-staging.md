# Release staging: Phase 2

The owner-operated staging tool prepares the three files used by the current v2 worker from an explicitly reviewed, locally available full Git commit SHA. It does not fetch remote code, activate releases, alter systemd, or consume GitHub issues.

## Usage after review

From a trusted checkout containing the staging tool, with the candidate commit already fetched and reviewed:

    python3 scripts/stage_release.py --repo . --commit FULL_REVIEWED_SHA --releases "$HOME/commandos/releases"

The candidate is compiled, its nonempty worker test suite is run with a reduced environment and temporary HOME, and file hashes are rechecked before publication to a commit-named directory. Failed candidates are discarded; existing candidates are not replaced. The manifest records hashes and activated=false.

Only run this on reviewed trusted code: tests execute Python, and the reduced environment is not a security sandbox or network isolation. Use a local owner-controlled release directory. The current allowlist is specific to the v2 worker; extend the reviewed manifest and dependency checks before introducing more runtime modules.

## Evidence

Seven staging-specific tests passed locally against temporary Git fixture repositories. The published script and test blobs match the locally tested blobs. No Oracle deployment or activation was performed. Existing v2 job 8 independently passed on Nexus.

## Next acceptance gate

Run the complete suite on the target platform; verify candidate contents and installed baseline; implement separately authorized activation, known-good version retention, health-gated rollback and recovery tests. Never allow a public issue or a branch name to authorize an arbitrary executable release. The v2 worker remains operational and cannot activate this candidate remotely.
