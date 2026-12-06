#!/usr/bin/env python3
"""Stage and rehearse Layer 2 from pinned Git bytes in local scratch."""

import argparse
from contextlib import contextmanager
from hashlib import file_digest, sha256
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

from stage_release import git


RUNTIME = (
    "adapter_dispatch.py", "adapter_registry.py", "archive_inventory.py", "nexus_heartbeat.py",
    "private_task_ledger.py", "layer2_catalog.py", "layer2_chatgpt.py", "layer2_demo.py",
    "layer2_inventory.py", "layer2_sources.py", "layer2_whatsapp.py", "layer2_worker.py",
)
TESTS = (
    "test_layer2_catalog.py", "test_layer2_chatgpt.py", "test_layer2_process.py",
    "test_layer2_whatsapp.py", "test_layer2_worker.py",
)
FILES = tuple(f"scripts/{name}" for name in RUNTIME) + tuple(f"tests/{name}" for name in TESTS)
REGISTRY = {
    "schema": 1,
    "adapter": {"name": "adapter_layer2", "binding": "layer2_worker.BoundAdapter",
                "dispatch": "explicit-bound-instance", "default_enabled": False, "network": False},
}
SHA256 = re.compile(r"[0-9a-f]{64}")
GIT_SHA = re.compile(r"[0-9a-f]{40}")
STATE_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}")

CHILD_START = """
import json
from pathlib import Path
import sys
package = Path(sys.argv[1])
sys.path.insert(0, str(package / 'scripts'))
"""
PROBE = """
import unittest
from adapter_dispatch import default_names
from layer2_demo import smoke
from layer2_worker import BoundAdapter, describe
adapter = json.loads((package / 'registry.json').read_text(encoding='utf-8'))['adapter']
if (adapter['name'] in default_names() or adapter['binding'] != 'layer2_worker.BoundAdapter'
        or BoundAdapter.__module__ != 'layer2_worker'
        or describe() != {key: adapter[key] for key in ('name', 'network', 'default_enabled')}):
    raise RuntimeError('Layer 2 adapter registration is inconsistent')
suite = unittest.defaultTestLoader.discover(str(package / 'tests'), pattern='test_layer2_*.py')
results = unittest.TextTestRunner(verbosity=2).run(suite)
if not results.wasSuccessful() or results.expectedFailures or results.testsRun <= len(results.skipped):
    raise RuntimeError('Packaged Layer 2 tests did not establish evidence')
counts = {'passed': results.testsRun - len(results.skipped), 'skipped': len(results.skipped)}
print(json.dumps({'tests': counts, 'smoke': smoke(Path(sys.argv[2]))}))
"""
CATALOG_CHECK = """
from contextlib import closing
import sqlite3
from layer2_catalog import Catalog
def verify_database(db):
    if (db.execute('PRAGMA quick_check').fetchone() != ('ok',)
            or db.execute('PRAGMA foreign_key_check').fetchone() is not None):
        raise RuntimeError('Catalogue integrity verification failed')
    if db.execute("SELECT 1 FROM sqlite_master WHERE name NOT GLOB 'layer2_*' "
                  "AND name NOT GLOB 'sqlite_*' LIMIT 1").fetchone() is not None:
        raise RuntimeError('Use a separate Layer 2 catalogue database')
path = Path(sys.argv[2])
if sys.argv[3] == 'migrate':
    with closing(sqlite3.connect(path)) as db:
        verify_database(db)
        catalogue = Catalog(db)
        print(json.dumps(catalogue.verify()))
else:
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        verify_database(db)
        print(json.dumps({'sqlite': 'ok'}))
"""


def _plain(info):
    return not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _directory(path):
    path = Path(path).absolute()
    for segment in (path, *path.parents):
        info = segment.lstat()
        if not stat.S_ISDIR(info.st_mode) or not _plain(info):
            raise ValueError("Use a regular local directory without redirected parents")
    return path


def _regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not _plain(info) or info.st_nlink != 1:
        raise ValueError(f"Not a regular staged file: {path.name}")


def _wire(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, indent=2) + "\n").encode("ascii")


def _write(path, data):
    with path.open("xb") as stream:
        stream.write(data)
    path.chmod(0o600)


def _digest(path):
    _regular(path)
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _commit(repo, commit):
    if not isinstance(commit, str) or not GIT_SHA.fullmatch(commit):
        raise ValueError("Use the full reviewed Git SHA")
    if git(repo, "rev-parse", "--verify", commit + "^{commit}").decode().strip() != commit:
        raise ValueError("Git commit mismatch")


