"""Read a running Android diagnostic queue without restarting or enabling it."""

import argparse
import json
from pathlib import Path
import re
import subprocess

PACKAGE = "app.zenptt"
RUNNER = "app.zenptt.test/androidx.test.runner.AndroidJUnitRunner"


def save_snapshot(serial: str, job: str, build: str, output: Path, *, request_snapshot=None) -> dict:
    if not all(re.fullmatch(r"[A-Za-z0-9._-]{1,80}", value) for value in (job, build)):
        raise ValueError("Job and build must be safe identifiers of at most 80 characters")
    if output.exists():
        raise ValueError("Snapshot output already exists")
    adb = ["adb", "-s", serial]

    def run(*args):
        return subprocess.run([*adb, *args], capture_output=True, text=True, timeout=30)

    def process():
        result = run("shell", "pidof", PACKAGE)
        if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
            return None
        result.check_returncode()
        pid = result.stdout.strip()
        if not re.fullmatch(r"[0-9]+", pid):
            raise RuntimeError("Expected exactly one running application process")
        return pid

    before = process()
    if before is None:
        artifact = {"jobId": job, "buildId": build, "available": False, "snapshot": None}
    else:
        if request_snapshot is None:
            # Default instrumentation force-stops the target, destroying its RAM queue.
            result = run("shell", "am", "instrument", "--no-restart", "-w", "-r",
                         "-e", "class", "app.zenptt.DiagnosticsSnapshotTest#saveCurrentQueue",
                         "-e", "diagnosticsJob", job, "-e", "diagnosticsBuild", build, RUNNER)
            result.check_returncode()
            if ("OK (1 test)" not in result.stdout
                    or re.search(r"INSTRUMENTATION_STATUS_CODE: -(?:[1-9][0-9]*)", result.stdout)
                    or "FAILURES!!!" in result.stdout):
                raise RuntimeError("Snapshot instrumentation did not pass")
        else:
            # The native acceptance RPC calls the same saveDiagnosticQueue owner.
            # Keep one instrumentation and preserve this adapter's PID/identity guards.
            request_snapshot()
        saved = run("shell", "run-as", PACKAGE, "cat", "files/diagnostics-snapshot.json")
        saved.check_returncode()
        artifact = json.loads(saved.stdout)
        if process() != before:
            raise RuntimeError("Application process changed while collecting diagnostics")
        if (not isinstance(artifact, dict) or artifact.get("jobId") != job
                or artifact.get("buildId") != build or type(artifact.get("available")) is not bool
                or (artifact["available"] and not isinstance(artifact.get("snapshot"), dict))
                or (not artifact["available"] and artifact.get("snapshot") is not None)):
            raise RuntimeError("Snapshot identity or contents differ")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        json.dump(artifact, stream, separators=(",", ":"))
    return artifact


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--build", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    save_snapshot(args.serial, args.job, args.build, args.output)


if __name__ == "__main__":
    main()
