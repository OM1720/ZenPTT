# Checks ordered byte-bounded output, ACK coalescing, and independent slow-client handling.
# Exercises send timeouts and resumable backpressure without losing queue accounting.
import asyncio
import json
import sys
from time import get_clock_info
from typing import Any

import pytest

from app.client_session import ClientSession
from app.domain import Channel, ClockMapping, ClockSample, LogicalMember, StoredFrame, TalkBurst
from app.media_timing import ServerMediaTimingDiagnostics
from app.ordered_output import PendingMedia
from app.protocol import AudioPolicy, DOWNLINK_MEDIA_TYPE, decode_media
from app.session import SessionManager
from app.settings import Settings


BURST_ID = "00000000-0000-0000-0000-000000111111"


def pending_media(payload: bytes, sequence: int = 0, *, revision: int = 0) -> PendingMedia:
    return PendingMedia(revision, "incarnation", BURST_ID, 0,
                        (StoredFrame(sequence, payload, 0, 0),), AudioPolicy().audio_lifetime_ms)


def media_session(socket, now_ms=lambda: 0) -> ClientSession:
    session = ClientSession(socket, now_ms=now_ms, resume_window_ms=AudioPolicy().resume_window_ms)
    session.channel = Channel("ROOM", 12, incarnation_id="incarnation")
    session.member = LogicalMember("listener", "ROOM", b"", 0, 1, session.session_id, 0)
    return session


def audio_at(packet: bytes) -> tuple[int, tuple[bytes, ...]]:
    envelope = decode_media(packet, expected_type=DOWNLINK_MEDIA_TYPE)
    return envelope.first_sequence, tuple(frame.payload for frame in envelope.frames)


class FakeWebSocket:
    def __init__(self, block: bool = False) -> None:
        self.block = block
        self.release = asyncio.Event()
        self.send_started = asyncio.Event()
        self.messages: list[tuple[str, Any]] = []
        self.close_code: int | None = None

    async def send_json(self, message: dict[str, Any]) -> None:
        if self.block:
            await self.release.wait()
        self.messages.append(("json", message))

    async def send_bytes(self, message: bytes) -> None:
        self.send_started.set()
        if self.block:
            await self.release.wait()
        self.messages.append(("bytes", message))

    async def close(self, code: int) -> None:
        self.close_code = code


@pytest.mark.asyncio
async def test_outbound_preserves_enqueue_order() -> None:
    socket = FakeWebSocket()
    session = media_session(socket)
    assert session.offer_ordered(pending_media(b"one"))
    assert session.offer_json({"type": "state"})
    assert session.offer_ordered(pending_media(b"two", 1))
    session.start_outbound()
    try:
        for _ in range(100):
            if len(socket.messages) == 3 and session.queued_bytes == 0:
                break
            await asyncio.sleep(0)
        assert [kind for kind, _ in socket.messages] == ["bytes", "json", "bytes"]
        assert audio_at(socket.messages[0][1]) == (0, (b"one",))
        assert socket.messages[1][1] == {"type": "state"}
        assert audio_at(socket.messages[2][1]) == (1, (b"two",))
        assert session.dispatched_cursor == (0, 2)
        assert session.queued_bytes == 0
    finally:
        await session.stop_outbound()


@pytest.mark.asyncio
async def test_pending_uplink_ack_respects_outbound_limit() -> None:
    burst_id = "00000000-0000-0000-0000-000000000001"
    session = ClientSession(FakeWebSocket(), max_outbound_bytes=128)
    assert session.queue_uplink_ack(burst_id, 3)
    assert not session.offer_json({"type": "filler", "payload": "x" * 80})
    await asyncio.sleep(0)
    assert session.closing
    assert session.websocket.close_code == 1008
    await session.stop_outbound()
    assert not session.pending_uplink_acks
    assert session.queued_bytes == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_fits", [True, False])
