# Checks diagnostic validation, privacy, unique storage, retention, and upload/work limits.
# Exercises collisions and storage failures without exposing internal errors to clients.
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.diagnostics import (
    DiagnosticReport,
    DiagnosticStore,
    DiagnosticUploadLimiter,
    REPORT_CODE_ALPHABET,
)
from app.main import create_app
from app.settings import Settings


def test_operator_policy_updates_live_and_survives_app_recreation(tmp_path) -> None:
    settings = Settings(diagnostics_directory=tmp_path)
    app = create_app(settings)
    store = app.state.diagnostic_store
    payload = json.loads((Path(__file__).resolve().parents[2] / "web/fixtures/diagnostics-v2.json").read_text())
    with TestClient(app) as client:
        assert client.get("/diagnostics/policy").json() == {"enabled": False, "collectionId": None}
        assert client.post("/diagnostics/policy", json={"enabled": True}).status_code == 405
        assert client.post("/diagnostics", json=report()).status_code == 403
        period = store.operator("on")["collectionId"]
        assert store.operator("on")["collectionId"] == period
        response = client.get("/diagnostics/policy")
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"enabled": True, "collectionId": period}
        assert client.post("/diagnostics", json=payload).status_code == 403
        payload["collectionId"] = period
        assert client.post("/diagnostics", json=payload).status_code == 201

    app = create_app(settings)
    store = app.state.diagnostic_store
    with TestClient(app) as client:
        assert client.get("/diagnostics/policy").json() == {"enabled": True, "collectionId": period}
        assert store.operator("off")["stoppedAtNs"] == store.operator("off")["stoppedAtNs"]
        assert client.post("/diagnostics", json=payload).status_code == 403
        assert store.operator("on")["collectionId"] != period
        assert client.post("/diagnostics", json={**payload, "batchId": str(uuid4())}).status_code == 403
        assert store.operator("status")["usedBytes"] > 0


def report(details: str = "channel=normal (redacted)\nmetrics=RTT 10ms") -> dict:
    return {
        "schemaVersion": 1,
        "createdAtMs": 123,
        "appVersion": "0.3.0",
        "androidVersion": "16 (SDK 36)",
        "networkStatus": "Connected",
        "headsetStatus": "Connected",
        "audioRoute": "Bluetooth headset",
        "details": details,
    }


def test_uploads_redacted_report_and_returns_id(tmp_path) -> None:
    app = create_app(Settings(diagnostics_directory=tmp_path))

    app.state.diagnostic_store.operator("on")
    with TestClient(app) as client:
        response = client.post("/diagnostics", json=report())

    assert response.status_code == 201
    report_id = response.json()["report_id"]
    assert re.fullmatch(r"\d{6}-[0-9A-HJKMNP-TV-Z]{4}", report_id)
    stored = json.loads((tmp_path / f"{report_id}.json").read_text(encoding="utf-8"))
    assert stored["report"]["details"].startswith("channel=normal (redacted)")
    assert "SECRET42" not in json.dumps(stored)


def test_report_code_uses_server_utc_date_and_unambiguous_alphabet(tmp_path) -> None:
    store = DiagnosticStore(tmp_path, 1_048_576, now=lambda: 0, suffix=lambda: "A234")

    report_id = store.save(DiagnosticReport.model_validate(report()))

    assert report_id == "700101-A234"
    assert set(REPORT_CODE_ALPHABET).isdisjoint("ILOU")


def test_retries_colliding_report_code_without_overwriting(tmp_path) -> None:
    existing = tmp_path / "700101-AAAA.json"
    existing.write_text("original", encoding="utf-8")
    suffixes = iter(["AAAA", "B234"])
    store = DiagnosticStore(
        tmp_path,
        1_048_576,
        now=lambda: 0,
        suffix=lambda: next(suffixes),
    )

    report_id = store.save(DiagnosticReport.model_validate(report()))

    assert report_id == "700101-B234"
    assert existing.read_text(encoding="utf-8") == "original"


def test_parallel_saves_have_unique_codes(tmp_path) -> None:
    sequence = count()
    store = DiagnosticStore(
        tmp_path,
        1_048_576,
        now=lambda: 0,
        suffix=lambda: f"{next(sequence):04X}",
    )
    diagnostic_report = DiagnosticReport.model_validate(report())

    with ThreadPoolExecutor(max_workers=8) as executor:
        report_ids = list(executor.map(lambda _: store.save(diagnostic_report), range(32)))

    assert len(set(report_ids)) == 32
    assert len(list(tmp_path.glob("*.json"))) == 32


def test_rejects_sensitive_details_and_unknown_fields(tmp_path) -> None:
    app = create_app(Settings(diagnostics_directory=tmp_path))

    with TestClient(app) as client:
        clear_channel = client.post("/diagnostics", json=report("channel=SECRET42"))
        audio_payload = client.post("/diagnostics", json=report("AuDiO_PaYlOaD=AAE="))
        extra_field = client.post("/diagnostics", json={**report(), "audioPayload": "AAE="})

    assert clear_channel.status_code == 422
    assert audio_payload.status_code == 422
    assert extra_field.status_code == 422
    assert list(tmp_path.glob("*.json")) == []


