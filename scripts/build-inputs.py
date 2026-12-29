"""Bind builds and deployment observations to their exact inputs."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import sys


MEDIA_PROTOCOL = "zenptt.v5"
APK_FIXTURES = tuple("tests/protocol_v5/" + name for name in
                     ("policy.json", "controls.json", "binary.json", "traces.json"))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def parse_record(raw):
    """Original admission records cannot hide duplicate keys or nonfinite values."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate original record key: ' + key)
            result[key] = value
        return result

    def number(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError('Nonfinite original record number')
        return result

    def constant(value):
        raise ValueError('Invalid original record constant: ' + value)

    return json.loads(raw, object_pairs_hook=unique,
                      parse_float=number, parse_constant=constant)


def read_record(path):
    return parse_record(Path(path).read_text(encoding='utf-8-sig'))


def source_files(root):
    names = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=root
    ).decode().split("\0")
    return {name: digest(root / name) for name in sorted(set(names)) if name and (root / name).is_file()}


def artifact_files(root, values):
    result = {}
    for value in values:
        path = (root / value).resolve()
        if not path.is_relative_to(root) or not path.exists():
            raise ValueError(f"Missing or out-of-tree artifact: {value}")
        paths = sorted(path.rglob("*")) if path.is_dir() else [path]
        for item in paths:
            if item.is_file():
                name = item.relative_to(root).as_posix()
                result[name] = digest(item)
    return result


def local_files(root, values):
    """Hash local files without adding their contents to transferable inputs."""
    result = {}
    for value in values:
        path = (root / value).resolve()
        if not path.is_file():
            raise ValueError(f"Missing local input: {value}")
        name = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
        result[name] = digest(path)
    return result