async def test_two_ack_slots_and_inflight_send_bound_final_terminal(
    terminal_fits: bool,
) -> None:
    class BlockedJsonSocket(FakeWebSocket):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()

        async def send_json(self, message: dict[str, Any]) -> None:
            if not self.messages:
                self.started.set()
                await self.release.wait()
            await super().send_json(message)

    first = "00000000-0000-0000-0000-000000000001"
    second = "00000000-0000-0000-0000-000000000002"
    first_ack = {"type": "uplink_ack", "burst_id": first, "next_sequence": 9, "lease_expires_at_ms": None}
    final_ack = {"type": "uplink_ack", "burst_id": second, "next_sequence": 10, "lease_expires_at_ms": None}
    burst = TalkBurst(
        burst_id=second, index=1, owner_member_id="owner", request_seq=1,
        grant_time_ms=0, lease_expires_at_ms=5_000,
        eligible_member_ids=frozenset({"owner"}), state="sealed",
        final_next_sequence=10, result="complete", sealed_at_ms=0,
        mapping=ClockMapping(0, 1), sample=ClockSample("transport", 1, 0, 0, 0, 0),
        policy=AudioPolicy(), announced_next_sequence=10, resolved_next_sequence=10,
        release_reason="released", released_at_ms=0, drain_until_ms=5000, result_expires_at_ms=3000,
    )
    terminal = {
        "type": "ptt_ended", "burst_id": second, "burst_index": 1,
        "state": "sealed", "release_reason": "released", "result": "complete", "final_next_sequence": 10,
        "request_seq": 1, "resolved_next_sequence": 10, "released_at_ms": 0,
        "drain_until_ms": 5000, "sealed_at_ms": 0, "result_expires_at_ms": 3000,
    }
    def compact_size(message: dict[str, Any]) -> int:
        return len(json.dumps(message, separators=(",", ":")).encode())

    full_limit = sum(map(compact_size, (first_ack, final_ack, terminal)))
    socket = BlockedJsonSocket()
    session = ClientSession(socket, max_outbound_bytes=full_limit - (not terminal_fits))
    manager = SessionManager(Settings())
    assert session.queue_uplink_ack(first, 9)
    session.flush_uplink_acks(first)
    session.start_outbound()
    try:
        await asyncio.wait_for(socket.started.wait(), 1)
        assert session.queued_bytes == compact_size(first_ack)
        assert session.queue_uplink_ack(second, 9)
        assert session.queue_uplink_ack(second, 10)
        assert session.queue_uplink_ack(second, 8)
        assert session.pending_uplink_acks[second][0] == 10
        assert session.queued_bytes == compact_size(first_ack) + compact_size(final_ack)

        manager.send_ptt_ended(session, burst)
        queued = [message for message, _ in session.outbound_queue]
        if terminal_fits:
            assert queued == [final_ack, terminal]
            assert not session.closing
            assert session.queued_bytes == full_limit
            socket.release.set()
            for _ in range(100):
                if session.queued_bytes == 0:
                    break
                await asyncio.sleep(0)
            assert [message for _, message in socket.messages] == [
                first_ack, final_ack, terminal,
            ]
            assert session.uplink_acks_sent == 2
        else:
            assert queued == [final_ack]
            assert session.closing
            await asyncio.sleep(0)
            assert socket.close_code == 1008
    finally:
        socket.release.set()
        await session.stop_outbound()
    assert session.queued_bytes == 0
    assert not session.pending_uplink_acks


@pytest.mark.asyncio
async def test_limit_uses_actual_serialized_bytes() -> None:
    socket = FakeWebSocket()
    session = ClientSession(socket, max_outbound_bytes=24)
    assert session.offer_json({"x": "1234"})
    assert session.offer_json({"x": "1234"})
    assert not session.offer_json({"x": "a"})
    await asyncio.sleep(0)
    assert session.queued_bytes == 24
    assert socket.close_code == 1008