def test_rejects_unsupported_schema_and_large_body(tmp_path) -> None:
    app = create_app(
        Settings(diagnostics_directory=tmp_path, diagnostics_max_body_bytes=64),
    )
    unsupported = {**report(), "schemaVersion": 2}

    with TestClient(app) as client:
        schema_response = client.post("/diagnostics", json=unsupported)
        size_response = client.post("/diagnostics", json=report())

    assert schema_response.status_code == 413
    assert size_response.status_code == 413


def test_retains_old_reports_without_age_limit(tmp_path) -> None:
    old_report = tmp_path / "old.json"
    old_report.write_text("{}", encoding="utf-8")
    app = create_app(
        Settings(
            diagnostics_directory=tmp_path,
            diagnostics_max_storage_bytes=32768,
        ),
    )

    app.state.diagnostic_store.operator("on")
    with TestClient(app) as client:
        for created_at in range(3):
            payload = {**report(), "createdAtMs": created_at}
            assert client.post("/diagnostics", json=payload).status_code == 201

    assert old_report.exists()
    assert len(list(tmp_path.glob("*.json"))) == 4


def test_storage_failure_returns_safe_error(tmp_path) -> None:
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("file", encoding="utf-8")
    app = create_app(Settings(diagnostics_directory=blocked))

    with TestClient(app) as client:
        response = client.post("/diagnostics", json=report())

    assert response.status_code == 503
    assert response.json() == {"detail": "Diagnostics storage unavailable"}


def test_rate_limits_diagnostic_uploads_before_storage(tmp_path) -> None:
    app = create_app(
        Settings(
            diagnostics_directory=tmp_path,
            diagnostics_max_uploads_per_minute=2,
            diagnostics_max_uploads_per_client_per_minute=2,
        )
    )

    app.state.diagnostic_store.operator("on")
    with TestClient(app) as client:
        assert client.post("/diagnostics", json=report()).status_code == 201
        assert client.post("/diagnostics", json=report()).status_code == 201
        rejected = client.post("/diagnostics", json=report())

    assert rejected.status_code == 429
    assert rejected.json() == {"detail": "Too many diagnostic reports"}
    assert rejected.headers["retry-after"] == "60"
    assert len(list(tmp_path.glob("*.json"))) == 2


@pytest.mark.asyncio
async def test_diagnostic_rate_limit_resets_after_window() -> None:
    current = [10.0]
    limiter = DiagnosticUploadLimiter(1, 1, 60, now=lambda: current[0])

    assert await limiter.allow("client-a")
    assert not await limiter.allow("client-a")
    current[0] += 60
    assert await limiter.allow("client-a")


@pytest.mark.asyncio
async def test_diagnostic_client_limit_does_not_consume_other_clients_global_slots() -> None:
    limiter = DiagnosticUploadLimiter(3, 1, 60)

    assert await limiter.allow("client-a")
    assert not await limiter.allow("client-a")
    assert await limiter.allow("client-b")
    assert await limiter.allow("client-c")
    assert not await limiter.allow("client-d")


def test_busy_diagnostic_storage_fails_fast(tmp_path) -> None:
    app = create_app(
        Settings(
            diagnostics_directory=tmp_path,
            diagnostics_max_concurrent_saves=1,
        )
    )
    started = threading.Event()
    release = threading.Event()

    def blocking_save(_report: DiagnosticReport, **_policy) -> str:
        started.set()
        assert release.wait(timeout=2)
        return "260723-TEST"

    app.state.diagnostic_store.save = blocking_save
    app.state.diagnostic_store.operator("on")
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(client.post, "/diagnostics", json=report())
        assert started.wait(timeout=1)
        try:
            busy = client.post("/diagnostics", json=report())
        finally:
            release.set()
        completed = first.result(timeout=2)

    assert completed.status_code == 201
    assert busy.status_code == 429
    assert busy.json() == {"detail": "Diagnostics server is busy"}
    assert busy.headers["retry-after"] == "1"


def test_v2_http_idempotency_conflict_and_privacy(tmp_path) -> None:
    payload = json.loads((Path(__file__).resolve().parents[2] / "web/fixtures/diagnostics-v2.json").read_text())
    app = create_app(Settings(diagnostics_directory=tmp_path))
    collection_id = app.state.diagnostic_store.operator("on")["collectionId"]
    payload["collectionId"] = collection_id
    with TestClient(app) as client:
        first = client.post("/diagnostics", json=payload)
        duplicate = client.post("/diagnostics", json=payload)
        conflict = client.post("/diagnostics", json={**payload, "droppedEvents": 1})
        private = client.post("/diagnostics", json={**payload, "secret": "SECRET-MUST-NOT-ECHO"})
    assert first.status_code == duplicate.status_code == 201
    assert first.json() == duplicate.json() == {"report_id": payload["batchId"]}
    assert conflict.status_code == 409
    assert private.status_code == 422
    assert "SECRET-MUST-NOT-ECHO" not in private.text
    assert len(list(tmp_path.glob("*.json"))) == 1


