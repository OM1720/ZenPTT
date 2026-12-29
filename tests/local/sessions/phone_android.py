"""Exercise one preconfigured Android client through its own Wi-Fi and cellular routes."""

import argparse
import asyncio
from contextlib import suppress
import hashlib
import json
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time
from urllib.parse import urlsplit

from android_driver import adb_command
from android_followup import screen_status
from common import FRAME_DURATION_MS, packet, save
from full_meter import heartbeat
from meter import Endpoint

ROOT = Path(__file__).resolve().parents[3]
PHRASE = ROOT / "tests/local/fixtures/mobile-audio/1272-128104-0001-car.opk"
ROUTES = ["WIFI", "CELLULAR", "WIFI"]
PACKAGES = {"app.zenptt": "application", "app.zenptt.test": "instrumentation"}


def apk_pair(provenance):
    checks = runpy.run_path(str(ROOT / "scripts/build-inputs.py"))
    checks["verify_apks"](ROOT, provenance)
    artifacts = checks["read_record"](provenance)["artifacts"]
    return {package: artifacts[role] for package, role in PACKAGES.items()}


def require_usb(adb, serial):
    if subprocess.check_output([adb, "-d", "get-serialno"], text=True, timeout=6).strip() != serial:
        raise RuntimeError("Expected one authorized USB phone")


def installed_hash(adb, package):
    base = adb("shell", "pm", "path", package).removeprefix("package:")
    if not re.fullmatch(r"/data/app/[A-Za-z0-9_=+./~-]+/base\.apk", base):
        raise ValueError("Missing or unsupported installed APK: " + package)
    return adb("shell", "sha256sum", base).split()[0]


def prepare(args):
    def adb(*params):
        return adb_command(args.adb, args.serial, *params)
    if args.serial.startswith("emulator-"):
        if adb("emu", "avd", "name").splitlines()[0] != "zenptt-local-api37-qpr2":
            raise ValueError("Select the dedicated test emulator")
    else:
        require_usb(args.adb, args.serial)
    if int(adb("shell", "getprop", "ro.build.version.sdk")) < 37:
        raise ValueError("Android capture requires API 37 or later; USB Web capture can run independently")
    installed = set(adb("shell", "pm", "list", "packages", "app.zenptt").splitlines())
    pair = apk_pair(args.apk_provenance)
    pending = []
    for package, artifact in pair.items():
        path = ROOT / artifact["path"]
        if "package:" + package in installed:
            if installed_hash(adb, package) != artifact["sha256"]:
                raise ValueError("Existing package differs; keep it installed: " + package)
        else:
            pending.append((package, path))
    for package, path in pending:
        # Android must refuse a conflicting installation even after preflight.
        subprocess.run([args.adb, "-s", args.serial, "install", "-R", "-t", str(path)],
                       check=True, timeout=90)
    if any(installed_hash(adb, package) != item["sha256"] for package, item in pair.items()):
        raise ValueError("Installed APK verification failed")
    print("Verified the installed application and observer")


def phrase_frames(path):
    raw = path.read_bytes()
    packets = []
    at = 0
    while at < len(raw):
        size = int.from_bytes(raw[at:at + 2], "little")
        at += 2
        if not 1 <= size <= 1275 or at + size > len(raw):
            raise ValueError("Invalid length-prefixed Opus")
        packets.append(raw[at:at + size])
        at += size
    if len(packets) != 250:
        raise ValueError("Expected a five-second phrase")
    return packets


def active_route(adb):
    dump = adb("shell", "dumpsys", "connectivity")
    active = re.search(r"Active default network: (\d+)", dump)
    if active:
        agent = re.search(r"NetworkAgentInfo\{network\{" + active[1] + r"\}[^\n]*?ni\{([^ ]+)", dump)
        if agent:
            if agent[1] == "WIFI":
                return "WIFI"
            if agent[1].startswith("MOBILE"):
                return "CELLULAR"
        older = re.search(r"NetworkAgentInfo\s*\[(WIFI|MOBILE)[^\]\n]*?\s-\s" + active[1] + r"\]", dump)
        if older:
            return "WIFI" if older[1] == "WIFI" else "CELLULAR"
    return "OTHER"


