"""Check the mobile clock bound and variation replay without a network or phone."""

import json
from pathlib import Path
import tempfile
import unittest

from mobile_web_trace import PRECISION_FAILURE, analyse, calibrated_replay, fingerprint, observed_nr_mode, replay_data


class MobileReplayClockTest(unittest.TestCase):
    def test_serving_nr_on_the_connected_data_sim(self):
        def phone(i, state, rat, extra=""):
            return (f"Phone Id={i}\n mDataConnectionState={state}\n"
                    f" mTelephonyDisplayInfo=TelephonyDisplayInfo {{network={rat}, overrideNetwork=NR_NSA}}\n{extra}")

        idle = phone(0, 0, "NR")
        nsa = phone(1, 2, "LTE", " mPhysicalChannelConfigs=[{mConnectionStatus=SecondaryServing,mNetworkType=NR}]\n")
        self.assertEqual(observed_nr_mode(idle + phone(1, 2, "NR")), "SA")
        self.assertEqual(observed_nr_mode(idle + nsa), "NSA")
        self.assertEqual(observed_nr_mode(phone(1, 2, "LTE",
                         " mServiceState=NetworkRegistrationInfo{ domain=PS transportType=WWAN nrState=CONNECTED}\n")), "NSA")
        for dump in (idle + phone(1, 2, "LTE"), phone(0, 2, "NR") + nsa,
                     phone(1, 2, "LTE") + "mPhoneCapability=x\n" + nsa):
            with self.assertRaises(ValueError):
                observed_nr_mode(dump)

    def test_concurrent_reference_preserves_absolute_transit_and_rejects_gaps(self):
        def stream(count, start, up, down):
            rows = []
            for i in range(count):
                server = start + 25 * i
                pc_ns = (server - 1000) * 1_000_000 + 500_000
                rows.append([i + 1, pc_ns - up * 1_000_000, server, server, pc_ns + down * 1_000_000])
            return rows

        def fixture(anchors):
            data = dict(schema=2, scope="4G", count=250, rows=stream(250, 1500, 13, 40),
                        interface=dict(phone_route="CELLULAR", radio="LTE", wifi_on=False, index=2),
                        calibration=dict(method="concurrent-reference-v1", index=1, rows=anchors,
                                         profile=dict(min_one_way_ms=6, clock_rate_ppm=1000)))
            data["sha256"] = fingerprint(data)
            return data

        anchors = stream(280, 1250, 10, 10)
        profile = calibrated_replay(fixture(anchors))
        nr = fixture(anchors)
        nr["scope"] = "5G"
        nr["interface"].update(radio="NR", nr_modes=["NSA", "NSA", "SA"])
        def sign(data):
            data["sha256"] = fingerprint({k: v for k, v in data.items() if k != "sha256"})
        sign(nr)
        self.assertEqual(calibrated_replay(nr), profile)
        nr["interface"]["nr_modes"][1] = "unconfirmed"
        sign(nr)
        with self.assertRaisesRegex(ValueError, "field route"):
            calibrated_replay(nr)
        self.assertEqual([t for t, delay in profile], list(range(0, 6250, 25)))
        self.assertTrue(all(abs(delay - 40) < .01 for t, delay in profile))
        with self.assertRaisesRegex(ValueError, "clock bounds"):
            calibrated_replay(fixture(stream(280, 1250, 60, 60)))
        sparse = anchors[:120] + anchors[131:]
        with self.assertRaisesRegex(ValueError, "concurrent"):
            calibrated_replay(fixture([[i, *row[1:]] for i, row in enumerate(sparse, 1)]))

    def test_wide_clock_bounds_only_admit_measured_variation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "field.unqualified.json"
            for clock_shift in (0, 12345):
                rows = []
                for i in range(250):
                    sent = i * 25
                    server = sent + 40 + clock_shift
                    received = sent + 80 + (i % 3) * 10
                    rows.append([i + 1, sent, server, server, received])
                data = dict(schema=1, scope="4G", interface={"phone_route": "CELLULAR"},
                            count=len(rows), rows=rows, rows_sha256=fingerprint(rows), **analyse(rows, len(rows)))
                data["sha256"] = fingerprint(data)
                data["failure"] = PRECISION_FAILURE
                path.write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    replay_data(path)
                self.assertEqual(replay_data(path, variation=True), [[i * 25, i % 3 * 10] for i in range(250)])

                data["failure"] = "USB route changed"
                path.write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    replay_data(path, variation=True)
                data["failure"] = PRECISION_FAILURE
                rows[7][4] += 1
                path.write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    replay_data(path, variation=True)


if __name__ == "__main__":
    unittest.main()
