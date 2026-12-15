"""Owner-operated private WhatsApp archive intake, query and backup."""

import argparse
from collections import Counter
from contextlib import closing
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import tempfile
import unicodedata
from urllib.error import HTTPError
from zipfile import ZipFile

from archive_inventory import CHUNK
from archive_transfer import ArchiveError, DriveArchive, Source, private_work, require, require_private
from archive_transfer import sync_directory, transfer, verify_archive
from drive_inventory import CONFIG

TEXT_LIMIT = 32 * CHUNK
UNPACKED_LIMIT = 12 * 1024**3
DATE_TIME = r"\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4},? \d{1,2}:\d{2}"
MESSAGE_START = re.compile(rf"^[\u200e\u200f]?(?:\[{DATE_TIME}[^\]]{{0,18}}\] |{DATE_TIME}.{{0,15}}? - )")

SCHEMA = """
CREATE TABLE IF NOT EXISTS source (file_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS members (
    id INTEGER PRIMARY KEY, filename TEXT NOT NULL, disposition TEXT NOT NULL,
    bytes INTEGER NOT NULL, crc INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, member INTEGER NOT NULL REFERENCES members,
    ordinal INTEGER NOT NULL, start_line INTEGER NOT NULL, body TEXT NOT NULL,
    UNIQUE(member, ordinal)
);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(body, content='messages', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS add_to_search AFTER INSERT ON messages BEGIN
    INSERT INTO search(rowid, body) VALUES(new.id, new.body);
END;
"""


def validated_members(archive):
    members = archive.infolist()
    require(len(members) <= 50_000 and sum(member.file_size for member in members) <= UNPACKED_LIMIT, "ZIP_EXPANSION_LIMIT")
    for member in members:
        name = member.filename
        path = PurePosixPath(name)
        require(not path.is_absolute() and ".." not in path.parts and ":" not in name and "\\" not in name,
                "ZIP_MEMBER_PATH")
        mode = stat.S_IFMT(member.external_attr >> 16)
        require(not member.flag_bits & 1 and mode in (0, stat.S_IFDIR, stat.S_IFREG), "ZIP_MEMBER_TYPE")
    require(archive.testzip() is None, "ZIP_MEMBER_CHECKSUM")
    return members


def parse_messages(stream):
    lines = []
    first_line = None
    for number, line in enumerate(stream, 1):
        if MESSAGE_START.match(line):
            if lines:
                yield first_line, "".join(lines)
            lines = []
            first_line = number
        if first_line is not None:
            lines.append(unicodedata.normalize("NFC", line))
    if lines:
        yield first_line, "".join(lines)


def open_db(path, create=False):
    if create and not path.exists() and not path.is_symlink():
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600))
    require_private(path, stat.S_ISREG)
    db = sqlite3.connect(path)
    db.execute("PRAGMA foreign_keys=ON")
    return closing(db)


def verify_db(db, source):
    row = db.execute("SELECT file_id, sha256 FROM source").fetchall()
    require(row == [(source.file_id, source.sha256)], "INDEX_SOURCE_MISMATCH")
    require(db.execute("PRAGMA quick_check").fetchone() == ("ok",), "INDEX_INTEGRITY")
    db.execute("INSERT INTO search(search, rank) VALUES('integrity-check', 1)")


def index_archive(source, work):
    path = work / "archive.zip"
    verify_archive(source, path)
    with open_db(work / "index.sqlite", create=True) as db:
        db.executescript(SCHEMA)
        with db:
            if db.execute("SELECT 1 FROM source").fetchone():
                verify_db(db, source)
                return summary(db)
            db.execute("INSERT INTO source VALUES(?, ?)", (source.file_id, source.sha256))
            with ZipFile(path) as archive:
                for member_id, member in enumerate(validated_members(archive), 1):
                    disposition = "directory" if member.is_dir() else "crc_verified_attachment"
                    rows = []
                    if PurePosixPath(member.filename).suffix.casefold() == ".txt":
                        require(member.file_size <= TEXT_LIMIT, "TRANSCRIPT_SIZE_LIMIT")
                        with io.TextIOWrapper(archive.open(member), encoding="utf-8-sig") as stream:
                            rows = list(parse_messages(stream))
                        if rows:
                            disposition = "indexed_transcript"
                    db.execute("INSERT INTO members VALUES(?, ?, ?, ?, ?)",
                               (member_id, member.filename, disposition, member.file_size, member.CRC))
                    db.executemany("INSERT INTO messages(member, ordinal, start_line, body) VALUES(?, ?, ?, ?)",
                                   ((member_id, ordinal, line, body) for ordinal, (line, body) in enumerate(rows, 1)))
            verify_db(db, source)
        return summary(db)


