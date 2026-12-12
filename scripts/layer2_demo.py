"""Run an offline Layer 2 smoke check using only generated fixtures."""

import argparse
from contextlib import closing
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from zipfile import ZipFile

from layer2_catalog import Catalog
from layer2_sources import Grant, MemberPin, Resolver, SourceUnavailable
from layer2_worker import LocalLayer2
import private_task_ledger


def fixture(root, snapshot, count):
    raw = b"12/6/26, 10:01 - Fixture: exact orchard phrase\n" * count
    path = root / (snapshot + ".zip")
    with ZipFile(path, mode="x") as archive:
        archive.writestr("transcript.txt", raw)
    path.chmod(0o600)
    with path.open("rb") as stream:
        archive_digest = file_digest(stream, "sha256").hexdigest()
    return MemberPin(snapshot, "synthetic", "fixture-chat", snapshot, path.name, archive_digest, 1,
                     sha256(raw).hexdigest(), len(raw), "whatsapp", count, "local-probe-1")


def smoke(root):
    source_root = root / "sources"
    source_root.mkdir(mode=0o700)
    members = {}
    for index, snapshot in enumerate(("v1", "v2"), 1):
        pin = fixture(source_root, snapshot, index)
        members[(pin.tenant, pin.snapshot)] = pin
    owner = Grant("synthetic", frozenset({"ingest", "retrieve", "status", "reconcile"}), 2000)

    def clock():
        return 1000

    resolver = Resolver(
        source_root=source_root, scratch_root=root, members=members,
        grants=lambda subject: (owner,) if subject == "fixture-owner" else (), clock=clock,
    )
    with closing(sqlite3.connect(root / "catalog.sqlite")) as data, closing(
        sqlite3.connect(root / "ledger.sqlite")
    ) as ledger:
        private_task_ledger.initialize(ledger)
        catalog = Catalog(data)
        worker = LocalLayer2(catalog=catalog, ledger=ledger, resolver=resolver, output_directory=root / "outputs")
        first = worker.run_ingest("fixture-owner", "synthetic", "v1", now=1000, deadline=1300, clock=clock)
        second = worker.run_ingest("fixture-owner", "synthetic", "v2", now=1000, deadline=1300, clock=clock)
        replay = worker.run_ingest("fixture-owner", "synthetic", "v2", now=1000, deadline=1300, clock=clock)
        if first["status"] != "succeeded" or second["status"] != "succeeded":
            raise RuntimeError("Synthetic publication failed")
        if not replay.get("duplicate") or replay["exec_id"] != second["exec_id"]:
            raise RuntimeError("Synthetic replay changed the execution")
        try:
            worker.search("fixture-other", "synthetic", "orchard")
        except SourceUnavailable:
            pass
        else:
            raise RuntimeError("Unauthorized synthetic caller was admitted")
        matches = worker.search("fixture-owner", "synthetic", "exact orchard phrase", snapshot="v2")
        if len(matches) != 2 or matches[0]["sha256"] != matches[1]["sha256"] or matches[0]["start"] == matches[1]["start"]:
            raise RuntimeError("Synthetic exact search lost an occurrence")
        mapping = worker.link_versions("fixture-owner", "synthetic", "v1", "v2",
                                       alignments=[(1, 1, "same")], evidence_ref="fixture-reviewed-prefix")
        canonical = worker.search("fixture-owner", "synthetic", "exact orchard phrase", view="canonical")
        if mapping["linked_records"] != 1 or len(canonical) != 2:
            raise RuntimeError("Synthetic canonical search changed a repeated occurrence")
        with closing(sqlite3.connect(root / "backup.sqlite")) as backup:
            copied = catalog.backup(backup)
        report = worker.dashboard("fixture-owner", "synthetic")
        if report != {"visible_versions": 2, "visible_records": 3} or copied["indexed_records"] != 3:
            raise RuntimeError("Synthetic catalogue totals changed")
    return {**report, "v2_distinct_occurrences": len(matches), "canonical_occurrences": len(canonical), "ledger_replay": True,
            "unauthorized_denied": True, "same_host_backup_verified": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch-parent", type=Path, required=True, help="Existing local directory for temporary fixtures")
    args = parser.parse_args()
    if os.name == "posix":
        os.umask(0o077)
    root = args.scratch_parent.resolve(strict=True)
    if not root.is_dir():
        parser.error("scratch parent must be an existing directory")
    with tempfile.TemporaryDirectory(prefix="commandos-layer2-demo-", dir=root) as scratch:
        data = smoke(Path(scratch))
    print(json.dumps(data, sort_keys=True))


if __name__ == "__main__":
    main()
