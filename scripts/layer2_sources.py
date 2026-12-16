"""Authorize and verify one locally pinned archive member before handing off bytes."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
from zipfile import BadZipFile, ZipFile


IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
ZIP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}\.zip")
DIGEST = re.compile(r"[0-9a-f]{64}")
CHUNK = 64 * 1024


class SourceUnavailable(ValueError):
    """The requested object is not available under the current grant."""


@dataclass(frozen=True)
class Grant:
    tenant: str
    operations: frozenset[str]
    expires_at: int
    snapshot: str | None = None


@dataclass(frozen=True)
class MemberPin:
    snapshot: str
    tenant: str
    source: str
    version: str
    archive_name: str
    archive_sha256: str
    member_ordinal: int
    member_sha256: str
    member_bytes: int
    format: str
    expected_records: int
    parser_revision: str

    def __post_init__(self):
        names = (self.snapshot, self.tenant, self.source, self.version, self.parser_revision)
        if not all(isinstance(value, str) and IDENTIFIER.fullmatch(value) for value in names):
            raise ValueError("Invalid source identity")
        if not ZIP_NAME.fullmatch(self.archive_name):
            raise ValueError("Invalid archive name")
        if not all(DIGEST.fullmatch(value) for value in (self.archive_sha256, self.member_sha256)):
            raise ValueError("Invalid source digest")
        integers = (self.member_ordinal, self.member_bytes, self.expected_records)
        if not all(type(value) is int and value >= 0 for value in integers) or self.member_ordinal == 0:
            raise ValueError("Invalid member or expected counts")
        if self.format not in ("chatgpt", "whatsapp"):
            raise ValueError("Invalid member format")

    @property
    def manifest_sha256(self):
        encoded = json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()


def require_private(info, kind):
    if not kind(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise SourceUnavailable()
    if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise SourceUnavailable()


def identity(info):
    observed = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    return (*observed, info.st_ctime_ns) if os.name == "posix" else observed


@contextmanager
def open_private_file(directory, filename, maximum):
    directory = Path(directory)
    if Path(filename).name != filename or "/" in filename or "\\" in filename or ":" in filename:
        raise SourceUnavailable()
    path = directory / filename
    directory_info = directory.lstat()
    require_private(directory_info, stat.S_ISDIR)
    before = path.lstat()
    require_private(before, stat.S_ISREG)
    if before.st_size > maximum:
        raise SourceUnavailable()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    dir_fd = None
    try:
        if os.open in os.supports_dir_fd:
            dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            if identity(os.fstat(dir_fd))[:2] != identity(directory_info)[:2]:
                raise SourceUnavailable()
            fd = os.open(filename, flags, dir_fd=dir_fd)
        else:
            fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            require_private(opened, stat.S_ISREG)
            if identity(before) != identity(opened):
                raise SourceUnavailable()
            yield stream
            if (identity(os.fstat(stream.fileno())) != identity(opened)
                    or identity(path.lstat()) != identity(opened)):
                raise SourceUnavailable()
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


class Resolver:
    """The injected grant reader and pin registry belong to the trusted caller."""

    def __init__(self, *, source_root, scratch_root, members, grants, clock,
                 max_archive_bytes=128 * 1024, max_member_bytes=1024 * 1024, max_members=1000):
        self.source_root = Path(source_root)
        self.scratch_root = Path(scratch_root)
        self.members = members
        self.grants = grants
        self.clock = clock
        self.max_archive_bytes = max_archive_bytes
        self.max_member_bytes = max_member_bytes
        self.max_members = max_members
        if any(type(limit) is not int or limit < 1 for limit in (max_archive_bytes, max_member_bytes, max_members)):
            raise ValueError("Source limits must be positive integers")

    def require(self, principal, tenant, operation, snapshot=None):
        now = self.clock()
        for grant in self.grants(principal):
            if (grant.tenant == tenant and now < grant.expires_at and operation in grant.operations
                    and (grant.snapshot is None or grant.snapshot == snapshot)):
                return
        raise SourceUnavailable()

    def resolve(self, principal, tenant, snapshot, *, operation="ingest"):
        self.require(principal, tenant, operation, snapshot)
        try:
            pin = self.members[(tenant, snapshot)]
        except KeyError:
            raise SourceUnavailable() from None
        if pin.tenant != tenant or pin.snapshot != snapshot:
            raise SourceUnavailable()
        return pin

    @contextmanager
    def open_member(self, principal, pin, *, include_archive=False):
        if self.resolve(principal, pin.tenant, pin.snapshot) != pin or pin.member_bytes > self.max_member_bytes:
            raise SourceUnavailable()
        try:
            require_private(self.scratch_root.lstat(), stat.S_ISDIR)
            staged = tempfile.SpooledTemporaryFile(max_size=CHUNK, dir=self.scratch_root)
            with staged:
                with open_private_file(self.source_root, pin.archive_name, self.max_archive_bytes) as archive:
                    self.verify_archive(archive, pin)
                    with ZipFile(archive) as zipped:
                        self.verify_member(zipped, pin, staged)
                        if self.resolve(principal, pin.tenant, pin.snapshot) != pin:
                            raise SourceUnavailable()
                        staged.seek(0)
                        yield (staged, zipped) if include_archive else staged
        except (OSError, BadZipFile, EOFError, NotImplementedError) as exc:
            raise SourceUnavailable() from exc

    def verify_archive(self, archive, pin):
        digest = hashlib.sha256()
        remaining = self.max_archive_bytes
        while chunk := archive.read(min(CHUNK, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise SourceUnavailable()
            digest.update(chunk)
        if digest.hexdigest() != pin.archive_sha256:
            raise SourceUnavailable()
        archive.seek(0)

    def verify_member(self, zipped, pin, staged):
        members = zipped.infolist()
        if not pin.member_ordinal <= len(members) <= self.max_members:
            raise SourceUnavailable()
        member = members[pin.member_ordinal - 1]
        name = PurePosixPath(member.filename)
        mode = stat.S_IFMT(member.external_attr >> 16)
        if (member.is_dir() or mode not in (0, stat.S_IFREG) or member.flag_bits & 1
                or name.is_absolute() or ".." in name.parts or "\\" in member.filename
                or ":" in member.filename or member.file_size != pin.member_bytes):
            raise SourceUnavailable()
        size = 0
        digest = hashlib.sha256()
        with zipped.open(member) as selected:
            while chunk := selected.read(min(CHUNK, pin.member_bytes - size + 1)):
                size += len(chunk)
                if size > pin.member_bytes:
                    raise SourceUnavailable()
                digest.update(chunk)
                staged.write(chunk)
        if size != pin.member_bytes or digest.hexdigest() != pin.member_sha256:
            raise SourceUnavailable()
