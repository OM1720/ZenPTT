"""Exercise the signed release on the dedicated AVD using the public UI, mixer and WSS."""

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid
from xml.etree import ElementTree

from websockets.asyncio.client import connect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests/local/sessions"))
from common import DOWNLINK, MAX_MESSAGE_BYTES, SUBPROTOCOL, packet, unpack  # noqa: E402
from android_service_checks import recording  # noqa: E402
from full_meter import heartbeat  # noqa: E402
from meter import Endpoint  # noqa: E402

APP = "app.zenptt"
INSTALLERS = {"com.google.android.packageinstaller", "com.android.packageinstaller",
              "com.android.permissioncontroller", "com.google.android.permissioncontroller"}
CODEC = ROOT / "tests/android_release_opus.mjs"


def named(node, title):
    return any(title in node.get(field, "").splitlines() for field in ("text", "content-desc"))


class Device:
    def __init__(self, adb, serial):
        self.command = [str(adb), "-s", serial]
        self.dump = "/data/local/tmp/zenptt-mic-" + uuid.uuid4().hex + ".xml"

    def run(self, *args):
        return subprocess.check_output(
            [*self.command, *map(str, args)],
            timeout=20,
            encoding="utf-8",
            errors="replace",
        ).strip()

    def nodes(self):
        # The accessibility root can briefly disappear while an activity or
        # Compose screen is changing. Never read the preceding dump as current.
        for _ in range(3):
            if "dumped to:" in self.run("shell", "uiautomator", "dump", self.dump):
                return list(ElementTree.fromstring(self.run("exec-out", "cat", self.dump)).iter("node"))
            time.sleep(.3)
        raise RuntimeError("Could not observe the Android UI")

    def tap(self, node):
        x, y = center(node)
        self.run("shell", "input", "tap", x, y)

    def home(self):
        self.run("shell", "input", "keyevent", "KEYCODE_WAKEUP")
        self.run("shell", "wm", "dismiss-keyguard")
        # The installer can already have reopened the client. Keep its live session.
        self.run("shell", "am", "start", "-W", "-n", "app.zenptt/.MainActivity")

    def wait_for(self, predicate, expected, *, navigate=None, scroll=None, seconds=25):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            nodes = self.nodes()
            match = next((node for node in nodes if predicate(node)), None)
            if match is not None:
                return match
            action = next((n for n in nodes if navigate and n.get("content-desc") == navigate), None)
            if action is not None:
                self.tap(action)
            elif scroll:
                area = next((n for n in nodes if n.get("package") == APP and n.get("scrollable") == "true"), None)
                if area is not None:
                    left, top, right, bottom = map(int, re.findall(r"\d+", area.get("bounds")))
                    x = (left + right) // 2
                    upper = top + (bottom - top) // 4
                    lower = bottom - (bottom - top) // 4
                    y1, y2 = (lower, upper) if scroll == "down" else (upper, lower)
                    self.run("shell", "input", "swipe", x, y1, x, y2, 350)
            time.sleep(0.3)
        raise TimeoutError("Android did not show " + expected)

    def server_field(self):
        return self.wait_for(
            lambda n: n.get("class") == "android.widget.EditText" and n.get("text", "").startswith(("wss://", "ws://")),
            "the server address", navigate="Settings", scroll="up",
        )

    def configure_server(self, url):
        address = url.removesuffix("/ws")
        field = self.server_field()
        if field.get("text") != address:
            for _ in range(3):
                self.tap(field)
                field = self.server_field()
                if field.get("focused") == "true":
                    break
            else:
                raise ValueError("Could not focus the server address")
            self.replace_focused_text(address)
        self.save_settings()

    def save_settings(self):
        self.tap(self.wait_for(lambda n: named(n, "Save and return home"), "the save button", scroll="up"))

    def identity(self, sha, version=None):
        installed = self.run("shell", "pm", "path", APP)
        if not re.fullmatch(r"package:/data/app/[^\n]+/base\.apk", installed):
            raise ValueError("Unexpected package path")
        info = self.run("shell", "dumpsys", "package", APP)
        code = int(re.search(r"\bversionCode=(\d+)\b", info)[1])
        if self.run("shell", "sha256sum", installed[8:]).split()[0] != sha or (version is not None and code != version):
            raise ValueError("Installed APK identity differs")
        return dict(version_code=code, sha256=sha, first_install=re.search(r"\bfirstInstallTime=([^\r\n]+)", info)[1].strip(),
                    uid=re.search(r"\b(?:userId|appId)=(\d+)\b", info)[1])

    def joined(self, room):
        self.wait_for(lambda n: n.get("class") == "android.widget.EditText" and n.get("text") == room, "saved frequency")
        # The stand retains the old transport's logical member for 30 s after an update.
        self.wait_for(lambda n: named(n, "1 active connections"), "sole Android membership",
                      navigate="Connect", seconds=60)

    def upgrade(self, args, room, sha, details):
        details["before"] = self.identity(args.baseline_sha, args.baseline_code)
        address = args.url.removesuffix("/ws") + ":443"
        self.configure_server(address)
        self.tune(room)
        self.joined(room)
        if self.server_field().get("text") != address:
            raise ValueError("Baseline failed to save the non-default address")
        details.update(server=address, room=room)
        title = "Install " + args.release_name

        def installer_action():
            action = self.wait_for(lambda n: named(n, title) or named(n, "Check for updates"), "update check", scroll="down")
            if named(action, "Check for updates"):
                self.tap(action)
                action = self.wait_for(lambda n: named(n, title), title, scroll="down")
            self.tap(action)
            return self.wait_for(lambda n: (n.get("package") == "com.android.settings" and
                                           (named(n, "Always allow") or named(n, "Allow from this source"))) or
                                 (n.get("package") in INSTALLERS and n.get("text", "").lower() == "update"),
                                 "installer for the stock update", seconds=90)

        action = installer_action()
        if action.get("package") == "com.android.settings":
            self.wait_for(lambda n: named(n, "ZenPTT") and n.get("package") == "com.android.settings", "update source")
            self.tap(action)
            self.run("shell", "input", "keyevent", "KEYCODE_BACK")
            action = installer_action()
        if action.get("package") not in INSTALLERS or not any("ZenPTT" in n.get("text", "") for n in self.nodes()):
            raise ValueError("Expected system installer confirmation for ZenPTT")
        details["installer"] = dict(package=action.get("package"), action=action.get("text"))
        self.tap(action)
        deadline = time.monotonic() + 75
        while not re.search(rf"\bversionCode={args.release_code}\b", self.run("shell", "dumpsys", "package", APP)):
            if time.monotonic() > deadline:
                raise TimeoutError("In-app update did not install the candidate")
            time.sleep(1)
        details["after"] = self.identity(sha, args.release_code)
        if any(details["before"][key] != details["after"][key] for key in ("first_install", "uid")):
            raise ValueError("Install identity changed during update")
        self.home()
        self.joined(room)
        if self.server_field().get("text") != address:
            raise ValueError("Candidate lost the saved non-default address")
        self.save_settings()

    def diagnostics(self, result, policy):
        self.server_field()
        def wait_status(state, scroll=None):
            self.wait_for(
                lambda n: n.get("package") == APP and named(n, "Log collection " + state)
                and n.get("clickable") == "false",
                "read-only diagnostic status " + state, scroll=scroll, seconds=30,
            )
        if policy("status") != "off":
            raise ValueError("Stand diagnostics must start disabled")
        wait_status("off", scroll="down")
        result["enabled_utc"] = datetime.now(timezone.utc).isoformat()
        try:
            if policy("on") != "on":
                raise ValueError("Stand did not enable diagnostics")
            wait_status("on")
            # Leave time for the normal idle upload. The caller verifies the
            # actual HTTP 201 and stored report using this observation window.
            time.sleep(5)
        finally:
            if policy("off") != "off":
                raise ValueError("Stand did not disable diagnostics")
        wait_status("off")
        result["disabled_utc"] = datetime.now(timezone.utc).isoformat()
        self.save_settings()

    def tune(self, room):
        self.tap(self.wait_for(lambda n: n.get("content-desc") == "Frequency", "the frequency editor"))
        nodes = self.nodes()
        if any(n.get("text") == "ECHO" and n.get("class") == "android.widget.TextView" for n in nodes):
            self.run("shell", "input", "keyevent", "KEYCODE_BACK")
        self.replace_focused_text(room)
        self.run("shell", "input", "keyevent", "KEYCODE_ENTER")

    def replace_focused_text(self, value):
        for _ in range(3):
            field = next(
                n
                for n in self.nodes()
                if n.get("class") == "android.widget.EditText"
                and n.get("package") == "app.zenptt"
                and n.get("focused") == "true"
            )
            length = len(field.get("text", ""))
            if not length:
                break
            self.run(
                "shell",
                "input",
                "keyevent",
                *(["KEYCODE_FORWARD_DEL"] * length + ["KEYCODE_DEL"] * length),
            )
        else:
            raise ValueError("Could not clear the focused text field")
        self.run("shell", "input", "text", value)
        if not any(
            n.get("class") == "android.widget.EditText" and n.get("text") == value for n in self.nodes()
        ):
            raise ValueError("Android did not enter the requested text")

    def press(self, room):
        until = time.monotonic() + 30
        while time.monotonic() < until:
            nodes = self.nodes()
            if not any(n.get("text") == room and n.get("class") == "android.widget.EditText" for n in nodes):
                raise ValueError("Lost the assigned test room")
            if any(n.get("content-desc") == "2 active connections" for n in nodes):
                ptt = next(n for n in nodes if n.get("content-desc") == "PTT" and n.get("enabled") == "true")
                x, y = center(ptt)
                self.run("shell", "input", "touchscreen", "motionevent", "DOWN", x, y)
                try:
                    time.sleep(3.6)
                finally:
                    self.run("shell", "input", "touchscreen", "motionevent", "UP", x, y)
                return
            action = next(
                (
                    n
                    for n in nodes
                    if n.get("content-desc") in ("Connect", "Reconnect") and n.get("enabled") == "true"
                ),
                None,
            )
            if action is not None:
                self.tap(action)
            time.sleep(0.2)
        raise TimeoutError("Expected the app and the reference listener in the test room")