def _git_files(repo, commit):
    tree = git(repo, "ls-tree", "-r", "-z", commit, "--", *FILES)
    objects = {}
    for entry in tree.split(b"\0")[:-1]:
        metadata, path = entry.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        if mode in (b"100644", b"100755") and kind == b"blob":
            objects[path.decode("ascii")] = oid
    if set(objects) != set(FILES):
        raise ValueError("Pinned Git tree is missing a regular allowlisted file")
    requests = b"".join(objects[name] + b"\n" for name in FILES)
    result = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"], input=requests,
                            capture_output=True, timeout=30, check=True)
    with io.BytesIO(result.stdout) as stream:
        for name in FILES:
            oid, kind, size = stream.readline().split()
            if oid != objects[name] or kind != b"blob" or not size.isdigit():
                raise ValueError("Pinned Git blob mismatch")
            count = int(size)
            raw = stream.read(count)
            if len(raw) != count or stream.read(1) != b"\n":
                raise ValueError("Pinned Git blob is incomplete")
            yield name, raw
        if stream.read(1):
            raise ValueError("Unexpected pinned Git data")


@contextmanager
def _destination(parent, name):
    parent = _directory(parent)
    if not STATE_NAME.fullmatch(name):
        raise ValueError("Invalid name for isolated destination")
    target = parent / name
    claim = parent / (".layer2-" + name + ".lock")
    claim.mkdir(mode=0o700)
    try:
        if target.exists() or target.is_symlink():
            raise FileExistsError(f"Destination already exists: {name}")
        with tempfile.TemporaryDirectory(prefix=".layer2-", dir=parent) as scratch:
            pending = Path(scratch) / "candidate"
            pending.mkdir(mode=0o700)
            yield pending, target
            if target.exists() or target.is_symlink():
                raise FileExistsError(f"Destination already exists: {name}")
            pending.rename(target)
    finally:
        claim.rmdir()


def _run(package, code, scratch, *args):
    home = Path(scratch) / "home"
    home.mkdir(mode=0o700, exist_ok=True)
    env = {"PATH": os.defpath, "HOME": str(home), "USERPROFILE": str(home), "LANG": "C.UTF-8",
           "TMP": str(scratch), "TEMP": str(scratch), "TMPDIR": str(scratch)}
    if os.name == "nt" and "SystemRoot" in os.environ:
        env["SystemRoot"] = os.environ["SystemRoot"]
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", CHILD_START + code, str(package), *map(str, args)],
        cwd=scratch, env=env, capture_output=True, text=True, encoding="utf-8", timeout=120, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Isolated Layer 2 check failed:\n{result.stderr}")
    return json.loads(result.stdout)


def _validate_layout(package, names):
    expected_dirs = {Path(name).parent for name in names} - {Path(".")}
    expected_files = {Path(name) for name in names}
    seen = set()
    for path in package.iterdir():
        relative = path.relative_to(package)
        if relative in expected_dirs:
            _directory(path)
            for member in path.iterdir():
                _regular(member)
                seen.add(member.relative_to(package))
        else:
            _regular(path)
            seen.add(relative)
    if seen != expected_files:
        raise ValueError("Package tree does not match the allowlist")


def _read_metadata(path):
    _regular(path)
    raw = path.read_bytes()
    document = json.loads(raw)
    if (not isinstance(document, dict) or type(document.get("schema")) is not int
            or raw != _wire(document)):
        raise ValueError(f"Invalid metadata: {path.name}")
    return document


def verify(repo, commit, package):
    """Verify package bytes against reviewed Git and the deterministic opt-in registry."""
    _commit(repo, commit)
    package = _directory(package)
    _validate_layout(package, (*FILES, "registry.json", "manifest.json"))
    manifest = _read_metadata(package / "manifest.json")
    hashes = {name: sha256(raw).hexdigest() for name, raw in _git_files(repo, commit)}
    hashes["registry.json"] = sha256(_wire(REGISTRY)).hexdigest()
    expected = {"format": "commandos-layer2", "schema": 1, "commit": commit, "activated": False, "files": hashes}
    if not isinstance(manifest, dict) or set(manifest) != {*expected, "checks"}:
        raise ValueError("Invalid candidate manifest")
    if any(manifest[key] != value for key, value in expected.items()) or manifest["activated"] is not False:
        raise ValueError("Candidate manifest does not match the pinned release")
    checks = manifest["checks"]
    if not isinstance(checks, dict) or set(checks) != {"tests", "smoke"}:
        raise ValueError("Invalid recorded check metadata")
    tests = checks["tests"]
    if (not isinstance(tests, dict) or set(tests) != {"passed", "skipped"}
            or type(tests["passed"]) is not int or tests["passed"] < 1
            or type(tests["skipped"]) is not int or tests["skipped"] < 0
            or not isinstance(checks["smoke"], dict)):
        raise ValueError("Invalid recorded check metadata")
    for name, digest in hashes.items():
        if _digest(package / name) != digest:
            raise ValueError(f"Layer 2 integrity check failed: {name}")
    return manifest


