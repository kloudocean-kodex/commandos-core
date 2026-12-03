#!/usr/bin/env python3
"""Read-only OCI discovery using the VM's native instance principal.
Detailed results remain on the VM; stdout is a compact status only.
"""
import datetime as dt
import json
import os
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path.home() / "commandos" / "state" / "providers"
TARGETS = ("compute", "block-storage", "object-storage")

def main():
    os.umask(0o077)
    import oci
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    req = urllib.request.Request("http://169.254.169.254/opc/v2/instance/",
                                 headers={"Authorization": "Bearer Oracle"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as response:
        metadata = json.load(response)
    signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
    tenancy = signer.tenancy_id
    region = metadata.get("canonicalRegionName") or metadata.get("region")
    config = {"region": region}
    args = {"signer": signer, "timeout": (10, 30), "retry_strategy": oci.retry.NoneRetryStrategy()}
    snapshot = {"schema_version": 1, "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "region": region, "checks": {}, "results": {}}
    def check(name, callback):
        try:
            value = callback()
            snapshot["results"][name] = oci.util.to_dict(value)
            snapshot["checks"][name] = {"status": "passed"}
            return value
        except oci.exceptions.ServiceError as exc:
            snapshot["checks"][name] = {"status": "failed", "http_status": exc.status, "code": exc.code}
        except Exception as exc:
            snapshot["checks"][name] = {"status": "failed", "error_type": type(exc).__name__}
        return None
    def pages(fn, *a, **kw):
        return oci.pagination.list_call_get_all_results(fn, *a, **kw).data
    identity = oci.identity.IdentityClient(config, **args)
    compute = oci.core.ComputeClient(config, **args)
    limits = oci.limits.LimitsClient(config, **args)
    compartments = check("compartments", lambda: pages(identity.list_compartments, tenancy,
                         compartment_id_in_subtree=True, access_level="ANY"))
    check("region_subscriptions", lambda: pages(identity.list_region_subscriptions, tenancy))
    check("current_compartment_instances", lambda: pages(compute.list_instances, metadata["compartmentId"]))
    services = check("limit_services", lambda: pages(limits.list_services, tenancy))
    if services is not None:
        names = {s.name for s in services}
        for service in TARGETS:
            if service not in names:
                snapshot["checks"]["limits:" + service] = {"status": "not_discovered"}
                continue
            check("limits:" + service, lambda s=service: pages(limits.list_limit_values, tenancy, s))
    # This snapshot deliberately does not infer free eligibility from a service limit.
    # It does not yet query per-limit usage, billing, or other compartments' instances.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=ROOT, delete=False) as f:
        json.dump(snapshot, f, indent=2)
        temp = f.name
    os.replace(temp, ROOT / "oci-discovery.json")
    print(json.dumps({"provider": "oci", "checks": snapshot["checks"],
                      "local_report_written": True}, indent=2))
    return 0 if all(v["status"] == "passed" for v in snapshot["checks"].values()) else 1

if __name__ == "__main__":
    raise SystemExit(main())