def center(node):
    x, y, r, b = map(int, re.findall(r"\d+", node.get("bounds", "")))
    return (x + r) // 2, (y + b) // 2


async def playback(device, args, folder, room):
    stimulus = folder / "playback-challenge.json"
    subprocess.run(["node", CODEC, "--challenge", args.wasm, stimulus], check=True, timeout=15)
    challenge = json.loads(stimulus.read_bytes())
    settings = json.loads(Path(args.android_settings).read_bytes())
    settings.update({"android-registration": args.registration, "serial": args.serial})
    peer = Endpoint(folder, "playback-sender")
    try:
        await peer.open(args.url, room)
        if peer.snapshot["channel"] != room:
            raise ValueError("Reference sender joined another room")
        await peer.sample()
        async with asyncio.TaskGroup() as group:
            beat = group.create_task(heartbeat(peer))
            try:
                await asyncio.to_thread(device.wait_for, lambda n: named(n, "2 active connections"), "Android and sender membership")
                async with recording(folder / "mixer", settings, wait_for_output=False):
                    grant = await peer.grant()
                    burst = grant["burst_id"]
                    started = time.perf_counter()
                    for seq, payload in enumerate(challenge["packets"]):
                        # Anchor every frame to the same clock. A relative sleep
                        # per send accumulates Windows scheduling and I/O delays.
                        await asyncio.sleep(max(0, started + .020 * seq - time.perf_counter()))
                        stamp = time.monotonic_ns() // 1_000_000 + grant["clock_offset_ms"]
                        await peer.send(packet(burst, seq, stamp, bytes.fromhex(payload)))
                    await peer.send(dict(type="burst_end", burst_id=burst, final_next_sequence=len(challenge["packets"])))
                    ended = await peer.wait("ptt_ended")
                    expected = len(challenge["packets"])
                    if (ended["burst_id"] != burst or ended["result"] != "complete"
                            or ended["final_next_sequence"] != expected or ended["resolved_next_sequence"] != expected):
                        raise ValueError("Incomplete source burst")
                    await asyncio.sleep(2)
            finally:
                beat.cancel()
        await peer.send(dict(type="disconnect"))
    finally:
        await peer.close()
    if peer.ws.close_code != 1000:
        raise ValueError("Unclean reference sender close")
    mixer = folder / "mixer/android-output.s16le"
    analysis = subprocess.run(["node", CODEC, "--playback", stimulus, mixer], capture_output=True, text=True, timeout=20)
    result = json.loads(analysis.stdout)
    analysis.check_returncode()
    capture = json.loads((mixer.parent / "android-output.json").read_bytes())
    digest = hashlib.sha256(mixer.read_bytes()).hexdigest()
    if capture["sha256"] != digest or not capture["closed"] or capture["rpc_end"] != ["CANCELLED"]:
        raise ValueError("Incomplete independent playback capture")
    return dict(**result, burst_id=burst, mixer_sha256=digest, frames=len(challenge["packets"]))


