"""Validate hosting candidates and deployed target observations."""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import stat
import zipfile

SPEC = importlib.util.spec_from_file_location(
    "build_inputs", Path(__file__).with_name("build-inputs.py"))
EVIDENCE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(EVIDENCE)
FILES = ("install-update.sh", "server.env", "zenptt-server.zip", "zenptt.apk")
DEFAULT_TARGET_ENV = "private/secrets/server.env"


def sha(value):
    return hashlib.sha256(EVIDENCE.canonical(value)).hexdigest()

def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))

def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as output:
        json.dump(value, output, indent=2, sort_keys=True)
        output.write("\n")

def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root)

def ignored(root, path):
    path = Path(path).resolve()
    if not path.is_relative_to(root) or subprocess.run(
            ["git", "check-ignore", "--quiet", "--", path.relative_to(root).as_posix()],
            cwd=root, capture_output=True).returncode:
        raise ValueError("Records must be in an ignored directory inside the checkout")
    return path

def snapshot(root):
    """Git-filtered bytes and modes survive a content-identical commit (including CRLF)."""
    index = {}
    for entry in git(root, "ls-files", "--stage", "-z").split(b"\0"):
        if entry:
            metadata, name = entry.split(b"\t", 1)
            mode, _, stage = metadata.decode().split()
            if stage != "0" or mode not in ("100644", "100755"):
                raise ValueError("Resolve conflicts/symlinks/submodules before freezing a delivery")
            index[name.decode()] = mode
    result = {}
    for name in EVIDENCE.source_files(root):
        path = root / name
        if path.is_symlink():
            raise ValueError("Symlinks require explicit delivery analysis")
        mode = index.get(name, "100644")
        if os.name != "nt":
            mode = "100755" if path.stat().st_mode & 0o111 else "100644"
        result[name] = {"mode": mode, "oid": git(root, "hash-object", "--path=" + name,
                                                 "--", name).decode().strip()}
    return result

def package_files(directory):
    if sorted(p.name for p in directory.iterdir()) != sorted(FILES):
        raise ValueError("Candidate must contain exactly the four delivery files")
    return {name: EVIDENCE.digest(directory / name) for name in FILES}

def caddy_image(path):
    """Read the single literal upstream image; reject custom build configuration."""
    import re
    text = Path(path).read_text()
    section = re.search(r"(?m)^  caddy:\s*\n((?:[ \t]+[^\n]*\n|\n)*)", text)
    if not section:
        raise ValueError("Pinned upstream Caddy service missing")
    body = section[1]
    images = re.findall(r"(?m)^    image: (caddy:[^\s]+@sha256:[a-f0-9]{64})$", body)
    if len(images) != 1 or re.search(r"(?m)^    build:", body):
        raise ValueError("Caddy requires one pinned upstream image and no build")
    return images[0]

def candidate(root, directory, provenance, inputs, target_env=None):
    input_record = read(inputs)
    EVIDENCE.validate_manifest(root, input_record)
    EVIDENCE.verify_apks(root, provenance)
    target_env = (target_env or root / DEFAULT_TARGET_ENV).resolve()
    if not target_env.is_relative_to(root):
        raise ValueError("Target environment file escaped the repository")
    target_path = target_env.relative_to(root).as_posix()
    if input_record["artifacts"].get(target_path) != EVIDENCE.digest(target_env):
        raise ValueError("Target environment file is not frozen in the candidate inputs")
    target_bytes = target_env.read_bytes()
    release = read(root / "server/releases/release.json")
    files = package_files(directory)
    apk = read(provenance)["artifacts"]["application"]
    if (files["zenptt.apk"] != apk["sha256"] or apk["sha256"] != release["sha256"]
            or (directory / "zenptt.apk").stat().st_size != release["size_bytes"]):
        raise ValueError("Candidate APK differs from provenance/release")
    if ((directory / "install-update.sh").read_bytes() != (root / "scripts/install-update.sh").read_bytes().replace(b"\r\n", b"\n")
            or (directory / "server.env").read_bytes() != target_bytes):
        raise ValueError("Candidate installer/configuration differs from build inputs")
    caddy_image(root / "compose.yaml")
    with zipfile.ZipFile(directory / "zenptt-server.zip") as archive:
        names = archive.namelist()
        required = {"bundle-manifest.env", "server/releases/release.json", "compose.yaml", "Caddyfile",
                    "web/dist/index.html", "headless/src/zenptt_headless/echo_supervisor.py"}
        if not required.issubset(names) or len(names) != len(set(names)):
            raise ValueError("Candidate ZIP has missing/duplicate entries")
        for name in names:
            if (name.startswith("/") or ".." in name.split("/") or "\\" in name
                    or name.endswith(".pyc") or "__pycache__" in name.split("/")
                    or name.startswith("caddy/") or "qrz" in name.lower() or name == "headless/compose.yaml"):
                raise ValueError("Invalid candidate ZIP entry")
            if name == "bundle-manifest.env":
                fields = dict(line.split("=", 1) for line in archive.read(name).decode().splitlines())
                domain = target_bytes.decode("utf-8-sig").splitlines()[0].removeprefix("ZENPTT_DOMAIN=")
                expected = {"BUNDLE_SCHEMA_VERSION": "1", "ZENPTT_DOMAIN": domain,
                            "APK_VERSION_CODE": str(release["version_code"]), "APK_VERSION_NAME": release["version_name"],
                            "APK_SHA256": release["sha256"], "APK_SIZE_BYTES": str(release["size_bytes"])}
                if fields != expected:
                    raise ValueError("Bundle metadata differs")
                continue
            source = {"collect-logs.sh": "scripts/collect-logs.sh",
                      "THIRD_PARTY_NOTICES.txt": "android/app/src/main/assets/THIRD_PARTY_NOTICES.txt"}.get(name, name)
            path = (root / source).resolve()
            if not path.is_relative_to(root):
                raise ValueError("Candidate path escaped root")
            data = path.read_bytes()
            if name == "collect-logs.sh":
                data = data.replace(b"\r\n", b"\n")
            if archive.read(name) != data:
                raise ValueError("Packaged content differs from checked inputs: " + name)
    return {"schema": 1, "kind": "candidate", "content": snapshot(root),
            "source_sha256": sha(EVIDENCE.source_files(root)), "files": files,
            "directory": directory.relative_to(root).as_posix(), "release": release,
            "provenance": provenance.relative_to(root).as_posix(),
            "provenance_sha256": EVIDENCE.digest(provenance),
            "inputs": inputs.relative_to(root).as_posix(), "inputs_sha256": EVIDENCE.digest(inputs),
            "target_env": target_path}

