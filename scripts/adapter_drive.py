"""Drive metadata, exact-id stat, and quota through the existing rclone remote. No content copy."""
import json
import re

from adapter_credentials import blocked
from drive_inventory import CONFIG, REMOTE, check_config

FILE_ID = re.compile(r"[A-Za-z0-9_-]{8,256}")


def describe():
    return {"name": "adapter_drive", "kind": "rclone-drive", "network": True, "content": False}


def run(params=None):
    params = params or {}
    action = params.get("action", "offline")
    if action == "quota":
        return quota()
    if action == "read":
        return read_id(params.get("file_id", ""))
    if action == "metadata":
        return metadata()
    return {"status": "offline", "content": False}


def _execute(argv, runner, timeout):
    try:
        return (runner or __import__("subprocess").run)(
            argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, __import__("subprocess").TimeoutExpired):
        return None


def metadata(runner=None, config=CONFIG):
    problem = _config_at(config)
    if problem:
        return problem
    result = _execute(
        ["rclone", "lsjson", REMOTE + ":", "--config", str(config), "--max-depth", "1",
         "--contimeout", "15s", "--timeout", "60s", "--retries", "1"],
        runner, 180)
    if result is None or result.returncode:
        return blocked("rclone metadata failed")
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {"status": "failed", "reason": "rclone metadata invalid"}
    if not isinstance(rows, list):
        return {"status": "failed", "reason": "rclone metadata invalid"}
    return {"status": "ok", "action": "metadata", "entries": len(rows),
            "directories": sum(isinstance(row, dict) and row.get("IsDir") is True for row in rows),
            "files": sum(isinstance(row, dict) and row.get("IsDir") is False for row in rows)}


def read_id(file_id, runner=None, config=CONFIG):
    if not isinstance(file_id, str) or not FILE_ID.fullmatch(file_id):
        return {"status": "rejected", "reason": "invalid drive file id"}
    problem = _config_at(config)
    if problem:
        return problem
    result = _execute(
        ["rclone", "lsjson", f"{REMOTE},root_folder_id={file_id}:", "--config", str(config),
         "--max-depth", "0", "--contimeout", "15s", "--timeout", "60s", "--retries", "1"],
        runner, 60)
    if result is None or result.returncode:
        return blocked("rclone id read failed")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {"status": "failed", "reason": "rclone id read invalid"}
    row = payload[0] if isinstance(payload, list) and payload else payload if isinstance(payload, dict) else {}
    size = row.get("Size") if isinstance(row, dict) else None
    return {"status": "ok", "action": "read", "file_id": file_id,
            "size": size if type(size) is int and size >= 0 else None}


def quota(runner=None, config=CONFIG):
    problem = _config_at(config)
    if problem:
        return problem
    result = _execute(
        ["rclone", "about", REMOTE + ":", "--json", "--config", str(config),
         "--contimeout", "15s", "--timeout", "30s"],
        runner, 40)
    if result is None or result.returncode:
        return blocked("rclone quota failed")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {"status": "failed", "reason": "rclone quota invalid"}
    if not isinstance(payload, dict):
        return {"status": "failed", "reason": "rclone quota invalid"}
    numbers = {key: payload.get(key) for key in ("total", "used", "free")}
    return {"status": "ok", "action": "quota",
            **{key: value if type(value) is int and value >= 0 else None for key, value in numbers.items()}}


def _config_at(config):
    try:
        check_config(config)
    except FileNotFoundError:
        return blocked("rclone config file is missing")
    except (OSError, ValueError):
        return blocked("rclone config unavailable")
    return None
