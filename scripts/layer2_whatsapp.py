"""Byte-preserving preview parser for private WhatsApp transcript members."""

import hashlib
import json
from pathlib import PurePosixPath
import re
import stat
from zipfile import BadZipFile
import zlib

from archive_inventory import CHUNK


# Match the archive indexer's header grammar without importing its POSIX transfer layer.
DATE_TIME = r"\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4},? \d{1,2}:\d{2}"
MESSAGE_START = re.compile(rf"^[\u200e\u200f]?(?:\[{DATE_TIME}[^\]]{{0,18}}\] |{DATE_TIME}.{{0,15}}? - )")
LINE_END = re.compile(rb"\r\n?|\n")
SHA256 = re.compile(r"[0-9a-f]{64}")
ATTACHED = re.compile(r"<attached: ([^<>\r\n]+)>|([^<>\r\n]+) \(file attached\)")
FILE_KIND = {
    ".gif": "image", ".jpeg": "image", ".jpg": "image", ".png": "image", ".webp": "image",
    ".mov": "video", ".mp4": "video", ".m4a": "audio", ".mp3": "audio", ".opus": "audio",
    ".pdf": "document", ".vcf": "contact",
}
OMITTED = {f"{kind} omitted": kind for kind in set(FILE_KIND.values())}


class TranscriptLimit(ValueError):
    """The input needs a larger authorized parsing budget."""


def _lines(stream, max_line_bytes, max_total_bytes):
    pending = bytearray()
    total = 0
    while True:
        chunk = stream.read(min(CHUNK, max_line_bytes + 1, max_total_bytes - total + 1))
        if not isinstance(chunk, bytes):
            raise TypeError("A binary transcript stream is required")
        if not chunk:
            if pending:
                yield bytes(pending)
            return
        total += len(chunk)
        if total > max_total_bytes:
            raise TranscriptLimit("TRANSCRIPT_TOTAL_LIMIT")
        start = 0
        if pending.endswith(b"\r"):
            if chunk.startswith(b"\n"):
                pending.extend(b"\n")
                start = 1
            if len(pending) > max_line_bytes:
                raise TranscriptLimit("TRANSCRIPT_LINE_LIMIT")
            yield bytes(pending)
            pending.clear()
        for ending in LINE_END.finditer(chunk, start):
            stop = ending.end()
            if stop == len(chunk) and ending.group() == b"\r":
                break
            pending.extend(chunk[start:stop])
            if len(pending) > max_line_bytes:
                raise TranscriptLimit("TRANSCRIPT_LINE_LIMIT")
            yield bytes(pending)
            pending.clear()
            start = stop
        pending.extend(chunk[start:])
        if len(pending) > max_line_bytes:
            raise TranscriptLimit("TRANSCRIPT_LINE_LIMIT")


def _attachment_markers(payload):
    payload = payload.rstrip("\r\n").lstrip("\u200e\u200f")
    if ": " in payload and not payload.startswith("<attached: "):
        payload = payload.split(": ", 1)[1].lstrip("\u200e\u200f")
    if payload in OMITTED:
        return [{"state": "omitted", "kind": OMITTED[payload]}]
    match = ATTACHED.fullmatch(payload)
    if not match:
        return []
    name = match[1] or match[2]
    return [{
        "state": "referenced", "kind": FILE_KIND.get(PurePosixPath(name).suffix.casefold(), "unknown"),
        "name": name,
    }]


def _record(raw, start, start_line, end_line, kind, attachments):
    try:
        body = raw.decode("utf-8")
        decoding = "utf8"
    except UnicodeDecodeError:
        body = raw.decode("utf-8", errors="replace")
        decoding = "utf8_replacement"
    return {
        "locator": f"{kind}:lines:{start_line}-{end_line}",
        "start": start,
        "end": start + len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "body": body,
        "details": {
            "kind": "unmatched" if kind == "preamble" else kind,
            "start_line": start_line, "end_line": end_line,
            "decoding": decoding, "attachments": attachments,
        },
        "raw": raw,
    }


