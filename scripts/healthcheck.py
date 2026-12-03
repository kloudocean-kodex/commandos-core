#!/usr/bin/env python3
"""Report basic capacity without exposing hostname, IP, secrets or environment."""
import json
import os
import platform
import shutil
from pathlib import Path

def memory_bytes():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemTotal:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("MemTotal not found")

def main():
    if platform.system() != "Linux":
        raise SystemExit("Linux required")
    disk = shutil.disk_usage("/")
    result = {
        "schema_version": 1,
        "architecture": platform.machine(),
        "logical_cpus": os.cpu_count(),
        "memory_bytes": memory_bytes(),
        "root_disk_total_bytes": disk.total,
        "root_disk_free_bytes": disk.free,
        "python_version": platform.python_version(),
    }
    print(json.dumps(result, indent=2, sort_keys=True))

if __name__ == "__main__":
    main()
