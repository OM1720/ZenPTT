"""Exercise the installed Android service against a loopback Caddy/server and one v5 peer."""

import argparse
import asyncio
import base64
from contextlib import asynccontextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import runpy
import subprocess
import time
from uuid import uuid4
import xml.etree.ElementTree as ET

import android_driver
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from acceptance_controller import JsonPeer
from android_driver import adb_command, environment
from android_followup import dominant_rejection, mixer_onsets_us, segments, until
from android_review import CUE_LEAD_QUIET, match_signal, samples, waveform
from android_timing import grant_cue
from common import (
    Capture,
    DOWNLINK,
    FRAME_DURATION_MS,
    SUBPROTOCOL,
    UPLINK,
    packet,
    save,
    unpack,
)
from full_meter import heartbeat
from meter import Endpoint


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


class ObservedLink:
    def __init__(self, folder, url, case):
        self.journal = Capture(folder / "android-link.jsonl")
        self.url, self.case = url, case
        self.offline = False
        self.online = asyncio.Event()
        self.online.set()
        self.resume_snapshot = asyncio.Event()
        self.resume_snapshot.set()
        self.held_snapshot = False
        self.sockets = set()
        self.pending = {}
        self.messages = []
        self.audio = []
        self.refused = []
        self.connections = 0

    def controls(self, direction, kind):
        return [msg for side, at, msg in self.messages if side == direction and msg["type"] == kind]

    async def cut(self):
        self.offline = True
        self.online.clear()
        self.journal.add("offline")
        await asyncio.gather(
            *(ws.close(1011, "local Android link interruption") for ws in list(self.sockets))
        )

    def restore(self):
        self.offline = False
        self.online.set()
        self.journal.add("restored")

    async def accept_handshake(self, client, _request):
        if self.case.startswith("duration-recovery") and self.offline:
            self.journal.add("handshake_waiting")
            await asyncio.wait_for(self.online.wait(), 5)
        if self.offline:
            return client.respond(503, "Android link offline")
        self.connections += 1
        number = self.connections
        self.journal.add("connecting", connection=number)
        # Android starts its v5 heartbeat on HTTP 101. Complete the real
        # upstream upgrade first, just as the deployment proxy does.
        try:
            upstream = await connect(
                self.url,
                proxy=None,
                subprotocols=[SUBPROTOCOL],
                compression=None,
                ping_interval=None,
                close_timeout=0.3,
            )
        except (OSError, asyncio.TimeoutError, InvalidHandshake):
            self.journal.add("upstream_unavailable", connection=number)
            return client.respond(502, "Upstream unavailable")
        self.pending[client] = number, upstream

    async def close(self):
        # An abandoned or rejected downstream handshake never enters handle().
        await asyncio.gather(*(ws.close() for _, ws in self.pending.values()))
        self.pending.clear()
        self.journal.close()

    async def handle(self, client):
        number, upstream = self.pending.pop(client)
        self.sockets.add(client)
        try:
            if self.offline:
                await client.close(1011, "local Android link offline")
                return
            self.journal.add("connected", connection=number)

            async def forward(source, dest, side):
                async for data in source:
                    at = time.monotonic()
                    if isinstance(data, bytes):
                        direction, frames = unpack(data)
                        require(
                            direction == (UPLINK if side == "up" else DOWNLINK),
                            "Unexpected media direction",
                        )
                        if side == "up":
                            self.audio.extend(frames)
                        self.journal.add(
                            "media",
                            side=side,
                            connection=number,
                            data=base64.b64encode(data).decode(),
                        )
                        if (
                            self.case == "capacity"
                            and side == "up"
                            and frames[0][1] == 0
                            and len(self.refused) < 2
                        ):
                            self.refused.append(frames)
                            refusal = dict(
                                type="audio_rejected",
                                reason="server_busy",
                                burst_id=frames[0][0],
                                first_sequence=frames[0][1],
                                next_sequence=frames[-1][1] + 1,
                            )
                            await source.send(json.dumps(refusal))
                            self.journal.add("refused", message=refusal)
                            continue
                    else:
                        msg = json.loads(data)
                        if (
                            side == "down"
                            and msg["type"] == "snapshot"
                            and not self.resume_snapshot.is_set()
                        ):
                            self.held_snapshot = True
                            self.journal.add("resume_snapshot_held", connection=number)
                            await asyncio.wait_for(self.resume_snapshot.wait(), 4)
                        self.messages.append((side, at, msg))
                        self.journal.add("control", side=side, connection=number, message=msg)
                    await dest.send(data)

            jobs = [
                asyncio.create_task(forward(client, upstream, "up")),
                asyncio.create_task(forward(upstream, client, "down")),
            ]
            try:
                done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
                for job in done:
                    job.result()
            finally:
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
        except ConnectionClosed:
            pass
        finally:
            # Only an explicit v5 disconnect retires the membership.
            await upstream.close(1011, "resumable Android link interruption")
            self.sockets.discard(client)
            self.journal.add("closed", connection=number)


