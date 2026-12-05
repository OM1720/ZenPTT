"""Drive the installed Android acceptance adapter against the local full-profile worker."""

import asyncio
import base64
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

from common import Capture, FRAME, FREQUENCIES, save

NATIVE_ORIGINALS = ("CODEC", "RESET", "LOSS", "TAIL", "CREDIT", "RECONNECT", "TRACE", "PERMISSION")
PERMISSION_CASE = "app.zenptt.MicrophonePermissionFlowTest::microphoneDenialNeedsANewPressAfterPermissionGrant"


def adb_command(adb, serial, *args):
    return subprocess.check_output([str(adb), "-s", serial, *args], text=True, timeout=20).strip()


def preserve_codec_originals(run, adb, serial, job, phase):
    native = "files/native-observations"
    as_app = ("shell", "run-as", "app.zenptt")
    adb_command(adb, serial, *as_app, "mkdir", "-p", native)
    existing = set(adb_command(adb, serial, *as_app, "ls", "-1", native).splitlines())
    files = [label + ".json" for label in NATIVE_ORIGINALS if label + ".json" in existing]
    if not files:
        return
    guest = f"{native}/local-{job}-{phase}"
    originals = run / ("android-codec-" + phase)
    originals.mkdir()
    adb_command(adb, serial, *as_app, "mkdir", guest)
    for name in files:
        path = f"{native}/{name}"
        target = f"{guest}/{name}"
        raw = subprocess.check_output([adb, "-s", serial, "exec-out", "run-as", "app.zenptt",
                                       "cat", path], timeout=20)
        expected = adb_command(adb, serial, *as_app, "sha256sum", path).split()[0]
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError("Android codec original changed during collection: " + name)
        with (originals / name).open("xb") as output:
            output.write(raw)
        adb_command(adb, serial, *as_app, "mv", path, target)
        if adb_command(adb, serial, *as_app, "sha256sum", target).split()[0] != expected:
            raise ValueError("Android codec original changed during archival: " + name)


def environment(adb, serial, registration_path, provenance, test_api):
    sdk_full = adb_command(adb, serial, "shell", "getprop", "ro.build.version.sdk_full")
    if sdk_full != test_api:
        raise ValueError(f"Android test API {test_api} required, SDK_FULL is {sdk_full!r}")
    registration = dict(line.split("=", 1) for line in Path(registration_path).read_text().splitlines() if "=" in line)
    if "emulator-" + registration["port.serial"] != serial:
        raise ValueError("Android serial differs from emulator registration")
    installed = {}
    for kind, package in (("application", "app.zenptt"), ("instrumentation", "app.zenptt.test")):
        path = adb_command(adb, serial, "shell", "pm", "path", package).removeprefix("package:")
        digest = adb_command(adb, serial, "shell", "sha256sum", path).split()[0]
        if digest != provenance["artifacts"][kind]["sha256"]:
            raise ValueError("Installed Android APK differs: " + kind)
        installed[kind] = digest
    avd = Path(registration["avd.dir"])
    emulator = Path(registration["launcher.dir"]) / "emulator.exe"
    return dict(installed=installed, avd=registration["avd.name"], sdk_full=sdk_full,
                fingerprint=adb_command(adb, serial, "shell", "getprop", "ro.build.fingerprint"),
                emulator_version=registration["emulator.version"],
                emulator_sha256=hashlib.sha256(emulator.read_bytes()).hexdigest(),
                avd_config_sha256=hashlib.sha256((avd / "config.ini").read_bytes()).hexdigest())


