"""Capture or assess one Android acoustic route using a shared-clock stereo recorder."""

import argparse
import array
import hashlib
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
import time
import wave


LIMIT_MS = 400  # docs/PRODUCT.md, Conversation quality
STEP_MS = 5
PRECISION_MS = 20  # resolve one media frame on the bench
CONFIDENCE = 0.95


def digest(data):
    return hashlib.sha256(data).hexdigest()


def envelopes(path, channels):
    """Short-time RMS tolerates microphone gain, phase and codec changes."""
    with wave.open(str(path), "rb") as wav:
        rate = wav.getframerate()
        count = wav.getnframes()
        if (wav.getnchannels() != channels or wav.getsampwidth() != 2
                or rate % (1000 // STEP_MS) or not 8000 <= rate <= 96000
                or not 0 < count <= 30 * rate):
            raise ValueError(f"Expected bounded PCM16 with {channels} channel(s): {path}")
        raw = wav.readframes(count)
    if len(raw) != count * channels * 2:
        raise ValueError(f"Truncated WAV: {path}")
    pcm = array.array("h", raw)
    if sys.byteorder != "little":
        pcm.byteswap()
    block = rate * STEP_MS // 1000
    result = []
    for channel in range(channels):
        values = pcm[channel::channels]
        result.append([math.sqrt(sum(v * v for v in values[i:i + block]) / block)
                       for i in range(0, len(values) - block + 1, block)])
    return result, rate


def locate(reference, observed):
    mean = statistics.mean(reference)
    ref = [x - mean for x in reference]
    norm = math.sqrt(sum(x * x for x in ref))
    width = len(ref)
    if norm == 0 or len(observed) < width:
        raise ValueError("The stimulus needs a distinctive envelope and a longer recording")
    scores = []
    for i in range(len(observed) - width + 1):
        window = observed[i:i + width]
        total = sum(window)
        variance = sum(x*x for x in window) - total*total / width
        scores.append(sum(a*b for a, b in zip(ref, window)) / (norm * math.sqrt(variance))
                      if variance > 0 else 0.0)
    best = max(range(len(scores)), key=scores.__getitem__)
    rival = max((v for i, v in enumerate(scores) if abs(i - best) * STEP_MS >= 30), default=0)
    # Reject silence, a weak match or an ambiguous second copy.
    if scores[best] < 0.8:
        return None
    if scores[best] - rival < 0.08:
        raise ValueError("Ambiguous or repeated speech event")
    if best == 0 or best == len(scores) - 1:
        raise ValueError("Event touches the acquisition boundary")
    return best * STEP_MS


def quantile95(values):
    return sorted(values)[math.ceil(0.95 * len(values)) - 1] if values else None


def binomial_tail(n, counts):
    # Exact binomial model at the boundary where 95 percent arrive on time.
    return sum(math.exp(math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n-k + 1)
                        + k * math.log(.95) + (n-k) * math.log(.05)) for k in counts)


def decide(delays, uncertainty):
    matched = [x for x in delays if x is not None]
    n = len(delays)
    on_time = sum(x + uncertainty <= LIMIT_MS for x in matched)
    late = sum(x - uncertainty > LIMIT_MS for x in matched)
    # Keep unmatched and boundary observations unresolved in both decisions.
    verdict = "inconclusive"
    if n and binomial_tail(n, range(on_time, n+1)) <= 1 - CONFIDENCE:
        verdict = "pass"
    elif n and binomial_tail(n, range(n-late+1)) <= 1 - CONFIDENCE:
        verdict = "fail"
    return dict(verdict=verdict, trials=n, matched=len(matched), unmatched=n-len(matched),
                matched_p95_ms=quantile95(matched), definitely_on_time=on_time,
                definitely_late=late, one_sided_confidence=CONFIDENCE)


