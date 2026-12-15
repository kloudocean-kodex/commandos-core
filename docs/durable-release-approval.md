# Durable protected-review intake

The existing release timer can consume an exact owner review and stage its tested
artifact. This channel is **disabled when `approval-policy.json` is absent**.
Installing the code does not enable it. No additional scheduler or database is
created. The local `desired-commit` owner channel remains available.

## Installation and enablement

Use reviewed controller maintenance to replace the complete controller module
directory. Revision-aware attestation requires the four legacy modules and, for
revisions containing the intake, its four dependencies. A four-module predecessor
can be restored atomically. Runtime activation never replaces this controller.

Before enabling, independently verify the protected environment, owner reviewer,
workflow ID and exact workflow bytes; retain their evidence with the reviewed
controller SHA, eligible RELEASE run/attempt, recovery proof and rollback plan.
Create `release-controller/approval-policy.json` as the service owner, mode 0600,
under a mode 0700 controller directory. Its exact schema is:

```json
{
  "schema": 1,
  "enabled": true,
  "workflow_id": 441961837,
  "environment_id": 29677274080,
  "workflow_sha256": "REPLACE_WITH_VERIFIED_64_CHARACTER_SHA256"
}
```

These IDs are historical examples requiring live verification before enablement.
Do not use the placeholder hash. The installed host needs its existing Git/GitHub
CLI artifact and attestation capabilities; this feature creates no credentials.

Dispatch the pinned approval workflow on the protected RELEASE branch at the
target full SHA. The required environment review must be from the pinned owner
and have the exact comment `APPROVE <current-full-SHA> -> <target-full-SHA>`.
The successful first attempt must be at most 24 hours old. The target also needs
one eligible protected-branch push with both source tests, both packaged tests
and both artifact attestations successful in the same run and attempt.

## Transaction and recovery

The existing controller lock covers intake, staging and activation. Intake reads
at most five recent workflow runs. It validates repository, workflow, actor,
reviewer, environment, full current/target revisions, workflow digest and expiry.
Only then does it download the exact native artifact and verify source contents,
retained archive, signed provenance and run/attempt binding.

An owner-only, fsynced `approval-consumption.json` records preparation before
staging. After preparation, intake rechecks local policy, installed and desired
revisions, current workflow/review status, clock and CI identity. It then writes
and fsyncs the desired pointer, followed by the consumed run high-water mark.
After checkout, artifact verification and prepared-runtime smoke tests, a final
gate refetches the exact review and CI evidence, checks expiry and local authority
again, and records the runtime transaction immediately before stopping services.
Failure at this gate leaves the running services and runtime untouched. Approval
must be valid when that transaction begins; an already-started transaction keeps
the existing rollback and interruption-recovery behavior.

A restart at any journal boundary revalidates the same grant before activation,
including after the consumed marker. Expiry, disabled policy, changed evidence or
failed-target state holds the transition for owner reconciliation. A pending
approval is never treated as an independent manual desired-pointer approval.
Completed grants cannot be replayed after installation. Existing runtime
interruption recovery runs before intake and does not automatically retry a
failed target.

Disabling the policy prevents new consumption. If a transaction is prepared or
armed, disabling holds that transaction. Preserve its journal and reconcile the
desired pointer with the actual installed revision through the existing reviewed
owner recovery process; deleting a journal would discard replay protection.

## Acceptance boundary

Isolated tests cover genuine review/CI validators, downloaded artifact plumbing,
permission/symlink rejection, replay, expiry during staging, review rejection,
rerun, policy revocation, clock rollback, failed artifacts, controller lock
ownership, process termination at each durable boundary and legacy dependency
upgrade/reversal. These tests do not prove a live host installation, protected
review availability, two no-SSH releases, reboot recovery or production G1.
Those operational gates require separate exact-release evidence and approval.