async def wait_until(predicate, seconds, error):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if await asyncio.to_thread(predicate):
            return
        await asyncio.sleep(.2)
    raise TimeoutError(error)


async def speak(endpoint, packets, request, observe):
    await endpoint.sample()
    await endpoint.send(dict(type="ptt_request", request_seq=request, clock_sample=endpoint.clock_sample))
    grant = await endpoint.wait("ptt_granted")
    burst = grant["burst_id"]
    start = time.perf_counter()
    for index, data in enumerate(packets):
        deadline = start + (index + 1) * FRAME_DURATION_MS / 1000
        while (remaining := deadline - time.perf_counter()) > 0:
            await asyncio.sleep(remaining)
        stamp = endpoint.clock_ns() // 1_000_000 + grant["clock_offset_ms"]
        await endpoint.send(packet(burst, index, stamp, data))
        if index == len(packets) // 2:
            observation = asyncio.get_running_loop().run_in_executor(None, observe)
    observed_during_speech = observation.done()
    state = await observation
    if not observed_during_speech or not all(state.values()):
        raise ValueError(f"Phone state was not confirmed during the phrase: {state}")
    await endpoint.send(dict(type="burst_end", burst_id=burst, final_next_sequence=len(packets)))
    end = await endpoint.wait("ptt_ended")
    if (end.get("burst_id"), end.get("state"), end.get("result"), end.get("final_next_sequence")) != (
            burst, "sealed", "complete", len(packets)):
        raise ValueError("Source did not seal the complete phrase")
    return burst, state


def replay_schedule(fixture, digest, payload_hash):
    stages = fixture["stages"]
    content = {k: v for k, v in fixture.items() if k != "sha256"}
    if (hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest() != fixture.get("sha256") or
            fixture.get("schema") != 1 or fixture.get("scope") not in ("emulator", "usb-phone") or
            fixture.get("phrase_sha256") != digest or fixture.get("consumed_sha256") != payload_hash or
            [s.get("route") for s in stages] != ROUTES or not fixture.get("snapshots") or
            any(type(s.get("at_ms")) is not int or s["frames"] != 250 or
                not all(s.get(flag) is True for flag in ("asleep", "keyguard", "foreground")) or
                type(s.get("speak_ms")) is not int or s["speak_ms"] < s["at_ms"] for s in stages)):
        raise ValueError("Invalid Android fixture or different phrase")
    times = [s["at_ms"] for s in stages]
    if times[0] != 0 or not 0 < times[1] < times[2] < 145000:
        raise ValueError("Invalid handover schedule")
    return stages


