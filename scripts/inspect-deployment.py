"""Read-only target inspection, run by the authorized external deployment adapter."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import zipfile
import base64


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def canonical_sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def command(*args):
    return subprocess.check_output(args, timeout=30).decode('utf-8')


def contained(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Target path escapes installation directory")
    return path


def verify_receipt(receipt, candidate, profile, kind, file_sha=sha):
    if (receipt.get("kind") != kind or receipt.get("candidate_sha256") != canonical_sha(candidate)
            or receipt.get("profile_sha256") != canonical_sha(profile)
            or receipt.get("status") != "passed" or receipt.get("exit_code") != 0
            or receipt.get("execution_complete") is not True or not receipt.get("job_id")):
        raise ValueError("Incomplete or unrelated target receipt: " + kind)
    log = Path(receipt["log_path"])
    if file_sha(log) != receipt["log_sha256"]:
        raise ValueError("Target receipt log changed")
    if kind == "preservation" and receipt.get("baseline_sha256") != profile["preservation_baseline_sha256"]:
        raise ValueError("Preservation baseline changed")


def verify(profile, candidate, installer, preservation, run=command, originals=None):
    """Retain the original reads in this inspection, including before a failure."""
    file_sha=sha
    if originals is not None:
        originals.update(files={}, commands=[])
        def file_sha(path):
            value=sha(path)
            stat=path.stat()
            originals['files'][path.as_posix()]=dict(sha256=value,mode=stat.st_mode & 0o777,uid=stat.st_uid,gid=stat.st_gid)
            return value
        original_run=run
        def run(*args):
            value=original_run(*args)
            originals['commands'].append(dict(argv=list(args),stdout_base64=base64.b64encode(value.encode('utf8')).decode()))
            return value
    return verify_originals(profile,candidate,installer,preservation,run,file_sha)


def verify_originals(profile,candidate,installer,preservation,run,file_sha,archive_path=None,mode=None):
    """Same parser for real inspection and retained reads; no commands on replay."""
    sha=file_sha
    install = Path(profile["install_directory"]).resolve()
    runtime = install / "runtime"
    for name, expected in candidate["files"].items():
        if sha(contained(install, name)) != expected:
            raise ValueError("Installed delivery differs: " + name)
    verify_receipt(installer, candidate, profile, "installer",file_sha)
    verify_receipt(preservation, candidate, profile, "preservation",file_sha)
    configuration = profile["runtime_overrides"]
    if set(configuration) - {"server.env", "Caddyfile", "compose.yaml", "compose.override.yaml"}:
        raise ValueError("Runtime override is outside the deployment configuration boundary")
    if canonical_sha(configuration) != profile["configuration_sha256"]:
        raise ValueError("Target configuration digest differs")
    for name, expected in configuration.items():
        if sha(contained(runtime, name)) != expected:
            raise ValueError("Runtime configuration differs: " + name)
    if "server.env" not in configuration:
        raise ValueError("Effective server.env must be frozen in the profile")
    private_mode=mode(runtime/'server.env') if mode else ((runtime/'server.env').stat().st_mode if os.name=='posix' else 0)
    if private_mode & 0o077:
        raise ValueError("Runtime server.env permissions expose private configuration")
    with zipfile.ZipFile(archive_path or install / "zenptt-server.zip") as archive:
        for name in archive.namelist():
            if name in configuration:
                continue
            if sha(contained(runtime, name)) != hashlib.sha256(archive.read(name)).hexdigest():
                raise ValueError("Installed runtime differs: " + name)
        apk_name = f"server/releases/zenptt-{candidate['release']['version_code']}.apk"
        if sha(contained(runtime, apk_name)) != candidate["files"]["zenptt.apk"]:
            raise ValueError("Runtime APK differs")
        ids = run("docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=" + profile["compose_project"]).split()
        if not ids:
            raise ValueError("Target Compose project is missing")
        containers = json.loads(run("docker", "inspect", *ids))
        services = {item["Config"]["Labels"]["com.docker.compose.service"]: item for item in containers}
        if len(containers) != 3 or set(services) != {"caddy", "zenptt-server", "echo-supervisor"}:
            raise ValueError("Unexpected target service inventory")
        for service, item in services.items():
            if not item["State"]["Running"] or item["State"].get("Restarting"):
                raise ValueError("Target service is not running")
            if item["HostConfig"].get("PortBindings", {}) != profile["ports"][service]:
                raise ValueError("Unexpected published ports")
        if services["zenptt-server"]["State"].get("Health", {}).get("Status") != "healthy":
            raise ValueError("Application health is not ready")
        if run("ss", "-H", "-ltn", "sport", "=", ":8000").strip():
            raise ValueError("Application port 8000 is exposed on the host")
        for service, prefix in (("zenptt-server", "server/"), ("echo-supervisor", "headless/")):
            expected_files = {"/app/" + name.removeprefix(prefix): hashlib.sha256(archive.read(name)).hexdigest()
                              for name in archive.namelist()
                              if name.startswith(prefix + ("app/" if service == "zenptt-server" else "src/"))}
            script = (
                "import os,json,hashlib; from pathlib import Path; "
                "files=json.loads(__import__('sys').argv[1]); "
                "status=dict(line.split(':',1) for line in Path('/proc/1/status').read_text().splitlines() if ':' in line); "
                "env=dict(item.split('=',1) for item in Path('/proc/1/environ').read_text().split('\\0') if '=' in item); "
                "print(json.dumps({'files':{p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in files},"
                "'launch':{'uid':int(status['Uid'].split()[0]),'cwd':os.readlink('/proc/1/cwd'),"
                "'executable':os.readlink('/proc/1/exe'),"
                "'argv':Path('/proc/1/cmdline').read_text().rstrip('\\0').split('\\0'),"
                "'umask':status['Umask'].strip(),'PATH':env.get('PATH'),'JAVA_HOME':env.get('JAVA_HOME')}}))")
            actual = json.loads(run("docker", "exec", services[service]["Id"], "python", "-c", script, json.dumps(expected_files)))
            if actual["files"] != expected_files or actual["launch"] != profile["launch"][service]:
                raise ValueError("Running source or actual launch environment differs: " + service)
        compose = archive.read("compose.yaml").decode().replace("\r\n", "\n")
        import re
        images = re.findall(r"(?m)^    image: (caddy:[^\s]+@sha256:[a-f0-9]{64})$", compose)
        if len(images) != 1:
            raise ValueError("Candidate requires one pinned upstream Caddy image")
        image_ref = images[0]
        expected_image = json.loads(run("docker", "image", "inspect", image_ref))
        if (len(expected_image) != 1 or image_ref not in expected_image[0].get("RepoDigests", [])
                and image_ref.split("@", 1)[0].split(":", 1)[0] + "@" + image_ref.split("@", 1)[1]
                    not in expected_image[0].get("RepoDigests", [])):
            raise ValueError("Pinned Caddy image digest is not locally resolved")
        if (services["caddy"]["Config"].get("Image") != image_ref
                or services["caddy"].get("Image") != expected_image[0]["Id"]
                or profile.get("caddy_image") != {"reference": image_ref, "image_id": expected_image[0]["Id"]}):
            raise ValueError("Running Caddy image differs from qualified image")
        caddy_probe = (
            "hash=$(sha256sum /proc/1/exe) || exit; "
            "exe=$(readlink /proc/1/exe) || exit; cwd=$(readlink /proc/1/cwd) || exit; "
            "uid=$(awk '/^Uid:/ {print $2}' /proc/1/status) || exit; "
            "mask=$(awk '/^Umask:/ {print $2}' /proc/1/status) || exit; "
            "path=$(tr '\\000' '\\n' </proc/1/environ | sed -n 's/^PATH=//p') || exit; "
            "printf '%s\\000%s\\000%s\\000%s\\000%s\\000%s\\000' "
            '"${hash%% *}" "$exe" "$cwd" "$uid" "$mask" "$path"; '
            "cat /proc/1/cmdline")
        fields = run("docker", "exec", services["caddy"]["Id"], "sh", "-c", caddy_probe).split("\0")
        if len(fields) < 8 or fields[-1] != "":
            raise ValueError("Incomplete running Caddy launch inspection")
        actual_caddy = {"sha256": fields[0], "executable": fields[1], "cwd": fields[2],
                        "uid": int(fields[3]), "umask": fields[4], "PATH": fields[5],
                        "argv": fields[6:-1]}
        if actual_caddy != profile["launch"]["caddy"]:
            raise ValueError("Running Caddy binary or actual launch environment differs")
        mounts = {item["Destination"]: item for item in services["caddy"]["Mounts"]}
        for destination, relative in {"/etc/caddy/Caddyfile": "Caddyfile", "/srv/web": "web/dist"}.items():
            mount = mounts.get(destination, {})
            expected_mount = runtime / relative
            # A deployment can mount a separately frozen TLS configuration.
            if relative == "Caddyfile" and profile.get("caddy_configuration"):
                configuration_file = profile["caddy_configuration"]
                expected_mount = contained(install, configuration_file["path"])
                if sha(expected_mount) != configuration_file["sha256"]:
                    raise ValueError("Effective Caddy configuration differs")
            if mount.get("RW") is not False or Path(mount.get("Source", "/")).resolve() != expected_mount:
                raise ValueError("Running Caddy mount differs")
    return {"candidate_sha256": canonical_sha(candidate), "profile_sha256": canonical_sha(profile),
            "installed_files": candidate["files"], "target": profile["target"],
            "configuration_sha256": profile["configuration_sha256"],
            **{name: True for name in ("installer_complete", "runtime_identity", "launch_environment",
                                      "service_health", "port_exposure", "preservation")}}


def replay(profile,candidate,installer,preservation,originals,archive_path):
    """Consume each retained target read exactly once with the existing inspector."""
    files={Path(name).resolve():row for name,row in originals['files'].items()}
    if len(files)!=len(originals['files']):
        raise ValueError('Duplicate target file identity')
    used=set()
    commands=iter(originals['commands'])
    def file_sha(path):
        path=path.resolve()
        used.add(path)
        if path not in files:
            raise ValueError('Missing original target file read')
        return files[path]['sha256']
    def run(*args):
        row=next(commands,None)
        if row is None or row['argv']!=list(args):
            raise ValueError('Target command order/identity differs')
        return base64.b64decode(row['stdout_base64'],validate=True).decode('utf8')
    result=verify_originals(profile,candidate,installer,preservation,run,file_sha,archive_path,
        mode=lambda path:files[path.resolve()]['mode'])
    private=files[(Path(profile['install_directory'])/'runtime/server.env').resolve()]
    if private['mode'] & 0o077:
        raise ValueError('Original target private configuration mode differs')
    if used!=set(files) or next(commands,None) is not None:
        raise ValueError('Unused original target reads')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("profile", "candidate", "installer-receipt", "preservation-receipt", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    values = [json.loads(path.read_text()) for path in (args.profile, args.candidate, args.installer_receipt, args.preservation_receipt)]
    result = verify(*values)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, indent=2, sort_keys=True)


if __name__ == "__main__":
    main()
