# Isolated Layer 2 package preparation

The Layer 2 stage command copies an explicit allowlist from a full local Git commit. It bundles the Layer 2 import closure, the existing named-job runner and ledger dependencies, five Layer 2 test modules, and an opt-in adapter descriptor. It runs packaged tests and the offline vertical-slice demonstration in synthetic temporary state, then verifies the staged tree against the reviewed Git objects. The manifest includes the commit, file SHA-256 values, the observed test and smoke results, and `activated: false`. `verify` independently binds package bytes to the supplied Git revision and registry contract. Retain the original run receipt separately when attesting its test results.

The generated `registry.json` identifies `adapter_layer2` as `layer2_worker.BoundAdapter`, with explicit bound-instance dispatch and `default_enabled: false`. The smoke test imports that adapter from the package and exercises it with the existing dispatcher against a generated source, disposable ledger and catalogue. The inherited default registry is copied as a pinned dependency and its adapter list excludes Layer 2. The package exposes the isolated Layer 2 named-job path. The HQ preview and operational service units have separate delivery paths.

## Rehearse in local scratch

From the repository, choose the full reviewed SHA and an existing owner-controlled scratch directory. The following PowerShell example stages the pinned candidate, verifies it, and prepares an empty catalogue. The stage root and state root can be separate directories.

```powershell
$reviewed = '<full-reviewed-sha>'
$scratch = '<existing-private-scratch-directory>'
python -B scripts/stage_layer2.py --repo . --commit $reviewed stage --releases $scratch
$package = Join-Path $scratch $reviewed
python -B scripts/stage_layer2.py --repo . --commit $reviewed verify --package $package
python -B scripts/stage_layer2.py --repo . --commit $reviewed migrate --package $package --scratch $scratch --name empty-catalogue
```

For an existing catalogue, use a closed, quiescent Layer 2 copy whose SQLite checkpoint is complete. The migrator refuses WAL, SHM or journal sidecars. It records and retains the exact source bytes as `before.sqlite`, copies them into a new catalogue, applies the existing additive schema, and verifies SQLite, FTS, receipts, raw records and alignment evidence in the candidate. Record the pre-migration SHA-256 independently as well as the migration report. Both successful state operations publish only to fresh named scratch directories.

```powershell
$prior = '<existing-quiescent-layer2-copy>'
$baseline = (Get-FileHash -Algorithm SHA256 -LiteralPath $prior).Hash.ToLowerInvariant()
python -B scripts/stage_layer2.py --repo . --commit $reviewed migrate --package $package --scratch $scratch --name prepared --previous $prior
python -B scripts/stage_layer2.py --repo . --commit $reviewed rollback --package $package --prepared (Join-Path $scratch 'prepared') --expected-sha256 $baseline --scratch $scratch --name restored
Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $scratch 'restored/catalogue.sqlite')
```

Rollback restores the byte-identical prior catalogue into `restored`, runs read-only SQLite and schema checks, and writes a rollback receipt. Keep the source, prepared copy and staging evidence available for comparison. With an empty initial catalogue, rollback means retaining the unused candidate in scratch while leaving the former state absent. A quarantined package or interrupted stage can be investigated in its original scratch directory. Use a fresh scratch directory for the next rehearsal if a terminated process left its publication lock behind.

The local migration and rollback exercise demonstrates one host's package and state verification. Acceptance still requires a verified independent encrypted backup and restore, approval for the exact revision, and the authorized Nexus synthetic canary. The controlled successor procedure must bind the staged package, adapter permission, verified migration copy, approved prior catalogue and rollback manifest before any operational switch. Layer 1 certification remains the activation gate.
