"""Diagnostic state-machine checks use injected time and HTTP, never a live service."""

import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from zenptt_headless.diagnostics import BATCH_BYTES, BUFFER_BYTES, Diagnostics


def collector(post=None):
    clock = [0.0]
    diagnostics = Diagnostics("wss://example.test/ws", now=lambda: clock[0],
                              wall=lambda: 1700000000, jitter=lambda: 0, post=post)
    diagnostics._schedule = lambda: None
    return diagnostics, clock


def test_off_privacy_and_read_only_snapshot():
    d, _ = collector()
    d.record("user_action", action="connect")
    assert not d.pending and d.size_bytes == 0
    d.set_enabled(True)
    d.record("error", message="SECRET")
    d.record("error", reason="SECRET")
    d.record("state_changed", state="connected")
    before = d.snapshot()
    assert before == d.snapshot()
    assert "SECRET" not in json.dumps(before)
    d.set_enabled(False)
    assert d.size_bytes == 0 and not d.pending and d.snapshot()["events"] == []


def test_shared_fixture_events_and_byte_budget():
    d, clock = collector()
    d.set_enabled(True)
    fixture = json.loads((Path(__file__).resolve().parents[2] / "web/fixtures/diagnostics-v2.json").read_text())
    for event in fixture["events"][1:]:
        clock[0] = event["offsetMs"] / 1000
        d.record(event["event"], **event["values"])
    packet = d._prepare()
    assert json.loads(packet[1])["events"] == fixture["events"]
    for index in range(10000):
        d.record("state_changed", count=index)
        assert d.size_bytes <= BUFFER_BYTES
    assert d._prepare() == packet
    assert len(packet[1]) <= BATCH_BYTES
    assert d.snapshot()["droppedEvents"] > 0


@pytest.mark.asyncio
async def test_idle_gate_shared_voice_retry_and_drain():
    bodies = []
    responses = [(429, "5"), (503, None), (201, None)]

    async def post(body):
        bodies.append(body)
        status, retry = responses.pop(0)
        return status, json.loads(body)["batchId"], retry

    d, clock = collector(post)
    d.set_enabled(True)
    await d._upload()
    assert not bodies
    clock[0] = 3
    d.voice_busy("first", True)
    d.voice_busy("second", True)
    d.voice_busy("first", False)
    await d._upload()
    assert not bodies
    d.voice_busy("second", False)
    clock[0] = 5.999
    await d._upload()
    assert not bodies
    clock[0] = 6
    await d._upload()
    clock[0] = 10.999
    await d._upload()
    assert len(bodies) == 1
    clock[0] = 11
    await d._upload()
    clock[0] = 13
    await d._upload()
    assert len(bodies) == 3 and len(set(bodies)) == 1 and not d.pending


@pytest.mark.asyncio
async def test_recovery_survives_ordinary_overflow_and_pinned_429():
    bodies = []

    async def post(body):
        bodies.append(body)
        if len(bodies) == 1:
            return 429, None, "5"
        return 201, json.loads(body)["batchId"], None

    d, clock = collector(post)
    d.set_enabled(True)
    clock[0] = 3
    await d._upload()
    streams = [d.stream(), d.stream()]
    chain = json.loads((Path(__file__).resolve().parents[2] /
                        "web/fixtures/diagnostics-v2-recovery.json").read_text())[1:]
    for count in range(4000):
        d.record("state_changed", count=count)
    for event in chain:
        for stream in streams:
            d.record(event["event"], stream=stream, **event["values"])
    clock[0] = 2  # A backward clock cannot make offsets decrease within a batch.
    d.record("transport", action="retry", reason="PRIVATE", generation=1)
    for count in range(4000):
        d.record("state_changed", count=count)
    assert d.size_bytes <= BUFFER_BYTES
    assert d.snapshot()["droppedEvents"] > 0
    clock[0] = 7.999
    await d._upload()
    assert len(bodies) == 1
    clock[0] = 8
    await d._upload()
    await d._upload()
    assert bodies[1] == bodies[0]
    events = json.loads(bodies[2])["events"]
    assert [e["seq"] for e in events] == sorted(e["seq"] for e in events)
    assert [e["offsetMs"] for e in events] == sorted(e["offsetMs"] for e in events)
    assert len(bodies[2]) <= BATCH_BYTES
    for stream in streams:
        assert [(e["event"], e["values"]) for e in events if e["values"].get("stream") == stream] == [
            (e["event"], dict(e["values"], stream=stream)) for e in chain
        ]


def test_priority_only_overflow_keeps_newest_incidents():
    d, _ = collector()
    d.set_enabled(True)
    for operation in range(4000):
        d.record("transport", action="retry", reason="pong_timeout", generation=1, operation=operation)
    snapshot = d.snapshot()
    assert 0 < snapshot["droppedEvents"] < 4001
    assert snapshot["events"][0]["seq"] == snapshot["droppedEvents"]
    assert snapshot["events"][-1]["values"]["operation"] == 3999
    assert d.size_bytes <= BUFFER_BYTES


