"""Offline API capability discovery. Catalog entries are never execution grants."""
import argparse
import json
import re
from pathlib import Path

METHODS = frozenset(("get", "head", "options", "post", "put", "patch", "delete", "trace"))
IDENT = re.compile(r"[a-z][a-z0-9_-]{0,63}")
OP_ID = re.compile(r"[A-Za-z0-9_.:-]{1,160}")
MAX_BYTES = 16 * 1024 * 1024
MAX_OPERATIONS = 20000


def catalog(provider, spec):
    if not isinstance(provider, str) or not IDENT.fullmatch(provider):
        raise ValueError("Invalid provider identifier")
    if not isinstance(spec, dict) or not isinstance(spec.get("openapi"), str) or not re.fullmatch(r"3\.[01]\.[0-9]+", spec["openapi"]):
        raise ValueError("OpenAPI 3.0/3.1 document required")
    paths = spec.get("paths")
    if not isinstance(paths, dict):
        raise ValueError("Missing paths")
    rows, seen = [], set()
    for path, item in paths.items():
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or len(path) > 512 or any(ord(c) < 32 for c in path):
            raise ValueError("Invalid path template")
        if not isinstance(item, dict):
            raise ValueError("Invalid path item")
        # No network resolution, code generation, or dereferencing of external specs.
        if "$ref" in item:
            continue
        for method, op in item.items():
            if method not in METHODS:
                continue
            if not isinstance(op, dict):
                raise ValueError("Invalid operation")
            if "$ref" in op:
                continue
            oid = op.get("operationId")
            if not isinstance(oid, str) or not OP_ID.fullmatch(oid):
                continue
            if oid in seen:
                raise ValueError("Duplicate operationId")
            seen.add(oid)
            summary = op.get("summary", "")
            if not isinstance(summary, str):
                summary = ""
            rows.append({"provider": provider, "operation": oid, "method": method.upper(),
                         "path_template": path, "summary": summary[:240],
                         "method_class": "read_candidate" if method in ("get", "head", "options") else "mutation_or_other",
                         "state": "discovered", "execution_enabled": False})
            if len(rows) > MAX_OPERATIONS:
                raise ValueError("Too many operations")
    return sorted(rows, key=lambda r: r["operation"])


def search(rows, query, limit=10):
    if not isinstance(query, str) or not query.strip() or len(query) > 200:
        raise ValueError("Nonempty bounded search required")
    if type(limit) is not int or not 1 <= limit <= 25:
        raise ValueError("Limit must be 1..25")
    words = query.casefold().split()
    ranked = []
    for row in rows:
        hay = " ".join(row[k] for k in ("provider", "operation", "method", "path_template", "summary")).casefold()
        score = sum(word in hay for word in words)
        if score:
            ranked.append((-score, row["provider"], row["operation"], row))
    ranked.sort(key=lambda x: x[:3])
    return [r[-1] for r in ranked[:limit]]


def load_spec(path):
    with Path(path).open("rb") as f:
        raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Spec exceeds local size limit")
    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise ValueError("Duplicate JSON key")
            result[k] = v
        return result
    return json.loads(raw, object_pairs_hook=unique)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--provider", required=True)
    p.add_argument("--spec", required=True, type=Path)
    p.add_argument("--query")
    p.add_argument("--limit", type=int, default=10)
    a = p.parse_args()
    rows = catalog(a.provider, load_spec(a.spec))
    # Full catalog stays local; searches provide bounded context for AI callers.
    print(json.dumps(search(rows, a.query, a.limit) if a.query is not None else rows, indent=2))


if __name__ == "__main__":
    main()
