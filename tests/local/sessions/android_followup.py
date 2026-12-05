"""Additional Android 17 scenarios using the real service and public mixer."""

import asyncio
import base64
import bisect
import hashlib
import itertools
import json
import math
import re
import time

from android_review import samples
from android_timing import grant_cue
from common import FRAME_DURATION_MS, save


IDLE_SECONDS = 600
PTT_TIMEOUT_MS = 5000
TAP_INTERVAL_MS = 800
REJECTION = "Connection unavailable — release and press PTT again."


async def until(peer, predicate, timeout, interval=.05):
    deadline = time.monotonic() + timeout
    state = None
    while time.monotonic() < deadline:
        state = await peer.command("state")
        if predicate(state):
            return state
        await asyncio.sleep(interval)
    raise TimeoutError(f"Android state did not reach the expected boundary: {state}")


def screen_status(adb, *, locked_display_off=False):
    power = adb("shell", "dumpsys", "power")
    services = adb("shell", "dumpsys", "activity", "services", "app.zenptt")
    policy = adb("shell", "dumpsys", "window", "policy")
    keyguard = bool(re.search(r"\b(?:showing|mShowingLockscreen|mKeyguardShowing)=true\b", policy))
    asleep = "mWakefulness=Asleep" in power
    if locked_display_off and keyguard and re.search(r"(?m)^\s*mWakefulness=Dozing\s*$", power):
        # Pixel can remain in Dozing with its primary display completely off.
        controllers = re.split(r"(?m)^\s*Display Power Controller:\s*$", adb("shell", "dumpsys", "display"))
        for controller in controllers[1:]:
            display_id = re.search(r"(?m)^\s*mDisplayId=(\d+)\s*$", controller)
            if display_id and display_id[1] == "0":
                asleep = bool(re.search(r"(?m)^\s*mScreenState=OFF\s*$", controller))
                break
    return dict(asleep=asleep, keyguard=keyguard,
                foreground="PttForegroundService" in services and "isForeground=true" in services)


async def preflight(folder, mode, peer, snapshot, adb):
    start = await peer.command("clock")
    initial = await peer.command("state")
    if mode == "locked":
        adb("shell", "input", "keyevent", "KEYCODE_SLEEP")
        await asyncio.sleep(2 * snapshot["audio_policy"]["resume_window_ms"] / 1000)
        state = await peer.command("state")
        screen = screen_status(adb)
        if not all(screen.values()) or state["status"] != "Ready":
            raise ValueError(f"Lock and foreground-service precondition failed: {screen}")
    else:
        if initial["audioRoute"] != "Phone":
            initial = await until(peer, lambda s: s["audioRoute"] == "Phone", 10)
        state = await until(peer, lambda s: s["audioRoute"] == "Standby" and s["audioMode"] == 0, 630, 4)
        screen = None
    end = await peer.command("clock")
    save(folder / "android-preflight.json", dict(start=start, end=end, initial=initial,
                                                state=state, screen=screen, snapshot=snapshot))


async def queued_attempts(folder, peer):
    offline = folder / "link-offline"
    attempts = []
    for hold_ms in (1200, PTT_TIMEOUT_MS):
        offline.touch(exist_ok=False)
        try:
            await until(peer, lambda s: s["status"] == "Reconnecting", 5)
            before = await peer.command("clock")
            press_start_us = time.time_ns() // 1000
            await peer.command("press")
            press_end_us = time.time_ns() // 1000
            if hold_ms == PTT_TIMEOUT_MS:
                state = await until(peer, lambda s: s["pttError"] == REJECTION, 7)
            else:
                await asyncio.sleep(hold_ms / 1000)
                state = await peer.command("state")
                await peer.command("release")
                await asyncio.sleep(1.25)
            end = await peer.command("clock")
        finally:
            offline.unlink()
        ready = await until(peer, lambda s: s["status"] == "Ready", 12)
        # Keep the expired physical hold through recovery and observe the wire
        # before explicitly releasing and starting a fresh positive-control PTT.
        await asyncio.sleep(.6)
        wire = await peer.command("wire")
        await peer.command("release")
        attempts.append(dict(hold_ms=hold_ms, before=before, end=end, state=state, ready=ready,
                             press_host_us=[press_start_us, press_end_us], wire=wire))
    save(folder / "android-queued-attempts.json", attempts)


