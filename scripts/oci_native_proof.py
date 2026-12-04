"""Owner-operated OCI API proof; uses the caller's existing authenticated OCI CLI.
No credential handling, arbitrary script input, deployment or sudo grant.
"""
import argparse
import json
import re
import subprocess

MARKER = "COMMANDOS_OCI_API_PROOF_OK"
SCRIPT = "#!/bin/bash\nset -e\nprintf '%s\\n' COMMANDOS_OCI_API_PROOF_OK\n"
REGION = re.compile(r"[a-z0-9-]{3,60}")


def check_id(value, kind):
    if not isinstance(value, str) or not re.fullmatch(r"ocid1\." + kind + r"\.[a-zA-Z0-9.-]{10,500}", value):
        raise ValueError("Invalid OCI identifier")


def cli(args, region):
    if not REGION.fullmatch(region):
        raise ValueError("Invalid region")
    result = subprocess.run(["oci", "--region", region, "--no-retry",
                             "--connection-timeout", "10", "--read-timeout", "30",
                             "--output", "json", *args], capture_output=True,
                            text=True, check=True, timeout=60)
    data = json.loads(result.stdout)["data"]
    if not isinstance(data, dict):
        raise ValueError("Unexpected OCI response")
    return data


def submit(compartment, instance, region):
    if not compartment.startswith(("ocid1.tenancy.", "ocid1.compartment.")):
        raise ValueError("Invalid compartment")
    check_id(compartment, "(?:tenancy|compartment)")
    check_id(instance, "instance")
    content = {"source": {"sourceType": "TEXT", "text": SCRIPT},
               "output": {"outputType": "TEXT"}}
    data = cli(["instance-agent", "command", "create", "--compartment-id", compartment,
                "--target", json.dumps({"instanceId": instance}),
                "--content", json.dumps(content), "--timeout-in-seconds", "60",
                "--display-name", "CommandOS-API-Proof"], region)
    command = data["id"]
    check_id(command, "instanceagentcommand")
    return command


def inspect(command, instance, region):
    check_id(command, "instanceagentcommand")
    check_id(instance, "instance")
    data = cli(["instance-agent", "command-execution", "get",
                "--command-id", command, "--instance-id", instance], region)
    if data.get("instance-id") != instance or data.get("instance-agent-command-id") != command:
        raise ValueError("Response target mismatch")
    content = data.get("content") or {}
    state = data.get("lifecycle-state")
    return {"state": state, "delivery": data.get("delivery-state"),
            "exit_code": content.get("exit-code"),
            "verified": state == "SUCCEEDED" and data.get("delivery-state") == "ACKED"
            and content.get("output-type") == "TEXT"
            and type(content.get("exit-code")) is int and content["exit-code"] == 0
            and isinstance(content.get("text"), str) and content["text"].strip() == MARKER}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--region", default="ap-mumbai-1")
    p.add_argument("--instance", required=True)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--submit-compartment")
    mode.add_argument("--inspect-command")
    a = p.parse_args()
    if a.submit_compartment:
        print(submit(a.submit_compartment, a.instance, a.region))
    else:
        print(json.dumps(inspect(a.inspect_command, a.instance, a.region)))


if __name__ == "__main__":
    main()
