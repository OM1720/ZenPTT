"""Independent v5 wire oracles; no services, real clocks or timing measurements."""

import importlib.util
from pathlib import Path

import pytest

from app.protocol import (
    AudioFrame,
    AudioPolicy,
    MediaEnvelope,
    decode_control,
    encode_control,
    decode_media,
    encode_media,
)

ROOT = Path(__file__).resolve().parents[2] / "tests/protocol_v5"
spec = importlib.util.spec_from_file_location("v5_reader", ROOT / "reader.py")
reader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reader)


@pytest.mark.parametrize(
    "case",
    reader.load("controls.json"),
    ids=lambda c: c["id"],
)
def test_control(case):
    if case["accept"]:
        reader.assert_observation(
            case["expected"], decode_control(case["raw"], direction=case["direction"]), case["id"]
        )
        encoded = encode_control(case["expected"], direction=case["direction"])
        assert decode_control(encoded, direction=case["direction"]) == case["expected"]
    else:
        with pytest.raises(ValueError):
            decode_control(case["raw"], direction=case["direction"])


@pytest.mark.parametrize("case", reader.load("binary.json"), ids=lambda c: c["id"])
def test_binary(case):
    wire = bytes.fromhex(case["hex"])
    options = dict(
        expected_type=case.get("expected_direction", 1), max_frames=case.get("max_frames", 3000)
    )
    if not case["accept"]:
        with pytest.raises(ValueError):
            decode_media(wire, **options)
        return
    actual = decode_media(wire, **options)
    expected = case["expected"]
    reader.assert_observation(
        expected,
        {
            "direction": actual.media_type,
            "burst_id": actual.burst_id,
            "first_sequence": actual.first_sequence,
            "frames": [
                {"source_timestamp_ms": f.source_timestamp_ms, "payload_hex": f.payload.hex()}
                for f in actual.frames
            ],
        },
        case["id"],
    )
    envelope = MediaEnvelope(
        expected["direction"],
        expected["burst_id"],
        expected["first_sequence"],
        tuple(
            AudioFrame(f["source_timestamp_ms"], bytes.fromhex(f["payload_hex"]))
            for f in expected["frames"]
        ),
    )
    assert encode_media(envelope, max_frames=case.get("max_frames", 3000)) == wire
    for length in range(len(wire)):
        with pytest.raises(ValueError):
            decode_media(wire[:length], **options)


@pytest.mark.parametrize("case", reader.load("binary_boundaries.json"), ids=lambda c: c["id"])
def test_binary_boundary(case):
    wire = reader.boundary_bytes(case)
    if case["accept"]:
        assert (
            encode_media(
                decode_media(
                    wire,
                    expected_type=case.get("expected_direction", 1),
                    max_frames=case.get("max_frames", 3000),
                ),
                max_frames=case.get("max_frames", 3000),
            )
            == wire
        )
    else:
        with pytest.raises(ValueError):
            decode_media(
                wire,
                expected_type=case.get("expected_direction", 1),
                max_frames=case.get("max_frames", 3000),
            )


def test_policy():
    assert AudioPolicy(**reader.load("policy.json")) == AudioPolicy()
    assert AudioPolicy().max_frames == 3000
    assert AudioPolicy().heartbeat_interval_ms == 500
    assert AudioPolicy().pong_timeout_ms == 1000
    assert AudioPolicy(audio_lifetime_ms=5001, group_frames=1).group_wait_ms == 0
    assert AudioPolicy(max_burst_ms=20).max_frames == 1
    for field, value in [
        ("audio_lifetime_ms", 40),
        ("group_frames", 51),
        ("initial_lease_ms", 60),
        ("active_lease_ms", 60),
        ("resume_window_ms", 0),
        ("max_burst_ms", 21),
        ("max_burst_ms", 20 * (1 << 32)),
        ("group_frames", True),
    ]:
        with pytest.raises(ValueError):
            AudioPolicy(**{field: value})
