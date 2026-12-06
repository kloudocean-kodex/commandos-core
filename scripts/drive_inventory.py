"""Bounded local Drive inventory. No credential or filename output to stdout."""
import argparse
import configparser
from collections import Counter
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from datetime import datetime, timezone

REMOTE = "commandos-drive"
CONFIG = Path.home() / ".config/rclone/rclone.conf"

def check_config(path):
    path = Path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("configuration permissions")
    c = configparser.ConfigParser(interpolation=None)
    c.read(path)
    if c.get(REMOTE, "type", fallback="") != "drive" or c.get(REMOTE, "scope", fallback="") not in {"drive", "drive.readonly"}:
        raise ValueError("configured scope must be drive or drive.readonly")
    if not c.get(REMOTE, "token", fallback=""):
        raise ValueError("missing token")
    return c.get(REMOTE, "scope")

def inventory(config, folder="", runner=subprocess.run, recursive=False):
    configured_scope = check_config(config)
    if folder.startswith("/") or any(p in (".", "..") for p in folder.split("/")) or any(ord(c)<32 for c in folder):
        raise ValueError("invalid folder")
    depth = ["--recursive"] if recursive else ["--max-depth", "1"]
    result = runner(["rclone", "lsjson", REMOTE+":"+folder, "--config", str(config),
                     *depth, "--contimeout", "15s", "--timeout", "60s",
                     "--retries", "1", "--low-level-retries", "2"],
                    capture_output=True, text=True, timeout=600 if recursive else 180, check=False)
    if result.returncode:
        raise RuntimeError("listing failed")
    rows = json.loads(result.stdout)
    if not isinstance(rows, list) or len(rows)>100000:
        raise ValueError("invalid or oversized listing")
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("Path"),str) or not isinstance(row.get("IsDir"),bool):
            raise ValueError("invalid entry")
    summary = {"entries":len(rows), "directories":sum(r["IsDir"] for r in rows),
               "files":sum(not r["IsDir"] for r in rows)}
    if recursive:
        files = [row for row in rows if not row["IsDir"]]
        paths = Counter(row["Path"] for row in rows)
        summary.update({"known_file_bytes":sum(row["Size"] for row in files if type(row.get("Size")) is int and row["Size"] >= 0),
                        "unknown_size_files":sum(not (type(row.get("Size")) is int and row["Size"] >= 0) for row in files),
                        "duplicate_path_groups":sum(n > 1 for n in paths.values()),
                        "zip_files":sum(row["Path"].lower().endswith(".zip") for row in files)})
    return {"schema":1,"observed_at":datetime.now(timezone.utc).isoformat(),
            "folder":folder,"configured_oauth_scope":configured_scope,
            "scope":("recursive" if recursive else "single directory level")+"; listing only; no token introspection or content transfer",
            "summary":summary,"entries":rows}

def publish(manifest, output):
    output=Path(output)
    parent=output.parent
    parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    info=parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode & 0o077:
        raise ValueError("output directory must be owner-only")
    fd,tmp=tempfile.mkstemp(prefix=".drive-inventory-",dir=parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(manifest,f,ensure_ascii=True,indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp,output)
    finally:
        os.unlink(tmp)
    return manifest["summary"]

def failure_code(exc, stage):
    """Return fixed diagnostic codes; never print arbitrary exception text."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return "LIST_TIMEOUT"
    if isinstance(exc, configparser.Error):
        return "CONFIG_PARSE_FAILED"
    if isinstance(exc, json.JSONDecodeError):
        return "LIST_JSON_INVALID"
    if isinstance(exc, FileExistsError):
        return "MANIFEST_ALREADY_EXISTS" if stage == "PUBLISH" else "INVENTORY_FILE_EXISTS"
    if isinstance(exc, FileNotFoundError):
        return stage + "_FILE_NOT_FOUND"
    if isinstance(exc, PermissionError):
        return stage + "_PERMISSION_DENIED"
    known = {
        "configuration permissions": "CONFIG_PERMISSIONS",
        "configured scope must be drive or drive.readonly": "CONFIG_SCOPE_OR_BACKEND",
        "missing token": "CONFIG_TOKEN_MISSING",
        "invalid folder": "FOLDER_INVALID",
        "listing failed": "RCLONE_LIST_FAILED",
        "invalid or oversized listing": "LIST_INVALID_OR_OVERSIZED",
        "invalid entry": "LIST_ENTRY_INVALID",
        "output directory must be owner-only": "MANIFEST_DIRECTORY_PERMISSIONS",
    }
    return known.get(str(exc), stage + "_UNCLASSIFIED")

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output",type=Path)
    parser.add_argument("--folder",default="")
    parser.add_argument("--recursive",action="store_true",help="Inventory nested entries; subject to listing limits")
    args=parser.parse_args()
    stage = "INVENTORY"
    try:
        manifest = inventory(CONFIG,args.folder,recursive=args.recursive)
        stage = "PUBLISH"
        summary = publish(manifest,args.output)
    except Exception as exc:
        print("COMMANDOS_DRIVE_INVENTORY_FAILED:", failure_code(exc, stage))
        return 1
    print(json.dumps(summary,sort_keys=True))
    print("COMMANDOS_DRIVE_INVENTORY_OK")
    return 0

if __name__=="__main__":
    raise SystemExit(main())
