"""Deterministic v2 contract and byte-quota checks; no service or real-clock waits."""

import json
import os
import asyncio
import io
import tarfile
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError
from fastapi import HTTPException
from starlette.requests import Request

from app.diagnostics import DiagnosticBatch, DiagnosticCapacity, DiagnosticCollectionClosed, DiagnosticConflict, DiagnosticStore
from app.diagnostic_collect import Collector, timestamp_ns
from app import diagnostic_export
from app.main import create_app
from app.settings import Settings

FIXTURE = Path(__file__).resolve().parents[2] / "web/fixtures/diagnostics-v2.json"


def batch(**changes):
    return DiagnosticBatch.model_validate({**json.loads(FIXTURE.read_text()), **changes})


def test_fixture_round_trip_and_restart_deduplication(tmp_path):
    report = batch()
    store = DiagnosticStore(tmp_path, 10000, now=lambda: 100)
    assert store.save(report) == report.batchId
    original = (tmp_path / f"{report.batchId}.json").read_bytes()
    restored = DiagnosticStore(tmp_path, 10000, now=lambda: 200)
    assert restored.save(report) == report.batchId
    assert (tmp_path / f"{report.batchId}.json").read_bytes() == original
    with pytest.raises(DiagnosticConflict):
        restored.save(batch(droppedEvents=1))
    assert len(list(tmp_path.glob("*.json"))) == 1


def test_quota_evicts_oldest_and_never_exceeds_limit_during_write(tmp_path, monkeypatch):
    for index in range(3):
        path = tmp_path / f"legacy-{index}.json"
        path.write_bytes(b" " * 700)
        os.utime(path, (index, index))
    original = os.fsync
    observed = []

    def check_space(fd):
        observed.append(sum(path.stat().st_size for path in tmp_path.iterdir()))
        original(fd)

    monkeypatch.setattr(os, "fsync", check_space)
    store = DiagnosticStore(tmp_path, 2200, now=lambda: 10)
    store.save(batch())
    assert not (tmp_path / "legacy-0.json").exists()
    assert (tmp_path / "legacy-2.json").exists()
    assert observed and max(observed) <= 2200


def test_startup_lower_quota_and_interrupted_write(tmp_path):
    (tmp_path / "orphan.tmp").write_bytes(b"x" * 500)
    for index in range(3):
        path = tmp_path / f"{index}.json"
        path.write_bytes(b"x" * 100)
        os.utime(path, (index, index))
    store = DiagnosticStore(tmp_path, 100)
    store.initialize()
    assert sorted(path.name for path in tmp_path.iterdir()) == [".collection-state", "2.json"]
    assert store.operator("status")["evictedBytes"] == 200


def test_oversize_does_not_delete_existing_reports(tmp_path):
    (tmp_path / "legacy.json").write_bytes(b"{}")
    with pytest.raises(DiagnosticCapacity):
        DiagnosticStore(tmp_path, 100).save(batch())
    assert (tmp_path / "legacy.json").read_bytes() == b"{}"


def test_failed_write_is_not_acknowledged_or_retained(tmp_path, monkeypatch):
    def broken_fsync(_fd):
        raise OSError("test disk error")
    monkeypatch.setattr(os, "fsync", broken_fsync)
    with pytest.raises(OSError):
        DiagnosticStore(tmp_path, 10000).save(batch())
    assert list(tmp_path.iterdir()) == []


def test_shared_quota_and_closed_collection_survive_restart(tmp_path):
    ticks = iter([1, 2, 3])
    store = DiagnosticStore(tmp_path, 1900, now=lambda: next(ticks))
    policy = store.operator("on")
    period = policy["collectionId"]
    first = batch(collectionId=period)
    store.save(first, admission=period, require_open=True)
    cursor = {"ns": policy["startedAtNs"]}
    store.save_service(period, "caddy", cursor, None, "x" * 1200, False)
    latest = batch(collectionId=period, batchId=str(uuid4()))
    store.save(latest, admission=period, require_open=True)
    assert not (tmp_path / f"{first.batchId}.json").exists()
    assert (tmp_path / f"{latest.batchId}.json").exists()
    assert len(list(tmp_path.glob("*.log"))) == 1
    assert store.operator("status")["evictedBytes"] > 0
    assert store.operator("status")["serviceSegmentBytes"] == 1900
    store.operator("off")
    recovered = DiagnosticStore(tmp_path, 1900)
    assert recovered.operator("status")["usedBytes"] == store.operator("status")["usedBytes"]
    with pytest.raises(DiagnosticCollectionClosed):
        recovered.save(latest, admission=period, require_open=True)


