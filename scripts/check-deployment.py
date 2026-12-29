"""External read-only deployment job; run under a bounded operator supervisor."""

import argparse
import contextlib
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import os
import subprocess
import base64


def module(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def transferred(root, manifest):
    for name, expected in (manifest["sources"] | manifest["artifacts"]).items():
        path = (root / name).resolve()
        if not path.is_relative_to(root) or digest(path) != expected:
            raise ValueError("Transferred deployment input differs: " + name)
    # Local-only credentials are never transferred; the local collector validates them.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "inputs", "candidate", "profile", "installer-receipt", "preservation-receipt", "output", "environment"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--job-id", required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    if Path(__file__).resolve() != root / "scripts/check-deployment.py":
        raise ValueError("Execute the worker from the frozen transferred source")
    inputs = read(args.inputs)
    candidate = read(args.candidate)
    profile = read(args.profile)
    transferred(root, inputs)
    # The backend profile, method and prerequisite receipts must all be frozen before this job.
    for path in (args.candidate, args.profile, args.installer_receipt, args.preservation_receipt, args.environment):
        name = path.resolve().relative_to(root).as_posix()
        if inputs["artifacts"].get(name) != digest(path):
            raise ValueError("Deployment job dependency was not frozen: " + name)
    args.output.mkdir(parents=True, exist_ok=True)
    result_path = args.output / "result.json"
    if result_path.exists() or (args.output / "check.log").exists():
        raise ValueError("Deployment job already has output; observe it without redispatch")
    inspector = module("inspect-deployment")
    probes = module("deployment-probes")
    method = {name: digest(Path(__file__).with_name(name)) for name in
              ("check-deployment.py", "inspect-deployment.py", "deployment-probes.py")}
    report = {"schema": 1, "media_protocol": "zenptt.v5", "check_set": "deployment", "job_id": args.job_id,
              "execution_scope": "deployed-target",
              "input_sha256": inputs["input_sha256"], "source_sha256": inputs["source_sha256"],
              "artifacts": inputs["artifacts"], "local_only": inputs.get("local_only", {}),
              "method_sha256": inspector.canonical_sha(method), "environment_sha256": digest(args.environment),
              "status": "failed", "exit_code": 1, "cleanup_status": "incomplete", "finalized": False,
              "inputs_verified_after": False, "execution_complete": False}
    with (args.output / "check.log").open("x", encoding="utf-8") as log:
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            try:
                transferred(root, inputs)
                target = inspector.verify(profile, candidate, read(args.installer_receipt), read(args.preservation_receipt))
                endpoints = probes.verify(profile, root / candidate["directory"])
                if endpoints.get("wss_v5") is not True or "wss_v4" in endpoints:
                    raise ValueError("Deployment requires a current zenptt.v5 probe")
                for name, value in (("target.json", target), ("probes.json", endpoints)):
                    with (args.output / name).open("x", encoding="utf-8") as output:
                        json.dump(value, output, indent=2, sort_keys=True)
                report["deployment"] = target | endpoints
                report["observations"] = {name: digest(args.output / name) for name in ("target.json", "probes.json")}
                transferred(root, inputs)
                report.update(status="passed", exit_code=0, inputs_verified_after=True,
                              cleanup_status="complete", execution_complete=True)
                print("Read-only target and endpoint verification completed for", profile["target"])
            except Exception as error:
                # Retain the primary failure; the supervisor separately records timeout/collection failures.
                print(type(error).__name__ + ": " + str(error))
    report.update(finalized=True, finished_at=datetime.now(timezone.utc).isoformat(),
                  log_sha256=digest(args.output / "check.log"))
    with result_path.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2, sort_keys=True)
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
