"""Local, read-only archive inventory; never uploads, extracts, or deletes originals."""
import argparse
import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path

CHUNK = 1024 * 1024

def fingerprint(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as f:
        before = os.fstat(f.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("not regular")
        h = hashlib.sha256()
        size = 0
        while True:
            data = f.read(CHUNK)
            if not data:
                break
            h.update(data)
            size += len(data)
        after = os.fstat(f.fileno())
        identity = lambda s: (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
        if identity(before) != identity(after) or size != after.st_size:
            raise ValueError("file changed during read")
        return {"sha256":h.hexdigest(),"bytes":size,"mtime_ns":after.st_mtime_ns}

def inventory(root):
    root = Path(root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("input must be directory")
    rows, errors, skipped = [], [], []
    def onerror(exc):
        name = os.path.relpath(exc.filename or root, root)
        errors.append({"path":name,"error":type(exc).__name__})
    for directory, dirs, names in os.walk(root, followlinks=False, onerror=onerror):
        for d in list(dirs):
            p = Path(directory)/d
            if p.is_symlink():
                dirs.remove(d)
                skipped.append({"path":str(p.relative_to(root)),"reason":"symlink"})
        for n in sorted(names):
            p = Path(directory)/n
            rel = str(p.relative_to(root))
            try:
                mode = p.lstat().st_mode
                if not stat.S_ISREG(mode):
                    skipped.append({"path":rel,"reason":"not_regular"})
                    continue
                rows.append({"path":rel,**fingerprint(p)})
            except (OSError,ValueError) as exc:
                errors.append({"path":rel,"error":type(exc).__name__})
        dirs.sort()
    rows.sort(key=lambda x:x["path"])
    groups = {}
    for row in rows:
        groups.setdefault(row["sha256"],[]).append(row)
    duplicate_groups = [{"sha256":k,"paths":[x["path"] for x in v],
                         "potential_duplicate_bytes":v[0]["bytes"]*(len(v)-1)}
                         for k,v in groups.items() if len(v)>1]
    return {"schema":1,"files":rows,"errors":errors,"skipped":skipped,
            "duplicate_groups":duplicate_groups,
            "summary":{"files":len(rows),"bytes":sum(x["bytes"] for x in rows),
                       "distinct_hashes":len(groups),"error_count":len(errors),
                       "skipped_count":len(skipped),
                       "potential_duplicate_bytes":sum(x["potential_duplicate_bytes"] for x in duplicate_groups)},
            "scope":"whole regular files only; no archive member or chat extraction; no deletion"}

def write_manifest(root, output):
    root=Path(root).resolve(strict=True)
    output=Path(output).resolve()
    if output == root or root in output.parents:
        raise ValueError("manifest must be outside source tree")
    if output.exists() or output.is_symlink():
        raise FileExistsError("choose a new manifest path")
    result=inventory(root)
    fd, temporary=tempfile.mkstemp(prefix=".inventory-",dir=output.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(result,f,ensure_ascii=True,indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        # Hard-link publication is atomic and refuses overwriting an existing destination.
        os.link(temporary,output)
    finally:
        os.unlink(temporary)
    return result["summary"]

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("source",type=Path)
    p.add_argument("manifest",type=Path)
    args=p.parse_args()
    print(json.dumps(write_manifest(args.source,args.manifest),sort_keys=True))

if __name__=="__main__":
    main()
