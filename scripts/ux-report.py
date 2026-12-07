"""Summarize one collection from a ZenPTT support export. Uses the Python standard library."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import statistics
import tarfile


ACTIONS = ("connect", "ptt", "audio_retry", "recovery")
SUCCESS = {"connect": "ready", "ptt": "confirmed", "audio_retry": "ready", "recovery": "ready"}
FAILURES = {"failed", "busy", "denied", "unavailable", "timeout", "interrupted", "unconfirmed", "rejected"}


def documents(source):
    if source.is_dir():
        yield "summary.txt", json.loads((source / "summary.txt").read_bytes())
        for path in sorted((source / "diagnostics").glob("*.json")):
            yield path.name, json.loads(path.read_bytes())
        return
    with tarfile.open(source, "r:*") as archive:
        for member in archive:
            path = Path(member.name)
            if member.isfile() and (path.as_posix() == "summary.txt" or
                                    path.parent.as_posix() == "diagnostics" and path.suffix == ".json"):
                with archive.extractfile(member) as stream:
                    yield path.name, json.load(stream)


def outcome(action, values):
    state = values.get("state")
    result = values.get("result")
    if state == SUCCESS[action] or action == "audio_retry" and state == "audio_ready":
        return "success"
    if state == "released_early":
        return "released_early" if values.get("reason") == "released" else "system_cancel"
    if state in FAILURES:
        return state
    if state == "displayed" and result in FAILURES:
        return values.get("reason") or result
    return None


def analyze(source, period):
    manifest = None
    sessions = defaultdict(dict)
    drops, rejected = Counter(), Counter()
    seen = {}
    positions = defaultdict(set)
    for name, doc in documents(source):
        if name == "summary.txt":
            manifest = doc
            continue
        batch = doc["report"]
        if batch.get("collectionId") != period or batch.get("platform") not in ("android", "web"):
            continue
        key = (batch["platform"], batch["appVersion"], batch["sessionId"])
        digest = hashlib.sha256(json.dumps(batch, sort_keys=True, separators=(",", ":")).encode()).digest()
        if batch["batchId"] in seen:
            if seen[batch["batchId"]] != digest:
                raise ValueError(f"Conflicting batch {batch['batchId']}")
            continue
        seen[batch["batchId"]] = digest
        drops[key] = max(drops[key], batch["droppedEvents"])
        for event in batch["events"]:
            seq = event["seq"]
            # The full trace can fill the disk quota. Keep only the UX subset
            # and ordered positions needed to assess observation boundaries.
            if event["event"] == "ux" or seq <= 1:
                if sessions[key].setdefault(seq, event) != event:
                    raise ValueError(f"Conflicting events in session {key[2]} at seq {seq}")
            positions[key].add(seq)
            rejected[key] = max(rejected[key], event.get("rejected", 0))
    if manifest is None or not positions:
        raise ValueError("Missing summary or no retained Android/Web sessions for the requested collection")
    rows = {}
    for key, recorded_positions in sorted(positions.items()):
        events = sessions[key]
        platform, version, _ = key
        row = rows.setdefault((platform, version), dict(platform=platform, version=version, sessions=0,
            sessions_without_connect_start=0, seq_gaps=0, dropped_events=0, rejected_traces=0,
            actions={}, signals=Counter(), web_initial_connection=Counter(), first_observed_connect=Counter()))
        row["sessions"] += 1
        row["seq_gaps"] += max(recorded_positions) + 1 - len(recorded_positions)
        row["dropped_events"] += drops[key]
        row["rejected_traces"] += rejected[key]
        attempts = {}
        if platform == "web":
            initial = events.get(1, {})
            state = "unknown"
            if events.get(0, {}).get("event") == "session_started" and initial.get("event") == "state_changed":
                state = initial.get("values", {}).get("state", "unknown")
            row["web_initial_connection"][state] += 1
        empty_at = None
        last_seq = -1
        for seq in sorted(recorded_positions):
            if empty_at is not None and seq != last_seq + 1:
                row["signals"]["queue_empty/unresolved"] += 1
                empty_at = None
            last_seq = seq
            event = events.get(seq)
            if event is None or event["event"] != "ux":
                continue
            v = event["values"]
            action, state, number = v.get("action"), v.get("state"), v.get("attempt")
            if action == "playback":
                signal = "queue_empty" if state == "blocked" and platform == "web" else state
                row["signals"][f"playback/{signal}"] += 1
                if platform == "web":
                    if empty_at is not None and state in ("ready", "confirmed", "interrupted", "blocked"):
                        next_state = state if state != "blocked" else "unresolved"
                        row["signals"][f"queue_empty/{next_state}"] += 1
                        empty_at = None
                    if state == "blocked":
                        empty_at = seq
            if action == "permission" or action in ("audio_preparation", "audio_retry") and state == "displayed":
                row["signals"]["/".join(str(v.get(k, "-")) for k in ("action", "state", "result", "reason"))] += 1
            if action not in ACTIONS or number is None:
                continue
            item = attempts.setdefault((action, number), {"start": None, "seen_outcome": None, "terminal": None})
            if state == "new_attempt":
                item.update(start=seq, when=event["offsetMs"], source=v.get("source", "unspecified"))
            value = outcome(action, v)
            if value:
                item.update(seen_outcome=value, terminal=seq, finished=event["offsetMs"])
        if empty_at is not None:
            row["signals"]["queue_empty/unresolved"] += 1
        if not any(action == "connect" and item["start"] is not None for (action, _), item in attempts.items()):
            row["sessions_without_connect_start"] += 1
        first = next((item for (action, _), item in attempts.items() if action == "connect"), None)
        if first is None:
            row["first_observed_connect"]["no_attempt_events"] += 1
        else:
            prefix = "partial/" if first["start"] is None else "started/"
            row["first_observed_connect"][prefix + (first["seen_outcome"] or "unknown")] += 1
        previous = {}
        for (action, _), item in attempts.items():
            bucket = row["actions"].setdefault(action, dict(starts=0, outcomes=Counter(), sources=Counter(),
                outcomes_by_source=defaultdict(Counter),
                starts_after_failure=0, partial_attempts=0, partial_outcomes=Counter(), durations=[]))
            value = item["seen_outcome"] or "unknown"
            if item["start"] is None:
                bucket["partial_attempts"] += 1
                bucket["partial_outcomes"][value] += 1
                continue
            bucket["starts"] += 1
            bucket["sources"][item["source"]] += 1
            bucket["outcomes"][value] += 1
            bucket["outcomes_by_source"][item["source"]][value] += 1
            prior = previous.get(action)
            if prior and prior["seen_outcome"] not in (None, "success", "released_early", "system_cancel") and prior["terminal"] < item["start"]:
                bucket["starts_after_failure"] += 1
            previous[action] = item
            if value == "success":
                bucket["durations"].append(item["finished"] - item["when"])
    for row in rows.values():
        for bucket in row["actions"].values():
            durations = bucket.pop("durations")
            bucket["median_success_ms"] = statistics.median(durations) if durations else None
    return dict(collection=period, batches=len(seen), snapshot_complete=manifest["complete"],
                store_evicted_bytes=manifest["evictedBytes"], collector_gaps=manifest["gaps"],
                groups=list(rows.values()))


def markdown(report):
    print(f'# UX report for {report["collection"]}\n')
    print(f'{report["batches"]} client batches. Export complete: {report["snapshot_complete"]}. '
          f'Store-wide evicted bytes: {report["store_evicted_bytes"]}. Collector gaps: {report["collector_gaps"]}.')
    for row in report["groups"]:
        print(f'\n## {row["platform"]} {row["version"]}\n')
        print(f'Sessions: {row["sessions"]}. Sessions without an observed Connect start: {row["sessions_without_connect_start"]}. '
              f'Sequence gaps: {row["seq_gaps"]}. Dropped events: {row["dropped_events"]}. Rejected traces: {row["rejected_traces"]}.')
        if row["web_initial_connection"]:
            print("Connection state when collection began: " + counts(row["web_initial_connection"]) + ".")
        print("First observed Connect per session: " + counts(row["first_observed_connect"]) + ".")
        print('\n| Action | Starts | Outcomes by source | Outcomes | Next start after failure | Partial attempts (outcome) | Median success, ms |')
        print('|---|---:|---|---|---:|---|---:|')
        for action, b in sorted(row["actions"].items()):
            by_source = ', '.join(f'{source} ({counts(outcomes)})'
                                  for source, outcomes in sorted(b["outcomes_by_source"].items()))
            print(f'| {action} | {b["starts"]} | {by_source or "—"} | {counts(b["outcomes"])} | '
                  f'{b["starts_after_failure"]} | {b["partial_attempts"]} ({counts(b["partial_outcomes"])}) | '
                  f'{b["median_success_ms"] if b["median_success_ms"] is not None else "—"} |')
        if row["signals"]:
            print('\nSignals: ' + counts(row["signals"]) + '.')
    print('\nPartial attempts have an observed stage but no start. Unknown means the terminal outcome is missing. '
          'Web playback/queue_empty counts empty render queues during an open phrase. '
          'Audibility and the duration of a mid-phrase gap require a render observation.')


def counts(values):
    return ', '.join(f'{k}={v}' for k, v in sorted(values.items())) or '—'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    parser.add_argument("--collection", required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        report = analyze(args.export, args.collection)
    except (OSError, ValueError, KeyError, tarfile.TarError) as error:
        parser.exit(1, f"UX report failed: {error}\n")
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        markdown(report)


if __name__ == "__main__":
    main()
