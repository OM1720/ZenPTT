"""Deterministic infrastructure checks, not v5 production conformance."""

import copy
import json
from pathlib import Path

import pytest

from reader import assert_observation, boundary_bytes, case, load


def test_fixed_policy_and_complete_requirement_index():
    assert load("policy.json") == {
        "audio_lifetime_ms": 5000, "group_frames": 3, "initial_lease_ms": 3000,
        "active_lease_ms": 3000, "max_burst_ms": 60000, "resume_window_ms": 3000,
    }
    coverage = load("coverage.json")
    assert [r["requirement"] for r in coverage] == [f"V5-{n:02}" for n in range(1, 68)]
    all_cases = {c["id"] for name in (
        "controls.json", "binary.json", "binary_boundaries.json", "traces.json"
    )
                 for c in load(name)}
    for row in coverage:
        assert row["assignments"], row["requirement"]
        for assignment in row["assignments"]:
            assert assignment["case"] in all_cases
            assert assignment["owner"] and assignment["resolved_nodes"]


@pytest.mark.parametrize("name", ["controls.json", "binary.json", "traces.json"])
def test_unique_case_ids(name):
    cases = load(name)
    assert len({c["id"] for c in cases}) == len(cases)


def test_all_catalog_rows_have_raw_positive_and_negative_cases():
    controls = load("controls.json")
    for direction, catalog in load("catalog.json").items():
        for kind, fields in catalog.items():
            item = case("controls.json", f"{direction}.{kind}.valid")
            assert item["accept"]
            assert set(json.loads(item["raw"])) == set(fields)
            assert any(c["id"] == f"{direction}.{kind}.duplicate" and not c["accept"]
                       for c in controls)
    assert '\\u0069d' in case("controls.json", "raw.escaped_duplicate")["raw"]


def test_opaque_unicode_vectors_isolate_character_limit():
    for kind, field in [('server.snapshot', 'resume_token'), ('client.resume', 'resume_token'),
                        ('client.join_echo_bot', 'ticket')]:
        for count in (256, 257):
            vector = case('controls.json', f'{kind}.unicode_{count}')
            raw = vector['raw']
            assert json.loads(raw)[field] == chr(0x1F680) * count
            assert raw.count(chr(0x1F680)) == count
            assert len(raw.encode('utf-8')) <= 4096
            assert vector['accept'] is (count == 256)



def test_hand_reviewed_binary_layout():
    item = case("binary.json", "binary.uplink.literal")
    wire = bytes.fromhex(item["hex"])
    assert len(wire) == 37
    assert wire[:2] == b"\x05\x01"
    assert wire[2:18].hex() == "00112233445566778899aabbccddeeff"
    assert wire[18:24].hex() == "000000000001"
    assert wire[24:32].hex() == "0001020304050607"
    assert int.from_bytes(wire[24:32], "big") == 283686952306183
    assert wire[32:34].hex() == "0003"
    assert wire[34:].hex() == "aabbcc"
    sizes = {c["id"]: len(boundary_bytes(c)) for c in load("binary_boundaries.json")}
    assert sizes["binary.bytes_4096"] == 4096
    assert sizes["binary.bytes_4097"] == 4097


@pytest.mark.parametrize("case_id,field,wrong", [
    ("clock_even", "labels", [840, 1060]),
    ("lifetime", "expired_at", [15000]),
    ("custody_prefix", "resolved_before_reset", 4),
    ("replay_gap_once", "decode_count", 2),
    ("interrupted_not_success", "success", True),
])
def test_trace_oracle_detects_negative_mutation(case_id, field, wrong):
    expected = case("traces.json", case_id)["expect"]
    mutated = copy.deepcopy(expected)
    mutated[field] = wrong
    assert_observation(expected, copy.deepcopy(expected), case_id)
    with pytest.raises(AssertionError, match=case_id):
        assert_observation(expected, mutated, case_id)


def test_byte_and_control_oracles_detect_mutation():
    wire = bytes.fromhex(case("binary.json", "binary.uplink.literal")["hex"])
    mutated = bytearray(wire)
    mutated[24:32] = reversed(mutated[24:32])
    with pytest.raises(AssertionError):
        assert_observation(wire.hex(), mutated.hex(), "binary.byte_order")
    expected = case("controls.json", "server.burst_started.valid")["expected"]
    with pytest.raises(AssertionError):
        assert_observation(expected, dict(expected, burst_index=True), "control.boolean")


def test_trace_structure_and_declared_virtual_time():
    for item in load("traces.json"):
        assert item["roles"] and item["forbid"] and item["expect"], item["id"]
        times = [step["at_ms"] for step in item["steps"]]
        assert times == sorted(times), item["id"]
        assert all(type(time) is int and time >= 0 for time in times)
        assert item["transport"] and item["generation"] >= 1


def test_browser_mirrors_are_exact():
    canonical = Path(__file__).parent
    mirror = canonical.parents[1] / "web/fixtures/protocol-v5"
    for name in ("policy.json", "controls.json", "binary.json", "traces.json"):
        assert (canonical / name).read_bytes() == (mirror / name).read_bytes(), name


def test_dispositions_are_individual_and_replacements_resolve():
    rows = load("test_disposition.json")["tests"]
    cases = {c["id"] for name in (
        "controls.json", "binary.json", "binary_boundaries.json", "traces.json"
    ) for c in load(name)}
    assert len(rows) == len({row["node"] for row in rows})
    for row in rows:
        assert "::" in row["node"] and row["source"] and row["discovery"]
        if "case" in row:
            assert row["case"] in cases, row["node"]


def test_current_discovery_and_all_requirement_references(monkeypatch):
    import importlib.util
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location('v5_discovery', root / 'scripts/check-protocol-v5.py')
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    checker.validate(root)
    original_read = checker.read
    discovery = original_read(root / 'tests/protocol_v5/discovery.json')
    for field in ('nodes', 'local_required'):
        missing = copy.deepcopy(discovery)
        if field == 'nodes':
            missing['nodes'].pop()
        else:
            missing['local_required']['server'].pop()
        with monkeypatch.context() as context:
            context.setattr(checker, 'read', lambda path: missing if path.name == 'discovery.json'
                            else original_read(path))
            with pytest.raises(ValueError):
                checker.validate(root)
    corpus = root / 'tests/protocol_v5'
    for change in ('missing', 'duplicate', 'invalid source'):
        current = original_read(corpus / 'test_disposition.json')
        rows = current['tests']
        if change == 'missing':
            rows.pop()
        elif change == 'duplicate':
            rows.append(rows[0])
        else:
            rows[0]['source'] = '../../outside.py'
        with monkeypatch.context() as context:
            context.setattr(checker, 'read', lambda path: current if path.name == 'test_disposition.json'
                            else original_read(path))
            with pytest.raises(ValueError):
                checker.validate_dispositions(corpus, set(discovery['nodes']))
