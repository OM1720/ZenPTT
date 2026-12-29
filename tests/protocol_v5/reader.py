"""Read independent fixtures; never derive an expected protocol transition."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def case(name, case_id):
    return next(item for item in load(name) if item["id"] == case_id)


def assert_observation(expected, actual, case_id):
    # Compare types too: Python considers True == 1, unlike the wire contract.
    def exact(left, right):
        if type(left) is not type(right):
            return False
        if isinstance(left, dict):
            return left.keys() == right.keys() and all(exact(v, right[k]) for k, v in left.items())
        if isinstance(left, list):
            return len(left) == len(right) and all(exact(a, b) for a, b in zip(left, right))
        return left == right

    assert exact(expected, actual), f"{case_id}: observation differs from independent fixture"


def boundary_bytes(item):
    entries = []
    for entry in item["entries"]:
        raw = bytes.fromhex(entry["timestamp_hex"] + entry["length_hex"])
        raw += bytes.fromhex(entry["payload_byte"]) * entry["payload_count"]
        entries.append(raw * entry["repeat"])
    return bytes.fromhex(item["header_hex"]) + b"".join(entries)
