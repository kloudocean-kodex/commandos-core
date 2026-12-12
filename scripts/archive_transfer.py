"""Download one pinned Drive archive with a private, durable byte checkpoint."""

from contextlib import contextmanager
import configparser
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from archive_inventory import CHUNK, fingerprint
from drive_inventory import REMOTE, check_config

RANGE_BYTES = 16 * CHUNK
MAX_ARCHIVE_BYTES = 8 * 1024**3


class ArchiveError(ValueError):
    """A fixed diagnostic suitable for a count-only job result."""


def require(condition, message):
    if not condition:
        raise ArchiveError(message)


@dataclass(frozen=True)
class Source:
    file_id: str
    size: int
    sha256: str

    @classmethod
    def read(cls, spec):
        require_private(spec, stat.S_ISREG)
        with spec.open("rb") as stream:
            raw = json.loads(stream.read(4096))
        require(isinstance(raw, dict) and set(raw) == {"file_id", "size", "sha256"}, "SOURCE_SCHEMA")
        file_id, size, sha256 = raw["file_id"], raw["size"], raw["sha256"]
        require(isinstance(file_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{8,256}", file_id)
                and type(size) is int and 0 < size <= MAX_ARCHIVE_BYTES
                and isinstance(sha256, str) and re.fullmatch(r"[0-9a-f]{64}", sha256), "SOURCE_SCHEMA")
        return cls(file_id, size, sha256)


def require_private(path, is_type):
    info = path.lstat()
    require(is_type(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
            "PRIVATE_PATH_REQUIRED")


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def private_work(work):
    work.mkdir(mode=0o700, exist_ok=True)
    require_private(work, stat.S_ISDIR)
    info = os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR
    with os.fdopen(os.open(work / ".lock", info, 0o600), "r+b") as lock:
        require_private(work / ".lock", stat.S_ISREG)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def atomic_write(path, value):
    fd, temporary = tempfile.mkstemp(prefix=".checkpoint-", dir=path.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


class DriveArchive:
    def __init__(self, source, config):
        check_config(config)
        parsed = configparser.ConfigParser(interpolation=None)
        parsed.read(config)
        self.token = json.loads(parsed[REMOTE]["token"])["access_token"]
        self.source = source

    def request(self, query, byte_range=None):
        headers = {"Accept-Encoding": "identity"}
        if byte_range is not None:
            headers["Range"] = byte_range
        url = f"https://www.googleapis.com/drive/v3/files/{self.source.file_id}?{urlencode(query)}"
        request = Request(url, headers=headers)
        request.add_unredirected_header("Authorization", "Bearer " + self.token)
        return urlopen(request, timeout=60)

    def version(self):
        with self.request({"fields": "id,size,sha256Checksum,version,capabilities(canDownload)",
                           "supportsAllDrives": "true"}) as response:
            item = json.load(response)
        require(item.get("id") == self.source.file_id and item.get("size") == str(self.source.size)
                and item.get("sha256Checksum") == self.source.sha256, "PROVIDER_SOURCE_MISMATCH")
        require(item.get("version") and item.get("capabilities", {}).get("canDownload") is True,
                "PROVIDER_DOWNLOAD_UNAVAILABLE")
        return item["version"]

    def open_range(self, first, last):
        return self.request({"alt": "media", "supportsAllDrives": "true"}, f"bytes={first}-{last}")


def verify_archive(source, archive):
    require_private(archive, stat.S_ISREG)
    result = fingerprint(archive)
    require(result["bytes"] == source.size and result["sha256"] == source.sha256, "ARCHIVE_CHECKSUM")


def resumed_digest(partial, committed, expected_digest):
    digest = hashlib.sha256()
    remaining = committed
    partial.seek(0)
    while remaining:
        data = partial.read(min(remaining, CHUNK))
        require(data, "CHECKPOINT_TRUNCATED")
        digest.update(data)
        remaining -= len(data)
    require(digest.hexdigest() == expected_digest, "CHECKPOINT_CHECKSUM")
    partial.truncate(committed)
    return digest


def append_range(provider, partial, digest, first, last, total):
    with provider.open_range(first, last) as response:
        require(response.status == 206 and response.headers.get("Content-Range") == f"bytes {first}-{last}/{total}",
                "PROVIDER_RANGE_MISMATCH")
        remaining = last - first + 1
        while data := response.read(CHUNK):
            require(len(data) <= remaining, "PROVIDER_RANGE_OVERFLOW")
            partial.write(data)
            digest.update(data)
            remaining -= len(data)
        require(remaining == 0, "PROVIDER_RANGE_TRUNCATED")
    partial.flush()
    os.fsync(partial.fileno())


def transfer(source, provider, work, max_ranges=None):
    """Return progress for one locked owner-only working directory."""
    archive, partial = work / "archive.zip", work / "archive.part"
    checkpoint = work / "checkpoint.json"
    if archive.exists() or archive.is_symlink():
        verify_archive(source, archive)
        return {"status": "complete", "bytes": source.size, "resumed_from_bytes": source.size, "downloaded_bytes": 0}
    binding = {"version": provider.version(), "source": source.file_id, "archive_sha256": source.sha256}
    if not checkpoint.exists() and not checkpoint.is_symlink():
        atomic_write(checkpoint, {**binding, "offset": 0, "prefix_sha256": hashlib.sha256().hexdigest()})
    require_private(checkpoint, stat.S_ISREG)
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    offset = saved.get("offset")
    require(all(saved.get(key) == value for key, value in binding.items()) and type(offset) is int
            and 0 <= offset <= source.size, "CHECKPOINT_SOURCE_MISMATCH")
    start = offset
    if partial.exists() or partial.is_symlink():
        require_private(partial, stat.S_ISREG)
    fd = os.open(partial, os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+b") as stream:
        digest = resumed_digest(stream, offset, saved.get("prefix_sha256"))
        ranges = 0
        while offset < source.size and (max_ranges is None or ranges < max_ranges):
            last = min(offset + RANGE_BYTES, source.size) - 1
            append_range(provider, stream, digest, offset, last, source.size)
            offset = last + 1
            ranges += 1
            atomic_write(checkpoint, {**binding, "offset": offset, "prefix_sha256": digest.hexdigest()})
    complete = offset == source.size
    if complete:
        require(digest.hexdigest() == source.sha256 and provider.version() == binding["version"], "ARCHIVE_CHECKSUM")
        partial.replace(archive)
        sync_directory(work)
    return {"status": "complete" if complete else "checkpointed", "bytes": offset, "resumed_from_bytes": start,
            "downloaded_bytes": offset - start}