@pytest.mark.asyncio
async def test_slow_listener_does_not_block_another_socket() -> None:
    from tests.delivery_helpers import DeliveryHarness
    from tests.helpers import audio_message

    h = DeliveryHarness()
    slow_entered, release, last_received, sealed = (asyncio.Event() for _ in range(4))
    try:
        owner, slow, fast = [(await h.join())[0] for _ in range(3)]
        burst_id = (await h.create(owner)).burst_id
        for listener in (slow, fast):
            await h.manager.listen(listener, 0, 0)
            assert listener.listen_registration == (0, 0)
            initial = await h.flush(listener)
        # Flush setup before starting either writer so no capacity callback can pump the first frame.
        start, = (m for m in initial if m["type"] != "channel_state")
        assert (start["type"], start["burst_id"]) == ("burst_started", burst_id)

        async def hold_first_audio(packet: bytes) -> None:
            assert audio_at(packet) == (0, (b"first",))
            slow_entered.set()
            await release.wait()

        async def observe_audio(packet: bytes) -> None:
            fast.websocket.messages.append(packet)
            if audio_at(packet)[0] == 1:
                last_received.set()

        async def observe_control(message: str) -> None:
            value = json.loads(message)
            fast.websocket.messages.append(value)
            if value["type"] == "burst_sealed":
                sealed.set()

        slow.websocket.send_bytes = hold_first_audio
        fast.websocket.send_bytes = observe_audio
        fast.websocket.send_text = observe_control
        slow.start_outbound()
        fast.start_outbound()
        for sequence, payload, received in ((0, b"first", slow_entered), (1, b"last", last_received)):
            packet = audio_message(sequence, burst_id=burst_id, timestamp_ms=h.now, payload=payload)
            await asyncio.wait_for(h.manager.handle_audio(owner, packet), 1)
            await asyncio.wait_for(received.wait(), 1)
        assert not sealed.is_set()
        await asyncio.wait_for(h.manager.handle_text(owner, json.dumps({
            "type": "burst_end", "burst_id": burst_id, "final_next_sequence": 2,
        })), 1)
        await asyncio.wait_for(sealed.wait(), 1)

        first, last, released, final = [
            m for m in fast.websocket.messages if isinstance(m, bytes) or m["type"] != "channel_state"
        ]
        for sequence, (packet, payload) in enumerate(((first, b"first"), (last, b"last"))):
            media = decode_media(packet, expected_type=DOWNLINK_MEDIA_TYPE)
            assert (media.burst_id, media.first_sequence) == (burst_id, sequence)
            assert tuple(frame.payload for frame in media.frames) == (payload,)
        assert (released["type"], released["burst_id"]) == ("burst_released", burst_id)
        assert (final["type"], final["burst_id"], final["final_next_sequence"], final["result"]) == (
            "burst_sealed", burst_id, 2, "complete",
        )
        assert fast.dispatched_cursor == (1, 0)
        assert slow.dispatched_cursor == (0, 0) and slow.ordered_inflight is not None
        assert not any(isinstance(m, bytes) for m in slow.websocket.messages)
    finally:
        release.set()
        await asyncio.wait_for(h.finish(), 1)


@pytest.mark.asyncio
async def test_in_flight_bytes_remain_inside_the_socket_budget() -> None:
    socket = FakeWebSocket(block=True)
    session = ClientSession(socket, max_outbound_bytes=13)
    session.start_outbound()
    try:
        assert session.offer_json({"x": "12345"})
        await asyncio.sleep(0)
        assert session.queued_bytes == 13
        assert not session.offer_json({"x": "a"})
        await asyncio.sleep(0)
        assert socket.close_code == 1008
    finally:
        socket.release.set()
        await session.stop_outbound()


async def check_send_watchdog(
    session: ClientSession, monkeypatch: pytest.MonkeyPatch,
    entered: asyncio.Event, cancelled: asyncio.Event,
) -> None:
    # docs/SERVER_STATE.md#ordered-dispatch documents the ten-second send watchdog.
    deadline = 10.0
    loop = asyncio.get_running_loop()
    real_time = loop.time
    now = 0.0

    async def wait_at_current_time(event: asyncio.Event, message: str) -> None:
        watchdog = real_time() + 1
        while not event.is_set():
            assert real_time() < watchdog, message
            await asyncio.sleep(0)

    with monkeypatch.context() as controlled:
        controlled.setattr(loop, "time", lambda: now)
        session.start_outbound()
        await wait_at_current_time(entered, "The blocked send never started")
        # asyncio may run a timer one clock tick early. Stay outside that window.
        now = deadline - 2 * get_clock_info("monotonic").resolution
        for _ in range(10):
            await asyncio.sleep(0)
        assert not cancelled.is_set(), "Send cancelled before the ten-second deadline"
        now = deadline
        await wait_at_current_time(cancelled, "Send stayed blocked at the ten-second deadline")


