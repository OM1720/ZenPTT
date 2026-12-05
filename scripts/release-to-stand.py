"""Run the local release battery and optionally update the configured Ubuntu stand."""

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import statistics
import subprocess
import sys
import time
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
DEFAULT_TARGET_ENV = "private/secrets/server.env"
BUILDS = runpy.run_path(str(SCRIPTS / "build-inputs.py"))
CLOSURE = runpy.run_path(str(SCRIPTS / "close-acceptance.py"))
RUNS = ROOT / "acceptance/artifacts/releases"
INSTALL = "/opt/zenptt"
ANDROID_ARGS = ("adb", "serial", "android-registration", "android-sdk", "grpc-python", "apk-provenance")
INSTALL_TIMEOUT = 1800


def save(path, record):
    with path.open("x", encoding="utf-8") as output:
        json.dump(record, output, indent=2, allow_nan=False)
        output.write("\n")


def checked(command, timeout):
    return subprocess.check_output(command, cwd=ROOT, timeout=timeout, text=True, encoding="utf-8",
                                   errors="replace", stderr=subprocess.STDOUT)


class Release:
    def __init__(self, directory):
        self.directory = directory
        self.stage = "preflight"
        self.log = None
        self.target = None
        self.remote_attempted = False
        self.host_observation = None
        self.pwsh = shutil.which("pwsh")

    def step(self, name, command, timeout):
        self.stage = name
        self.log = self.directory / (name + ".log")
        print(f"{name}: {self.log}", flush=True)
        with self.log.open("xb") as output:
            subprocess.run([str(arg) for arg in command], cwd=ROOT, stdout=output,
                           stderr=subprocess.STDOUT, timeout=timeout, check=True)

    def powershell(self, name, script, *args, timeout):
        self.step(name, [self.pwsh, "-NoProfile", "-File", SCRIPTS / script, *args], timeout)

    def prepare_apk(self, settings, manifest):
        self.stage = "apk"
        self.log = None
        manifest = manifest.resolve(strict=True)
        BUILDS["verify_apks"](ROOT, manifest)
        provenance = BUILDS["read_record"](manifest)
        sdk = Path(settings["android-sdk"]).resolve(strict=True)
        os.environ["ANDROID_HOME"] = str(sdk)
        tools = sdk / "build-tools/35.0.0"
        apk = provenance["artifacts"]["application"]
        source = ROOT / apk["path"]
        release_dir = ROOT / "server/releases"
        previous_record = release_dir / "release.json"
        previous = BUILDS["read_record"](previous_record) if previous_record.is_file() else None
        identity = BUILDS["read_record"](ROOT / "private/checks/android-identities.json") if previous is None else None

        def signer(path):
            output = checked([str(tools / "apksigner.bat"), "verify", "--print-certs", str(path)], 30)
            signatures = set(re.findall(r"certificate SHA-256 digest: ([a-fA-F0-9]{64})", output))
            if len(signatures) != 1:
                raise ValueError("Expected one Android signing certificate")
            return signatures.pop().lower()

        certificate = signer(source)
        if previous is None:
            expected_signer = identity["certificate_sha256"]
        else:
            previous_apk = release_dir / f"zenptt-{int(previous['version_code'])}.apk"
            if BUILDS["digest"](previous_apk) != previous["sha256"]:
                raise ValueError("The current local release cannot serve as a signing reference")
            expected_signer = signer(previous_apk)
        if certificate != expected_signer or apk.get("certificate_sha256", certificate) != certificate:
            raise ValueError("APK certificate differs from the trusted signing reference or provenance")
        apk["certificate_sha256"] = certificate
        normalized = self.directory / "android-apks.json"
        save(normalized, provenance)
        info = checked([str(tools / "aapt.exe"), "dump", "badging", str(source)], 30)
        version = re.search(r"(?m)^package: name='app\.zenptt' versionCode='(\d+)' versionName='([^']+)'", info)
        if version is None:
            raise ValueError("Could not identify the application APK")
        if re.search(r"(?m)^application-debuggable\s*$", info):
            raise ValueError("The release APK must be non-debuggable")
        code, name = int(version[1]), version[2]
        if ((previous is not None and code < previous["version_code"])
                or (identity is not None and code <= identity["bootstrap_version_floor"])):
            raise ValueError("Application APK version code is below the allowed release range")
        staged = self.directory / "apk"
        staged.mkdir()
        shutil.copyfile(source, staged / "app.apk")
        save(staged / "output-metadata.json",
             {"elements": [{"versionCode": code, "versionName": name, "outputFile": "app.apk"}]})
        self.powershell("stage-apk", "publish-apk.ps1", "-SkipBuild", "-ApkDirectory", staged, timeout=60)
        if BUILDS["digest"](release_dir / f"zenptt-{code}.apk") != apk["sha256"]:
            raise ValueError("Published local APK differs from the verified input")
        (staged / "app.apk").unlink()
        (staged / "output-metadata.json").unlink()
        staged.rmdir()
        return normalized

    def timing(self, android, source_hash):
        timing = self.directory / "timing"
        timing.mkdir()
        mixer_control = (
            "import asyncio,json,sys; from pathlib import Path; "
            "sys.path.insert(0, 'tests/local/sessions'); "
            "from android_service_checks import qualify_mixer; "
            "settings=json.loads(Path(sys.argv[1]).read_bytes()); "
            "print(json.dumps(asyncio.run(qualify_mixer(Path(sys.argv[2]),settings))))"
        )
        for client in ("android", "web", "headless"):
            if client == "android":
                for index in range(1, 4):
                    name = f"android-mixer-{index}"
                    self.step(name, [sys.executable, "-B", "-c", mixer_control,
                                     self.directory / "android-settings.json", timing / name], 90)
            samples = []
            for phase in ("calibrate-1", "calibrate-2", "calibrate-3", "measure"):
                self.stage = f"{client}-{phase}"
                mode = phase.split("-")[0]
                folder = timing / self.stage
                if mode == "measure":
                    save(timing / f"{client}-calibration.json", summarize_controls(samples))
                if client == "web":
                    self.powershell(self.stage, "test-web.ps1", "-UseExistingWebBuild",
                                    "-UseExistingDependencies", "-TimingPhase", mode,
                                    "-ProjectName", f"zenptt-{self.directory.name}-{self.stage}",
                                    "-EvidenceDirectory", folder, timeout=1500)
                    if mode == "calibrate":
                        reports = list(folder.rglob("ptt-calibration.json"))
                        if len(reports) != 1:
                            raise ValueError("Expected one Web timing control report")
                        rows = BUILDS["read_record"](reports[0])
                        samples.append([row["differenceMs"] for row in rows])
                    elif len(list(folder.rglob("ptt-access.json"))) != 1:
                        raise ValueError("Expected one Web PTT access report")
                else:
                    args = ["--timing", mode] if client == "headless" else [
                        "--android", *android, "--android-timing", mode]
                    self.step(self.stage, [sys.executable, ROOT / "tests/local/sessions/local_sessions.py",
                                          "--directory", folder, *args], 1200)
                    result = BUILDS["read_record"](folder / "result.json")
                    if result["source_sha256"] != source_hash or result["cleaned"] is not True:
                        raise ValueError("Timing run did not finish on the release sources")
                    measurement = result["measurement"]
                    if mode == "calibrate":
                        samples.append(measurement["aa_ms"] if client == "headless" else
                                       [row["aa_ms"] for row in measurement["clock"]["trials"]])

    def deploy(self, base, ssh, host_key, candidate):
        self.stage = "ssh-preflight"
        self.log = None
        if not shutil.which("plink") or not shutil.which("pscp"):
            raise ValueError("PuTTY plink and pscp are required")
        options = ["-batch", "-agent", "-hostkey", host_key]
        connect = ["plink", *options, "-ssh", ssh]
        job = self.directory.name
        remote = f"{INSTALL}/.deliveries/{job}"
        unit = f"zenptt-release-{job}"
        self.target = {"ssh": ssh, "base_url": base, "directory": remote, "unit": unit}
        candidate_path = candidate / "candidate.json"
        record = BUILDS["read_record"](candidate_path)
        package = candidate / "package"
        worker = SCRIPTS / "install-stand-delivery.py"
        inventory = dict(record["files"], **{worker.name: BUILDS["digest"](worker)})
        hashes = self.directory / "SHA256SUMS"
        hashes.write_bytes("".join(f"{digest}  {name}\n" for name, digest in inventory.items()).encode("ascii"))
        self.step("ssh-preflight", [*connect, "test $(id -u) = 0 && "
                  f"test -d {INSTALL} && command -v systemd-run python3"], 30)
        save(self.directory / "stand-job.json", self.target)
        self.step("remote-stage", [*connect, f"umask 077 && mkdir -p {INSTALL}/.deliveries && mkdir {remote}"], 30)
        self.step("upload", ["pscp", *options, "-sftp", *(package / name for name in record["files"]),
                             worker, hashes, f"{ssh}:{remote}/"], 180)
        self.remote_attempted = True
        try:
            self.step("dispatch", [*connect, f"cd {remote} && sha256sum -c SHA256SUMS && "
                      f"systemd-run --unit={unit} --property=RuntimeMaxSec={INSTALL_TIMEOUT} "
                      "--property=RemainAfterExit=yes --property=TimeoutStopSec=120 "
                      f"'--property=ExecStopPost=/usr/bin/python3 -B {remote}/{worker.name} --finalize' "
                      f"/usr/bin/python3 -B {remote}/{worker.name}"], 30)
        except subprocess.SubprocessError:
            # SSH may have closed after systemd accepted the job.
            print(f"Dispatch outcome uncertain. Inspecting {unit}; see {self.log}", file=sys.stderr)
        self.collect(base, connect, remote, unit, record, package, hashes)

    def collect(self, base, connect, remote, unit, record, package, hashes):
        self.stage = "remote-install"
        self.log = self.directory / "installer.log"
        deadline = time.monotonic() + INSTALL_TIMEOUT + 120 + 90
        while time.monotonic() < deadline:
            fields = checked([*connect, f"systemctl show {unit} -p LoadState -p ActiveState -p SubState"],
                             25).splitlines()
            state = dict(field.split("=", 1) for field in fields)
            if state["LoadState"] == "not-found":
                raise ValueError(f"Systemd job {unit} was not found. See dispatch.log")
            if state["SubState"] == "exited" or state["ActiveState"] in ("failed", "inactive"):
                break
            time.sleep(5)
        else:
            raise ValueError(f"Installation outcome pending. Inspect {unit} on the same server")
        self.log.write_text(checked([*connect, f"cd {remote} && cat installer.log"], 30), encoding="utf-8")
        raw = checked([*connect, f"cd {remote} && cat result.json"], 30)
        observation = json.loads(raw)
        if state["ActiveState"] == "failed":
            cleanup = checked([*connect, f"cd {remote} && if test -f cleanup.json; then cat cleanup.json; fi"], 30)
            if cleanup.strip():
                observation["finalizer"] = json.loads(cleanup)
        installed = self.directory / "installed.json"
        save(installed, observation)
        self.host_observation = {"record": installed.name, "unit_state": state,
                                 "status": observation["status"], "release": observation.get("release")}
        if (state["ActiveState"] != "active" or state["SubState"] != "exited" or observation["status"] != "passed"
                or observation["files"] != record["files"]
                or observation["release"] != record["release"]
                or observation["input_sha256"] != BUILDS["digest"](hashes)):
            raise ValueError("Installation or verification on the host failed")
        profile = self.directory / "https-target.json"
        save(profile, {"base_url": base})
        self.step("public-endpoints", [sys.executable, SCRIPTS / "deployment-probes.py", "--profile", profile,
                                       "--package", package, "--output", self.directory / "endpoints.json"], 300)


