"""Sample local adapter: memory, disk, and CPU count. No network and no secrets."""
import os
from pathlib import Path
import shutil


def describe():
    return {"name": "adapter_resource_probe", "kind": "local-health", "network": False}


def run(params=None):
    if params is None:
        params = {}
    if not isinstance(params, dict) or set(params) - {"label"}:
        raise ValueError("Unsupported params")
    label = params.get("label", "nexus")
    if not isinstance(label, str) or not 1 <= len(label) <= 32 or not label.replace("-", "").isalnum():
        raise ValueError("Invalid label")
    available = None
    for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
        key, value = line.split(":", 1)
        if key == "MemAvailable":
            available = int(value.split()[0]) * 1024
    if type(available) is not int:
        raise OSError("MemAvailable unavailable")
    return {"label": label, "cpu_count": os.cpu_count() or 0,
            "memory_available_bytes": available, "disk_free_bytes": shutil.disk_usage("/").free}
