"""Verify the current v5 behavior against independent fixture data."""

import importlib.util
from pathlib import Path

import pytest

from app.protocol import integer, validate_control

_spec = importlib.util.spec_from_file_location(
    "v5_server_reader", Path(__file__).resolve().parents[2] / "tests/protocol_v5/reader.py"
)
reader = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reader)


def test_v5_reader_existing_control_validation():
    valid = reader.case("controls.json", "client.listen.valid")["expected"]
    validate_control(valid)
    observed = dict(valid, burst_index=integer(valid["burst_index"], 0, 0x7FFFFFFF))
    reader.assert_observation(valid, observed, "client.listen.valid")
    with pytest.raises(ValueError):
        validate_control(dict(valid, extra=1))
    with pytest.raises(AssertionError):
        reader.assert_observation(valid, dict(observed, next_sequence=1), "cursor mutation")


def test_v5_reader_raw_and_binary_inputs_remain_literal():
    raw = reader.case("controls.json", "raw.escaped_duplicate")["raw"]
    assert '\\u0069d' in raw
    wire = bytes.fromhex(reader.case("binary.json", "binary.uplink.literal")["hex"])
    assert wire[24:32].hex() == "0001020304050607"
