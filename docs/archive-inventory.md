# MEMORY archive inventory
Local first stage: SHA-256 inventory of regular files in an owner-selected directory, with byte counts, duplicate groups, skipped paths and errors. Stream files in chunks, never modify originals, no network, no extraction, no deletion. Run on a stable private filesystem (do not concurrently mutate the source). Choose a new manifest path outside the input tree on the same local filesystem as its temporary manifest. Manifest contains sensitive filenames and hashes; keep it private, never commit it or publish logs. Example: python3 scripts/archive_inventory.py /private/imports /private/manifests/inventory-001.json . Duplicate bytes are potential, not verified disk savings (hard links and compression may affect actual usage). This is whole-file inventory, not ZIP-member inspection, chat parsing, semantic deduplication, permission verification, or complete knowledge ingestion. Next: format-specific importers, provenance, access partitions, searchable index, reconciliation counts, encrypted independent backups and evaluation.

## Ingest a private WhatsApp archive

Run from a reviewed checkout on Linux as the archive owner. Prepare an owner-only JSON file with exactly three fields. Supply the Drive file ID as a string, the size in bytes as an integer, and the provider SHA-256 as lowercase hexadecimal. Derive these from the exact authorized Drive object before retrieval. Use a private working directory dedicated to that source.

~~~bash
python3 scripts/archive_ingest.py download --source /private/source.json --work /private/intake
python3 scripts/archive_ingest.py index --source /private/source.json --work /private/intake
python3 scripts/archive_ingest.py search-count --source /private/source.json --work /private/intake --query-file /private/query.txt
python3 scripts/archive_ingest.py snapshot --source /private/source.json --work /private/intake --destination /private-backups/archive
~~~

The download uses the existing authenticated rclone Drive config, or an owner-only copy selected with the config option. If its access token expires, refresh it through the existing authorized rclone session and rerun the same command. Reusing the working directory resumes from the last flushed and hash-verified 16 MiB checkpoint. A changed provider version or checksum stops the transfer. The optional max-ranges limit allows a controlled pause. The tool uses the Drive download endpoint for the pinned file only.

The index verifies ZIP member CRCs without extracting files, preserves member occurrence, transcript line and message ordinal, and keeps text in owner-only SQLite FTS5. It records attachments as CRC-verified, with content analysis pending. Repeating index on the verified source checks the existing index and returns the same counts. Search takes an owner-only query file and returns a match count.

To restore, use the same snapshot command with the backup as the working directory and a fresh destination under an existing private parent. The new snapshot is published only after the ZIP checksum and SQLite/FTS integrity checks pass. Verify the restored result with search-count. Store a backup in an existing private location independent from the working host when the recovery test must cover host loss.

The command handles a single authorized source per working directory. Task scheduling, production worker registration, a network retrieval API and cross-tenant access control are separate deployment work.