def assess(manifest, calibration_only=False):
    spec = json.loads(manifest.read_bytes())
    if spec["direction"] not in ("android-send", "android-receive") or not spec["route"].strip():
        raise ValueError("Identify one Android direction and actual audio route")
    root = manifest.parent
    files = {}

    def bind(name):
        path = root / name
        data = path.read_bytes()
        if not data:
            raise ValueError(f"Empty evidence: {name}")
        files[name] = digest(data)
        return path

    for key in ("setup_record", "network_trace", "apk"):
        bind(spec[key])
    setup = json.loads((root / spec["setup_record"]).read_bytes())
    if (setup["scope"] not in ("physical", "reader-control")
            or setup["android_sdk_full"] != "37.2" or setup["direction"] != spec["direction"]
            or setup["route"] != spec["route"] or setup["apk_sha256"] != files[spec["apk"]]
            or setup["network_trace_sha256"] != files[spec["network_trace"]]):
        raise ValueError("Setup record does not match the Android 17 route, APK or trace")
    (reference,), _ = envelopes(bind(spec["stimulus"]), 1)
    if not 40 <= len(reference) <= 500:
        raise ValueError("Use a distinctive 0.2 to 2.5 second speech excerpt")
    seen = set()
    observations = []
    common_rate = None

    def observe(name):
        nonlocal common_rate
        path = bind(name)
        if files[name] in seen:
            raise ValueError(f"Recording reused: {name}")
        seen.add(files[name])
        (left, right), rate = envelopes(path, 2)
        if common_rate is not None and common_rate != rate:
            raise ValueError("The recorder rate changed after calibration")
        common_rate = rate
        source, output = locate(reference, left), locate(reference, right)
        if source is None:
            raise ValueError(f"Missing or ambiguous source event: {name}")
        delay = None if output is None else output - source
        observations.append(dict(file=name, source_ms=source, output_ms=output, delay_ms=delay))
        return delay

    if len(spec["calibration"]) < 3:
        raise ValueError("Require three independent calibration runs")
    errors = []
    run_means = []
    spreads = []
    for run in spec["calibration"]:
        # Muted far-end output must not pick up the near-end stimulus acoustically.
        if observe(run["muted"]) is not None:
            raise ValueError("Acoustic isolation control failed")
        signed = []
        for key, expected in (("zero", 0), ("delayed", LIMIT_MS)):
            if len(run[key]) < 3:
                raise ValueError("Require three repeats of each known effect per run")
            for name in run[key]:
                measured = observe(name)
                if measured is None:
                    raise ValueError(f"Missing calibration event: {name}")
                signed.append(measured - expected)
        errors.extend(signed)
        run_means.append(statistics.mean(signed))
        spreads.append(max(signed) - min(signed))
    instrument = spec["instrument_uncertainty_ms"]
    if isinstance(instrument, bool) or not math.isfinite(instrument) or instrument < 0:
        raise ValueError("Invalid instrument uncertainty")
    uncertainty = max(map(abs, errors)) + 2 * STEP_MS + instrument
    if uncertainty > PRECISION_MS:
        raise ValueError(f"Calibration uncertainty {uncertainty:g} ms exceeds bench resolution")
    result = dict(verdict="qualified")
    if not calibration_only:
        delays = [observe(name) for name in spec["trials"]]
        if not delays or any(x is not None and x < -uncertainty for x in delays):
            raise ValueError("Missing trials or reversed acoustic endpoints")
        result = decide(delays, uncertainty)
    return dict(**result, scope=setup["scope"],
                product_verdict=result["verdict"] if setup["scope"] == "physical" and not calibration_only
                else "unmeasured",
                route=spec["route"], direction=spec["direction"],
                limit_ms=LIMIT_MS, uncertainty_ms=uncertainty, calibration_errors_ms=errors,
                within_run_spreads_ms=spreads, between_run_mean_spread_ms=max(run_means)-min(run_means),
                observations=observations, input_sha256=files, manifest_sha256=digest(manifest.read_bytes()),
                method_sha256=digest(Path(__file__).read_bytes()))


def capture(device, stimulus, output, seconds):
    envelopes(stimulus, 1)
    with wave.open(str(stimulus), "rb") as wav:
        duration = wav.getnframes() / wav.getframerate()
    if not duration + 3 <= seconds <= 30:
        raise ValueError("Allow at least three seconds of acquisition margin, up to 30 seconds")
    if output.exists():
        raise FileExistsError(output)
    # Request stereo on the physical input. Upmixing mono would give a false zero.
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-n", "-f", "dshow",
           "-sample_rate", "48000", "-channels", "2", "-sample_size", "16", "-i", "audio=" + device,
           "-t", str(seconds), "-c:a", "pcm_s16le", "-flush_packets", "1", "-f", "wav", str(output)]
    recorder = subprocess.Popen(cmd)
    try:
        deadline = time.monotonic() + 10
        while not output.exists() or output.stat().st_size < 48000:
            if recorder.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("Stereo recorder did not deliver baseline samples")
            time.sleep(.025)
        subprocess.run(["ffplay", "-nodisp", "-autoexit", "-loglevel", "error",
                        str(stimulus)], stdin=subprocess.DEVNULL, check=True, timeout=seconds)
        if recorder.wait(timeout=seconds + 5):
            raise RuntimeError("Stereo recording failed")
        envelopes(output, 2)
        with wave.open(str(output), "rb") as wav:
            if wav.getframerate() != 48000 or abs(wav.getnframes()/48000 - seconds) > STEP_MS/1000:
                raise ValueError("Recorder did not deliver the complete requested acquisition")
    finally:
        if recorder.poll() is None:
            recorder.kill()
        recorder.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    record = sub.add_parser("capture")
    record.add_argument("device")
    record.add_argument("stimulus", type=Path)
    record.add_argument("output", type=Path)
    record.add_argument("--seconds", type=float, default=6)
    for action in ("qualify", "assess"):
        review = sub.add_parser(action)
        review.add_argument("manifest", type=Path)
        review.add_argument("report", type=Path)
    args = parser.parse_args()
    if args.action == "capture":
        capture(args.device, args.stimulus, args.output, args.seconds)
        return 0
    report = assess(args.manifest, calibration_only=args.action == "qualify")
    with args.report.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
    print(report["verdict"], "product:", report["product_verdict"])
    return 0 if report["verdict"] in ("pass", "qualified") else 1


if __name__ == "__main__":
    sys.exit(main())
