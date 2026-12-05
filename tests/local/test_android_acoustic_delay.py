"""Independent reader controls; generated PCM has no product acceptance credit."""

import array
import json
import math
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
import wave

import android_acoustic_delay as meter


RATE = 8000


def wav(path, channels, data):
    with wave.open(str(path), "wb") as out:
        out.setparams((channels, 2, RATE, 0, "NONE", "not compressed"))
        samples = array.array("h", data)
        if sys.byteorder != "little":
            samples.byteswap()
        out.writeframes(samples.tobytes())


class AcousticDelayTest(unittest.TestCase):
    def test_percentile_and_sampling_uncertainty(self):
        self.assertEqual("inconclusive", meter.decide([300] * 58, 10)["verdict"])
        self.assertEqual("pass", meter.decide([300] * 59, 10)["verdict"])
        self.assertEqual("inconclusive", meter.decide([395] * 60, 10)["verdict"])
        self.assertEqual("fail", meter.decide([425] * 60, 10)["verdict"])
        missing = meter.decide([320] * 40 + [None] * 20, 10)
        self.assertEqual((320, 20, "inconclusive"),
                         (missing["matched_p95_ms"], missing["unmatched"], missing["verdict"]))
        self.assertEqual(310, meter.quantile95([450] + [310] * 19))

    def test_recordings_and_command(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rng = random.Random(723)
            envelope = [rng.randrange(900, 10000) for _ in range(32)]
            token = [int(envelope[i//80] * math.sin(i * 2 * math.pi * 400 / RATE))
                     for i in range(80 * len(envelope))]
            # An independent receive transducer changes polarity, gain and harmonics.
            received = [int(-.43 * v + .15 * envelope[i//80] * math.sin(i*2*math.pi*800/RATE))
                        for i, v in enumerate(token)]
            wav(root / "word.wav", 1, token)
            run_index = 0

            def recording(delay_ms):
                nonlocal run_index
                run_index += 1
                start = 802 + run_index
                length = start + RATE + len(token)
                left = [0] * length
                right = [0] * length
                left[start:start+len(token)] = token
                if delay_ms is not None:
                    begin = start + int(RATE * delay_ms / 1000)
                    right[begin:begin+len(token)] = received
                name = f"trial-{run_index}.wav"
                wav(root / name, 2, (v for pair in zip(left, right) for v in pair))
                return name

            (root / "fixture-apk").write_bytes(b"reader-control")
            (root / "fixture-trace").write_bytes(b"reader-control-trace")
            setup = dict(scope="reader-control", android_sdk_full="37.2", direction="android-send",
                         route="fixture", apk_sha256=meter.digest(b"reader-control"),
                         network_trace_sha256=meter.digest(b"reader-control-trace"))
            (root / "setup.json").write_text(json.dumps(setup))
            runs = [dict(muted=recording(None), zero=[recording(0) for _ in range(3)],
                         delayed=[recording(400) for _ in range(3)]) for _ in range(3)]
            manifest = dict(setup_record="setup.json", apk="fixture-apk", network_trace="fixture-trace",
                            direction="android-send", route="fixture", stimulus="word.wav",
                            calibration=runs, trials=[recording(335) for _ in range(59)],
                            instrument_uncertainty_ms=1)
            path = root / "campaign.json"
            path.write_text(json.dumps(manifest))
            result = root / "result.json"
            subprocess.run([sys.executable, meter.__file__, "assess", path, result], check=True,
                           capture_output=True, timeout=60)
            report = json.loads(result.read_bytes())
            self.assertEqual(("pass", "unmeasured", 335, 59),
                             (report["verdict"], report["product_verdict"], report["matched_p95_ms"],
                              report["matched"]))
            manifest["trials"] = [recording(-60)]
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "reversed"):
                meter.assess(path)
            runs[0]["muted"] = recording(0)
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "isolation"):
                meter.assess(path)
            runs[0]["muted"] = recording(None)
            runs[0]["delayed"][0] = recording(300)
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "uncertainty"):
                meter.assess(path)


if __name__ == "__main__":
    unittest.main()