def test_web_trace_persists_with_the_batch_and_rejects_private_fields(tmp_path) -> None:
    fixture = json.loads((Path(__file__).resolve().parents[2] / "web/fixtures/diagnostics-v2.json").read_text())
    previous = fixture["events"][-1]
    trace = {
        "schema": 1, "ordinal": 2, "event": "clock", "at": 1234,
        "values": {"action": "invalid", "reason": "clock", "kind": "clock_diverged", "offset": -200, "limit": 1},
    }
    entry = {
        "seq": previous["seq"] + 1, "offsetMs": previous["offsetMs"] + 1,
        "event": "web_trace", "trace": trace, "rejected": 0,
    }
    timeout = {
        **entry, "seq": entry["seq"] + 1, "offsetMs": entry["offsetMs"] + 1001, "trace": {
            "schema": 1, "ordinal": 3, "event": "transport", "at": 2235,
            "values": {"action": "retry", "reason": "pong_timeout", "kind": "late_pong",
                       "operation": 11, "pingSent": 1234, "waitMs": 1001},
        },
    }
    payload = {**fixture, "platform": "web", "events": [*fixture["events"], entry, timeout]}
    app = create_app(Settings(diagnostics_directory=tmp_path))
    collection_id = app.state.diagnostic_store.operator("on")["collectionId"]
    payload["collectionId"] = collection_id
    with TestClient(app) as client:
        first = client.post("/diagnostics", json=payload)
        duplicate = client.post("/diagnostics", json=payload)
        assert first.status_code == duplicate.status_code == 201
        assert first.json() == duplicate.json() == {"report_id": payload["batchId"]}
        assert client.post("/diagnostics", json={**payload, "platform": "android"}).status_code == 422
        for values in ({"token": "PRIVATE"}, {"reason": "PRIVATE"}, {"offset": True}):
            invalid = {**entry, "trace": {**trace, "values": values}}
            response = client.post("/diagnostics", json={**payload, "events": [invalid]})
            assert response.status_code == 422
            assert "PRIVATE" not in response.text
    stored = json.loads((tmp_path / f"{payload['batchId']}.json").read_text())
    assert stored["report"] == payload


def test_v2_wire_size_limit_is_smaller_than_legacy(tmp_path) -> None:
    payload = json.loads((Path(__file__).resolve().parents[2] / "web/fixtures/diagnostics-v2.json").read_text())
    body = json.dumps(payload) + " " * 16384
    with TestClient(create_app(Settings(diagnostics_directory=tmp_path))) as client:
        response = client.post("/diagnostics", content=body, headers={"content-type": "application/json"})
    assert response.status_code == 413
    assert not list(tmp_path.glob("*.json"))


@pytest.mark.parametrize("platform", ["android", "headless"])
def test_native_recovery_reports_are_saved_with_allowlisted_values(tmp_path, platform):
    fixtures = Path(__file__).resolve().parents[2] / "web/fixtures"
    payload = json.loads((fixtures / "diagnostics-v2.json").read_text())
    events = json.loads((fixtures / "diagnostics-v2-recovery.json").read_text())
    if platform == "headless":
        for event in events[1:]:
            event["values"]["stream"] = 1
    payload.update(platform=platform, events=events)
    app = create_app(Settings(diagnostics_directory=tmp_path))
    collection_id = app.state.diagnostic_store.operator("on")["collectionId"]
    payload["collectionId"] = collection_id
    with TestClient(app) as client:
        assert client.post("/diagnostics", json=payload).status_code == 201
        for values in ({"reason": "PRIVATE"}, {"token": "PRIVATE"}, {"generation": True}, {"waitMs": -1}):
            response = client.post("/diagnostics", json={**payload, "events": [{**events[1], "values": values}]})
            assert response.status_code == 422
            assert "PRIVATE" not in response.text
    assert json.loads((tmp_path / f"{payload['batchId']}.json").read_text())["report"] == payload


def test_eight_diagnostic_sessions_share_one_ip_without_spurious_rate_limit(tmp_path) -> None:
    # The shared resource is the per-IP intake limit; no voice clients are needed.
    fixture = json.loads((Path(__file__).resolve().parents[2] / "web/fixtures/diagnostics-v2.json").read_text())
    batches = [{**fixture, "sessionId": str(uuid4()), "batchId": str(uuid4())} for _ in range(8)]
    app = create_app(Settings(diagnostics_directory=tmp_path))
    collection_id = app.state.diagnostic_store.operator("on")["collectionId"]
    for item in batches:
        item["collectionId"] = collection_id
    with TestClient(app) as client:
        for payload in batches + batches:
            response = client.post("/diagnostics", json=payload)
            assert response.status_code == 201
            assert response.json() == {"report_id": payload["batchId"]}
    assert len(list(tmp_path.glob("*.json"))) == 8