def validate_candidate(root, path):
    value = read(path)
    if value != candidate(root, root / value["directory"], root / value["provenance"], root / value["inputs"],
                          root / value["target_env"]):
        raise ValueError("Candidate source, inputs or files changed")
    return value

def verify_retained(root, record):
    """Check installed package bytes independently of build-time sources and APK provenance."""
    location = Path(record["directory"])
    if (location.is_absolute() or len(location.parts) != 4
            or location.parts[:2] != ("dist", "candidates") or location.name != "package"
            or not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9_-])?", location.parts[2])):
        raise ValueError("Invalid retained delivery directory")
    folder = root / location
    if folder.resolve(strict=True) != folder or any(
            not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            for info in (p.lstat() for p in folder.iterdir())):
        raise ValueError("Redirected retained package")
    if package_files(folder) != record["files"]:
        raise ValueError("Retained delivery file hashes differ")
    return folder


def verify_deployment(root, directory, candidate_path, profile_path):
    built = validate_candidate(root, candidate_path)
    profile = read(profile_path)
    manifest, report = EVIDENCE.verify_deployment_report(root, directory)
    if manifest["source_sha256"] != built["source_sha256"]:
        raise ValueError("Deployment source differs")
    for path in (candidate_path, profile_path):
        name = path.relative_to(root).as_posix()
        if manifest["artifacts"].get(name) != EVIDENCE.digest(path):
            raise ValueError("Deployment did not freeze candidate/profile")
    for name, digest in built["files"].items():
        if manifest["artifacts"].get(built["directory"] + "/" + name) != digest:
            raise ValueError("Deployment package input differs")
    expected = {"candidate_sha256": sha(built), "profile_sha256": sha(profile),
                "installed_files": built["files"], "target": profile["target"],
                "configuration_sha256": profile["configuration_sha256"]}
    actual = report.get("deployment", {})
    observations = report.get("observations", {})
    observed = {}
    for name in ("target.json", "probes.json"):
        if observations.get(name) != EVIDENCE.digest(directory / name):
            raise ValueError("Deployment observations changed or missing")
        observed.update(read(directory / name))
    if observed != actual:
        raise ValueError("Deployment report differs from retained observations")
    for key, val in expected.items():
        if actual.get(key) != val:
            raise ValueError("Wrong deployment identity: " + key)
    for check in ("installer_complete", "runtime_identity", "launch_environment", "service_health",
                  "port_exposure", "preservation", "trusted_https", "health",
                  "release", "apk_hash", "apk_range", "web_content", "wss_v5"):
        if actual.get(check) is not True:
            raise ValueError("Missing deployment check: " + check)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("candidate", "verify-candidate", "verify-deployment", "verify-retained"))
    parser.add_argument("--root", type=Path, default=Path(__file__).parents[1])
    for name in ("candidate", "profile", "deployment", "output", "provenance", "inputs", "package", "record",
                 "target-env"):
        parser.add_argument("--" + name, type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    required = {
        "candidate": ("package", "provenance", "inputs"),
        "verify-candidate": ("candidate",),
        "verify-retained": ("record",),
        "verify-deployment": ("deployment", "candidate", "profile"),
    }
    for name in required[args.command]:
        if getattr(args, name) is None:
            parser.error("--" + name + " is required")
        setattr(args, name, getattr(args, name).resolve())
    try:
        if args.command == "candidate":
            result = candidate(root, args.package, args.provenance, args.inputs, args.target_env)
            if args.output:
                write(ignored(root, args.output), result)
            else:
                print(json.dumps(result, indent=2))
        elif args.command == "verify-candidate":
            validate_candidate(root, args.candidate)
        elif args.command == "verify-retained":
            verify_retained(root, read(args.record)["delivery"])
        else:
            verify_deployment(root, args.deployment, args.candidate, args.profile)
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, subprocess.CalledProcessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