def stage(repo, commit, releases):
    """Copy the exact allowlist, check the packaged runtime, then publish into scratch."""
    _commit(repo, commit)
    with _destination(releases, commit) as (candidate, target):
        (candidate / "scripts").mkdir(mode=0o700)
        (candidate / "tests").mkdir(mode=0o700)
        hashes = {}
        for name, raw in _git_files(repo, commit):
            compile(raw, name, "exec")
            _write(candidate / name, raw)
            hashes[name] = sha256(raw).hexdigest()
        registry = _wire(REGISTRY)
        _write(candidate / "registry.json", registry)
        hashes["registry.json"] = sha256(registry).hexdigest()
        with tempfile.TemporaryDirectory(prefix="checks-", dir=candidate.parent) as tests:
            fixture = Path(tests) / "fixture"
            fixture.mkdir(mode=0o700)
            checks = _run(candidate, PROBE, tests, fixture)
        _write(candidate / "manifest.json", _wire({
            "format": "commandos-layer2", "schema": 1, "commit": commit,
            "activated": False, "files": hashes, "checks": checks,
        }))
        verify(repo, commit, candidate)
    return target


def _copy_quiescent_catalogue(source, destination):
    source = Path(source).absolute()
    _directory(source.parent)
    sidecars = tuple(source.with_name(source.name + suffix) for suffix in ("-wal", "-shm", "-journal"))
    if any(path.exists() or path.is_symlink() for path in sidecars):
        raise ValueError("Use a quiescent catalogue copy without SQLite sidecars")
    before = _digest(source)
    with source.open("rb") as original, destination.open("xb") as copied:
        shutil.copyfileobj(original, copied)
    destination.chmod(0o600)
    if (_digest(destination) != before or _digest(source) != before
            or any(path.exists() or path.is_symlink() for path in sidecars)):
        raise ValueError("Catalogue input changed during copy")
    return before


def migrate(repo, commit, package, scratch, name, previous=None):
    """Prepare a separate SQLite catalogue and retain an exact copy for rehearsed rollback."""
    verify(repo, commit, package)
    package = _directory(package)
    with _destination(scratch, name) as (candidate, target):
        database = candidate / "catalogue.sqlite"
        anchor = None
        if previous is not None:
            baseline = candidate / "before.sqlite"
            anchor = _copy_quiescent_catalogue(previous, baseline)
            _copy_quiescent_catalogue(baseline, database)
        details = _run(package, CATALOG_CHECK, candidate.parent, database, "migrate")
        database.chmod(0o600)
        _write(candidate / "migration.json", _wire({
            "schema": 1, "commit": commit, "activated": False,
            "previous_sha256": anchor, "catalogue_sha256": _digest(database), "verification": details,
        }))
    return target


def rollback(repo, commit, package, prepared, expected_sha256, scratch, name):
    """Restore a pinned baseline into another fresh directory, preserving all inputs."""
    if not isinstance(expected_sha256, str) or not SHA256.fullmatch(expected_sha256):
        raise ValueError("Use the recorded pre-migration SHA-256")
    verify(repo, commit, package)
    prepared = _directory(prepared)
    package = _directory(package)
    report = _read_metadata(prepared / "migration.json")
    if (report.get("commit") != commit or report.get("previous_sha256") != expected_sha256
            or report.get("schema") != 1 or report.get("activated") is not False):
        raise ValueError("Rollback baseline does not match the recorded migration")
    with _destination(scratch, name) as (candidate, target):
        database = candidate / "catalogue.sqlite"
        if _copy_quiescent_catalogue(prepared / "before.sqlite", database) != expected_sha256:
            raise ValueError("Rollback baseline SHA-256 mismatch")
        details = _run(package, CATALOG_CHECK, candidate.parent, database, "rollback")
        if _digest(database) != expected_sha256:
            raise ValueError("Restored original changed during verification")
        _write(candidate / "rollback.json", _wire({
            "schema": 1, "commit": commit, "activated": False,
            "restored_sha256": expected_sha256, "verification": details,
        }))
    return target


def main():
    if os.name == "posix":
        os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    stage_args = commands.add_parser("stage")
    stage_args.add_argument("--releases", type=Path, required=True)
    for command in ("verify", "migrate", "rollback"):
        sub = commands.add_parser(command)
        sub.add_argument("--package", type=Path, required=True)
        if command != "verify":
            sub.add_argument("--scratch", type=Path, required=True)
            sub.add_argument("--name", required=True)
        if command == "migrate":
            sub.add_argument("--previous", type=Path)
        if command == "rollback":
            sub.add_argument("--prepared", type=Path, required=True)
            sub.add_argument("--expected-sha256", required=True)
    args = parser.parse_args()
    key = (args.repo, args.commit)
    if args.command == "stage":
        print(stage(*key, args.releases))
    elif args.command == "verify":
        print(json.dumps(verify(*key, args.package), sort_keys=True))
    elif args.command == "migrate":
        print(migrate(*key, args.package, args.scratch, args.name, args.previous))
    else:
        print(rollback(*key, args.package, args.prepared, args.expected_sha256, args.scratch, args.name))


if __name__ == "__main__":
    main()