def segments(raw):
    """Measure mixer events using a 5 ms RMS gate above the qualified silence floor."""
    values = samples(raw)
    block = 48000 * 5 // 1000
    spans = []
    start = None
    for i in range(0, len(values) - block + 1, block):
        rms = math.sqrt(sum(v*v for v in values[i:i+block]) / block)
        ms = i // block * 5
        if rms >= 32:
            if start is None:
                start = ms
        elif start is not None:
            spans.append((start, ms - start))
            start = None
    if start is not None:
        raise ValueError("Mixer event was truncated")
    return spans


def mixer_onsets_us(raw, spans, capture):
    """Locate observed PCM onsets on the emulator packet clock across capture gaps."""
    packets = capture["packets"]
    if (capture["format"] != "s16le/48000/mono" or not capture["closed"] or
            not capture["stop_requested"] or capture["rpc_end"] != ["CANCELLED"] or
            capture["sha256"] != hashlib.sha256(raw).hexdigest() or not packets or
            any(p["bytes"] <= 0 or p["bytes"] % 2 for p in packets) or
            any(b["timestamp_us"] < a["timestamp_us"] for a, b in zip(packets, packets[1:]))):
        raise ValueError("Invalid Android mixer packet recording")
    ends = list(itertools.accumulate(p["bytes"] // 2 for p in packets))
    if ends[-1] != capture["samples"] or ends[-1] * 2 != len(raw):
        raise ValueError("Android mixer packets do not account for the recorded samples")
    onsets = []
    for at_ms, _ in spans:
        sample = at_ms * 48
        i = bisect.bisect_right(ends, sample)
        onsets.append(packets[i]["timestamp_us"] - round((ends[i] - sample) * 1000 / 48))
    return onsets


def dominant_rejection(raw, at_ms, length_ms):
    count = 48000 * length_ms // 1000
    offset = 48000 * at_ms // 1000
    signal = samples(raw[2*offset:2*(offset+count)])

    def energy(hz):
        step = 2 * math.pi * hz / 48000
        return math.hypot(sum(value * math.cos(i*step) for i, value in enumerate(signal)),
                          sum(value * math.sin(i*step) for i, value in enumerate(signal)))

    return energy(360) > 3 * max(energy(300), energy(420), 1)


def text_messages(wire, event):
    return [json.loads(base64.b64decode(row["base64"], validate=True))
            for row in wire["events"] if row["event"] == event]


def timer_observations(events):
    attempts = []
    for event in events:
        detail, at = event["detail"], event["atMs"]
        if event["phase"] == "Queued":
            attempts.append(dict(origin_ms=at, due_offsets_ms=[], dispatch_lateness_ms=[],
                                 audio_track_play_offsets_ms=[], rejection_play_offset_ms=None))
        elif detail.startswith("queued_cue dispatched") and attempts:
            due = int(detail.rsplit("=", 1)[1])
            attempts[-1]["due_offsets_ms"].append(due - attempts[-1]["origin_ms"])
            attempts[-1]["dispatch_lateness_ms"].append(at - due)
        elif detail.startswith("indicator play_returned") and attempts:
            if event["indicator"] == "PttQueued":
                attempts[-1]["audio_track_play_offsets_ms"].append(at - attempts[-1]["origin_ms"])
            elif event["indicator"] == "PttRejected":
                attempts[-1]["rejection_play_offset_ms"] = at - attempts[-1]["origin_ms"]
    return attempts


def review(folder, mode, base):
    def read(name):
        return json.loads((folder / name).read_bytes())

    if base.get("case_status") != "pass":
        return dict(passed=False, reason="Independent v5 or PCM baseline failed")
    native = read("android-native.json")
    raw = (folder / "android-output.s16le").read_bytes()
    if mode == "queued":
        attempts = read("android-queued-attempts.json")
        timer = timer_observations(read("android-cue-timing.json"))
        no_request = all(not any(msg["type"] == "ptt_request" for msg in
                                 text_messages(a["wire"], "send_text")) for a in attempts)
        spans = segments(raw)
        fresh_grant = grant_cue(raw, 1)
        grant_start = next((at for at, length in spans if 90 <= length <= 120), None)
        queued = [(at, length) for at, length in spans if grant_start is None or at < grant_start]
        taps = [at for at, length in queued if 10 <= length <= 45]
        rejection = [(at, length) for at, length in queued if 50 <= length <= 85]
        expired = taps[2:]
        allowance = 3 * FRAME_DURATION_MS
        capture = read("android-output.json")
        onsets = dict(zip((at for at, _ in spans), mixer_onsets_us(raw, spans, capture)))
        def elapsed_ms(first, last):
            return (onsets[last] - onsets[first]) / 1000

        intervals = [elapsed_ms(expired[0], at) for at in expired]
        first_after_press = []
        if len(taps) == 9:
            for at, attempt in zip((taps[0], taps[2]), attempts):
                if "press_host_us" in attempt:
                    first_after_press.append([(onsets[at] - bound) / 1000
                                              for bound in reversed(attempt["press_host_us"])])
        expiry_ms = (attempts[1]["end"]["elapsedNs"] - attempts[1]["before"]["elapsedNs"]) / 1e6
        passed = (grant_start is not None and fresh_grant["passed"] and no_request
                  and len(queued) == 11 and len(taps) == 9 and len(rejection) == 2
                  and taps[-1] < rejection[0][0]
                  and all(dominant_rejection(raw, at, length) for at, length in rejection)
                  and attempts[0]["state"]["pttError"] != REJECTION
                  and attempts[1]["state"]["pttError"] == REJECTION
                  and abs(elapsed_ms(taps[0], taps[1]) - TAP_INTERVAL_MS) <= allowance
                  and all(abs(at - i*TAP_INTERVAL_MS) <= allowance for i, at in enumerate(intervals))
                  and abs(elapsed_ms(expired[0], rejection[0][0]) - PTT_TIMEOUT_MS) <= allowance
                  and abs(elapsed_ms(rejection[0][0], rejection[1][0]) - 120) <= FRAME_DURATION_MS
                  and PTT_TIMEOUT_MS - FRAME_DURATION_MS <= expiry_ms <= PTT_TIMEOUT_MS + 250)
        timer_ok = (len(timer) == 2 and timer[0]["due_offsets_ms"] == [0, TAP_INTERVAL_MS]
                    and timer[0]["rejection_play_offset_ms"] is None
                    and timer[1]["due_offsets_ms"] == [i * TAP_INTERVAL_MS for i in range(7)]
                    and len(timer[1]["audio_track_play_offsets_ms"]) == 7
                    and timer[1]["rejection_play_offset_ms"] is not None)
        return dict(passed=passed and timer_ok, timer_passed=timer_ok, mixer_passed=passed,
                    timer=timer, no_stale_request=no_request, mixer_events_ms=spans,
                    first_tap_after_press_bounds_ms=first_after_press,
                    pcm_tap_offsets_ms=[at - expired[0] for at in expired],
                    expired_tap_offsets_ms=intervals, expiry_observed_ms=expiry_ms,
                    fresh_grant=fresh_grant)
    pre = read("android-preflight.json")
    messages = text_messages(native["wire"], "receive_text")
    original = pre["snapshot"]
    memberships = [m for m in messages if m["type"] == "snapshot"]
    commands = text_messages(native["wire"], "send_text")
    same = ([m["type"] for m in commands if m["type"] in ("join", "resume")] == ["join"]
            and bool(memberships)
            and all(m[k] == original[k] for m in memberships
                    for k in ("member_id", "generation", "channel_incarnation_id")))
    elapsed = (pre["end"]["elapsedNs"] - pre["start"]["elapsedNs"]) / 1e9
    if mode == "locked":
        after = read("android-screen-after.json")
        resume = original["audio_policy"]["resume_window_ms"]
        return dict(passed=same and elapsed * 1000 > resume and all(after.values()),
                    original_membership=same, preflight_seconds=elapsed, resume_window_ms=resume,
                    pre_screen=pre["screen"], post_screen=after)
    sleep = IDLE_SECONDS - 5 <= elapsed <= IDLE_SECONDS + 15 and pre["state"]["audioRoute"] == "Standby"
    if mode == "sleep-receive":
        # Exact mixer comparison already requires speech starting at frame zero
        # and only the channel-free cue after all speech.
        return dict(passed=sleep and same, idle_seconds=elapsed, original_membership=same,
                    complete_output=base["android_output"])
    signal = grant_cue(raw, 3)
    gaps = signal["gaps_ms"]
    tones = signal["durations_ms"]
    passed = (sleep and same and len(tones) == 3 and len(gaps) == 2
              and all(abs(ms - 100) <= FRAME_DURATION_MS for ms in [*tones, gaps[0]])
              and gaps[1] >= 300)
    return dict(passed=passed, idle_seconds=elapsed, original_membership=same,
                tone_ms=tones, gaps_ms=gaps)