@pytest.mark.asyncio
async def test_disable_fences_late_success():
    d = None

    async def post(body):
        d.set_enabled(False)
        d.set_enabled(True)
        return 201, json.loads(body)["batchId"], None

    d, clock = collector(post)
    d.set_enabled(True)
    old = d.snapshot()["sessionId"]
    clock[0] = 3
    await d._upload()
    assert d.pending and d.snapshot()["sessionId"] != old


@pytest.mark.asyncio
async def test_voice_cancels_and_preserves_packet():
    started = asyncio.Event()
    canceled = asyncio.Event()

    async def post(_body):
        started.set()
        try:
            await asyncio.Future()
        finally:
            canceled.set()

    d, clock = collector(post)
    d.set_enabled(True)
    clock[0] = 3
    d._start_upload()
    await started.wait()
    packet = d._packet
    d.voice_busy("voice", True)
    await canceled.wait()
    with pytest.raises(asyncio.CancelledError):
        await d._task
    assert d._packet == packet


@pytest.mark.asyncio
@pytest.mark.parametrize("session_lost", [False, True])
async def test_receive_recovery_blocks_upload_until_audio_is_consumed_or_abandoned(session_lost):
    from zenptt_headless import ClientConfig, HeadlessClient
    from zenptt_headless.assembler import BurstAssembler

    class Decoder:
        def close(self):
            pass

    started = asyncio.Event()
    bodies = []

    async def post(body):
        bodies.append(body)
        if len(bodies) == 1:
            started.set()
            await asyncio.Future()
        return 201, json.loads(body)["batchId"], None

    d, clock = collector(post)
    client = HeadlessClient(ClientConfig("ws://test"), diagnostics=d)
    client._now = lambda: int(clock[0] * 1000)
    client._assembler = BurstAssembler(Decoder, pcm_budget=client._pcm_budget)
    d.set_enabled(True)
    clock[0] = 3
    d._start_upload()
    await started.wait()
    old = client._attach_transport(object())
    await client._handle_control(
        {"type": "burst_started", "burst_id": "voice", "burst_index": 0}, context=old,
    )
    with pytest.raises(asyncio.CancelledError):
        await d._task
    client._assembler.gaps("voice", [{"first_sequence": 0, "count": 1}])
    assert client._detach_transport(old)
    clock[0] = 30
    await d._upload()
    assert len(bodies) == 1

    resumed = client._attach_transport(object())
    assert not client._detach_transport(old)
    if session_lost:
        client._lose_session("resume_rejected", resumed)
        preserved = await client.receive()
        assert preserved.audio.byte_length == 640 and preserved.incomplete
    else:
        sealed = {"type": "burst_sealed", "burst_id": "voice", "burst_index": 0,
                  "final_next_sequence": 1, "resolved_next_sequence": 1, "result": "complete"}
        await client._handle_control(sealed, context=old)
        assert client._events.empty()
        await client._handle_control(sealed, context=resumed)
        clock[0] = 60
        await d._upload()
        assert len(bodies) == 1  # Completed audio still belongs to the consumer queue.
        assert len((await client.receive()).audio.data) == 640

    clock[0] += 2.999
    await d._upload()
    assert len(bodies) == 1
    clock[0] += 0.002
    await d._upload()
    assert len(bodies) == 2 and bodies[0] == bodies[1]


@pytest.mark.asyncio
async def test_permanent_error_suspends_until_reenabled():
    calls = []

    async def post(body):
        calls.append(body)
        return 422, None, None

    d, clock = collector(post)
    d.set_enabled(True)
    clock[0] = 3
    await d._upload()
    clock[0] = 100
    await d._upload()
    assert len(calls) == 1 and d.pending
    d.set_enabled(False)
    d.set_enabled(True)
    clock[0] = 103
    await d._upload()
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_client_and_bot_share_collector_without_independent_logs(caplog):
    from zenptt_headless import ClientConfig, HeadlessClient
    from zenptt_headless.bot import BotConfig, _BotRunner
    from zenptt_headless.types import PcmAudio, ReceivedBurst

    d, _ = collector()
    first = HeadlessClient(ClientConfig("ws://test"), diagnostics=d)
    second = HeadlessClient(ClientConfig("ws://test"), diagnostics=d)
    first.record_diagnostic("error", reason="handler")
    assert not d.pending
    d.set_enabled(True)

    async def fail(_burst):
        raise ValueError("PRIVATE ERROR MESSAGE")

    runner = _BotRunner(BotConfig(first.config), fail, first)
    await runner._handle_burst(ReceivedBurst("private-burst", 0, PcmAudio(bytes(640)), (), (), "complete"))
    assert any(event["event"] == "error" and event["values"].get("reason") == "handler"
               for event in d.snapshot()["events"])
    assert "PRIVATE" not in json.dumps(d.snapshot()) and caplog.text == ""
    second.record_diagnostic("state_changed", state="connected")
    assert first.diagnostic_snapshot() == second.diagnostic_snapshot()
    await first.stop()
    assert d.enabled and d.pending
    d.set_enabled(False)


