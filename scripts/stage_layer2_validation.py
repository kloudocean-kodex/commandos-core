#!/usr/bin/env python3
"""Build a non-activatable Layer 2 validation bundle over the current runtime."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import zipfile

from stage_release import validate_contract


LAYER2_RUNTIME = (
    "scripts/layer2_catalog.py",
    "scripts/layer2_chatgpt.py",
    "scripts/layer2_inventory.py",
    "scripts/layer2_sources.py",
    "scripts/layer2_whatsapp.py",
    "scripts/layer2_worker.py",
)
LAYER2_TOOLS = ("scripts/layer2_demo.py",)
LAYER2_TESTS = (
    "tests/test_layer2_catalog.py",
    "tests/test_layer2_chatgpt.py",
    "tests/test_layer2_process.py",
    "tests/test_layer2_whatsapp.py",
    "tests/test_layer2_worker.py",
)
MANIFEST_NAME = "layer2-validation.json"
SCHEMA = "commandos-layer2-validation-bundle.v1"


def _git(repo, *args):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return result.stdout.decode("utf-8").strip()


def _read_source(repo, relative):
    path = PurePosixPath(relative)
    if (path.is_absolute() or str(path) != relative or "\\" in relative
            or any(part in ("", ".", "..") for part in path.parts)):
        raise ValueError("Unsafe Layer 2 package path")
    source = repo.joinpath(*path.parts)
    info = source.lstat()
    if not stat.S_ISREG(info.st_mode) or source.is_symlink():
        raise ValueError("Package input is not a regular file: " + relative)
    raw = source.read_bytes()
    if source.suffix == ".py":
        compile(raw, relative, "exec")
    return raw


def _zip_info(name):
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.compress_type = zipfile.ZIP_STORED
    info.external_attr = (stat.S_IFREG | 0o600) << 16
    return info


def stage(repo, output):
    repo = Path(repo).resolve(strict=True)
    output = Path(output).resolve()
    if output == repo or repo in output.parents:
        raise ValueError("Validation bundle must be written outside the checkout")
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists() or output.is_symlink():
        raise FileExistsError("Refusing to overwrite a validation bundle")

    contract_path = repo / "release-package.json"
    contract_raw = contract_path.read_bytes()
    contract = validate_contract(contract_raw)
    layer2_names = {PurePosixPath(name).name for name in LAYER2_RUNTIME}
    default_package_paths = [
        name for group in ("runtime", "support", "heartbeat_units", "tests")
        for name in contract[group]
    ]
    if any(PurePosixPath(name).name in layer2_names for name in default_package_paths):
        raise ValueError("Layer 2 must remain outside the default RELEASE package")

    commit = _git(repo, "rev-parse", "HEAD")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Invalid source commit")
    tree_clean = not bool(_git(repo, "status", "--porcelain", "--untracked-files=all"))

    files = {}
    source_bytes = {}
    groups = {"base_runtime": [], "layer2_runtime": [], "tools": [], "tests": []}
    for relative in contract["runtime"]:
        raw = _read_source(repo, relative)
        target = "runtime/" + PurePosixPath(relative).name
        if target in files:
            raise ValueError("Base runtime module collision")
        files[target] = raw
        source_bytes[relative] = raw
        groups["base_runtime"].append(target)

    for relative in LAYER2_RUNTIME:
        raw = _read_source(repo, relative)
        target = "runtime/" + PurePosixPath(relative).name
        if target in files:
            raise ValueError("Layer 2 module collides with base runtime")
        files[target] = raw
        source_bytes[relative] = raw
        groups["layer2_runtime"].append(target)

    for relative in LAYER2_TOOLS:
        raw = _read_source(repo, relative)
        target = "tools/" + PurePosixPath(relative).name
        if target in files:
            raise ValueError("Duplicate validation package member")
        files[target] = raw
        source_bytes[relative] = raw
        groups["tools"].append(target)

    for relative in LAYER2_TESTS:
        raw = _read_source(repo, relative)
        target = relative
        if target in files:
            raise ValueError("Duplicate validation package member")
        files[target] = raw
        source_bytes[relative] = raw
        groups["tests"].append(target)
    for relative, staged_bytes in source_bytes.items():
        source = repo.joinpath(*PurePosixPath(relative).parts)
        if source.read_bytes() != staged_bytes:
            raise RuntimeError("Source changed while staging: " + relative)
    if contract_path.read_bytes() != contract_raw:
        raise RuntimeError("Default release contract changed while staging")

    manifest = {
        "schema": SCHEMA,
        "purpose": "isolated Layer 2 validation only",
        "activated": False,
        "default_release_package_unchanged": True,
        "source_commit": commit,
        "source_tree_clean": tree_clean,
        "default_release_contract_sha256": hashlib.sha256(contract_raw).hexdigest(),
        "base_runtime_files": groups["base_runtime"],
        "layer2_runtime_files": groups["layer2_runtime"],
        "tool_files": groups["tools"],
        "test_files": groups["tests"],
        "files": {name: hashlib.sha256(raw).hexdigest() for name, raw in sorted(files.items())},
    }
    manifest_raw = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
    try:
        with output.open("xb") as raw_archive:
            with zipfile.ZipFile(raw_archive, "w", allowZip64=True) as archive:
                for name, raw in sorted(files.items()):
                    archive.writestr(_zip_info(name), raw)
                archive.writestr(_zip_info(MANIFEST_NAME), manifest_raw)
    except Exception:
        output.unlink(missing_ok=True)
        raise
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    print(stage(args.repo, args.output))


if __name__ == "__main__":
    main()