@pytest.mark.asyncio
async def test_blocked_send_closes_socket_for_resume(monkeypatch: pytest.MonkeyPatch, record_property) -> None:
    loop = asyncio.get_running_loop()
    record_property("timer_runtime", f"{sys.platform}:{type(loop).__module__}.{type(loop).__name__}")
    socket = FakeWebSocket()
    session = media_session(socket)
    entered, cancelled = asyncio.Event(), asyncio.Event()
    send_bytes = socket.send_bytes

    async def blocked_send(packet: bytes) -> None:
        if audio_at(packet) == (0, (b"received",)):
            await send_bytes(packet)
            return
        assert audio_at(packet) == (1, (b"pending",))
        assert session.dispatched_cursor == (0, 1)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(socket, "send_bytes", blocked_send)
    try:
        assert session.offer_ordered(pending_media(b"received"))
        assert session.offer_ordered(pending_media(b"pending", 1))
        await check_send_watchdog(session, monkeypatch, entered, cancelled)
        await asyncio.wait_for(session.outbound_task, 1)
        await asyncio.wait_for(session.close_task, 1)
        assert cancelled.is_set() and socket.close_code == 1001
        assert session.dispatched_cursor == (0, 1)
        (kind, packet), = socket.messages
        assert kind == "bytes" and audio_at(packet) == (0, (b"received",))
    finally:
        await asyncio.wait_for(session.stop_outbound(), 1)


@pytest.mark.asyncio
async def test_send_timeout_retains_bytes_until_cancelled_writer_retires(monkeypatch) -> None:
    socket = FakeWebSocket()
    entered, cancelled, retire = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def blocked_send(packet: bytes) -> None:
        assert audio_at(packet) == (0, (b"audio",))
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await retire.wait()
            raise

    monkeypatch.setattr(socket, "send_bytes", blocked_send)
    session = media_session(socket)
    events: list[str] = []
    session.media_timing = ServerMediaTimingDiagnostics(session.session_id, emit=events.append)
    item = pending_media(b"audio")
    try:
        assert session.offer_ordered(item)
        await check_send_watchdog(session, monkeypatch, entered, cancelled)
        assert socket.close_code is None
        assert session.queued_bytes == item.reserved_bytes
        assert session.ordered_inflight is item
        assert session.dispatched_cursor is None
        retire.set()
        await asyncio.wait_for(session.outbound_task, 1)
        await asyncio.wait_for(session.close_task, 1)

        assert socket.close_code == 1001
        assert session.queued_bytes == 0
        assert session.ordered_inflight is None
        assert session.dispatched_cursor is None
        assert len(events) == 1 and "server_public_send_invoked" in events[0]
    finally:
        retire.set()
        await asyncio.wait_for(session.stop_outbound(), 1)


@pytest.mark.asyncio
async def test_completed_slow_send_records_queue_and_send_delay() -> None:
    clock = [0]
    socket = FakeWebSocket(block=True)
    session = media_session(socket, now_ms=lambda: clock[0])
    events: list[str] = []
    session.media_timing = ServerMediaTimingDiagnostics(session.session_id, emit=events.append)
    finished = asyncio.Event()
    session.outbound_capacity_callback = finished.set
    item = pending_media(b"audio", 7)
    try:
        assert session.offer_ordered(item)
        clock[0] = 150
        session.start_outbound()
        await asyncio.wait_for(socket.send_started.wait(), 1)
        clock[0] = 400
        socket.release.set()
        await asyncio.wait_for(finished.wait(), 1)

        assert events == [
            f"media_timing type=server_public_send_{phase} session={session.session_id[-6:]} "
            f"burst=111111 first=7 live_frames=1 expired_frames=0 "
            f"source_enqueue_age={age}ms queue={item.reserved_bytes}B"
            for phase, age in (("invoked", 150), ("completed", 400))
        ]
        assert session.dispatched_cursor == (0, 8)
    finally:
        await session.stop_outbound()
