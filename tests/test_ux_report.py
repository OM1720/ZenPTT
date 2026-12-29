import io
import json
from pathlib import Path
import runpy
import tarfile

import pytest


analyze = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/ux-report.py"))["analyze"]


def ux(seq, action, state, **values):
    return {"seq": seq, "offsetMs": 10 * seq, "event": "ux",
            "values": {"action": action, "state": state, **values}}


def write_export(path, packets):
    manifest = {"complete": False, "evictedBytes": 4096, "gaps": {"caddy": 1}}
    documents = {"summary.txt": manifest}
    for index, packet in enumerate(packets):
        documents[f"diagnostics/{index}.json"] = {"report": packet}
    if path.suffix == ".gz":
        with tarfile.open(path, "w:gz") as archive:
            for name, value in documents.items():
                data = json.dumps(value).encode()
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
    else:
        (path / "diagnostics").mkdir(parents=True)
        for name, value in documents.items():
            (path / name).write_text(json.dumps(value))


def batch(identity, events, **fields):
    return {"platform": "web", "appVersion": "test", "collectionId": "active", "sessionId": "one",
            "batchId": identity, "events": events, "droppedEvents": 0, **fields}


@pytest.mark.parametrize("filename", ["unpacked", "support.tar.gz"])
def test_observation_boundaries_and_outcomes(tmp_path, filename):
    first = batch("initial", [
        {"seq": 0, "offsetMs": 0, "event": "session_started"},
        {"seq": 1, "offsetMs": 0, "event": "state_changed", "values": {"state": "connecting"}},
        ux(2, "connect", "ready", attempt=1),
        ux(3, "ptt", "new_attempt", attempt=2, source="screen"),
        ux(4, "ptt", "displayed", attempt=2, result="busy"),
    ])
    later = batch("later", [
        ux(5, "ptt", "new_attempt", attempt=3, source="keyboard"),
        ux(6, "ptt", "confirmed", attempt=3),
        ux(7, "playback", "blocked"),
        ux(9, "playback", "confirmed"),
        ux(10, "ptt", "new_attempt", attempt=4, source="screen"),
    ], droppedEvents=2)
    target = tmp_path / filename
    write_export(target, [later, first, later, batch("old", [], collectionId="other"),
                          batch("bot", [], platform="headless")])
    report = analyze(target, "active")
    assert report["batches"] == 2 and not report["snapshot_complete"]
    group, = report["groups"]
    assert group["web_initial_connection"] == {"connecting": 1}
    assert group["first_observed_connect"] == {"partial/success": 1}
    assert group["seq_gaps"] == 1 and group["dropped_events"] == 2
    assert group["actions"]["connect"]["starts"] == 0
    assert group["signals"]["queue_empty/unresolved"] == 1
    ptt = group["actions"]["ptt"]
    assert ptt["outcomes"] == {"success": 1, "busy": 1, "unknown": 1}
    assert ptt["starts_after_failure"] == 1 and ptt["median_success_ms"] == 10
    assert ptt["outcomes_by_source"]["keyboard"] == {"success": 1}


def test_conflicting_replay_is_rejected(tmp_path):
    write_export(tmp_path, [batch("same", [ux(0, "playback", "blocked")]),
                            batch("same", [ux(0, "playback", "confirmed")])])
    with pytest.raises(ValueError, match="Conflicting batch"):
        analyze(tmp_path, "active")


def test_queue_empty_is_distinct_from_permission_denial_and_playback_failure(tmp_path):
    events = [
        ux(0, "playback", "blocked"), ux(1, "playback", "ready"),
        ux(2, "playback", "blocked"), ux(3, "playback", "confirmed"),
        ux(4, "audio_preparation", "displayed", result="failed", reason="permission"),
        ux(5, "audio_retry", "displayed", reason="audio_output"),
        ux(6, "audio_retry", "new_attempt", attempt=1),
        ux(7, "audio_retry", "audio_ready", attempt=1),
    ]
    write_export(tmp_path, [batch("playback", events)])
    group, = analyze(tmp_path, "active")["groups"]
    assert group["signals"]["playback/queue_empty"] == 2
    assert group["signals"]["queue_empty/confirmed"] == group["signals"]["queue_empty/ready"] == 1
    assert group["signals"]["audio_preparation/displayed/failed/permission"] == 1
    assert group["actions"]["audio_retry"]["outcomes"] == {"success": 1}