@asynccontextmanager
async def native(folder, settings, assignment, adb):
    serial = settings["serial"]
    job, room, build = assignment["job"], assignment["room"], assignment["application"]
    args = [
        settings["adb"],
        "-s",
        serial,
        "shell",
        "am",
        "instrument",
        "-w",
        "-r",
        "-e",
        "class",
        "app.zenptt.DiagnosticsSnapshotTest#controlNativeClient",
    ]
    for key, value in dict(
        acceptanceJob=job,
        acceptanceChannel=room,
        acceptanceBuild=build,
        acceptanceProfile="functional",
        acceptanceCues="true",
        acceptanceOutput="continuous-silence",
        serverAddress="ws://127.0.0.1:18080",
    ).items():
        args += ["-e", key, value]
    args += ["app.zenptt.test/androidx.test.runner.AndroidJUnitRunner"]
    port, writer, peer = None, None, None
    with (folder / "instrumentation.log").open("xb") as log:
        proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 35
            while "@zenptt-acceptance-" + job not in await asyncio.to_thread(
                adb, "shell", "cat", "/proc/net/unix"
            ):
                if time.monotonic() >= deadline or proc.poll() is not None:
                    raise RuntimeError("Android controller did not enter ready session")
                await asyncio.sleep(0.15)
            port = adb("forward", "tcp:0", "localabstract:zenptt-acceptance-" + job)
            reader, writer = await asyncio.open_connection("127.0.0.1", int(port), limit=8 * 1024 * 1024)
            peer = JsonPeer(job, reader, writer)
            await peer.command("prepare", variant=0)
            yield peer
        finally:
            try:
                if peer and peer.failure is None:
                    await peer.command("stop")
                    await asyncio.to_thread(proc.wait, 30)
            finally:
                if writer:
                    writer.close()
                    await writer.wait_closed()
                if port:
                    adb("forward", "--remove", "tcp:" + port)
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(10)
        require(
            proc.returncode == 0 and b"OK (1 test)" in (folder / "instrumentation.log").read_bytes(),
            "Native fixture or cleanup failed",
        )