def create(root, output, artifacts, local_inputs=()):
    sources = source_files(root)
    values = {"schema": 1, "media_protocol": MEDIA_PROTOCOL,
              "sources": sources, "artifacts": artifact_files(root, artifacts),
              "local_only": local_files(root, local_inputs), "artifact_roots": list(artifacts)}
    values["source_sha256"] = hashlib.sha256(canonical(sources)).hexdigest()
    values["input_sha256"] = hashlib.sha256(canonical(values)).hexdigest()
    output.parent.mkdir(parents=True, exist_ok=False) if not output.parent.exists() else None
    if output.exists():
        raise ValueError(f"Input manifest already exists: {output}")
    output.write_text(json.dumps(values, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return values


def validate_manifest(root, manifest, *, require_artifacts=True):
    artifacts = manifest.get("artifacts")
    if (manifest.get("schema") != 1 or not manifest.get("sources") or not isinstance(artifacts, dict)
            or (require_artifacts and not artifacts)):
        raise ValueError("Incomplete input manifest")
    if manifest.get("media_protocol") != MEDIA_PROTOCOL:
        raise ValueError("Input manifest does not identify zenptt.v5")
    source_hash = hashlib.sha256(canonical(manifest["sources"])).hexdigest()
    raw = {key: value for key, value in manifest.items() if key != "input_sha256"}
    if source_hash != manifest.get("source_sha256") or hashlib.sha256(canonical(raw)).hexdigest() != manifest.get("input_sha256"):
        raise ValueError("Input manifest digest differs")
    if source_files(root) != manifest["sources"]:
        raise ValueError("Source inventory or contents changed")
    if "artifact_roots" in manifest and artifact_files(root, manifest["artifact_roots"]) != manifest["artifacts"]:
        raise ValueError("Artifact inventory or contents changed")
    for name, expected in (manifest["sources"] | manifest["artifacts"]).items():
        path = (root / name).resolve()
        if not path.is_relative_to(root) or not path.is_file() or digest(path) != expected:
            raise ValueError(f"Input changed: {name}")
    if local_files(root, manifest.get("local_only", {})) != manifest.get("local_only", {}):
        raise ValueError("Local input changed")


def verify_deployment_report(root, stage_directory):
    stage = "deployment"
    manifest = json.loads((stage_directory / "inputs.json").read_text(encoding="utf-8"))
    report = json.loads((stage_directory / "result.json").read_text(encoding="utf-8"))
    validate_manifest(root, manifest)
    validate_completion(report, manifest, stage)
    if report["log_sha256"] != digest(stage_directory / "check.log"):
        raise ValueError("Deployment log hash differs")
    if report.get("execution_scope") != "deployed-target":
        raise ValueError("Wrong deployment execution scope")
    return manifest, report


def validate_completion(report, manifest, stage):
    expected = {
        "schema": 1,
        "media_protocol": MEDIA_PROTOCOL,
        "check_set": stage,
        "input_sha256": manifest["input_sha256"],
        "source_sha256": manifest["source_sha256"],
        "artifacts": manifest["artifacts"],
        "local_only": manifest.get("local_only", {}),
        "status": "passed",
        "exit_code": 0,
        "cleanup_status": "complete",
        "finalized": True,
        "inputs_verified_after": True,
        "execution_complete": True,
    }
    for key, value in expected.items():
        if report.get(key) != value:
            raise ValueError(f"{stage}: invalid or missing {key}")
    if (not report.get("job_id") or not report.get("finished_at")
            or any(not isinstance(report.get(field), str)
                   or not re.fullmatch(r"[0-9a-f]{64}", report[field])
                   for field in ("log_sha256", "method_sha256", "environment_sha256"))):
        raise ValueError(f"{stage}: incomplete report")


def validate_case_results(required, report, discovery_sha256):
    if report.get('discovery_sha256') != discovery_sha256:
        raise ValueError('Case discovery identity differs')
    results = report.get('case_results', {})
    if not isinstance(results, dict) or set(required) != results.keys():
        raise ValueError('Required cases missing or renamed, or unexpected cases present')
    if any(value != 'passed' for value in results.values()):
        raise ValueError('Failed, skipped or unfinished case')


LOCAL_CHECKS = {
    "web-build": ["pinned-web-build"],
}


def finish_local(root, directory, check_set, artifacts):
    initial = json.loads((directory / "inputs.json").read_text())
    validate_manifest(root, initial)
    report = {"status": "passed", "exit_code": 0, "check_set": check_set,
              "checks": LOCAL_CHECKS[check_set], "source_sha256": initial["source_sha256"],
              "artifacts": artifact_files(root, artifacts), "artifact_roots": list(artifacts),
              "log_sha256": digest(directory / "check.log")}
    result = directory / "result.json"
    if result.exists():
        raise ValueError("Local result already exists")
    result.write_text(json.dumps(report, indent=2) + "\n")


def verify_local(root, directory, check_set, source_hash):
    initial = json.loads((directory / "inputs.json").read_text())
    validate_manifest(root, initial)
    report = json.loads((directory / "result.json").read_text())
    if (report.get("status") != "passed" or report.get("exit_code") != 0
            or report.get("check_set") != check_set or report.get("checks") != LOCAL_CHECKS[check_set]
            or report.get("source_sha256") != source_hash or initial["source_sha256"] != source_hash
            or report.get("log_sha256") != digest(directory / "check.log")
            or report.get("artifacts") != artifact_files(root, report["artifact_roots"])):
        raise ValueError(f"Invalid local check evidence: {check_set}")


def jvm_test_source(name):
    # These two default JVM source sets are not packaged in either APK.
    return ("\\" not in name and ".." not in name.split("/") and name.startswith((
        "android/app/src/test/", "android/headset/src/test/")))


def verify_apks(root, path):
    provenance = json.loads(path.read_text())
    for name, expected in provenance["inputs"].items():
        item = (root / name).resolve()
        if not item.is_relative_to(root):
            raise ValueError(f"APK provenance input escaped root: {name}")
        if not jvm_test_source(name) and digest(item) != expected:
            raise ValueError(f"APK provenance input changed: {name}")
    current = {name: value for name, value in source_files(root).items()
               if (name.startswith("android/") and not jvm_test_source(name))
               or name in APK_FIXTURES}
    recorded = {name: value for name, value in provenance["inputs"].items() if name in current}
    if current != recorded:
        raise ValueError("APK Android source inventory differs")
    for item in provenance["artifacts"].values():
        apk = (root / item["path"]).resolve()
        if not apk.is_relative_to(root) or digest(apk) != item["sha256"] or apk.stat().st_size != item["size_bytes"]:
            raise ValueError("APK bytes differ from provenance")


def record_apks(root, frozen, output, sdk, application, instrumentation=None):
    before = read_record(frozen)
    validate_manifest(root, before, require_artifacts=False)
    android_inputs = {
        name: checksum for name, checksum in before["sources"].items()
        if (name.startswith("android/") and not jvm_test_source(name)) or name in APK_FIXTURES
    }
    android_inputs.update(before["local_only"])
    if "private/secrets/server.env" not in android_inputs:
        raise ValueError("Freeze private/secrets/server.env before building the APKs")

    tools = sdk / "build-tools/35.0.0"
    windows = sys.platform == "win32"
    aapt = tools / ("aapt.exe" if windows else "aapt")
    apksigner = tools / ("apksigner.bat" if windows else "apksigner")
    artifacts = {}
    paths = {"application": application}
    if instrumentation is not None:
        paths["instrumentation"] = instrumentation
    for role, path in paths.items():
        path = path.resolve(strict=True)
        if not path.is_relative_to(root) or path.stat().st_mtime_ns < frozen.stat().st_mtime_ns:
            raise ValueError("Record a fresh APK built inside the frozen checkout")
        checksum = digest(path)
        badging = subprocess.check_output([str(aapt), "dump", "badging", str(path)], text=True, timeout=30)
        signing = subprocess.check_output([str(apksigner), "verify", "--print-certs", str(path)],
                                          text=True, timeout=30)
        package = re.search(r"^package: name='([^']+)' versionCode='([0-9]+)' versionName='([^']*)'",
                            badging, re.M)
        certificates = set(re.findall(r"certificate SHA-256 digest: ([0-9A-Fa-f]{64})", signing))
        expected_package = "app.zenptt" if role == "application" else "app.zenptt.test"
        if not package or package[1] != expected_package or len(certificates) != 1 or checksum != digest(path):
            raise ValueError("APK identity, signer or bytes could not be verified: " + role)
        artifacts[role] = dict(path=path.relative_to(root).as_posix(), sha256=checksum,
                               size_bytes=path.stat().st_size, package=package[1],
                               version_code=int(package[2]), version_name=package[3],
                               certificate_sha256=certificates.pop().lower())
    if instrumentation is not None:
        app, observer = artifacts["application"], artifacts["instrumentation"]
        if (app["certificate_sha256"] != observer["certificate_sha256"]
                or app["version_code"] == observer["version_code"]):
            raise ValueError("The Android test pair needs one signer and two distinct version codes")
    validate_manifest(root, before, require_artifacts=False)
    with output.open("x", encoding="utf-8", newline="") as file:
        json.dump({"inputs": android_inputs, "artifacts": artifacts}, file, indent=2)
        file.write("\n")



def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("create", "finish-local", "verify-local", "verify-apks", "verify-inputs", "record-apks"):
        command = sub.add_parser(name)
        command.add_argument("--root", type=Path, required=True)
        if name == "create":
            command.add_argument("--output", type=Path, required=True)
            command.add_argument("--artifact", action="append", default=[])
            command.add_argument("--local-input", action="append", default=[])
        elif name in ("finish-local", "verify-local"):
            command.add_argument("--stage-directory", type=Path, required=True)
            command.add_argument("--stage", choices=LOCAL_CHECKS, required=True)
            command.add_argument("--artifact", action="append", required=name == "finish-local")
        elif name == "record-apks":
            for key in ("inputs", "output", "sdk", "application"):
                command.add_argument("--" + key, required=True, type=Path)
            command.add_argument("--instrumentation", type=Path)
        elif name in ("verify-apks", "verify-inputs"):
            command.add_argument("--manifest", type=Path, required=True)
            if name == "verify-inputs":
                command.add_argument("--artifact", action="append")
                command.add_argument("--local-input", action="append")
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        if args.command == "create":
            create(root, args.output.resolve(), args.artifact, args.local_input)
        elif args.command == "finish-local":
            finish_local(root, args.stage_directory.resolve(), args.stage, args.artifact)
        elif args.command == "verify-local":
            verify_local(root, args.stage_directory.resolve(), args.stage,
                         hashlib.sha256(canonical(source_files(root))).hexdigest())
        elif args.command == "verify-apks":
            verify_apks(root, args.manifest.resolve())
        elif args.command == "record-apks":
            record_apks(root, args.inputs.resolve(), args.output.resolve(), args.sdk.resolve(),
                        args.application, args.instrumentation)
        elif args.command == "verify-inputs":
            manifest = json.loads(args.manifest.read_text())
            validate_manifest(root, manifest)
            if args.artifact is not None and sorted(args.artifact) != sorted(manifest.get("artifact_roots", [])):
                raise ValueError("Requested artifact roots differ from frozen inputs")
            if args.local_input is not None and local_files(root, args.local_input) != manifest.get("local_only", {}):
                raise ValueError("Requested local inputs differ from frozen inputs")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
