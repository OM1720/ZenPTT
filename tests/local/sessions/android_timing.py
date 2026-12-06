"""Qualify the Android elapsed clock and assess live capture pacing."""

import asyncio
import array
import cmath
import ctypes
import itertools
import math
import sys
import time

from common import FRAME_DURATION_MS as FRAME_MS


TRIALS = 3
# Sample beyond a burst of delayed Windows loopback replies.
PROBES_PER_ENDPOINT = 9
CLOCK_BRACKET_MS = FRAME_MS / 2
CONTROL_DELAY_MS = 4 * FRAME_MS


def grant_cue(raw, count):
    """Locate the grant tone's two simultaneous frequencies in the public mixer PCM."""
    pcm = array.array("h")
    pcm.frombytes(raw)
    rate = 48_000
    window_ms = 5
    size = rate * window_ms // 1000
    waves = [[cmath.exp(-2j * math.pi * hz * i / rate) for i in range(size)]
             for hz in (400, 1200, 680)]
    levels = []
    for offset in range(0, len(pcm) - size + 1, size):
        chunk = pcm[offset:offset + size]
        low, high, release = [abs(sum(v * w for v, w in zip(chunk, wave))) for wave in waves]
        levels.append(min(low, high) if min(low, high) > 1.5 * release else 0)
    peak = max(levels, default=0)
    spans = []
    for on, group in itertools.groupby(enumerate(levels), lambda item: item[1] > peak / 2):
        indices = [i for i, _ in group]
        if on:
            spans.append((indices[0] * window_ms, (indices[-1] + 1) * window_ms))
    durations = [end - begin for begin, end in spans]
    spaces = [b[0] - a[1] for a, b in zip(spans, spans[1:])]
    return dict(passed=len(spans) == count and all(abs(ms - 100) <= FRAME_MS for ms in durations + spaces),
                durations_ms=durations, gaps_ms=spaces, window_ms=window_ms)


async def observe_clock(peer):
    timer = ctypes.WinDLL("winmm") if sys.platform == "win32" else None
    if timer is not None and timer.timeBeginPeriod(1) != 0:
        raise RuntimeError("Could not request the 1 ms Android observer timer")
    try:
        return await sample_clock(peer)
    finally:
        if timer is not None:
            timer.timeEndPeriod(1)


async def sample_clock(peer):
    host_clock = time.get_clock_info("perf_counter")
    tick = math.ceil(host_clock.resolution * 1_000_000_000)

    async def point():
        earliest = time.perf_counter_ns()
        device = await peer.command("clock")
        latest = time.perf_counter_ns()
        return dict(host_before_ns=earliest, host_after_ns=latest,
                    device_ns=device["elapsedNs"], pid=device["pid"])

    async def pair(extra_ms):
        first = [await point() for _ in range(PROBES_PER_ENDPOINT)]
        wait_start = time.perf_counter_ns()
        await asyncio.sleep(CONTROL_DELAY_MS / 1000)
        injection = None
        if extra_ms:
            before_wait = time.perf_counter_ns()
            await asyncio.sleep(extra_ms / 1000)
            injection = [before_wait, time.perf_counter_ns()]
        wait_end = time.perf_counter_ns()
        second = [await point() for _ in range(PROBES_PER_ENDPOINT)]
        return dict(first=first, second=second, injection_ns=injection,
                    wait_start_ns=wait_start, wait_end_ns=wait_end)

    # Allow the instrumented ADB path to settle before the timed trials.
    transport_warm_up = []
    for _ in range(12):
        transport_warm_up.append([await point() for _ in range(PROBES_PER_ENDPOINT)])
        await asyncio.sleep(CONTROL_DELAY_MS / 1000)
    warm_up = await pair(0)
    trials = []
    arms = (("a0", 0), ("a1", 0), ("delay", CONTROL_DELAY_MS))
    for index in range(TRIALS):
        order = arms[index:] + arms[:index]
        trials.append({name: await pair(extra_ms) for name, extra_ms in order})
    return dict(host_clock=host_clock.implementation, host_resolution_ns=tick,
                transport_warm_up=transport_warm_up, warm_up=warm_up, trials=trials)