def iter_transcript(stream, *, max_line_bytes=CHUNK, max_record_bytes=4 * CHUNK, max_total_bytes=32 * CHUNK):
    """Yield source partitions with zero-based, half-open byte ranges and one-based line locators."""
    if any(type(limit) is not int or limit <= 0 for limit in (max_line_bytes, max_record_bytes, max_total_bytes)):
        raise ValueError("Transcript budgets must be positive integers")
    record = bytearray()
    kind = "preamble"
    attachments = []
    start = 0
    start_line = 1
    end_line = 0
    for end_line, line in enumerate(_lines(stream, max_line_bytes, max_total_bytes), start=1):
        text = line.decode("utf-8", errors="replace")
        if end_line == 1:
            text = text.removeprefix("\ufeff")
        header = MESSAGE_START.match(text)
        if header:
            if record:
                yield _record(bytes(record), start, start_line, end_line - 1, kind, attachments)
                start += len(record)
                record.clear()
            start_line = end_line
            kind = "message"
            attachments = _attachment_markers(text[header.end():])
        if len(record) + len(line) > max_record_bytes:
            raise TranscriptLimit("TRANSCRIPT_RECORD_LIMIT")
        record.extend(line)
    if record:
        yield _record(bytes(record), start, start_line, end_line, kind, attachments)


def _allowed_member_path(name):
    path = PurePosixPath(name)
    return bool(path.name and not path.is_absolute() and ".." not in path.parts
                and "\\" not in name and ":" not in name)


def resolve_attachment(archive, reference, *, tenant_id, max_attachment_bytes=64 * CHUNK, max_members=50_000):
    """Resolve an authorized ZIP member reference and hash its uncompressed original bytes."""
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("A tenant is required")
    if any(type(limit) is not int or limit <= 0 for limit in (max_attachment_bytes, max_members)):
        raise ValueError("Attachment budgets must be positive integers")
    if reference["state"] == "omitted":
        return dict(reference)
    if reference["state"] != "referenced":
        raise ValueError("A transcript attachment marker is required")
    name = reference["name"]
    if not _allowed_member_path(name):
        return {**reference, "state": "unsupported"}
    members = archive.infolist()
    if len(members) > max_members:
        return {**reference, "state": "limit_exceeded"}
    has_path = "/" in name
    candidates = [
        (ordinal, member) for ordinal, member in enumerate(members, start=1)
        if not member.is_dir() and (member.filename if has_path else PurePosixPath(member.filename).name) == name
    ]
    if not candidates:
        return {**reference, "state": "missing"}
    if len(candidates) != 1:
        return {**reference, "state": "ambiguous"}
    ordinal, member = candidates[0]
    result = {**reference, "member_ordinal": ordinal, "bytes": member.file_size}
    mode = stat.S_IFMT(member.external_attr >> 16)
    if (not _allowed_member_path(member.filename) or member.flag_bits & 1
            or mode not in (0, stat.S_IFREG)):
        return {**result, "state": "unsupported"}
    if member.file_size > max_attachment_bytes:
        return {**result, "state": "limit_exceeded"}
    digest = hashlib.sha256()
    size = 0
    try:
        with archive.open(member) as stream:
            while chunk := stream.read(min(CHUNK, max_attachment_bytes - size + 1)):
                size += len(chunk)
                if size > max_attachment_bytes:
                    return {**result, "state": "limit_exceeded"}
                digest.update(chunk)
    except (BadZipFile, EOFError, OSError, NotImplementedError, zlib.error):
        return {**result, "state": "unreadable"}
    if size != member.file_size:
        return {**result, "state": "unreadable"}
    sha256 = digest.hexdigest()
    return {**result, "state": "verified", "sha256": sha256, "storage_key": (tenant_id, sha256)}


def classify_payload(payload, *, recorded_digests):
    """Compare one authorized message's decoded payload with variants recorded for its scoped ID."""
    evidence = tuple(recorded_digests)
    if any(not isinstance(digest, str) or not SHA256.fullmatch(digest) for digest in evidence):
        raise ValueError("A recorded payload digest is invalid")
    if not isinstance(payload, dict):
        raise TypeError("A decoded message object is required")
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(b"whatsapp-message-json-v1\n" + encoded).hexdigest()
    if digest in evidence:
        state = "replay"
    else:
        state = "conflict" if evidence else "new"
    return {"state": state, "sha256": digest}
