"""Verify the current v5 behavior against independent fixture data."""

import importlib.util
from pathlib import Path

import pytest

from zenptt_headless.protocol import parse_control

_spec = importlib.util.spec_from_file_location(
    "v5_headless_reader", Path(__file__).resolve().parents[2] / "tests/protocol_v5/reader.py"
)
reader = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reader)


def test_v5_reader_calls_production_control_parser():
    case = reader.case("controls.json", "server.burst_started.valid")
    actual = parse_control(case["raw"])
    reader.assert_observation(case["expected"], actual, case["id"])
    with pytest.raises(AssertionError):
        reader.assert_observation(dict(case["expected"], burst_index=1), actual, case["id"])
    duplicate = reader.case("controls.json", "server.burst_started.duplicate")
    with pytest.raises(ValueError):
        parse_control(duplicate["raw"])


def test_v5_reader_loads_trace_without_simulating_owner():
    trace = reader.case("traces.json", "custody_prefix")
    assert trace["expect"]["stored_before_consume"] == [0, 1, 2]
    with pytest.raises(AssertionError):
        reader.assert_observation(trace["expect"], dict(trace["expect"], held_after=[]), trace["id"])