async def wait_file(path, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return path.read_bytes()
        except (FileNotFoundError, PermissionError):
            await asyncio.sleep(.02)
    raise TimeoutError("File did not become readable: " + path.name)


def wire_journal(folder, native):
    with_capture = Capture(folder / "reference.jsonl")
    try:
        for event in native["wire"]["events"]:
            kind = event["event"]
            if kind not in ("send_text", "send_binary", "receive_text", "receive_binary"):
                continue
            raw = base64.b64decode(event["base64"], validate=True)
            binary = kind.endswith("binary")
            with_capture.add("send_enter" if kind.startswith("send") else "receive", binary=binary,
                             data=event["base64"] if binary else raw.decode(), transport=event["socket"],
                             observed_ns=event["entered_elapsed_ns"])
    finally:
        with_capture.close()


def latest_snapshot(wire):
    for event in reversed(wire["events"]):
        if event["event"] == "receive_text":
            message = json.loads(base64.b64decode(event["base64"]))
            if message["type"] == "snapshot":
                return message
    raise ValueError("Missing Android membership snapshot")


async def session(run, config, key, peer_type):
    folder = run / "originals" / key.replace(":", "-")
    assignment = json.loads(await wait_file(folder / "assignment.json"))
    settings = config["android"]
    adb, serial = settings["adb"], settings["serial"]
    job = assignment["channel"].removeprefix("ACCEPT.").lower()
    args = [adb, "-s", serial, "shell", "am", "instrument", "-w", "-r", "-e", "class",
            "app.zenptt.DiagnosticsSnapshotTest#controlNativeClient", "-e", "acceptanceJob", job,
            "-e", "acceptanceChannel", assignment["channel"], "-e", "acceptanceBuild", config["build"].split(":")[1],
            "-e", "acceptanceProfile", "functional", "-e", "serverAddress", assignment["url"]]
    receiving = assignment["role"] == "receive"
    followup = config.get("android_followup", "")
    observe_output = receiving or bool(config.get("android_timing") or followup)
    if observe_output:
        args += ["-e", "acceptanceOutput", "continuous-silence"]
    if followup == "queued":
        args += ["-e", "acceptanceCues", "true"]
    args += ["app.zenptt.test/androidx.test.runner.AndroidJUnitRunner"]
    writer = forward = None
    with (folder / "instrumentation.log").open("xb") as log, (folder / "audio.log").open("xb") as audio_log:
        native_process = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT)
        audio_process = None
        try:
            deadline = time.monotonic() + 25
            while "@zenptt-acceptance-" + job not in adb_command(adb, serial, "shell", "cat", "/proc/net/unix"):
                if native_process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("Android controller did not become ready")
                await asyncio.sleep(.15)
            forward = adb_command(adb, serial, "forward", "tcp:0", "localabstract:zenptt-acceptance-" + job)
            reader, writer = await asyncio.open_connection("127.0.0.1", int(forward), limit=8*1024*1024)
            peer = peer_type(job, reader, writer)
            await peer.command("enable", enabled=True)
            initial = await peer.command("pcm")
            snapshot = latest_snapshot(initial["wire"])
            if snapshot["channel"] != assignment["channel"]:
                raise ValueError("Android joined another channel")
            await peer.command("prepare", variant=0, sleepBeforePress=config.get("android_timing") == "calibrate")
            if config.get("android_timing"):
                from android_timing import observe_clock

                save(folder / "android-clock-controls.json", await observe_clock(peer))
            if followup.startswith("sleep-") or followup == "locked":
                from android_followup import preflight

                await preflight(folder, followup, peer, snapshot, lambda *args: adb_command(adb, serial, *args))
            if assignment['case'] == 'backlog':
                await peer.command('playback-hold', action='arm')
            if observe_output and (await peer.command("state")).get("outputGuardPlaying") is not True:
                raise ValueError("Digital silence track was not active before acquisition")
            audio_process = subprocess.Popen([settings["grpc_python"], str(run / "android_audio.py"), str(folder),
                                              str(run / "local-job.json")], stdout=audio_log, stderr=subprocess.STDOUT)
            await wait_file(folder / "audio-ready.json", 20)
            if observe_output:
                # The silence track should reach the recorder before the peer sends speech.
                pcm_output = folder / "android-output.s16le"
                deadline = time.monotonic() + 10
                while not pcm_output.is_file() or pcm_output.stat().st_size == 0:
                    if audio_process.poll() is not None:
                        raise ValueError("Emulator audio reader stopped before receiving PCM")
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Emulator audio reader did not observe the silence track")
                    await asyncio.sleep(.02)
            save(folder / "peer-ready.json", dict(role=assignment["role"], url=assignment["url"],
                 channel=snapshot["channel"], incarnation=snapshot["channel_incarnation_id"],
                 build=config["build"], device=config["device"]))
            await wait_file(folder / "go.json", 10)
            if followup == "queued":
                from android_followup import queued_attempts

                await queued_attempts(folder, peer)
                await peer.command("prepare", variant=0)
            if assignment['case'] == 'backlog':
                deadline = time.monotonic() + 2
                while True:
                    wire = await peer.command('wire')
                    messages = [(e, json.loads(base64.b64decode(e['base64']))) for e in wire['events']
                                if e['event'] in ('receive_text', 'send_text')]
                    sealed = [e['ordinal'] for e, m in messages if e['event'] == 'receive_text' and m['type'] == 'burst_sealed']
                    held = await peer.command('playback-hold', action='status')
                    # A callback's completion timestamps are mutable until its delegate returns.
                    settled = all(e.get('delegate_outcome') != 'pending' for e in wire['events'])
                    if (settled and sealed and held['entered'] and any(
                            e['ordinal'] > max(sealed) and m['type'] == 'pong'
                            for e, m in messages if e['event'] == 'receive_text')):
                        break
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Held Android FIFO did not reach a post-seal heartbeat')
                    await asyncio.sleep(.02)
                evidence = dict(wire=wire, hold=held, state=await peer.command('state'),
                                capture=await peer.command('capture-status'))
                evidence['release'] = await peer.command('playback-hold', action='release')
                save(folder / 'android-backlog.json', evidence)
            prior_bursts = []
            if assignment["role"] == "send":
                for index in range(assignment['bursts']):
                    if index:
                        # Sleep/wake keeps the membership. The disconnect case
                        # waits for the fresh membership created after resume rejection.
                        while True:
                            current = latest_snapshot(await peer.command('wire'))
                            state = await peer.command('state')
                            same_member = current['member_id'] == snapshot['member_id']
                            expected_member = same_member if followup == "sleep-send" else not same_member
                            if (expected_member
                                    and current['channel_incarnation_id'] == snapshot['channel_incarnation_id']
                                    and state['status'] == 'Ready' and state['queuedFrames'] == 0):
                                break
                            if (folder / 'stop.json').exists():
                                raise TimeoutError('Expected ready Android membership did not arrive')
                            await asyncio.sleep(.05)
                        prior_bursts.append(await peer.command('pcm'))
                        await peer.command('prepare', variant=0)
                    await peer.command("press")
                    deadline = time.monotonic() + 5
                    while not (await peer.command("state"))["captureTailReady"]:
                        if time.monotonic() >= deadline:
                            raise RuntimeError("Android source did not reach its final frame")
                        await asyncio.sleep(.01)
                    await peer.command("release")
                    if followup == "sleep-send" and index == 0:
                        await asyncio.sleep(.4)  # Separate the two grant signals in the independent recording.
            save(folder / 'android-prior-bursts.json', prior_bursts)
            if receiving:
                await wait_file(folder / "meter-source-done.json", 15)
            deadline = time.monotonic() + 20
            while True:
                state = await peer.command("state")
                drained = (state["status"] == "Ready" and not state["capturing"]
                           and not state["trackActive"] and state["queuedFrames"] == 0)
                received = (state["observer"]["pcmBytes"] >= assignment["bursts"] * len(FREQUENCIES) * FRAME * 2
                            and state["completedChannelFreeCues"] > 0)
                if drained and (not receiving or received):
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError("Android did not report the drained observation boundary")
                await asyncio.sleep(.02)
            wire = await peer.command("wire")
            terminals = [json.loads(base64.b64decode(e["base64"])) for e in wire["events"]
                         if e["event"] == "receive_text"]
            final = next(m["burst_id"] for m in reversed(terminals)
                         if (m["type"] == "burst_sealed" if receiving else
                             m["type"] == "ptt_ended" and m["state"] == "sealed"))
            save(folder / "client-done.json", dict(burst_id=final))
            await wait_file(folder / "stop.json", 15)
            state = await peer.command("state")
            if followup == "locked":
                from android_followup import screen_status

                save(folder / "android-screen-after.json",
                     screen_status(lambda *args: adb_command(adb, serial, *args)))
            if receiving and state.get("outputGuardPlaying") is not True:
                raise ValueError("Digital silence track stopped during acquisition")
            native = await peer.command("pcm")
            if native["timestamps"] or native["state"]["firstDecodedNs"] is not None or "timestampMethod" in native:
                raise ValueError("Functional Android observer sampled the presentation clock")
            if followup == "queued":
                save(folder / "android-cue-timing.json", await peer.command("cue-timing"))
            diagnostics = await peer.command("snapshot")
            save(folder / "android-diagnostics.json", diagnostics)
            save(folder / "android-native.json", native)
            save(folder / "android-state.json", state)
            wire_journal(folder, native)
            raw = base64.b64decode(native["pcmS16le48k"], validate=True)
            (folder / "client-output.s16le").write_bytes(raw)
            save(folder / "client-output.json", dict(format="s16le/48000/mono", tap="software-consumption",
                 sha256=hashlib.sha256(raw).hexdigest(), samples=len(raw)//2, closed=True, lost=0))
            events = Capture(folder / "client-events.jsonl")
            if assignment["role"] == "send":
                from android_review import completions
                for completion in completions(diagnostics):
                    events.add("source_result", result=completion)
            events.close()
            await peer.command("enable", enabled=False)
            # Seal the complete recording while the zero-only track still owns
            # the mixer. Native disconnect and cleanup have a separate verdict.
            # The guest can finish its tracks while the public mixer still has their tail.
            # Record one complete voice-and-cue sequence past the native completion.
            postroll = 0
            if receiving:
                from android_review import channel_free
                postroll = len(raw) // 2 + state["completedChannelFreeCues"] * len(channel_free())
            save(folder / "audio-stop.json", dict(stop=True, postroll_samples=postroll))
            if await asyncio.to_thread(audio_process.wait, 10):
                raise ValueError("Independent emulator capture failed")
            await peer.command("stop")
            # Allow the native cleanup and instrumentation result to finish after its stop acknowledgement.
            code = await asyncio.to_thread(native_process.wait, 30)
            if code or "OK (1 test)" not in (folder / "instrumentation.log").read_text():
                raise ValueError("Android instrumentation or cleanup failed")
        except Exception as error:
            save(folder / "browser-failure.json", dict(error=str(error)))
            raise
        finally:
            if writer:
                writer.close()
                await writer.wait_closed()
            if forward:
                adb_command(adb, serial, "forward", "--remove", "tcp:" + forward)
            if not (folder / "audio-stop.json").exists():
                save(folder / "audio-stop.json", dict(stop=True))
            for process in (native_process, audio_process):
                if process is not None and process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
    save(folder / "browser-finished.json", dict(ok=True))


async def main(run, proxy_port, timeout=None):
    config = json.loads((run / "local-job.json").read_bytes())
    settings = config["android"]
    from acceptance_controller import JsonPeer

    adb, serial = settings["adb"], settings["serial"]
    adb_command(adb, serial, "reverse", "--no-rebind", "tcp:18080", "tcp:" + proxy_port)
    try:
        async def observe_sessions():
            for key in config["sessions"]:
                await session(run, config, key, JsonPeer)

        await asyncio.wait_for(observe_sessions(), timeout)
        await wait_file(run / "android-functional-ready")
        try:
            if not config.get("android_timing") and not config.get("android_followup"):
                run_functional_instrumentation(run, config, adb, serial)
        finally:
            (run / "android-functional-complete").touch(exist_ok=False)
        after = environment(adb, serial, settings["registration"], dict(artifacts=config["android_apks"]),
                            config["android_environment"]["sdk_full"])
        if after != config["android_environment"]:
            raise ValueError("Installed Android environment changed during observation")
        save(run / "android-after.json", after)
    finally:
        adb_command(adb, serial, "reverse", "--remove", "tcp:18080")


def run_functional_instrumentation(run, config, adb, serial):
    preserve_codec_originals(run, adb, serial, config["id"], "before")
    try:
        selected = config["local_instrumentation"]
        if PERMISSION_CASE not in selected:
            raise ValueError("The separate local permission case must be selected")
        for permission in ("RECORD_AUDIO", "BLUETOOTH_CONNECT"):
            name = "android.permission." + permission
            adb_command(adb, serial, "shell", "pm", "revoke", "app.zenptt", name)
            # A reused emulator can otherwise suppress the permission dialog.
            adb_command(adb, serial, "shell", "pm", "clear-permission-flags",
                        "app.zenptt", name, "user-set", "user-fixed")
        for filename, cases, budget in (
            ("android-permission.log", [PERMISSION_CASE], 90),
            ("android-functional.log", [node for node in selected if node != PERMISSION_CASE], 300),
        ):
            with (run / filename).open("xb") as log:
                subprocess.run([adb, "-s", serial, "shell", "am", "instrument", "-w", "-r",
                                "-e", "class", ",".join(node.replace("::", "#") for node in cases),
                                "-e", "serverAddress", "ws://127.0.0.1:18080",
                                "app.zenptt.test/androidx.test.runner.AndroidJUnitRunner"],
                               stdout=log, stderr=subprocess.STDOUT, check=True, timeout=budget)
    finally:
        preserve_codec_originals(run, adb, serial, config["id"], "current")


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else None))