def test_stop_serializes_with_a_writer_and_rejects_late_segment(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    store = DiagnosticStore(tmp_path, 10_000)
    period = store.operator("on")["collectionId"]
    entered, finish = Event(), Event()
    write = store._write

    def blocked(*args):
        entered.set()
        assert finish.wait(3)
        write(*args)

    monkeypatch.setattr(store, "_write", blocked)
    packet = batch(collectionId=period)
    with ThreadPoolExecutor(max_workers=2) as workers:
        save = workers.submit(store.save, packet, admission=period, require_open=True)
        assert entered.wait(3)
        stop = workers.submit(store.operator, "off")
        assert not stop.done()
        finish.set()
        assert save.result(3) == packet.batchId
        stopped = stop.result(3)["stoppedAtNs"]
    with pytest.raises(DiagnosticCollectionClosed):
        store.save_service(period, "caddy", {"ns": stopped}, None, "late", False)


def test_docker_collector_resumes_after_anchor_and_uses_exclusive_stop(tmp_path, monkeypatch):
    collector = Collector(tmp_path)
    start = b'2026-12-07T10:00:00.000000001Z '
    middle = b'2026-12-07T10:00:01.000000001Z '
    end = b'2026-12-07T10:00:02.000000001Z '
    source = start + b'{"status":200,"request":{"uri":"/health?secret=x"}}\n'
    following = middle + b'{"status":201,"request":{"uri":"/diagnostics"}}\n'
    outside = end + b'{"status":500}\n'
    commands = []
    monkeypatch.setattr(collector, "compose", lambda *_: b"container-id")
    monkeypatch.setattr(collector, "docker", lambda *_, **_options: source + following + outside)
    monkeypatch.setattr(collector, "control", lambda action, **data: commands.append((action, data)))
    collector.collect_service("period", "caddy", None, timestamp_ns(start), timestamp_ns(middle))
    first = commands.pop()[1]
    assert first["lines"].endswith('{"status":200,"path":"/health"}\n')
    assert not first["gap"]
    collector.collect_service("period", "caddy", first["cursor"], timestamp_ns(start), timestamp_ns(end))
    second = commands.pop()[1]
    assert second["lines"].endswith('{"status":201,"path":"/diagnostics"}\n')
    assert '/health' not in second["lines"] and '500' not in second["lines"]
    assert not second["gap"]
    monkeypatch.setattr(collector, "docker", lambda *_, **_options: outside)
    collector.collect_service("period", "caddy", second["cursor"], timestamp_ns(start), timestamp_ns(end) + 1)
    assert commands.pop()[1]["gap"]


def test_streamed_export_reports_a_file_lost_to_rotation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    store = DiagnosticStore(tmp_path, 10_000)
    report = batch()
    store.save(report)
    report_path = tmp_path / f"{report.batchId}.json"
    status = json.dumps(store.operator("status")).encode()
    monkeypatch.setenv("DIAGNOSTICS_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(diagnostic_export.subprocess, "check_output", lambda *_: status)
    original_open = Path.open

    def rotated(path, *args, **kwargs):
        if path == report_path:
            path.unlink()
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", rotated)
    output = io.BytesIO()
    monkeypatch.setattr(diagnostic_export, "sys", SimpleNamespace(executable="python", stdout=SimpleNamespace(buffer=output)))
    diagnostic_export.main()
    output.seek(0)
    with tarfile.open(fileobj=output) as archive:
        manifest = json.load(archive.extractfile("summary.txt"))
        assert manifest["snapshotChanged"] is True
        assert manifest["omitted"] == [report_path.name]
        assert manifest["complete"] is False


@pytest.mark.parametrize("changes", [
    {"sessionId": "permanent-device-id"},
    {"batchId": str(uuid4()).upper()},
    {"appVersion": "private channel"},
    {"events": [{"seq": 0, "offsetMs": 0, "event": "error", "values": {"message": "secret"}}]},
    {"events": [{"seq": 0, "offsetMs": 0, "event": "error", "values": {"reason": "secret"}}]},
    {"events": [{"seq": 0, "offsetMs": 0, "event": "error", "values": {"count": True}}]},
    {"events": []},
])
def test_rejects_private_or_invalid_payloads(changes):
    with pytest.raises(ValidationError):
        batch(**changes)


@pytest.mark.asyncio
async def test_canceled_http_keeps_save_slot_until_writer_finishes(tmp_path, monkeypatch):
    application = create_app(Settings(diagnostics_directory=tmp_path, diagnostics_max_concurrent_saves=1))
    endpoint = next(route.endpoint for route in application.routes if route.path == "/diagnostics")
    started = asyncio.Event()
    writer = asyncio.get_running_loop().create_future()

    async def controlled_thread(_save, _report, **_policy):
        started.set()
        return await writer

    monkeypatch.setattr("app.main.asyncio.to_thread", controlled_thread)

    def request():
        async def receive():
            return {"type": "http.request", "body": FIXTURE.read_bytes(), "more_body": False}
        return Request({"type": "http", "headers": []}, receive=receive)

    first = asyncio.create_task(endpoint(request()))
    await started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(HTTPException) as busy:
        await endpoint(request())
    assert busy.value.status_code == 429
    assert busy.value.detail == "Diagnostics server is busy"
    assert busy.value.headers == {"Retry-After": "1"}
    assert not writer.cancelled()
    writer.set_result(batch().batchId)
    # Drain the coroutine and its completion callback; no elapsed-time measurement.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    receipt = await endpoint(request())
    assert receipt.report_id == batch().batchId