def summarize_controls(groups):
    means = list(map(statistics.mean, groups))
    center = statistics.mean(means)
    # Three independent run means, Student t with two degrees of freedom.
    half = 4.303 * statistics.stdev(means) / len(means) ** 0.5
    return {"jobs": len(groups), "pairs_per_job": list(map(len, groups)),
            "within_job_sample_sd_ms": list(map(statistics.stdev, groups)),
            "between_job_mean_sample_sd_ms": statistics.stdev(means),
            "mean_ms": center, "mean_95_percent_ci_ms": [center - half, center + half]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--android-settings", type=Path, default=os.environ.get("ZENPTT_LOCAL_ANDROID"))
    parser.add_argument("--deploy", action="store_true", help="Install only after every local gate passes")
    parser.add_argument("--upgrade-from-record", type=Path,
                        help="After deployment, run unattended stand acceptance from this accepted Android version")
    parser.add_argument("--initial-release", action="store_true",
                        help="Verify a clean Android installation without claiming an in-app upgrade")
    parser.add_argument("--source-commit", help="Full release Git ID for the unattended stand acceptance")
    parser.add_argument("--ssh-target", help="Root PuTTY target. Defaults to root at ZENPTT_DOMAIN")
    parser.add_argument("--host-key", help="Trusted SHA256 fingerprint of the SSH server")
    parser.add_argument("--release-id", help="Register this fresh attempt under an existing release")
    parser.add_argument("--candidate-record", type=Path, help="Reuse an existing verified candidate in place")
    parser.add_argument("--release-apk-provenance", type=Path, help="Provenance of the signed release APK for a new candidate")
    parser.add_argument("--target-env", type=Path,
                        help=f"Deployment environment file for a new candidate (default: {DEFAULT_TARGET_ENV})")
    parser.add_argument("--register-only", action="store_true", help="Reserve a directory for a custom release attempt")
    args = parser.parse_args()
    if (args.initial_release and args.upgrade_from_record
            or bool(args.source_commit) != bool(args.initial_release or args.upgrade_from_record)
            or (args.source_commit and not args.deploy)):
        parser.error("Use --source-commit with --deploy and either --initial-release or --upgrade-from-record")
    if args.register_only and (args.deploy or args.candidate_record or args.release_apk_provenance or args.target_env):
        parser.error("--register-only reserves an attempt without executing it")
    if args.candidate_record and (args.release_apk_provenance or args.target_env):
        parser.error("--candidate-record already identifies the release APK and target environment")
    if not (args.register_only or args.candidate_record or args.release_apk_provenance):
        parser.error("--release-apk-provenance is required for a new candidate")
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + uuid4().hex[:12]
    directory = RUNS / run_id
    RUNS.mkdir(parents=True, exist_ok=True)
    release = Release(directory)
    candidate = ROOT / "dist/candidates" / run_id
    status = {"status": "failed"}
    lock = ExitStack()
    registered = False
    cache_owner = None
    try:
        lock.enter_context(CLOSURE["acceptance_lock"](RUNS / "release.lock"))
        if (args.deploy or args.release_id) and (RUNS.parent / "accepted-versions/.delivery-pending.json").exists():
            raise ValueError("Resume the pending delivery closure before deploying another release")
        release_id = args.release_id or run_id
        CLOSURE["register_attempt"](ROOT, release_id, run_id)
        registered = True
        status["release_id"] = release_id
        print(f"Release {release_id}, attempt {run_id}: {directory}", flush=True)
        if args.register_only:
            return 0
        if os.name != "nt" or not release.pwsh or not args.android_settings:
            raise ValueError("Use Windows, PowerShell 7 and --android-settings or ZENPTT_LOCAL_ANDROID")
        release_manifest = args.release_apk_provenance
        if args.candidate_record:
            path = args.candidate_record.resolve(strict=True)
            if path.name != "candidate.json" or path.parent.parent != ROOT / "dist/candidates":
                raise ValueError("Expected an existing dist/candidates/<name>/candidate.json")
            candidate = path.parent
            pipeline = runpy.run_path(str(SCRIPTS / "delivery-pipeline.py"))
            existing = pipeline["validate_candidate"](ROOT, path)
            if ROOT / existing["directory"] != candidate / "package":
                raise ValueError("The supplied record belongs to a different candidate directory")
            target_env = ROOT / existing["target_env"]
            release_manifest = ROOT / existing["provenance"]
        else:
            target_env = (args.target_env or ROOT / DEFAULT_TARGET_ENV).resolve(strict=True)
        if not target_env.is_relative_to(ROOT):
            raise ValueError("Target environment file escaped the repository")
        settings = BUILDS["read_record"](args.android_settings)
        for name in ANDROID_ARGS:
            if name != "serial":
                path = Path(settings[name])
                if not path.is_file() and not path.is_dir():
                    raise ValueError(f"Android setting {name} points to a missing path: {path}")
                settings[name] = str(path.resolve(strict=True))
        if not re.fullmatch(r"emulator-\d+", settings["serial"]):
            raise ValueError("Select the qualified local Android emulator by its adb serial")
        BUILDS["verify_apks"](ROOT, Path(settings["apk-provenance"]))
        settings_path = directory / "android-settings.json"
        save(settings_path, settings)
        os.environ["ZENPTT_LOCAL_ANDROID"] = str(settings_path)
        release.step("android-preflight", [settings["adb"], "-s", settings["serial"], "get-state"], 25)
        domain = target_env.read_text(encoding="utf-8-sig").splitlines()[0]
        if not re.fullmatch(r"ZENPTT_DOMAIN=[a-zA-Z0-9.-]+", domain):
            raise ValueError("The first target environment line must contain ZENPTT_DOMAIN")
        domain = domain.split("=", 1)[1]
        ssh = args.ssh_target or "root@" + domain
        if not re.fullmatch(r"root@[a-zA-Z0-9][a-zA-Z0-9.-]*", ssh):
            raise ValueError("Use root@HOST for the Pageant SSH connection")
        if args.deploy and (not args.host_key or not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", args.host_key)):
            raise ValueError("Provide the trusted server fingerprint with --host-key")
        normalized = release.prepare_apk(settings, release_manifest)
        lifecycle = runpy.run_path(str(SCRIPTS / "test-run.py"))
        owner = directory / "buildkit/docker-ownership.json"
        owner.parent.mkdir()
        lifecycle["prepare_named"](owner, ROOT, "zenptt-cache-" + run_id, [])
        builder = lifecycle["start_cache"](owner, shared=True)
        status["buildkit_owner"] = owner.relative_to(directory).as_posix()
        cache_owner = owner
        os.environ["ZENPTT_RELEASE_CACHE_OWNER"] = str(owner)
        if os.environ.get("BUILDX_BUILDER") or builder != "desktop-linux":
            raise ValueError("Use the documented native desktop-linux release context")
        android = [part for name in ANDROID_ARGS for part in ("--" + name, settings[name])]
        local = directory / "local"
        release.powershell("local-battery", "test-local.ps1", "-All", "-RunDirectory", local,
                           "-RetainEvidence", *(("-CandidateRecord", candidate / "candidate.json")
                                                if args.candidate_record else ()), timeout=10800)
        local_result = BUILDS["read_record"](local / "result.json")
        build = local / "web-build"
        source_hash = local_result["source_sha256"]
        if local_result["status"] != "passed" or set(local_result["selection"]) != {
                "Server", "Headless", "Android", "Web", "Infrastructure", "Deployment"}:
            raise ValueError("The full local battery did not pass")
        BUILDS["verify_local"](ROOT, build, "web-build", source_hash)
        if args.candidate_record:
            print(f"build-candidate: reusing verified files in {candidate}", flush=True)
            pipeline["validate_candidate"](ROOT, candidate / "candidate.json")
        else:
            release.powershell("build-candidate", "build-hosting-package.ps1", "-ExistingAndroidApkManifest", normalized,
                               "-TargetEnv", target_env, "-WebBuildEvidence", build,
                               "-CandidateDirectory", candidate, timeout=900)
        release.powershell("exact-package", "test-linux-installer.ps1", "-BundleDirectory", candidate / "package",
                           "-EvidenceDirectory", directory / "exact-package", timeout=1500)
        release.timing(android, source_hash)
        release.step("verify-candidate", [sys.executable, SCRIPTS / "delivery-pipeline.py", "verify-candidate",
                                         "--root", ROOT, "--candidate", candidate / "candidate.json"], 180)
        lifecycle["seal_cache"](owner, ["zenptt-web-build:latest"] if "zenptt-web-build:latest" in
                                lifecycle["tagged_images"](ROOT) else [])
        cache_owner = None
        if args.deploy:
            configured = (candidate / "package/server.env").read_text(encoding="utf-8-sig").splitlines()[0]
            if configured != "ZENPTT_DOMAIN=" + domain:
                raise ValueError("Packaged domain changed after selecting the stand")
            if args.source_commit:
                CLOSURE["verify_committed_sources"](ROOT, BUILDS["read_record"](candidate / "candidate.json"), args.source_commit)
                args.upgrade_from_record.resolve(strict=True)
            release.deploy("https://" + domain, ssh, args.host_key, candidate)
        status["status"] = "deployed" if args.deploy else "local-passed"
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        status["error"] = str(error)
        print(f"{release.stage}: {error}", file=sys.stderr)
        if isinstance(error, subprocess.CalledProcessError) and error.output:
            print(error.output.strip(), file=sys.stderr)
        if release.log:
            print(f"See {release.log}", file=sys.stderr)
    finally:
        if cache_owner is not None:
            try:
                lifecycle["seal_cache"](cache_owner, ["zenptt-web-build:latest"] if "zenptt-web-build:latest" in
                                        lifecycle["tagged_images"](ROOT) else [])
            except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
                status["cache_collection_error"] = str(error)
        status.update(stage=release.stage, log=str(release.log) if release.log else None,
                      candidate=str(candidate), target=release.target, dispatch_attempted=release.remote_attempted)
        if release.host_observation is not None:
            status["host_installation"] = release.host_observation
        try:
            if registered and (not args.register_only or "error" in status):
                save(directory / "result.json", status)
                print(f"Result: {directory / 'result.json'}")
        finally:
            lock.close()
        if status["status"] == "deployed" and not args.source_commit:
            print(f"Run scripts/accept-installed-stand.py against {directory}, then close the verified release "
                  "with the reviewed delivery manifest (docs/TESTING.md#close-version-acceptance).")
    if status["status"] == "deployed" and args.source_commit:
        # ECHO binds its result to the immutable, completed installation receipt.
        output = RUNS.parent / "stand-probes" / run_id / "acceptance"
        return subprocess.run([sys.executable, "-B", SCRIPTS / "accept-installed-stand.py", "--run", directory,
                               "--source-commit", args.source_commit, "--host-key", args.host_key,
                               "--android-settings", settings_path,
                               *(["--initial-release"] if args.initial_release else
                                 ["--upgrade-from-record", args.upgrade_from_record]),
                               "--output", output], cwd=ROOT, timeout=1800).returncode
    return int(status["status"] == "failed")


if __name__ == "__main__":
    sys.exit(main())
