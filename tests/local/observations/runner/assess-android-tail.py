"""Independent PCM oracle for the selected native-tail signal; no codec or target run."""

import hashlib
import math
import statistics
import struct

PROFILE = "android-tail-marker-v1"
FREQUENCIES = (1300, 1700, 2300, 3100, 1900)
LEVELS = (0.2, 0.7, 0.35, 0.9, 0.15, 0.55, 0.8, 0.3)


def reference(rate):
    """Independent definition: 1.9 s envelope followed by five distinct 20 ms tones."""
    result = []
    for index in range(rate * 2):
        frame, sample = divmod(index, rate // 50)
        if frame >= 95:
            amplitude, frequency, phase_sample = 9000, FREQUENCIES[frame - 95], sample
        else:
            block = index // (rate // 4)
            amplitude = 12000 * LEVELS[block]
            frequency, phase_sample = (700 if block % 2 == 0 else 1100), index
        result.append(int(amplitude * math.sin(2 * math.pi * frequency * phase_sample / rate)))
    return result


def samples(data, length):
    if len(data) != length * 2:
        raise ValueError("PCM duration differs; padding/trimming is forbidden")
    return struct.unpack("<" + "h" * length, data)


def tone_fraction(values, frequency):
    """Least-squares sine/cosine energy; phase and moderate gain are immaterial."""
    mean = statistics.fmean(values)
    centered = [value - mean for value in values]
    sine = [math.sin(2 * math.pi * frequency * i / 48000) for i in range(len(values))]
    cosine = [math.cos(2 * math.pi * frequency * i / 48000) for i in range(len(values))]
    # Center the basis too, so DC cannot masquerade as tone energy.
    sm, cm = statistics.fmean(sine), statistics.fmean(cosine)
    sine, cosine = [s - sm for s in sine], [c - cm for c in cosine]
    ss, cc = sum(s*s for s in sine), sum(c*c for c in cosine)
    sc = sum(s*c for s, c in zip(sine, cosine))
    ys = sum(y*s for y, s in zip(centered, sine))
    yc = sum(y*c for y, c in zip(centered, cosine))
    total = sum(y*y for y in centered)
    if total == 0:
        return 0.0
    a, b = (ys*cc - yc*sc)/(ss*cc - sc*sc), (yc*ss - ys*sc)/(ss*cc - sc*sc)
    return max(0.0, min(1.0, (a*ys + b*yc)/total))


def rms(values):
    return math.sqrt(statistics.fmean(value * value for value in values))


def assess(source, rendered):
    original, output = samples(source, 32000), samples(rendered, 96000)
    if max(abs(a-b) for a, b in zip(original, reference(16000))) > 1:
        raise ValueError("Source PCM is not the independently specified marker profile")
    gains, prefix, levels = [], [], []
    competitors = (*FREQUENCIES, 700, 1100)
    # Fixed interior windows: no tail-driven lag fit, dynamic crop or threshold tuning.
    for block in range(8):
        start = block * 12000 + 4800
        window = output[start:start + 1536]
        frequency = 700 if block % 2 == 0 else 1100
        fraction = tone_fraction(window, frequency)
        if fraction <= max(tone_fraction(window, f) for f in competitors if f != frequency):
            raise ValueError("Prefix spectrum differs at block " + str(block))
        levels.append(rms(window))
        gains.append(levels[-1] / (12000 * LEVELS[block] / math.sqrt(2)))
        prefix.append(fraction)
    gain = statistics.median(gains)
    ordered = sorted(range(len(LEVELS)), key=LEVELS.__getitem__)
    if any(levels[a] >= levels[b] for a, b in zip(ordered, ordered[1:])):
        raise ValueError("Prefix envelope/gain differs")
    markers = []
    for index, frequency in enumerate(FREQUENCIES):
        # Last 4 ms of each 20 ms marker. No accepting a nearby earlier frame.
        start = (95 + index) * 960 + 768
        window = output[start:start + 192]
        powers = {f: tone_fraction(window, f) for f in competitors}
        other = max(value for f, value in powers.items() if f != frequency)
        relative_gain = rms(window)/(9000/math.sqrt(2))/gain
        if powers[frequency] <= other:
            raise ValueError("Missing/wrong/repeated tail marker at frame " + str(95 + index))
        markers.append(dict(frame=95+index, frequency_hz=frequency, start_sample=start,
                            sample_count=192, tone_fraction=powers[frequency],
                            competing_fraction=other, relative_gain=relative_gain))
    return dict(status="passed", signal_profile=PROFILE, prefix_fractions=prefix, gain=gain,
                markers=markers, source_pcm_sha256=hashlib.sha256(source).hexdigest(),
                rendered_pcm_sha256=hashlib.sha256(rendered).hexdigest(), product_gate_pass=False,
                scope="Independent software PCM marker evidence; requires matching trace, consumed head, job/APK/profile and full gate")