def test_only_pending_audio_holds_receive_queue_gate():
    from zenptt_headless import ClientConfig, HeadlessClient
    from zenptt_headless.types import ReceiveInterrupted

    d, _ = collector()
    client = HeadlessClient(ClientConfig("ws://test"), diagnostics=d)
    client._offer_event(ReceiveInterrupted(None, None, "session_lost"))
    assert not d._busy


@pytest.mark.asyncio
async def test_off_on_reserves_canceled_http_payload_until_completion():
    started = asyncio.Event()
    wire = []

    async def post(body):
        wire.append(body)
        started.set()
        await asyncio.Future()

    d, clock = collector(post)
    d.set_enabled(True)
    for count in range(200):
        d.record("state_changed", count=count)
    clock[0] = 3
    d._start_upload()
    await started.wait()
    d.set_enabled(False)
    d.set_enabled(True)
    for count in range(10000):
        d.record("state_changed", count=count)
    independently_counted = sum(len(body) for _, body in (*d._queue, *d._priority)) + len(wire[0])
    assert independently_counted <= BUFFER_BYTES
    assert d.size_bytes == independently_counted
    assert d.snapshot()["inFlight"] is None
    with pytest.raises(asyncio.CancelledError):
        await d._task
    assert d.pending


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"not-json", b"", b'{"report_id":', b"\xff"])
async def test_malformed_successful_http_receipt_suspends_until_reenabled(monkeypatch, body):
    calls = []

    class Response:
        status_code = 200
        is_success = True
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def aiter_bytes(self):
            yield body

    class Http:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        def stream(self, *_args, **kwargs):
            calls.append(kwargs["content"])
            return Response()

    # Exercise the production body parser; transport and deadline do no real I/O.
    async def controlled_wait(awaitable, _timeout):
        return await awaitable

    monkeypatch.setitem(sys.modules, "httpx", SimpleNamespace(AsyncClient=Http))
    monkeypatch.setattr(asyncio, "wait_for", controlled_wait)
    d, clock = collector()
    d.set_enabled(True)
    clock[0] = 3
    await d._upload()
    clock[0] = 1000
    await d._upload()
    assert len(calls) == 1 and d.pending
    d.set_enabled(False)
    d.set_enabled(True)
    clock[0] += 3
    await d._upload()
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["denied", "encoder_failure", "empty", "sent", "canceled"])
async def test_bot_and_client_record_one_outcome_per_send(monkeypatch, outcome):
    from zenptt_headless import ClientConfig, HeadlessClient, PcmAudio, SendResult
    from zenptt_headless.bot import BotConfig, _BotRunner

    class Encoder:
        def __init__(self):
            if outcome == "encoder_failure":
                raise RuntimeError("controlled encoder failure")

        def close(self):
            pass

    async def floor(_outgoing):
        if outcome == "canceled":
            raise asyncio.CancelledError
        if outcome == "sent":
            grant(_outgoing, {})
            return {"type": "ptt_granted"}
        return {"type": "ptt_denied", "reason": "server_busy"}

    def grant(outgoing, _grant):
        outgoing.burst_id = "test-burst"
        outgoing.phase = "ending"

    async def finish(outgoing):
        outgoing.buffer.next_sequence = 1
        return SendResult("sent", "complete", outgoing.burst_id)

    d, _ = collector()
    d.set_enabled(True)
    client = HeadlessClient(ClientConfig("ws://test"), diagnostics=d)
    client._now = lambda: 0
    client._encoder_factory = Encoder
    monkeypatch.setattr(client, "_request_floor", floor)
    monkeypatch.setattr(client, "_accept_grant", grant)
    monkeypatch.setattr(client, "_finish_outgoing", finish)
    runner = _BotRunner(BotConfig(client.config), None, client)
    audio = PcmAudio(b"" if outcome == "empty" else bytes(640))
    if outcome == "canceled":
        with pytest.raises(asyncio.CancelledError):
            await runner._send_response("source", audio, 0)
    else:
        await runner._send_response("source", audio, 0)
    finished = [event for event in d.snapshot()["events"] if event["event"] == "transmission_finished"]
    assert len(finished) == 1
    assert finished[0]["values"]["result"] == {
        "sent": "accepted", "canceled": "interrupted",
    }.get(outcome, "rejected")