async def run(args):
    if not re.fullmatch(r"FIELD\.[A-Z0-9]{4,12}", args.room):
        raise ValueError("Use an exclusive FIELD test channel")
    emulator = args.serial.startswith("emulator-")
    host = urlsplit(args.url)
    if host.path != "/ws" or (not emulator and host.scheme != "wss"):
        raise ValueError("A phone requires the approved wss:// endpoint")
    if args.replay and (not emulator or host.hostname not in ("127.0.0.1", "localhost")):
        raise ValueError("Offline replay requires an emulator and a loopback meter")
    packets = phrase_frames(args.phrase)
    digest = hashlib.sha256(args.phrase.read_bytes()).hexdigest()
    payload_hash = hashlib.sha256("".join(hashlib.sha256(p).hexdigest() for p in packets).encode()).hexdigest()
    original = json.loads(args.replay.read_bytes()) if args.replay else None
    schedule = replay_schedule(original, digest, payload_hash) if args.replay else None
    def adb(*params):
        return adb_command(args.adb, args.serial, *params)
    if adb("get-state") != "device" or active_route(adb) != "WIFI":
        raise RuntimeError("Select one authorized device with Wi-Fi as the default route")
    if not emulator:
        require_usb(args.adb, args.serial)
    if adb("reverse", "--list").strip():
        raise RuntimeError("Existing ADB reverse route; use a direct network path")
    if args.replay:
        if adb("shell", "getprop", "ro.kernel.qemu") != "1":
            raise ValueError("Expected Android Emulator")
        adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
        adb("shell", "wm", "dismiss-keyguard")
    initial = screen_status(adb, locked_display_off=True)
    if initial["asleep"] or initial["keyguard"]:
        raise RuntimeError("Start with the phone awake and unlocked")
    pair = apk_pair(args.apk_provenance)
    identity = {package: installed_hash(adb, package) for package in pair}
    if identity != {package: item["sha256"] for package, item in pair.items()}:
        raise ValueError("Installed APKs differ from the selected build provenance")
    folder = args.output
    folder.mkdir(parents=True)
    endpoint = Endpoint(folder, "meter", clock_ns=time.perf_counter_ns)
    proc = None
    keepalive = None
    changed_wifi = slept = False
    output = folder / "observer.log"
    def marker(name):
        def present():
            contents = output.read_text(errors="replace")
            if re.search(r"^INSTRUMENTATION_STATUS: phone=" + name + "$", contents, re.M):
                return True
            if proc.poll() is not None:
                raise RuntimeError("Observer stopped; see " + str(output))
            return False
        return present
    try:
        await endpoint.open(args.url, args.room)
        resume_ms = endpoint.snapshot["audio_policy"]["resume_window_ms"]
        if original and original["resume_window_ms"] != resume_ms:
            raise ValueError("Configure the local server with the recorded RESUME_WINDOW_MS before replay")
        await endpoint.sample()
        keepalive = asyncio.create_task(heartbeat(endpoint))
        with output.open("xb") as logfile:
            proc = subprocess.Popen([args.adb, "-s", args.serial, "shell", "am", "instrument", "-w", "-r",
                "-e", "class", "app.zenptt.DiagnosticsSnapshotTest#controlNativeClient",
                "-e", "phoneChannel", args.room, "app.zenptt.test/androidx.test.runner.AndroidJUnitRunner"],
                stdout=logfile, stderr=subprocess.STDOUT)
            await wait_until(marker("ready"), 35, "Observer did not join the configured channel")
            slept = True
            await asyncio.to_thread(adb, "shell", "input", "keyevent", "KEYCODE_SLEEP")
            await wait_until(lambda: screen_status(adb, locked_display_off=True)["asleep"], 5, "Screen stayed awake")
            started = time.monotonic()
            stages, ids = [], []
            for i, route in enumerate(ROUTES):
                if schedule:
                    await asyncio.sleep(max(0, started + schedule[i]["at_ms"] / 1000 - time.monotonic()))
                at_ms = round((time.monotonic() - started) * 1000) if i else 0
                if i:
                    changed_wifi = True
                    await asyncio.to_thread(adb, "shell", "svc", "wifi", "disable" if i == 1 else "enable")
                    if i == 2:
                        await wait_until(lambda: "Wifi is enabled" in adb("shell", "cmd", "wifi", "status"), 12, "Wi-Fi stayed off")
                        await asyncio.to_thread(adb, "shell", "cmd", "wifi", "start-scan")
                await wait_until(lambda: active_route(adb) == route, 70, "Missing default route " + route)
                # A probe follows handover after the observer's service has time to rejoin.
                await asyncio.sleep(args.settle if i else resume_ms / 1000)
                if schedule:
                    await asyncio.sleep(max(0, started + schedule[i]["speak_ms"] / 1000 - time.monotonic()))
                speak_ms = round((time.monotonic() - started) * 1000)
                burst, during = await speak(endpoint, packets, i + 1, lambda: screen_status(adb, locked_display_off=True))
                ids.append(burst)
                await wait_until(marker("consumed" + str(i + 1)), 16, "Phone did not consume complete phrase")
                state = await asyncio.to_thread(screen_status, adb, locked_display_off=True)
                # Android stops the instrumented process after its third consumption marker.
                # The service must be foreground during every phrase and between phrases.
                if (await asyncio.to_thread(active_route, adb) != route or not state["asleep"] or
                        not state["keyguard"] or (i < len(ROUTES) - 1 and not state["foreground"])):
                    raise ValueError(f"Unexpected route, lock or foreground state after {route} phrase: {state}")
                stages.append(dict(route=route, at_ms=at_ms, speak_ms=speak_ms, frames=len(packets), **during))
                save(folder / f"stage-{i + 1}.json", dict(**stages[-1], after_consumption=state))
            await asyncio.to_thread(proc.wait, 20)
        log = output.read_text(errors="replace")
        found = re.search(r"^INSTRUMENTATION_STATUS: phoneResult=(.+)$", log, re.M)
        if proc.returncode or not found or "OK (1 test)" not in log:
            raise ValueError("Instrumentation did not complete")
        observed = json.loads(found[1])
        # Playback keys are scoped to the channel incarnation independently observed by the meter.
        incarnation = endpoint.snapshot["channel_incarnation_id"]
        if observed["bursts"] != [dict(burst=f"{incarnation}/{b}", digest=payload_hash) for b in ids]:
            raise ValueError("Consumed burst identities, packet contents or order differ")
        fixture = dict(schema=1, scope="emulator" if emulator else "usb-phone",
                       android=await asyncio.to_thread(adb, "shell", "getprop", "ro.build.fingerprint"), apks=identity,
                       phrase_sha256=digest, consumed_sha256=payload_hash, resume_window_ms=resume_ms,
                       stages=stages, snapshots=observed["snapshots"])
        fixture["sha256"] = hashlib.sha256(json.dumps(fixture, sort_keys=True).encode()).hexdigest()
        replay_schedule(fixture, digest, payload_hash)
        # Fresh sockets can resume the same membership. Compare changes of member, not socket counts.
        if original:
            def memberships(saved):
                sequence = [s["member"] for s in saved["snapshots"]]
                return [member for i, member in enumerate(sequence) if i == 0 or member != sequence[i - 1]]
            if memberships(fixture) != memberships(original):
                raise ValueError("Observed membership continuity differs from the recorded handover")
    except BaseException as error:
        save(folder / "failure.json", dict(error=type(error).__name__, message=str(error)))
        raise
    finally:
        try:
            if keepalive:
                keepalive.cancel()
                with suppress(asyncio.CancelledError):
                    await keepalive
        finally:
            try:
                if slept:
                    adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
                if changed_wifi:
                    adb("shell", "svc", "wifi", "enable")
                    await wait_until(lambda: active_route(adb) == "WIFI", 30, "Restore Wi-Fi manually")
            finally:
                try:
                    if proc is not None and proc.poll() is None:
                        await asyncio.to_thread(proc.wait, 190)
                finally:
                    await endpoint.close()
    save(folder / "fixture.json", fixture)


if __name__ == "__main__":
    if sys.argv[1:2] == ["prepare"]:
        setup = argparse.ArgumentParser(description="Install missing APKs from the verified build, keeping existing packages and data")
        setup.add_argument("--adb", required=True)
        setup.add_argument("--serial", required=True)
        setup.add_argument("--apk-provenance", type=Path, required=True)
        prepare(setup.parse_args(sys.argv[2:]))
        raise SystemExit(0)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--adb", required=True)
    cli.add_argument("--serial", required=True)
    cli.add_argument("--url", required=True)
    cli.add_argument("--room", required=True)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--apk-provenance", type=Path, required=True)
    cli.add_argument("--phrase", type=Path, default=PHRASE)
    cli.add_argument("--replay", type=Path)
    cli.add_argument("--settle", type=int, choices=range(2, 16), default=5)
    asyncio.run(run(cli.parse_args()))
