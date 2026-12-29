"""Validate closed Android trace structure and externally expected operations.

This reader cannot certify native, wire, timing or custody observations by itself.
"""

import argparse
import json
from pathlib import Path
import uuid

MAX_BYTES = 64 * 1024 * 1024
MAX_RECORD = 768
SAFE = 2**53 - 1
EVENTS = set("Service Support Transport Validation Heartbeat Clock Ptt Capture EncoderReady "
             "CaptureStopped Produced FinalSequence Group PublicSend Skip Ack Recovery Result "
             "Listen Reset Custody Decode Playback Consumed Loss Route Permission Power".split())
REASONS = set("None Start Stop Accepted Refused Stale Invalid Expired Capacity Requested "
              "Granted Denied Released Enqueued Written Drained Failed".split())
NUMBERS = set("generation operation alias first next count bytes time deadline offset returned".split())
CONTROLS = set("Join Resume Disconnect Ping PttRequest PttCancel UplinkSkip BurstEnd Listen "
               "Snapshot ResumeRejected ChannelState PttGranted PttDenied UplinkAck AudioRejected "
               "BurstStarted BurstReleased BurstGaps BurstSealed ListenReset PttEnded Pong Error".split())


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate trace field")
        result[key] = value
    return result


def integer(value, minimum=0):
    return type(value) is int and minimum <= value <= SAFE


def read_trace(data: bytes, *, identity: dict, closed: bool, expected: list) -> list:
    if not closed or not data or len(data) > MAX_BYTES or not data.endswith(b"\n"):
        raise ValueError("Missing confirmed closure or invalid trace size")
    lines = data.splitlines(keepends=True)
    if len(lines) < 3 or any(len(line) > MAX_RECORD for line in lines):
        raise ValueError("Invalid trace record count or size")
    rows = [json.loads(line, object_pairs_hook=unique_pairs) for line in lines]
    header, *events, end = rows
    if (set(header) != {"kind", "schema", "segment", "process", "version", "origin"}
            or header != dict(identity, kind="header", schema=1)
            or type(header["schema"]) is not int
            or not integer(header["version"]) or not integer(header["origin"])):
        raise ValueError("Trace identity differs")
    for key in ("segment", "process"):
        if str(uuid.UUID(header[key])) != header[key]:
            raise ValueError("Invalid generated identity")
    previous = 0
    for index, row in enumerate(events, 1):
        if (type(row) is not dict or set(row) != {"kind", "ordinal", "elapsed", "event", "facts"}
                or row["kind"] != "event" or row["ordinal"] != index
                or not integer(row["ordinal"]) or not integer(row["elapsed"])
                or row["elapsed"] < previous or row["event"] not in EVENTS):
            raise ValueError("Missing, reordered or invalid event")
        previous = row["elapsed"]
        facts = row["facts"]
        if (type(facts) is not dict or not set(facts) <= NUMBERS | {"reason", "accepted", "control", "inbound"}
                or facts.get("reason") not in REASONS
                or any(not integer(value, -SAFE if key == "offset" else 0)
                       for key, value in facts.items() if key in NUMBERS)
                or any(key in facts and type(facts[key]) is not bool for key in ("accepted", "inbound"))
                or ("control" in facts and facts["control"] not in CONTROLS)):
            raise ValueError("Invalid or private trace facts")
    if (set(end) != {"kind", "ordinal", "lost", "rejected", "complete"}
            or end != {"kind": "end", "ordinal": len(events) + 1,
                       "lost": 0, "rejected": 0, "complete": True}
            or type(end["complete"]) is not bool
            or any(type(end[key]) is not int for key in ("ordinal", "lost", "rejected"))):
        raise ValueError("Incomplete trace")
    if not expected:
        raise ValueError("Independent expected operations are required")
    # Exact ordered projection prevents a merely well-formed or empty-operation pass.
    selected = {row["event"] for row in expected}
    actual = [{"event": row["event"], "facts": row["facts"]} for row in events
              if row["event"] in selected]
    if actual != expected:
        raise ValueError("Trace operations differ from independent expectations")
    return events


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("expectations", type=Path,
                        help="Frozen independent identity and expected event projection")
    args = parser.parse_args()
    binding = json.loads(args.expectations.read_text(encoding="utf-8"))
    closure = args.trace.with_suffix(".closed")
    rows = read_trace(args.trace.read_bytes(), identity=binding["identity"],
                      expected=binding["expected"], closed=closure.is_file() and closure.stat().st_size == 0)
    print(json.dumps({"trace_complete": True, "events": len(rows)}))


if __name__ == "__main__":
    main()