@asynccontextmanager
async def recording(folder, settings, *, wait_for_output=True):
    folder.mkdir()
    config = folder / "config.json"
    save(
        config,
        dict(
            android=dict(
                registration=settings["android-registration"],
                sdk=settings["android-sdk"],
                serial=settings["serial"],
            )
        ),
    )
    with (folder / "recorder.log").open("xb") as log:
        proc = subprocess.Popen(
            [
                settings["grpc-python"],
                str(Path(android_driver.__file__).with_name("android_audio.py")),
                str(folder),
                str(config),
            ],
            creationflags=getattr(subprocess, "ABOVE_NORMAL_PRIORITY_CLASS", 0),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            await wait_for(
                lambda: (folder / "audio-ready.json").exists() or proc.poll() is not None,
                15,
                "Mixer recorder did not initialize",
            )
            require(proc.poll() is None, "Mixer initialization failed; see recorder.log")
            deadline = time.monotonic() + 5
            while wait_for_output and (
                not (folder / "android-output.s16le").exists()
                or not (folder / "android-output.s16le").stat().st_size
            ):
                require(
                    time.monotonic() < deadline and proc.poll() is None,
                    "Mixer did not receive silence",
                )
                await asyncio.sleep(0.02)
            yield
            await asyncio.sleep(0.5)
        finally:
            save(folder / "audio-stop.json", dict(stop=True))
            status = await asyncio.to_thread(proc.wait, 12)
        require(status == 0, "Incomplete mixer recording; see recorder.log")


def read_audio(folder):
    raw = (folder / "android-output.s16le").read_bytes()
    events = segments(raw)
    mixer_onsets_us(raw, events, json.loads((folder / "android-output.json").read_bytes()))
    return raw, events


def complete_grant(raw, spans):
    # The single grant precedes channel-free. Isolate it halfway between
    # neighboring events so the RMS window cannot crop either fade.
    begin, duration = spans[-2]
    previous_end = sum(spans[-3]) if len(spans) > 2 else 0
    start = (previous_end + begin) * 48 // 2
    stop = (begin + duration + spans[-1][0]) * 48 // 2
    observed = samples(raw)[start:stop]
    expected = []
    for i in range(4800):
        phase = 2 * math.pi * i / 48000
        envelope = min(1, i / 240, (4799 - i) / 240)
        expected.append(round(32767 * 0.4 * envelope * (math.sin(400 * phase) + math.sin(1200 * phase))))
    match = match_signal(expected, observed, lead_quiet=CUE_LEAD_QUIET)
    require(
        match and all(abs(v) <= CUE_LEAD_QUIET for v in observed[match["next"]:]),
        "Incomplete 4800-sample grant on the public mixer",
    )
    return dict(samples=len(expected), quiet_insertions=match["quiet_insertions"])


async def qualify_mixer(folder, settings):
    # The preloaded track has no network, microphone or application cue scheduling.
    async with recording(folder, settings, wait_for_output=False):
        with (folder / "instrumentation.log").open("xb") as log:
            await asyncio.to_thread(
                subprocess.run, [
                    settings["adb"], "-s", settings["serial"], "shell", "am", "instrument", "-w",
                    "-e", "class", "app.zenptt.AudioIndicatorPlayerTest#knownPcmPulseTrainForMixerClock",
                    "app.zenptt.test/androidx.test.runner.AndroidJUnitRunner",
                ], stdout=log, stderr=subprocess.STDOUT, check=True, timeout=45,
            )
    require(b"OK (1 test)" in (folder / "instrumentation.log").read_bytes(), "PCM control failed")
    raw = (folder / "android-output.s16le").read_bytes()
    spans = segments(raw)
    offsets = (0, 800, 1600, 2400, 3200, 4000, 4900)
    require(len(spans) == len(offsets), f"Incomplete mixer pulse train: {spans}")
    capture = json.loads((folder / "android-output.json").read_bytes())
    onsets = mixer_onsets_us(raw, spans, capture)
    errors = [(t - onsets[0]) / 1000 - ms for t, ms in zip(onsets, offsets)]
    require(max(map(abs, errors)) <= 20, f"Mixer clock error in milliseconds: {errors}")
    expected = [int(4000 * math.sin(2 * math.pi * 1200 * i / 48000)) for i in range(1536)]
    observed = samples(raw)
    cursor = 0
    for index, (start, duration) in enumerate(spans):
        end = ((start + duration + spans[index + 1][0]) * 24
               if index + 1 < len(spans) else len(observed))
        section = observed[cursor:end]
        match = match_signal(expected, section, lead_quiet=CUE_LEAD_QUIET)
        require(match and all(abs(v) <= CUE_LEAD_QUIET for v in section[match["next"]:]),
                f"Mixer dropped or altered samples in control pulse {index + 1}")
        cursor = end
    return dict(pulses=len(spans), samples_per_pulse=len(expected), onset_errors_ms=errors)


async def six_frames(peer, meter, link):
    await until(peer, lambda s: s["captureTailReady"], 5, 0.01)
    await peer.command("release")
    media = []
    while len(media) < 6:
        direction, frames = unpack(await asyncio.wait_for(meter.frames.get(), 6))
        require(direction == DOWNLINK, "Wrong peer media direction")
        media.extend(frames)
    await until(peer, lambda s: not s["capturing"] and s["status"] == "Ready", 7)
    native_pcm = await peer.command("pcm")
    expected = [base64.b64decode(item) for item in native_pcm["referencePackets"]]
    require(
        len(expected) == 6
        and len(base64.b64decode(native_pcm["encoderS16le16k"])) == 3840
        and [f[1] for f in media] == list(range(6))
        and [f[3] for f in media] == expected,
        "Meter speech differs from six independently encoded source frames",
    )
    (grant,) = link.controls("down", "ptt_granted")
    terminal = link.controls("down", "ptt_ended")[-1]
    require(
        all(f[0] == grant["burst_id"] for f in media)
        and terminal["burst_id"] == grant["burst_id"]
        and terminal["result"] == "complete"
        and terminal["final_next_sequence"] == 6,
        "Incomplete burst",
    )
    return media


async def deferred(case, folder, settings, peer, meter, link, room):
    async with recording(folder / "mixer", settings):
        await link.cut()
        await until(peer, lambda s: s["status"] == "Reconnecting", 4)
        await peer.command("press")
        await until(peer, lambda s: s["pendingPtt"], 1)
        for _ in range(50):
            cues = await peer.command("cue-timing")
            if any(c["phase"] == "Started" and c["indicator"] == "PttQueued" for c in cues):
                break
            await asyncio.sleep(0.01)
        else:
            raise ValueError("No queued tap before intervention")
        if case == "disconnect":
            await peer.command("disconnect-session")
            await until(peer, lambda s: s["channel"] is None, 3)
        elif case == "switch":
            await peer.command("change-channel", channel=room[:-1] + "SW")
            await until(peer, lambda s: s["channel"] == room[:-1] + "SW", 3)
        link.restore()
        if case == "ready":
            await six_frames(peer, meter, link)
        else:
            if case == "disconnect":
                await peer.command("connect-session")
            await until(peer, lambda s: s["status"] == "Ready" and not s["pendingPtt"], 8)
            # Keep the original press through the original deadline.
            await asyncio.sleep(5)
            await peer.command("release")
    raw, spans = read_audio(folder / "mixer")
    cues = await peer.command("cue-timing")
    save(folder / "cues.json", cues)
    taps = [c for c in cues if c["phase"] == "Started" and c["indicator"] == "PttQueued"]
    requests = link.controls("up", "ptt_request")
    require(
        taps and not any(c["indicator"] == "PttRejected" for c in cues),
        "Unexpected rejection",
    )
    snapshots = link.controls("down", "snapshot")
    expected_room = room[:-1] + "SW" if case == "switch" else room
    require(
        snapshots[-1]["channel"] == expected_room and snapshots[0]["channel"] == room,
        "Wrong membership",
    )
    if case == "ready":
        resumed_member(snapshots)
        require(
            len(requests) == 1
            and grant_cue(raw, 1)["passed"]
            and len(spans) == len(taps) + 2
            and all(10 <= duration <= 45 for _, duration in spans[: len(taps)])
            and 80 <= spans[-2][1] <= 120
            and spans[-3][0] + spans[-3][1] < spans[-2][0],
            f"Queued tap, grant and release not separated: {spans}",
        )
        origin = next(c["atMs"] for c in cues if c["phase"] == "Queued")
        wire = await peer.command("wire")
        at = next(
            e["entered_elapsed_ns"] / 1e6
            for e in wire["events"]
            if e["event"] == "send_text"
            and json.loads(base64.b64decode(e["base64"]))["type"] == "ptt_request"
        )
        granted = next(
            e["entered_elapsed_ns"] / 1e6
            for e in wire["events"]
            if e["event"] == "receive_text"
            and json.loads(base64.b64decode(e["base64"]))["type"] == "ptt_granted"
        )
        require(0 <= at - origin <= granted - origin < 5000, "Grant outside original hold")
    else:
        require(
            not requests
            and not link.audio
            and 0 < len(spans) <= len(taps)
            and all(duration <= 45 for _, duration in spans),
            f"Stale request, media or sound: {spans}",
        )
        stopped = next(c["atMs"] for c in cues if c["detail"] == "queued_cue stopped")
        require(all(c["atMs"] <= stopped for c in taps), "Tap after cancellation")
    return dict(
        requests=len(requests),
        taps=len(taps),
        mixer_events_ms=spans,
        channel=expected_room,
        grant_after_queued_ms=round(granted - origin, 1) if case == "ready" else None,
        grant_pcm=complete_grant(raw, spans) if case == "ready" else None,
    )


def resumed_member(snapshots):
    first, last = snapshots[0], snapshots[-1]
    require(
        all(first[key] == last[key] for key in ("channel_incarnation_id", "member_id"))
        and last["generation"] > first["generation"],
        "The interruption replaced the session instead of resuming it",
    )


async def capacity(folder, settings, peer, meter, link):
    async with recording(folder / "mixer", settings):
        await peer.command("press")
        await wait_for(
            lambda: len(link.refused) == 2,
            4,
            "Missing repeated capacity refusal while held",
        )
        await six_frames(peer, meter, link)
        await until(peer, lambda s: s["completedChannelFreeCues"] == 1, 5)
    raw, spans = read_audio(folder / "mixer")
    cues = await peer.command("cue-timing")
    save(folder / "cues.json", cues)
    refused = link.refused
    require(
        len(refused) == 2 and refused[0] == refused[1] and all(link.audio.count(f) >= 3 for f in refused[0]),
        "Retry changed a refused frame identity, timestamp or payload",
    )
    rejected = [(at, ms) for at, ms in spans if 50 <= ms <= 85 and dominant_rejection(raw, at, ms)]
    require(
        len(rejected) == 2
        and len(spans) == 4
        and grant_cue(raw, 1)["passed"]
        and sum(c["phase"] == "Started" and c["indicator"] == "PttRejected" for c in cues) == 1,
        f"Expected a single two-tone rejection: {spans}",
    )
    return dict(
        rejections_injected=2,
        warning_signals=1,
        mixer_events_ms=spans,
        verified_frames=6,
    )


async def wait_for(predicate, seconds, what):
    end = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= end:
            raise TimeoutError(what)
        await asyncio.sleep(0.03)


def interruption_waveform(raw):
    # Identify every sample of the 220 ms falling tone. A silent mixer
    # insertion can split one tone into two RMS spans.
    count, fade = 10560, 240
    phase = 0.0
    expected = []
    for i in range(count):
        envelope = min(1, i / fade, (count - 1 - i) / fade)
        expected.append(round(32767 * 0.45 * envelope * math.sin(phase)))
        phase += 2 * math.pi * (700 - 350 * i / (count - 1)) / 48000
    observed = samples(raw)
    match = match_signal(expected, observed, lead_quiet=CUE_LEAD_QUIET)
    # Either adjacent track can leave the calibrated 8-LSB transition.
    if match and not any(abs(value) > CUE_LEAD_QUIET for value in observed[match["next"] :]):
        return match
    return None


async def duration(case, folder, settings, peer, link):
    await peer.command("continuous-input")
    await peer.command("press")
    await until(peer, lambda s: s["capturing"] and s["status"] == "Transmitting", 6)
    grant_at, grant = next(
        (at, msg) for side, at, msg in link.messages if side == "down" and msg["type"] == "ptt_granted"
    )
    limit = grant["burst_deadline_ms"] - grant["granted_at_ms"]
    require(limit == 60000, "Wrong server duration profile")
    # Compare the observer with the frozen clock mapping the sender actually uses.
    deadline = grant["burst_deadline_ms"] - grant["clock_offset_ms"]
    while time.monotonic() < grant_at + 54:
        await asyncio.sleep(2)
        require(
            (await peer.command("state"))["capturing"],
            "Capture ended during the held burst",
        )
    async with recording(folder / "deadline-mixer", settings):
        await asyncio.sleep(max(0, grant_at + 58.7 - time.monotonic()))
        require(
            (await peer.command("state"))["capturing"],
            "Capture ended before the final second",
        )
        if case == "duration-recovery":
            # Resume the real transport within R. Keep Android reconciling its
            # snapshot until its original capture deadline has elapsed.
            await asyncio.sleep(max(0, grant_at + 59.6 - time.monotonic()))
            link.resume_snapshot.clear()
            await link.cut()
            link.restore()
        before = None
        for _ in range(120):
            start = (await peer.command("clock"))["elapsedNs"] / 1e6
            st = await peer.command("state")
            end = (await peer.command("clock"))["elapsedNs"] / 1e6
            if not st["capturing"]:
                after = end
                break
            before = start
            await asyncio.sleep(0.03)
        else:
            raise ValueError("Capture continued through its deadline")
        save(
            folder / "capture-deadline.json",
            dict(
                burst=grant["burst_id"],
                local_deadline_ms=deadline,
                last_capturing_ms=before,
                first_stopped_ms=after,
            ),
        )
        if link.offline:
            link.restore()
        if case == "duration-recovery":
            require(link.held_snapshot, "No resumed snapshot reached the stand before capture stopped")
            link.journal.add("resume_snapshot_released")
            link.resume_snapshot.set()
        await until(peer, lambda s: s["status"] == "Ready" and not s["capturing"], 10)
        if case == "duration-recovery":
            resumed_member(link.controls("down", "snapshot"))
        await asyncio.sleep(0.9)
    cues = await peer.command("cue-timing")
    save(folder / "cues.json", cues)
    require(
        len(link.controls("up", "ptt_request")) == 1
        and len({msg["burst_id"] for msg in link.controls("down", "ptt_granted")}) == 1,
        "Original hold obtained another floor",
    )
    frames = [f for f in link.audio if f[0] == grant["burst_id"]]
    require(
        frames
        and max(f[1] for f in frames) < 3000
        and all(f[2] <= grant["burst_deadline_ms"] for f in frames),
        "Media beyond the absolute burst limit",
    )
    # Native AudioRecord may finish draining after the production deadline. Report
    # that separately from the labels/timestamps actually admitted by the client.
    require(
        before is not None and abs(before - deadline) < 350 and abs(after - deadline) < 350,
        f"Capture stopped outside the observed deadline window: {before}, {after}, {deadline}",
    )
    await peer.command("release")
    await peer.command("press")
    await until(peer, lambda s: s["status"] == "Transmitting" and s["capturing"], 5)
    await asyncio.sleep(0.28)
    await peer.command("release")
    await until(peer, lambda s: s["status"] == "Ready" and not s["capturing"], 6)
    grants = {m["burst_id"] for m in link.controls("down", "ptt_granted")}
    require(
        len(grants) == 2 and len(link.controls("up", "ptt_request")) == 2,
        "Fresh press did not create a distinct burst",
    )
    raw, spans = await asyncio.to_thread(read_audio, folder / "deadline-mixer")
    sweep = await asyncio.to_thread(interruption_waveform, raw)
    require(
        sum(c["phase"] == "Started" and c["indicator"] == "TransmissionInterrupted" for c in cues) == 1
        and not any(c["phase"] == "Started" and c["indicator"] == "ChannelFree" for c in cues)
        and sweep
        and spans
        and 185 <= spans[-1][0] + spans[-1][1] - spans[0][0] <= 245,
        f"Expected one 220 ms interruption: {spans}",
    )
    return dict(
        burst=grant["burst_id"],
        limit_ms=limit,
        max_sequence=max(f[1] for f in frames),
        latest_media_before_deadline_ms=grant["burst_deadline_ms"] - max(f[2] for f in frames),
        capture_stop_relative_to_deadline_ms=[before - deadline, after - deadline],
        interruption_mixer_ms=spans,
        interruption_pcm=sweep,
        connections=link.connections,
        fresh_grants=len(grants),
    )


def open_notification(adb, title, folder):
    adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
    adb("shell", "wm", "dismiss-keyguard")
    adb("shell", "cmd", "statusbar", "expand-notifications")
    time.sleep(0.5)
    path = "/data/local/tmp/zenptt-notification-" + uuid4().hex + ".xml"
    for attempt in range(4):
        report = adb("shell", "uiautomator", "dump", path)
        if "dumped to:" not in report:
            (folder / f"notification-{title}-{attempt}.log").write_text(report)
            continue
        try:
            raw = adb("exec-out", "cat", path)
        finally:
            adb("shell", "rm", path)
        (folder / f"notification-{title}-{attempt}.xml").write_text(raw, encoding="utf-8")
        tree = ET.fromstring(raw)
        row = next(
            (
                row
                for row in tree.iter("node")
                if row.get("resource-id") == "com.android.systemui:id/expandableNotificationRow"
                and any(n.get("text", "").startswith("ZenPTT - ") for n in row.iter("node"))
            ),
            None,
        )
        if row is None:
            # The activity opened by PTT can finish its transition after the
            # first expansion request and return focus to the app.
            adb("shell", "cmd", "statusbar", "expand-notifications")
            time.sleep(0.5)
            continue
        for node in row.iter("node"):
            if (
                node.get("text", "").casefold() == title.casefold()
                and node.get("package") == "com.android.systemui"
            ):
                x, y, xx, yy = map(int, re.findall(r"\d+", node.get("bounds")))
                adb("shell", "input", "tap", str((x + xx) // 2), str((y + yy) // 2))
                return
        # Expand the ZenPTT notification group before reading its actions.
        for node in row.iter("node"):
            if node.get("resource-id", "").endswith("expand_button") and node.get("clickable") == "true":
                x, y, xx, yy = map(int, re.findall(r"\d+", node.get("bounds")))
                adb("shell", "input", "tap", str((x + xx) // 2), str((y + yy) // 2))
                break
    raise ValueError("System notification action is unavailable: " + title)


def system_state(adb, task_id=None):
    services = adb("shell", "dumpsys", "activity", "services", "app.zenptt")
    notif = adb("shell", "dumpsys", "notification", "--noredact")
    power = adb("shell", "dumpsys", "power")
    tasks = adb("shell", "dumpsys", "activity", "recents")
    activity = adb("shell", "dumpsys", "activity", "activities")
    return dict(
        service=bool(re.search(r"ServiceRecord\{[^\n]*app\.zenptt/\.PttForegroundService", services)),
        foreground="isForeground=true" in services,
        notification=bool(
            re.search(
                r"^\s*NotificationRecord\([^\n]*pkg=app\.zenptt [^\n]*id=1001\b",
                notif,
                re.M,
            )
        ),
        ptt_wake=bool(re.search(r"^\s*PARTIAL_WAKE_LOCK\s+[^\n]*ZenPTT", power, re.M | re.I)),
        recent=any(
            task_id is None or int(match[1]) == task_id
            for match in re.finditer(
                r"^\s*\* Recent #\d+: Task\{[^\n]*? #(\d+) [^\n]*app\.zenptt(?=[\s}/])", tasks, re.M
            )
        ),
        resumed=bool(
            re.search(
                r"(?:topResumedActivity|mResumedActivity)[^\n]*app\.zenptt/\.MainActivity",
                activity,
            )
        ),
    )


async def background(folder, settings, peer, meter, link, adb):
    original = list(link.controls("down", "snapshot"))
    active_connections = link.connections
    initial = await asyncio.to_thread(system_state, adb)
    require(
        initial["service"] and initial["notification"] and initial["foreground"] and initial["resumed"],
        f"No initial active notification: {initial}",
    )
    task = await peer.command("remove-task")
    await asyncio.sleep(0.5)
    removed = await asyncio.to_thread(system_state, adb, task["task"])
    save(folder / "task-removed.json", dict(task=task, state=removed))
    require(
        not removed["recent"]
        and not removed["resumed"]
        and removed["service"]
        and removed["foreground"]
        and removed["notification"],
        f"Task removal did not leave an independent foreground service: {removed}",
    )
    await peer.command("press")
    sent = await six_frames(peer, meter, link)
    await until(peer, lambda s: s["completedChannelFreeCues"] == 1, 5)
    await peer.command("prepare", variant=0)
    async with recording(folder / "background-receive", settings):
        grant = await meter.grant()
        for _, seq, _, payload in sent:
            await meter.send(
                packet(
                    grant["burst_id"],
                    seq,
                    time.monotonic_ns() // 1000000 + grant["clock_offset_ms"],
                    payload,
                )
            )
            await asyncio.sleep(FRAME_DURATION_MS / 1000)
        await meter.send(dict(type="burst_end", burst_id=grant["burst_id"], final_next_sequence=6))
        await until(
            peer,
            lambda s: s["status"] == "Ready" and s["completedChannelFreeCues"] == 2,
            8,
        )
    native_pcm = await peer.command("pcm")
    raw, _ = read_audio(folder / "background-receive")
    decoded = base64.b64decode(native_pcm["pcmS16le48k"])
    signal = waveform(samples(decoded), samples(raw))
    (folder / "background-receive" / "native.s16le").write_bytes(decoded)
    save(folder / "background-output.json", signal)
    require(
        link.connections == active_connections and link.controls("down", "snapshot") == original,
        "Task removal or background speech replaced the session",
    )
    require(
        len(decoded) == 6 * 960 * 2 and signal["status"] == "pass",
        "Background mixer failed complete speech and channel-free check",
    )
    return dict(
        task=task,
        initial=initial,
        removed=removed,
        sent_frames=len(sent),
        received_samples=len(decoded) // 2,
        output=signal,
    )


async def standalone(adb, link, room):
    n = len(link.controls("down", "snapshot"))
    await asyncio.to_thread(adb, "shell", "am", "start", "-W", "-n", "app.zenptt/.MainActivity")
    await wait_for(
        lambda: len(link.controls("down", "snapshot")) > n,
        12,
        "Standalone app did not rejoin",
    )
    require(
        link.controls("down", "snapshot")[-1]["channel"] == room,
        "Other session",
    )
    before = await asyncio.to_thread(system_state, adb)
    require(
        before["foreground"] and before["notification"],
        "Standalone precondition: no active session",
    )
    return before


async def notification(adb, link, room, folder):
    await standalone(adb, link, room)
    active_connections = link.connections
    original = list(link.controls("down", "snapshot"))
    disconnects = len(link.controls("up", "disconnect"))
    await asyncio.to_thread(adb, "shell", "input", "keyevent", "KEYCODE_HOME")
    hidden = await asyncio.to_thread(system_state, adb)
    require(not hidden["resumed"] and hidden["foreground"], "Standalone session did not enter background")
    await asyncio.to_thread(open_notification, adb, "PTT", folder)
    await asyncio.sleep(0.5)
    reopened = await asyncio.to_thread(system_state, adb)
    save(folder / "reopened.json", reopened)
    require(
        reopened["resumed"] and reopened["recent"],
        f"PTT notification did not open the activity: {reopened}",
    )
    require(
        link.connections == active_connections and link.controls("down", "snapshot") == original,
        "Background actions replaced the session",
    )
    await asyncio.to_thread(open_notification, adb, "Disconnect", folder)
    await wait_for(
        lambda: len(link.controls("up", "disconnect")) > disconnects and not link.sockets,
        8,
        "Disconnect kept the session",
    )
    await asyncio.sleep(0.6)
    ended = await asyncio.to_thread(system_state, adb)
    # MainActivity holds a binding through onStop. Wait for that callback and
    # the system's subsequent service destruction after leaving the activity.
    if ended["service"]:
        await asyncio.to_thread(adb, "shell", "cmd", "statusbar", "collapse")
        await asyncio.to_thread(adb, "shell", "input", "keyevent", "KEYCODE_HOME")
        for _ in range(8):
            await asyncio.sleep(0.5)
            ended = await asyncio.to_thread(system_state, adb)
            if not ended["service"]:
                break
    (folder / "service-after-disconnect.txt").write_text(
        await asyncio.to_thread(adb, "shell", "dumpsys", "activity", "services", "app.zenptt"),
        encoding="utf-8",
    )
    save(folder / "disconnected.json", dict(state=ended, connections_remaining=len(link.sockets)))
    require(
        not any(ended[k] for k in ("service", "foreground", "notification", "ptt_wake")) and not link.sockets,
        f"Resources still owned after Disconnect: {ended}",
    )
    return dict(hidden=hidden, reopened=reopened, ended=ended)


async def cold_boot(adb, link, port, room, settings, folder):
    before = await standalone(adb, link, room)
    old = adb("shell", "cat", "/proc/sys/kernel/random/boot_id")
    registration = Path(settings["android-registration"])
    grpc_port = next(
        line.split("=", 1)[1]
        for line in registration.read_text().splitlines()
        if line.startswith("grpc.port=")
    )
    avd = adb("emu", "avd", "name").splitlines()[0]
    require(avd == "zenptt-local-api37-qpr2", "Cold boot requires the dedicated local AVD")
    last = link.connections
    adb("emu", "kill")
    await wait_for(lambda: not registration.exists(), 35, "AVD did not power off")
    serial_port = settings["serial"].removeprefix("emulator-")
    # The emulator keeps appending until it is stopped after the campaign.
    with folder.with_name(folder.name + "-emulator.log").open("xb") as log:
        subprocess.Popen(
            [
                str(Path(settings["android-sdk"]) / "emulator/emulator.exe"),
                "-avd",
                avd,
                "-port",
                serial_port,
                "-lowram",
                "-memory",
                "3072",
                "-no-snapshot",
                "-grpc",
                grpc_port,
                "-grpc-use-token",
                "-gpu",
                "swiftshader_indirect",
                "-audio",
                "none",
                "-no-window",
                "-qemu",
                "-append",
                "virtio_snd.pcm_buffer_ms=1200 virtio_snd.pcm_period_ms_max=600 "
                "virtio_snd.pcm_period_ms_min=272",
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            env={**os.environ, "QEMU_AUDIO_DAC_FIXED_FREQ": "48000"},
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.ABOVE_NORMAL_PRIORITY_CLASS,
        )
    end = time.monotonic() + 150
    routed = False
    while time.monotonic() < end:
        await asyncio.sleep(2)
        try:
            new = adb("shell", "cat", "/proc/sys/kernel/random/boot_id")
            if new != old and not routed:
                adb("reverse", "--no-rebind", "tcp:18080", "tcp:" + str(port))
                routed = True
            if routed and adb("shell", "getprop", "sys.boot_completed") == "1":
                break
        except subprocess.SubprocessError:
            pass
    else:
        raise TimeoutError("Android did not complete an independent boot")
    (current,) = [
        p
        for p in registration.parent.glob("pid_*.ini")
        if "port.serial=" + serial_port in p.read_text().splitlines()
    ]
    settings["android-registration"] = str(current)
    adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
    adb("shell", "wm", "dismiss-keyguard")
    for _ in range(30):
        if adb("shell", "am", "get-started-user-state", "0").splitlines()[-1].strip() == "RUNNING_UNLOCKED":
            break
        await asyncio.sleep(1)
    else:
        raise TimeoutError("Android user did not reach RUNNING_UNLOCKED after boot")
    await asyncio.sleep(6)
    after = await asyncio.to_thread(system_state, adb)
    require(
        not any(after[k] for k in ("service", "notification", "foreground", "ptt_wake"))
        and last == link.connections,
        f"Session restored after reboot: {after}",
    )
    return dict(
        previous_boot=old,
        boot=new,
        before=before,
        after=after,
        additional_connections=link.connections - last,
    )


async def run(args):
    folder = args.directory.resolve()
    settings = json.loads(args.settings.read_bytes())
    repo = Path.cwd()
    provenance = Path(settings["apk-provenance"])
    identities = json.loads(provenance.read_bytes())
    runpy.run_path(str(repo / "scripts/build-inputs.py"))["verify_apks"](repo, provenance)
    device = environment(
        settings["adb"],
        settings["serial"],
        settings["android-registration"],
        identities,
        "37.2",
    )
    job = uuid4().hex
    room = "ACCEPT." + job.upper()
    case = args.case
    assignment = dict(
        job=job,
        room=room,
        case=case,
        method_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        device=device,
        application=device["installed"]["application"],
    )
    save(folder / "assignment.json", assignment)
    mixer_control = await qualify_mixer(folder / "mixer-control", settings) if case == "normal" else None

    def adb(*command):
        return adb_command(settings["adb"], settings["serial"], *command)

    link = ObservedLink(folder, args.server, case)
    try:
        async with serve(
            link.handle,
            "127.0.0.1",
            0,
            subprotocols=[SUBPROTOCOL],
            compression=None,
            ping_interval=None,
            close_timeout=0.3,
            process_request=link.accept_handshake,
        ) as proxy:
            port = proxy.sockets[0].getsockname()[1]
            adb("reverse", "--no-rebind", "tcp:18080", "tcp:" + str(port))
            try:
                async with native(folder, settings, assignment, adb) as peer:
                    if case == "duration-recovery-sender":
                        result = await duration("duration-recovery", folder, settings, peer, link)
                    else:
                        meter = Endpoint(folder, "meter")
                        await meter.open(args.server, room)
                        task = None
                        try:
                            await meter.sample()
                            # A minute-long sender check only needs a live channel
                            # member. The Android uplink is measured at the proxy.
                            if not case.startswith("duration"):
                                await meter.send(dict(type="listen", burst_index=0, next_sequence=0))
                            task = asyncio.create_task(heartbeat(meter))
                            if case == "normal":
                                async with recording(folder / "mixer", settings):
                                    await peer.command("press")
                                    media = await six_frames(peer, meter, link)
                                    await until(
                                        peer,
                                        lambda s: s["completedChannelFreeCues"] == 1,
                                        5,
                                    )
                                raw, spans = read_audio(folder / "mixer")
                                require(
                                    grant_cue(raw, 1)["passed"] and len(spans) == 2,
                                    "Invalid mixer control",
                                )
                                result = dict(source_frames=len(media), mixer_events_ms=spans,
                                              grant_pcm=complete_grant(raw, spans), mixer_control=mixer_control)
                            elif case in ("ready", "disconnect", "switch"):
                                result = await deferred(case, folder, settings, peer, meter, link, room)
                            elif case == "capacity":
                                result = await capacity(folder, settings, peer, meter, link)
                            elif case.startswith("duration"):
                                result = await duration(case, folder, settings, peer, link)
                            elif case == "background":
                                result = await background(folder, settings, peer, meter, link, adb)
                            elif case in ("boot", "notification"):
                                result = {}
                            save(folder / "client-observations.json", result)
                        finally:
                            stopped = task is not None and task.done()
                            if task:
                                task.cancel()
                            try:
                                # Close before joining. A pong can race cancellation
                                # on Python 3.10 and leave the heartbeat running.
                                await meter.close()
                            finally:
                                if task:
                                    await asyncio.gather(task, return_exceptions=True)
                                if stopped:
                                    task.result()
                                    raise RuntimeError("Independent heartbeat stopped")
                if case == "notification":
                    result = await notification(adb, link, room, folder)
                if case == "boot":
                    result = await cold_boot(adb, link, port, room, settings, folder)
            finally:
                if any(row.split()[1:2] == ["tcp:18080"] for row in adb("reverse", "--list").splitlines()):
                    adb("reverse", "--remove", "tcp:18080")
    finally:
        await link.close()
    require(
        device
        == environment(
            settings["adb"],
            settings["serial"],
            settings["android-registration"],
            identities,
            "37.2",
        ),
        "Android build or environment changed",
    )
    save(
        folder / "result.json",
        dict(
            passed=True,
            **assignment,
            observations=result,
            originals={
                p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in folder.rglob("*")
                if p.is_file() and "grpc" not in p.parts
            },
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--case",
        choices=(
            "normal",
            "ready",
            "disconnect",
            "switch",
            "duration",
            "duration-recovery",
            "duration-recovery-sender",
            "capacity",
            "background",
            "notification",
            "boot",
        ),
        required=True,
    )
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--server", required=True)
    args = parser.parse_args()
    require(
        re.fullmatch(r"ws://127\.0\.0\.1:[0-9]+/ws", args.server),
        "Local test endpoint required",
    )
    args.directory.mkdir(parents=True, exist_ok=False)
    try:
        asyncio.run(asyncio.wait_for(run(args), 240))
    except Exception as exc:
        if (
            args.directory.exists()
            and (args.directory / "assignment.json").exists()
            and not (args.directory / "result.json").exists()
        ):
            save(
                args.directory / "failure.json",
                dict(type=type(exc).__name__, reason=str(exc)),
            )
        raise