def qualify_clock(original):
    def interval(pair):
        first, second = pair["first"], pair["second"]

        def width(point):
            return point["host_after_ns"] - point["host_before_ns"]

        a, b = min(first, key=width), min(second, key=width)
        tick = original["host_resolution_ns"]
        lo = (b["host_before_ns"] - a["host_after_ns"] - 2 * tick) / 1e6
        hi = (b["host_after_ns"] - a["host_before_ns"] + 2 * tick) / 1e6
        elapsed = (b["device_ns"] - a["device_ns"]) / 1e6
        start, end = pair["wait_start_ns"], pair["wait_end_ns"]
        # Translate both ends to the recorded wait boundaries. This shifts the
        # elapsed value and its bounds equally, preserving their uncertainty.
        before_wait_ns = start - a["host_after_ns"] + width(a) / 2
        after_wait_ns = b["host_before_ns"] - end + width(b) / 2
        outside_ms = (before_wait_ns + after_wait_ns) / 1e6
        injection = pair["injection_ns"]
        applied = 0.0
        ok = (len(first) == len(second) == PROBES_PER_ENDPOINT and
              len({point["pid"] for point in first + second}) == 1 and
              all(width(point) >= 0 for point in first + second) and
              all(p["host_after_ns"] <= q["host_before_ns"]
                  for batch in (first, second) for p, q in zip(batch, batch[1:])) and
              first[-1]["host_after_ns"] <= start < end <= second[0]["host_before_ns"] and
              0 < lo <= elapsed <= hi and hi - lo <= CLOCK_BRACKET_MS)
        if injection is not None:
            begin_delay, end_delay = injection
            ok = ok and start <= begin_delay < end_delay <= end
            applied = (end_delay - begin_delay) / 1e6
        return dict(elapsed_ms=elapsed, host_bounds_ms=[lo, hi],
                    probe_overhead_ms=outside_ms, wait_elapsed_ms=elapsed - outside_ms,
                    wait_bounds_ms=[lo - outside_ms, hi - outside_ms],
                    error_ms=elapsed - (lo + hi) / 2, applied_wait_ms=applied, passed=ok,
                    selected_probes=[first.index(a), second.index(b)])

    trials = []
    for row in original["trials"]:
        result = {arm: interval(pair) for arm, pair in row.items()}
        a0, a1, delayed = (result[arm] for arm in ("a0", "a1", "delay"))
        a0_lo, a0_hi = a0["wait_bounds_ms"]
        a1_lo, a1_hi = a1["wait_bounds_ms"]
        delay_lo, delay_hi = delayed["wait_bounds_ms"]
        effect_lo = delay_lo - (a0_hi + a1_hi) / 2
        effect_hi = delay_hi - (a0_lo + a1_lo) / 2
        aa_ms = a1["error_ms"] - a0["error_ms"]
        effect_ms = delayed["wait_elapsed_ms"] - (a0["wait_elapsed_ms"] + a1["wait_elapsed_ms"]) / 2
        trials.append(dict(arms=result, aa_ms=aa_ms,
                           wait_aa_ms=a1["wait_elapsed_ms"] - a0["wait_elapsed_ms"],
                           raw_aa_ms=a1["elapsed_ms"] - a0["elapsed_ms"], effect_ms=effect_ms,
                           effect_error_ms=effect_ms - (effect_lo + effect_hi) / 2,
                           host_effect_bounds_ms=[effect_lo, effect_hi]))
    passed = len(trials) == TRIALS and all(
        all(arm["passed"] for arm in sample["arms"].values()) and
        abs(sample["aa_ms"]) <= CLOCK_BRACKET_MS and
        sample["arms"]["a0"]["applied_wait_ms"] == sample["arms"]["a1"]["applied_wait_ms"] == 0 and
        abs(sample["arms"]["delay"]["applied_wait_ms"] - CONTROL_DELAY_MS) <= FRAME_MS and
        sample["host_effect_bounds_ms"][0] >= FRAME_MS
        for sample in trials
    )
    return dict(passed=passed, trials=trials, max_host_bracket_ms=CLOCK_BRACKET_MS,
                controlled_delay_ms=CONTROL_DELAY_MS, resolution_ms=FRAME_MS)


def capture_pacing(native):
    events = native["capture"]["events"]
    presses = [event for event in events if event["event"] == "ptt_press"]
    starts = [event for event in events if event["event"] == "encoder_started"]
    ready = [event for event in events if event["event"] == "encoder_ready"]
    count = native["sourceFrames"]
    if (len(presses) != 1 or count < 2 or len(starts) != count or len(ready) != count or
            len({event["capture_id"] for event in starts + ready}) != 1 or
            [event["produced_index"] for event in starts] != list(range(count))):
        raise ValueError("Capture pacing originals differ from the single observed transmission")
    gaps = [b["elapsed_ms"] - a["elapsed_ms"] for a, b in zip(starts, starts[1:])]
    return dict(passed=all(gap >= FRAME_MS for gap in gaps), min_interval_ms=FRAME_MS,
                device_timestamp_resolution_ms=1, encoder_start_gaps_ms=gaps,
                ptt_to_first_encoded_ms=ready[0]["elapsed_ms"] - presses[0]["elapsed_ms"])
