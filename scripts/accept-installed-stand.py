"""Verify an installed release against its Git tree, then exercise the public Android and ECHO paths."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from urllib.parse import urlsplit


SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
CLOSURE = runpy.run_path(str(SCRIPTS / "close-acceptance.py"))
PIPELINE = runpy.run_path(str(SCRIPTS / "delivery-pipeline.py"))
read = CLOSURE["RECORDS"]["read_record"]
digest = CLOSURE["RECORDS"]["digest"]


def save(path, data):
    with path.open("x", encoding="utf-8") as file:
        json.dump(data, file, indent=2)
        file.write("\n")


def run(command, log, timeout):
    print(log.stem, flush=True)
    with log.open("xb") as file:
        subprocess.run(command, cwd=ROOT, timeout=timeout, check=True, stdout=file, stderr=subprocess.STDOUT)


def installed_identity(ssh, key):
    CLOSURE["check_stand_access"](ssh, key)
    command = ["plink", "-batch", "-agent", "-hostkey", key, "-ssh", ssh, "python3 -B - --verify-installed"]
    result = subprocess.run(command, input=(SCRIPTS / "install-stand-delivery.py").read_bytes(),
                            capture_output=True, timeout=180)
    if result.returncode:
        raise ValueError("Stand inspection failed: " + result.stderr.decode(errors="replace")[-1200:])
    return json.loads(result.stdout)


def diagnostic_upload(ssh, key, window, version, host):
    # Filter inside the stand. Unrelated requests and report contents stay there.
    CLOSURE["check_stand_access"](ssh, key)
    since, drained, until = [datetime.fromisoformat(window[name]).timestamp()
                             for name in ("enabled_utc", "drained_utc", "disabled_utc")]
    if not (since <= drained <= until and 0 < until - since < 180):
        raise ValueError("Incomplete Android diagnostic observation")
    command = ["plink", "-batch", "-agent", "-hostkey", key, "-ssh", ssh,
               f"python3 -B - {since:.6f} {until:.6f}"]
    script = """import json, subprocess, sys
from pathlib import Path
start, end = map(float, sys.argv[1:])
def docker(*args):
    return subprocess.check_output(['docker', *args], stderr=subprocess.STDOUT, timeout=20).decode()
caddy, = docker('ps', '-q', '--filter', 'label=com.docker.compose.project=zenptt',
                '--filter', 'label=com.docker.compose.service=caddy').split()
logs = docker('logs', '--since', str(start), '--until', str(end), caddy)
uploads = []
for line in logs.splitlines():
    if not line.startswith('{'): continue
    entry = json.loads(line)
    req = entry.get('request', {})
    if (req.get('method') == 'POST' and req.get('uri') == '/diagnostics' and entry.get('status') == 201
            and any(s.startswith('okhttp/') for s in req.get('headers', {}).get('User-Agent', []))):
        uploads.append({'host': req['host'], 'ts': entry['ts'], 'status': entry['status']})
directory = Path(docker('volume', 'inspect', '-f', '{{.Mountpoint}}', 'zenptt_diagnostics-data').strip())
sessions = []
for path in directory.glob('*.json'):
    if not start <= path.stat().st_mtime <= end: continue
    stored = json.loads(path.read_bytes())
    report = stored['report']
    if (report.get('platform') == 'android' and report.get('schemaVersion') == 2 and
            start <= stored['received_at_ms']/1000 <= end and
            any(e.get('event') == 'session_started' for e in report['events'])):
        sessions.append({k:report[k] for k in ('appVersion','sessionId','batchId')})
