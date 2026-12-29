"""Activate one verified delivery under systemd on the installed Ubuntu host."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile
from zipfile import ZipFile


INSTALL = Path("/opt/zenptt")
FILES = ("install-update.sh", "server.env", "zenptt-server.zip", "zenptt.apk")
VOLUME_MOUNTS = {
    ("caddy", "/data"): "zenptt_caddy-data",
    ("caddy", "/config"): "zenptt_caddy-config",
    ("zenptt-server", "/data/diagnostics"): "zenptt_diagnostics-data",
}
SERVICES = {"caddy", "echo-supervisor", "zenptt-server"}


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def command(*args):
    return subprocess.check_output(args, text=True, timeout=30)


def verify_runtime(install, files):
    runtime = install / "runtime"
    service_ids = command("docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=zenptt").split()
    if len(service_ids) != len(SERVICES):
        raise ValueError("Unexpected ZenPTT container count")
    services = {item["Config"]["Labels"]["com.docker.compose.service"]: item
                for item in json.loads(command("docker", "inspect", *service_ids))}
    if services.keys() != SERVICES or not all(r["State"]["Running"] and not r["State"]["Restarting"]
                                               for r in services.values()):
        raise ValueError("Unexpected service inventory or a service is not running")
    if services["zenptt-server"]["State"]["Health"]["Status"] != "healthy":
        raise ValueError("ZenPTT server healthcheck is not ready")
    for name, service in services.items():
        bindings = service["HostConfig"]["PortBindings"] or {}
        actual = {(port, row["HostPort"]) for port, rows in bindings.items() for row in rows}
        expected = {("80/tcp", "80"), ("443/tcp", "443")} if name == "caddy" else set()
        if actual != expected:
            raise ValueError(f"Unexpected published ports for {name}")
    if command("ss", "-H", "-ltn", "sport", "=", ":8000").strip():
        raise ValueError("Host port 8000 is listening")
    mounts = {(name, item["Destination"]): item for name, service in services.items() for item in service["Mounts"]}
    for key, name in VOLUME_MOUNTS.items():
        if mounts[key]["Type"] != "volume" or mounts[key]["Name"] != name:
            raise ValueError(f"Unexpected volume mount at {key}")
    for service, destination, path in (
        ("caddy", "/etc/caddy/Caddyfile", "Caddyfile"), ("caddy", "/srv/web", "web/dist"),
        ("zenptt-server", "/data/releases", "server/releases"),
    ):
        mount = mounts[service, destination]
        if mount["RW"] or Path(mount["Source"]).resolve() != runtime / path:
            raise ValueError(f"Unexpected runtime mount at {destination}")
    if digest(runtime / "server.env") != files["server.env"] or (runtime / "server.env").stat().st_mode & 0o077:
        raise ValueError("Effective server.env bytes or permissions differ")
    with ZipFile(install / "zenptt-server.zip") as archive:
        file_hashes = {name: hashlib.sha256(archive.read(name)).hexdigest() for name in archive.namelist()}
        for name, expected in file_hashes.items():
            path = (runtime / name).resolve()
            if not path.is_relative_to(runtime) or digest(path) != expected:
                raise ValueError(f"Installed runtime differs at {name}")
        metadata = json.loads(archive.read("server/releases/release.json"))
        apk = runtime / "server/releases" / f"zenptt-{metadata['version_code']}.apk"
        if set(apk.parent.glob("*.apk")) != {apk}:
            raise ValueError("Installed runtime must expose exactly the current APK")
        if digest(apk) != files["zenptt.apk"]:
            raise ValueError("Installed runtime APK differs")
        pin, = re.findall(r"(?m)^    image: (caddy:[^\s]+@sha256:[a-f0-9]{64})$",
                          archive.read("compose.yaml").decode().replace("\r\n", "\n"))
        image, = json.loads(command("docker", "image", "inspect", pin))
        if services["caddy"]["Config"]["Image"] != pin or services["caddy"]["Image"] != image["Id"]:
            raise ValueError("Running Caddy image differs from the pinned image")
        for service, prefix, owner in (("zenptt-server", "server/", "app/"),
                                        ("echo-supervisor", "headless/", "src/")):
            expected = {"/app/" + name.removeprefix(prefix): value for name, value in file_hashes.items()
                        if name.startswith(prefix + owner)}
            output = command("docker", "exec", services[service]["Id"], "sha256sum", *expected)
            actual = {path: value for value, path in (row.split(None, 1) for row in output.splitlines())}
            if not expected or expected != actual:
                raise ValueError(f"Running source differs for {service}")
    return metadata


def installed_volumes():
    return json.loads(command("docker", "volume", "inspect", *VOLUME_MOUNTS.values()))


def apply(job, install, log, result, lock_fd):
    subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=job, stdout=log, stderr=log, check=True)
    volume_baseline = installed_volumes()
    files = {name: digest(job / name) for name in FILES}
    for name in FILES:
        staged = job / ("incoming-" + name)
        shutil.copyfile(job / name, staged)
        staged.chmod(0o600 if name == "server.env" else 0o644)
    for name in FILES:
        (job / ("incoming-" + name)).replace(install / name)
    result["installer_exit"] = subprocess.run(["bash", "install-update.sh", "--run", job.name, str(lock_fd)],
                                              cwd=install, stdout=log, stderr=log, pass_fds=(lock_fd,)).returncode
    if result["installer_exit"]:
        raise ValueError("Installer failed. See installer.log for the activation failure and shutdown status")
    if files != {name: digest(install / name) for name in FILES}:
        raise ValueError("Installed delivery differs")
    result["release"] = verify_runtime(install, files)
    if installed_volumes() != volume_baseline:
        raise ValueError("Persistent volumes differ")
    result.update(files=files, volumes=list(VOLUME_MOUNTS.values()), status="passed")


def save_result(path, result):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        json.dump(result, output, indent=2)
    temporary.replace(path)


def finalize(job):
    observation = {key.lower(): os.environ.get(key) for key in ("SERVICE_RESULT", "EXIT_CODE", "EXIT_STATUS")}
    pending = INSTALL / "state/activation.pending"
    observation["cleanup_exit"] = None
    with (job / "installer.log").open("a", encoding="utf-8") as log:
        try:
            if pending.is_file() and pending.read_text().splitlines()[:1] == [job.name]:
                observation["cleanup_exit"] = subprocess.run(
                    ["bash", "install-update.sh", "--finalize", job.name], cwd=INSTALL,
                    stdout=log, stderr=log, timeout=100).returncode
        except (OSError, subprocess.SubprocessError) as error:
            observation["cleanup_error"] = str(error)
            print(error, file=log)
    save_result(job / "cleanup.json", observation)
    if not (job / "result.json").exists():
        save_result(job / "result.json", {"status": "failed", "input_sha256": digest(job / "SHA256SUMS"),
                                         "error": "Job interrupted before recording an installation result",
                                         "finalizer": observation})
    return int(observation["cleanup_exit"] not in (None, 0) or "cleanup_error" in observation)


def main():
    if sys.argv[1:] == ["--verify-installed"]:
        with (INSTALL / ".install.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if (INSTALL / "state/activation.pending").exists():
                raise ValueError("An activation is pending")
            files = {name: digest(INSTALL / name) for name in FILES}
            print(json.dumps({"files": files, "release": verify_runtime(INSTALL, files)}))
        return 0
    job = Path(__file__).resolve().parent
    if job.parent != INSTALL / ".deliveries":
        raise ValueError("Expected a dedicated job under the installation directory")
    if sys.argv[1:] == ["--finalize"]:
        return finalize(job)
    if sys.argv[1:]:
        raise ValueError("Unknown stand installer mode")
    result = {"status": "failed", "input_sha256": digest(job / "SHA256SUMS")}
    with (job / "installer.log").open("x", encoding="utf-8") as log:
        try:
            with (INSTALL / ".install.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if (INSTALL / "state/activation.pending").exists():
                    raise ValueError("An earlier activation is pending cleanup")
                apply(job, INSTALL, log, result, lock.fileno())
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            result["error"] = str(error)
            print(error, file=log)
        save_result(job / "result.json", result)
    return int(result["status"] != "passed")


if __name__ == "__main__":
    sys.exit(main())
