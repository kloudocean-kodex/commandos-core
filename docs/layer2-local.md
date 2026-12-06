# Layer 2 local implementation

The isolated implementation takes a scoped, pinned member through source authorization, streaming parsing, a separate SQLite catalogue and one manually invoked named job. The defaults for the existing adapter registry, scheduler, release manifests and services are unchanged.

## Run locally

From this worktree, with Python 3.14 and an existing scratch parent:

    python -I -B -m unittest discover -s tests -p "test_layer2*.py" -v
    python -I -B -m unittest discover -s tests -p "test_private_task_ledger.py" -v

The demo accepts no historical input. It creates two synthetic ZIPs, an isolated catalogue and ledger, and a same-host verified SQLite backup in a temporary subdirectory. Use the ordinary interpreter invocation for this script so its adjacent modules are importable:

    python -B scripts/layer2_demo.py --scratch-parent <existing-scratch-directory>

Expected evidence is two visible versions, three stored source occurrences and two canonical occurrences after explicitly linking one reviewed overlap. The latest snapshot contains two distinct occurrences with identical text. Exact replay returns the same run receipt, and an unauthorized fixture identity is denied.

## Boundaries

- The caller supplies trusted grants, pins and a dedicated catalogue connection. The resolver verifies both the archive and selected member hashes. Named jobs are explicitly invoked and never register on the default runtime path.
- The catalogue seals record bytes and its canonical receipt transactionally. The owner-local read model also checks the bound named-job receipt and exact output checksum before returning search results or dashboard counts. An orphaned output file has no visibility authority.
- Changed WhatsApp payloads for a scoped native message are preserved as private versions. Searchable transcript contents and delivery versions have separate purposes. No live webhook calls the new version store.
- Search returns only authorized published source versions. The default source view retains every occurrence. The canonical view links only the exact published versions and ordered occurrences covered by an authorized review, preserving edited revisions and repeated messages. Unreviewed or clipped histories and live/archive identity joins require separate evidence.
- The Windows smoke does not attest POSIX permissions, actual process loss on Linux, independent encrypted host-loss recovery, current Nexus resource isolation, provider grants, or historical corpus completeness. The isolated Linux canary and one authorized member are controlled later steps.

## Off-host Linux check

Use a fresh checkout of the exact candidate, an existing owner-controlled scratch parent, and the same three commands above with the local Python interpreter. Record the OS, machine architecture and Git commit. The Layer 2 suite includes a real child-process kill and a POSIX ownership check. A valid Linux claim requires both cases to execute. The hosted ARM64 run requires separate authority and available included compute, and the Nexus non-regression evidence remains a separate gate.
