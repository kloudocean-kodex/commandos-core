#!/usr/bin/env python3
"""Build an immutable, tested runtime package from one reviewed Git commit."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile

CONTRACT_PATH = "release-package.json"
CONTRACT_GROUPS = ("runtime", "heartbeat_units", "support", "tests")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30).stdout


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key in release package contract")
        result[key] = value
    return result


def validate_contract(raw):
    try:
        contract = json.loads(raw, object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid release package contract") from exc
    if not isinstance(contract, dict) or contract.get("schema") != 1:
        raise ValueError("Unsupported release package contract")
    paths = []
    for group in CONTRACT_GROUPS:
        values = contract.get(group)
        if not isinstance(values, list) or not values:
            raise ValueError("Missing release package group: " + group)
        prefix = {"runtime": "scripts/", "support": "scripts/",
                  "heartbeat_units": "systemd/", "tests": "tests/"}[group]
        for value in values:
            if (not isinstance(value, str) or "\\" in value or
                    not value.startswith(prefix)):
                raise ValueError("Unsafe path in release package contract")
            path = PurePosixPath(value)
            if (path.is_absolute() or str(path) != value or
                    any(part in ("", ".", "..") for part in path.parts)):
                raise ValueError("Unsafe path in release package contract")
            if group in ("runtime", "support") and path.suffix not in (".py", ".sh"):
                raise ValueError("Unexpected script file in release package contract")
            if group == "runtime" and path.suffix != ".py":
                raise ValueError("Runtime entries must be Python modules")
            if group == "tests" and path.suffix != ".py":
                raise ValueError("Test entries must be Python modules")
            paths.append(value)
    if len(paths) != len(set(paths)):
        raise ValueError("Release package contract repeats a file")
    if len({PurePosixPath(path).name for path in contract["runtime"]}) != len(contract["runtime"]):
        raise ValueError("Flattened runtime module names must be unique")
    smoke = contract.get("smoke_imports")
    modules = {PurePosixPath(path).stem for path in contract["runtime"]}
    if (not isinstance(smoke, list) or any(not isinstance(name, str) or
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name not in modules
            for name in smoke) or len(smoke) != len(set(smoke))):
        raise ValueError("Invalid installed-runtime smoke import list")
    return contract


def contract_for_revision(repo, commit):
    raw = git(repo, "show", commit + ":" + CONTRACT_PATH)
    contract = validate_contract(raw)
    paths = [path for group in CONTRACT_GROUPS for path in contract[group]]
    return contract, raw, paths


def _write(path, raw, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    path.chmod(mode)


def _hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _test_candidate(candidate, home):
    runner = ("import sys, unittest; suite = unittest.defaultTestLoader.discover('tests'); "
              "sys.exit(not (suite.countTestCases() and unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()))")
    env = {"PATH": os.defpath, "HOME": str(home), "LANG": "C.UTF-8"}
    subprocess.run([sys.executable, "-B", "-c", runner], cwd=candidate,
                   env=env, check=True, timeout=180)


def _smoke_installed_runtime(candidate, contract, home):
    if not contract["smoke_imports"]:
        return "not-configured"
    if sys.platform != "linux":
        raise RuntimeError("Installed runtime smoke checks require Linux")
    runtime = candidate / "runtime"
    env = {"PATH": os.defpath, "HOME": str(home), "LANG": "C.UTF-8"}
    script = ("import importlib, pathlib, sys; root=pathlib.Path(sys.argv[1]).resolve(); "
              "sys.path.insert(0, str(root)); "
              "mods=[importlib.import_module(name) for name in sys.argv[2:]]; "
              "assert all(pathlib.Path(m.__file__).resolve().parent == root for m in mods)")
    subprocess.run([sys.executable, "-I", "-B", "-c", script, str(runtime),
                    *contract["smoke_imports"]], cwd=home, env=env, check=True, timeout=60)
    for filename in ("nexus_heartbeat.py", "scheduled_report_delivery.py"):
        target = runtime / filename
        if target.is_file():
            entrypoint = ("import pathlib, runpy, sys; "
                          "root=pathlib.Path(sys.argv[1]).resolve(); "
                          "target=pathlib.Path(sys.argv[2]).resolve(); "
                          "sys.path.insert(0, str(root)); "
                          "sys.argv=[str(target), '--help']; "
                          "runpy.run_path(str(target), run_name='__main__')")
            subprocess.run([sys.executable, "-I", "-B", "-c", entrypoint, str(runtime), str(target)], cwd=home,
                           env=env, check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, timeout=30)
    return "passed"


@contextmanager
def _stage_lock(path):
    """Use a nonblocking native file lock on Linux and Windows staging hosts."""
    stream = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)
    finally:
        stream.close()


def stage(repo, commit, releases):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("A full reviewed commit SHA is required")
    if git(repo, "rev-parse", "--verify", commit + "^{commit}").decode().strip() != commit:
        raise ValueError("Commit mismatch")
    releases = Path(releases).resolve()
    releases.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = releases / commit
    if target.exists() or target.is_symlink():
        raise FileExistsError("Candidate already exists; do not overwrite")
    contract, contract_raw, inputs = contract_for_revision(repo, commit)
    with tempfile.TemporaryDirectory(prefix=".stage-", dir=releases) as tmp:
        candidate = Path(tmp) / "candidate"
        candidate.mkdir(mode=0o700)
        hashes = {}
        for name in [CONTRACT_PATH, *inputs]:
            entry = git(repo, "ls-tree", commit, "--", name).decode().strip()
            if not entry or entry.split()[0] not in ("100644", "100755"):
                raise ValueError("Missing or nonregular release file: " + name)
            raw = contract_raw if name == CONTRACT_PATH else git(repo, "show", commit + ":" + name)
            dest = candidate.joinpath(*PurePosixPath(name).parts)
            if dest.suffix == ".py":
                compile(raw, name, "exec")
            _write(dest, raw, 0o700 if name in contract["runtime"] or name in contract["support"] else 0o600)
            hashes[name] = hashlib.sha256(raw).hexdigest()

        runtime = candidate / "runtime"
        seen = set()
        for name in contract["runtime"]:
            module = PurePosixPath(name).name
            if module in seen:
                raise ValueError("Runtime module collision after flattening")
            seen.add(module)
            source = candidate.joinpath(*PurePosixPath(name).parts)
            dest = runtime / module
            raw = source.read_bytes()
            compile(raw, module, "exec")
            _write(dest, raw, 0o700)
            hashes["runtime/" + module] = hashlib.sha256(raw).hexdigest()

        home = Path(tmp) / "test-home"
        home.mkdir(mode=0o700)
        _test_candidate(candidate, home)
        smoke_status = _smoke_installed_runtime(candidate, contract, home)
        for name, digest in hashes.items():
            if _hash(candidate.joinpath(*PurePosixPath(name).parts)) != digest:
                raise RuntimeError("Candidate changed during tests: " + name)
        (candidate / "manifest.json").write_text(json.dumps({
            "schema": 2, "commit": commit, "contract_sha256": hashlib.sha256(contract_raw).hexdigest(),
            "files": hashes, "tests": "passed", "installed_runtime_smoke": smoke_status,
            "activated": False,
        }, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        with _stage_lock(releases / ".stage.lock"):
            if target.exists() or target.is_symlink():
                raise FileExistsError("Candidate already exists")
            candidate.rename(target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--releases", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    print(stage(args.repo, args.commit, args.releases))


if __name__ == "__main__":
    main()
