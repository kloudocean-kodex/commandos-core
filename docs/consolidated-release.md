# Phase 2 consolidated release

This branch combines release staging, MAXIMUS, UNIVERSAL, VISION and route decisions with the existing worker. The fixed capabilities-demo job combines synthetic catalog discovery, resource assessment and route logic (five checks). It does not invoke a browser or provider API. Existing v2 jobs remain unchanged. No live Nexus update has been performed.

## Owner-operated deployment
Use the reviewed full SHA of this branch only after the matching CI run passes. From a trusted checkout at that SHA on the existing enrolled Nexus account, with the existing timer active:
```sh
git fetch origin phase2/consolidated
git worktree add --detach "$HOME/commandos-phase2-review" FULL_REVIEWED_SHA
cd "$HOME/commandos-phase2-review"
python3 scripts/stage_release.py --repo . --commit FULL_REVIEWED_SHA --releases "$HOME/commandos/releases"
python3 scripts/activate_release.py --commit FULL_REVIEWED_SHA
```
Replace FULL_REVIEWED_SHA with the reviewed immutable commit; never install a moving branch or untrusted code. Staging checks source hashes and reruns tests. Activation checks the manifest again, runs the integrated synthetic job, stops the timer and service, preserves the entire old runtime under runtime-backups, installs the candidate, starts a real service pass and verifies a fresh online snapshot before restarting the timer. The service pass may handle an already queued authorized job. No service unit change or credential change is intended. This is not remote self-update or an authorization boundary; operator trusts reviewed code and local storage.

## Recovery
If activation raises, it attempts to stop timer/service, restore previous directory and resume timer. Review actual timer status and installed-commit before resuming. Power loss, SIGKILL or a second systemctl failure can interrupt recovery; keep SSH/local recovery and the previous runtime backup. Do not blindly rerun after failure. If runtime is missing, inspect runtime-backups and restore the known-good directory under a stopped timer/service. No schema migration is performed. Browser dependencies are not installed by this release. Test real target service health, owner recovery and reboot persistence before treating as production-ready.

## Acceptance gates
CI must pass unit tests and exact commit staging on standard x64 and ARM64 runners. Local activation tests mock systemd; they are not proof of target service health. After owner enrollment, submit the existing healthcheck and new capabilities-demo through GitHub; confirm results and installed version locally. Keep all repos public, private data local, no new spend.