def summary(db):
    dispositions = Counter(dict(db.execute("SELECT disposition, count(*) FROM members GROUP BY disposition")))
    return {
        "members": dispositions.total(),
        "member_dispositions": dict(dispositions),
        "indexed_records": db.execute("SELECT count(*) FROM messages").fetchone()[0],
    }


def search_count(source, work, phrase):
    # A quoted phrase gives deterministic matching without accepting unrestricted FTS syntax.
    require(0 < len(phrase) <= 256 and "\x00" not in phrase, "QUERY_INVALID")
    expression = '"' + phrase.replace('"', '""') + '"'
    with open_db(work / "index.sqlite") as db:
        require(db.execute("SELECT file_id, sha256 FROM source").fetchall() == [(source.file_id, source.sha256)],
                "INDEX_SOURCE_MISMATCH")
        return {"matches": db.execute("SELECT count(*) FROM search WHERE search MATCH ?", (expression,)).fetchone()[0]}


def copy_snapshot(source, work, destination):
    archive = work / "archive.zip"
    verify_archive(source, archive)
    require_private(destination.parent, stat.S_ISDIR)
    require(not destination.exists() and not destination.is_symlink(), "SNAPSHOT_EXISTS")
    with tempfile.TemporaryDirectory(prefix=".snapshot-", dir=destination.parent) as temporary:
        prepared = Path(temporary) / "ready"
        prepared.mkdir(mode=0o700)
        with archive.open("rb") as original, (prepared / "archive.zip").open("xb") as snapshot:
            shutil.copyfileobj(original, snapshot, CHUNK)
            snapshot.flush()
            os.fsync(snapshot.fileno())
        verify_archive(source, prepared / "archive.zip")
        with open_db(work / "index.sqlite") as original, open_db(prepared / "index.sqlite", create=True) as snapshot:
            original.backup(snapshot)
            with snapshot:
                verify_db(snapshot, source)
            totals = summary(snapshot)
        sync_directory(prepared)
        require(not destination.exists() and not destination.is_symlink(), "SNAPSHOT_EXISTS")
        prepared.rename(destination)
        sync_directory(destination.parent)
    return totals


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("download", "index", "search-count", "snapshot"))
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--max-ranges", type=int)
    parser.add_argument("--query-file", type=Path)
    parser.add_argument("--destination", type=Path)
    args = parser.parse_args()
    try:
        source = Source.read(args.source)
        with private_work(args.work):
            if args.operation == "download":
                require(args.max_ranges is None or args.max_ranges > 0, "RANGE_LIMIT_INVALID")
                result = transfer(source, DriveArchive(source, args.config), args.work, args.max_ranges)
            elif args.operation == "index":
                result = index_archive(source, args.work)
            elif args.operation == "search-count":
                require(args.query_file is not None, "QUERY_FILE_REQUIRED")
                require_private(args.query_file, stat.S_ISREG)
                with args.query_file.open(encoding="utf-8") as stream:
                    result = search_count(source, args.work, stream.read(257).strip())
            else:
                require(args.destination is not None, "SNAPSHOT_DESTINATION_REQUIRED")
                with private_work(args.destination.parent):
                    result = copy_snapshot(source, args.work, args.destination)
    except Exception as exc:
        code = str(exc) if isinstance(exc, ArchiveError) else type(exc).__name__
        if isinstance(exc, HTTPError):
            code += "_" + str(exc.code)
        print(json.dumps({"operation": args.operation, "failure": code}, sort_keys=True))
        return 1
    print(json.dumps({"operation": args.operation, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
