"""Independent clock fixtures for the Android wait-window calibration."""

import unittest

from android_timing import qualify_clock


def arm(extra_ms, fastest, minimum_ms=1):
    tick = 1_000_000
    at = 100 * tick

    def batch(index):
        nonlocal at
        samples = []
        for i in range(9):
            duration = (minimum_ms if i == index else minimum_ms + 6) * tick
            samples.append(dict(host_before_ns=at, host_after_ns=at + duration,
                                device_ns=at + duration // 2 + 123 * tick, pid=7))
            at += duration + tick
        return samples

    first = batch(fastest[0])
    start = at
    at += (80 + extra_ms) * tick
    end = at
    at += 2 * tick
    second = batch(fastest[1])
    return dict(first=first, second=second, wait_start_ns=start, wait_end_ns=end,
                injection_ns=[start + 80 * tick, end] if extra_ms else None)


def controls(extra_ms=80, minimum_ms=1):
    return dict(host_resolution_ns=1, trials=[
        dict(a0=arm(0, (0, 8), minimum_ms), a1=arm(0, (2, 7), minimum_ms),
             delay=arm(extra_ms, (8, 0), minimum_ms)) for _ in range(3)
    ])


class AndroidWaitClockTest(unittest.TestCase):
    def test_zero_and_known_delay_with_displaced_probes(self):
        report = qualify_clock(controls())
        self.assertTrue(report["passed"])
        for trial in report["trials"]:
            self.assertEqual(trial["wait_aa_ms"], 0)
            self.assertEqual(trial["effect_ms"], 80)
            self.assertNotEqual(trial["raw_aa_ms"], 0)
            self.assertLess(trial["arms"]["delay"]["elapsed_ms"], trial["arms"]["a0"]["elapsed_ms"])
            for name, result in trial["arms"].items():
                self.assertEqual(result["wait_elapsed_ms"], 160 if name == "delay" else 80)
                lo, hi = result["wait_bounds_ms"]
                self.assertAlmostEqual(hi - lo, 2.000004)
                self.assertAlmostEqual(result["host_bounds_ms"][1] - result["host_bounds_ms"][0], hi - lo)

    def test_reported_insertion_without_observed_effect_fails(self):
        data = controls(extra_ms=0)
        for row in data["trials"]:
            delay = row["delay"]
            delay["injection_ns"] = [delay["wait_start_ns"], delay["wait_end_ns"]]
        report = qualify_clock(data)
        self.assertFalse(report["passed"])
        self.assertEqual(report["trials"][0]["effect_ms"], 0)

    def test_wide_bracket_and_inconsistent_device_clock_fail(self):
        self.assertFalse(qualify_clock(controls(minimum_ms=6))["passed"])
        data = controls()
        for point in data["trials"][0]["a0"]["second"]:
            point["device_ns"] += 8_000_000
        self.assertFalse(qualify_clock(data)["passed"])

    def test_wait_must_lie_between_the_two_probe_batches(self):
        data = controls()
        row = data["trials"][0]["a0"]
        row["wait_start_ns"] = row["first"][-1]["host_before_ns"]
        self.assertFalse(qualify_clock(data)["passed"])