async def receive(device, url, room, out):
    frames = []
    burst = None
    released = None
    sealed = None
    async with connect(
        url,
        subprotocols=[SUBPROTOCOL],
        compression=None,
        ping_interval=None,
        open_timeout=10,
        close_timeout=2,
        max_size=MAX_MESSAGE_BYTES,
    ) as ws:

        async def send(kind, **fields):
            await ws.send(json.dumps(dict(type=kind, **fields)))

        if ws.subprotocol != SUBPROTOCOL:
            raise ValueError("Expected zenptt.v5")
        await send("join", channel=room)
        snapshot = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if snapshot.get("type") != "snapshot" or snapshot["channel"] != room:
            raise ValueError("Unexpected membership snapshot")
        await send("listen", burst_index=snapshot["eligible_from_index"], next_sequence=0)

        async def heartbeat():
            ping = 1
            while True:
                await send("ping", id=ping, client_send_ms=time.monotonic_ns() // 1000000)
                ping += 1
                await asyncio.sleep(snapshot["audio_policy"]["resume_window_ms"] / 6000)

        beat = asyncio.create_task(heartbeat())
        pressing = asyncio.create_task(asyncio.to_thread(device.press, room))
        try:
            async with asyncio.timeout(50):
                while True:
                    if pressing.done():
                        pressing.result()
                    raw = await ws.recv()
                    if isinstance(raw, bytes):
                        direction, batch = unpack(raw)
                        for bid, seq, _, payload in batch:
                            if direction != DOWNLINK or bid != burst or seq != len(frames):
                                raise ValueError("Unexpected burst, direction or sequence")
                            frames.append(payload.hex())
                    else:
                        m = json.loads(raw)
                        if m["type"] == "burst_started":
                            if burst is not None:
                                raise ValueError("Unexpected second talker")
                            burst = m["burst_id"]
                        elif m["type"] == "burst_released":
                            released = m
                        elif m["type"] == "burst_sealed":
                            sealed = m
                            if (
                                m["burst_id"] != burst
                                or m["result"] != "complete"
                                or m["final_next_sequence"] != len(frames)
                                or m["resolved_next_sequence"] != len(frames)
                            ):
                                raise ValueError(f"Incomplete Android burst ({len(frames)} received): {m}")
                            break
                        elif m["type"] in ("error", "listen_reset", "burst_gaps"):
                            raise ValueError("Listener failure: " + m["type"])
                await pressing
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
            await asyncio.gather(pressing, return_exceptions=True)
            (out / "opus-packets.json").write_text(json.dumps(frames), encoding="utf-8")
            (out / "outgoing-seal.json").write_text(json.dumps(dict(burst_id=burst, received_frames=len(frames),
                                                     released=released, sealed=sealed), indent=2), encoding="utf-8")
        await send("disconnect")
    if ws.close_code != 1000:
        raise ValueError("Unclean WebSocket close")
    return burst, frames


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("adb", "serial", "apk", "url", "wasm", "output"):
        parser.add_argument("--" + key, required=True)
    for key in ("baseline-sha", "release-name", "android-settings", "registration", "stand-ssh", "stand-host-key"):
        parser.add_argument("--" + key)
    parser.add_argument("--initial-release", action="store_true")
    parser.add_argument("--baseline-code", type=int)
    parser.add_argument("--release-code", type=int)
    args = parser.parse_args()
    if not args.url.startswith("wss://") or not re.fullmatch(r"emulator-\d+", args.serial):
        parser.error("Expected dedicated emulator and WSS")
    if (args.baseline_sha or args.initial_release) and not (args.stand_ssh and args.stand_host_key):
        parser.error("Stand diagnostics require a verified SSH target and host key")

    def policy(state):
        value = subprocess.check_output(
            ["plink", "-batch", "-agent", "-hostkey", args.stand_host_key, "-ssh", args.stand_ssh,
             "cd /opt/zenptt/runtime && docker compose --env-file server.env exec -T zenptt-server"
             " python -m app.diagnostic_policy " + state], text=True, timeout=15,
        ).strip()
        if value in ("on", "off"):
            return value
        status = json.loads(value)
        return "on" if status["enabled"] else "off"
    device = Device(args.adb, args.serial)
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=False)
    report = dict(
        status="failed",
        serial=args.serial,
        room="ACCEPT." + uuid.uuid4().hex.upper(),
        endpoint=args.url,
    )
    try:
        if device.run("emu", "avd", "name").splitlines()[0] != "zenptt-local-api37-qpr2":
            raise ValueError("Unexpected AVD")
        prop = device.run("shell", "getprop", "ro.boot.audio.tinyalsa.simulate_input")
        if prop not in ("true", "1"):
            raise ValueError("Missing HAL input generator")
        report["simulate_input"] = prop
        sha = hashlib.sha256(Path(args.apk).read_bytes()).hexdigest()
        report["apk_sha256"] = sha
        for permission in ("RECORD_AUDIO", "POST_NOTIFICATIONS"):
            device.run("shell", "pm", "grant", "app.zenptt", "android.permission." + permission)
        device.home()
        if args.baseline_sha:
            report["upgrade"] = {}
            device.upgrade(args, report["room"], sha, report["upgrade"])
        else:
            device.identity(sha)
            device.configure_server(args.url)
            device.tune(report["room"])
        if args.baseline_sha or args.initial_release:
            report["diagnostics"] = {}
            device.diagnostics(report["diagnostics"], policy)
        # Finish microphone capture before opening the emulator's mixer recorder.
        burst, packets = asyncio.run(receive(device, args.url, report["room"], out))
        report.update(burst_id=burst, frames=len(packets))
        packet_file = out / "opus-packets.json"
        with (out / "detector-controls.json").open("xb") as controls:
            subprocess.run(
                ["node", CODEC, "--self-test", args.wasm], stdout=controls, check=True, timeout=20
            )
        analyzed = subprocess.run(
            ["node", CODEC, args.wasm, packet_file, out / "peer.pcm"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        report["signal"] = json.loads(analyzed.stdout)
        analyzed.check_returncode()
        if args.baseline_sha or args.initial_release:
            report["incoming"] = asyncio.run(playback(device, args, out, report["room"]))
        report["status"] = "passed"
    except Exception as error:
        report["error"] = repr(error)
        try:
            (out / "last-ui.xml").write_text(device.run("exec-out", "cat", device.dump), encoding="utf-8")
            (out / "android.log").write_text(device.run("logcat", "-d", "-t", "500"), encoding="utf-8")
        except subprocess.SubprocessError:
            pass
        raise
    finally:
        try:
            device.run("shell", "rm", "-f", device.dump)
        finally:
            (out / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
