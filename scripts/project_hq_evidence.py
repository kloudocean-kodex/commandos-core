"""Update the existing HQ evidence model from timestamped release and runtime receipts."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import re

from layer2_dashboard import safe_url, validate
from private_task_broker import unique_fields


def revision(value, *, required=False):
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value):
        return value
    if value is not None or required:
        raise ValueError("Expected an exact Git revision")
    return None


def slot_counts(window):
    expected, verified, missing, failed = (
        window[key] for key in ("expected", "verified", "missing", "failed_attempts")
    )
    if (any(type(n) is not int or n < 0 for n in (expected, verified, missing, failed))
            or verified + missing != expected or not expected):
        raise ValueError("Inconsistent heartbeat denominators")
    first, through = (datetime.fromisoformat(window[key]) for key in ("first", "through"))
    if (first.tzinfo is None or through.tzinfo is None
            or (through - first).total_seconds() != (expected - 1) * 300):
        raise ValueError("Inconsistent heartbeat window")
    return expected, verified, missing, failed, through


def replace(rows, entry):
    for index, row in enumerate(rows):
        if row[0] == entry[0]:
            rows[index] = entry
            return
    rows.append(entry)


def project(model, receipt, releases):
    if receipt.get("status") != "verified_readback" or releases.get("schema") != 1:
        raise ValueError("Expected verified versioned evidence")
    installed = revision(receipt.get("installed"), required=True)
    desired = revision(receipt.get("desired"))
    expected, verified, missing, failed, through = slot_counts(receipt["cross_release"])
    final_expected, final_verified, final_missing, final_failed, final_through = slot_counts(
        receipt["final_revision_from_first_natural_slot"]
    )
    as_of = datetime.fromisoformat(receipt["observed_at"])
    if as_of.tzinfo is None or through != final_through or through > as_of:
        raise ValueError("Heartbeat cutoffs disagree")
    if through.utcoffset().total_seconds() != 19_800:
        raise ValueError("Expected an IST observation")

    baseline, checked, local = (releases[k] for k in ("baseline", "latest_validated", "latest_local"))
    baseline_rev = revision(baseline["revision"], required=True)
    checked_rev = revision(checked["revision"], required=True)
    local_rev = revision(local["revision"], required=True)
    checked_url, baseline_url = (safe_url(item["ci"]) for item in (checked, baseline))
    passed, skipped = (checked[field] for field in ("passed_per_architecture", "skipped_per_architecture"))
    if type(passed) is not int or type(skipped) is not int or passed < 1 or skipped < 0:
        raise ValueError("Invalid CI outcomes")

    cutoff = through.strftime("%d %B %Y at %H:%M IST")
    continuity = (f"{verified}/{expected} cross-release and {final_verified}/{final_expected} exact-revision "
                  f"slots through {cutoff}. Cross-release misses: {missing}. Failed attempts: {failed}. "
                  f"Exact-revision misses: {final_missing}. Failed attempts: {final_failed}.")
    first = model["layer1"]
    first["description"] = f"Verified Nexus readback through {cutoff}."
    replace(first["cards"], ["Natural heartbeat slots", f"{verified} / {expected}", cutoff])
    replace(first["cards"], ["Latest installed revision in evidence", installed[:8], "Exact Nexus installed marker."])
    replace(first["cards"], ["Desired Nexus revision", None if desired is None else desired[:8],
                             "Read from the protected controller marker."])
    replace(first["readiness"], ["72-hour stability evidence", "Open", continuity + " Sign-off remains open."])
    replace(model["overview_cards"], ["Layer 2 Linux verification", f"{passed} passed per architecture",
                                     f"{checked_rev[:8]} · {skipped} skipped per architecture."])
    second = model["layer2"]
    second["cards"][:] = [card for card in second["cards"] if card[0] != "Release candidate"]
    replace(second["cards"], ["Layer 2 baseline", baseline_rev[:8], "Prior dual-architecture verification."])
    replace(second["cards"], ["Latest validated Layer 2", checked_rev[:8], "ARM64 and x86-64 verification."])
    replace(second["cards"], ["Latest local HQ", local_rev[:8], "Local engineering candidate."])
    if releases.get("access_origin") is not None:
        origin_rev = revision(releases["access_origin"]["revision"], required=True)
        replace(second["cards"], ["HQ HTTPS origin candidate", origin_rev[:8], "Local Access verification only."])
    replace(second["links"], ["Baseline validation", baseline_url])
    replace(second["links"], ["Latest validated commit and CI", checked_url])
    control = next(row for row in model["controls"] if row["id"] == "A02")
    control["detail"] = continuity + " Scheduled delivery and certification sign-off remain open."
    validate(model)
    return model


def read(path):
    with path.open(encoding="utf-8-sig") as stream:
        return json.load(stream, object_pairs_hook=unique_fields)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("model", "observations", "revisions", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    model = project(read(args.model), read(args.observations), read(args.revisions))
    with args.output.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(model, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