print(json.dumps({'uploads':uploads, 'sessions':sessions}))
"""
    raw = subprocess.run(command, input=script.encode(), timeout=60, capture_output=True)
    if raw.returncode:
        raise ValueError("Could not read diagnostic evidence: " + raw.stderr.decode(errors="replace")[-1000:])
    data = json.loads(raw.stdout)
    sessions = [s for s in data["sessions"] if s["appVersion"] == version]
    uploads = [u for u in data["uploads"] if urlsplit("//" + u["host"]).hostname == host]
    if len(sessions) != 1 or not uploads:
        raise ValueError(f"Expected one new Android session and a successful POST, got {len(sessions)}/{len(uploads)}")
    return dict(session=sessions[0], uploads=uploads)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True, type=Path, help="Official deployed release directory")
    parser.add_argument("--source-commit", required=True, help="Full Git ID of the frozen release")
    parser.add_argument("--host-key", required=True, help="Trusted PuTTY SHA256 fingerprint")
    parser.add_argument("--android-settings", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--upgrade-from-record", type=Path)
    mode.add_argument("--initial-release", action="store_true")
    parser.add_argument("--output", required=True, type=Path, help="Fresh evidence directory")
    args = parser.parse_args()
    run_dir, out = args.run.resolve(), args.output.resolve()
    artifacts = ROOT / "acceptance/artifacts"
    if run_dir.parent != artifacts / "releases" or not CLOSURE["RUN_ID"].fullmatch(run_dir.name):
        parser.error("Expected an official release run")
    if not run_dir.exists():
        run_dir = (artifacts / "accepted-versions/evidence" / run_dir.name / "releases" / run_dir.name).resolve(strict=True)
    if not out.is_relative_to(ROOT / "acceptance/artifacts/stand-probes" / run_dir.name):
        parser.error("Use a fresh output directory under stand-probes/<deployed-run-id>")
    out.mkdir(parents=True, exist_ok=False)
    report = dict(status="failed", run_id=run_dir.name, source_commit=args.source_commit,
                  started_at=datetime.now(timezone.utc).isoformat())
    try:
        deployed = read(run_dir / "result.json")
        installed = read(run_dir / "installed.json")
        baseline_args = []
        if args.upgrade_from_record:
            baseline_path = args.upgrade_from_record.resolve(strict=True)
            baseline = read(baseline_path)
            if (baseline_path.parent != ROOT / "acceptance/artifacts/accepted-versions"
                    or baseline["deployed"] is not True or baseline["cleanup"]["status"] != "complete"
                    or baseline["target"] != read(run_dir / "https-target.json")["base_url"].removeprefix("https://")):
                raise ValueError("Expected an accepted Android release for this target")
            baseline_args = ["-UpgradeFromRecord", baseline_path]
        else:
            baseline_args = ["-InitialRelease"]
        report["android_mode"] = "install-and-voice" if args.initial_release else "upgrade-and-voice"
        candidate, package = CLOSURE["delivery_candidate"](ROOT, Path(deployed["candidate"]).name, PIPELINE)
        CLOSURE["verify_committed_sources"](ROOT, candidate, args.source_commit)
        folder = ROOT / package["directory"]
        record = folder.parent / "candidate.json"
        origin = read(run_dir / "https-target.json")["base_url"]
        host = urlsplit(origin).hostname
        ssh = deployed["target"]["ssh"]
        if (deployed["status"] != "deployed" or installed["status"] != "passed"
                or installed["files"] != package["files"] or installed["release"] != candidate["release"]
                or origin != deployed["target"]["base_url"]
                or (folder / "server.env").read_text(encoding="utf-8-sig").splitlines()[0] != "ZENPTT_DOMAIN=" + host):
            raise ValueError("Frozen candidate, deployment or target differs")
        report.update(candidate_sha256=digest(record), endpoint=origin, files=package["files"],
                      official_result_sha256=digest(run_dir / "result.json"))
        report["automation_head"] = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, timeout=15, text=True).strip()
        report["automation_worktree_clean"] = not subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=ROOT, timeout=30)
        report["stage"] = "installed-runtime"
        observed = installed_identity(ssh, args.host_key)
        if observed != {"files": package["files"], "release": candidate["release"]}:
            raise ValueError("Live stand differs from the release")
        save(out / "installed.json", observed)
        report["stage"] = "public-endpoints"
        run([sys.executable, "-B", SCRIPTS / "deployment-probes.py", "--profile", run_dir / "https-target.json",
             "--package", folder, "--output", out / "endpoints.json"], out / "public-endpoints.log", 300)
        report["stage"] = "echo"
        run([sys.executable, "-B", SCRIPTS / "stand-echo.py", run_dir, out / "echo"], out / "echo.log", 180)
        report["stage"] = "android"
        run([shutil.which("pwsh") or "pwsh", "-NoProfile", "-File", SCRIPTS / "test-android-release-mic.ps1",
             "-CandidateRecord", record, "-AndroidSettings", args.android_settings.resolve(strict=True),
             *baseline_args,
             "-OutputDirectory", out / "android"], out / "android.log", 1200)
        android = read(out / "android/result.json")
        probe = out / "android/probe/result.json"
        if (android["status"] != "passed" or android["cleaned"] is not True or android["mode"] != report["android_mode"]
                or android["candidate_sha256"] != digest(record) or android["probe_sha256"] != digest(probe)):
            raise ValueError("Incomplete Android acceptance or candidate mismatch")
        report["stage"] = "diagnostics"
        version = candidate["release"]
        diag = diagnostic_upload(ssh, args.host_key, read(probe)["diagnostics"],
                                 f"{version['version_name']}+{version['version_code']}", host)
        save(out / "diagnostics.json", diag)
        report["evidence"] = {name: digest(out / name) for name in (
            "installed.json", "endpoints.json", "echo/result.json", "echo/verification.json",
            "android/result.json", "android/probe/result.json", "diagnostics.json")}
        report.update(status="passed", stage="complete")
    except Exception as error:
        report["error"] = str(error)
        raise
    finally:
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        save(out / "result.json", report)


if __name__ == "__main__":
    main()
