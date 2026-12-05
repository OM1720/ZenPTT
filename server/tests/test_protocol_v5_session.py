"""Session/queue behavior with explicit time and no running transport or timer."""

import asyncio
import json
from dataclasses import asdict

import pytest
import pytest_asyncio

from app.client_session import ClientSession, MessageRateLimiter
from app.domain import NotJoined
from app.protocol import MAX_MESSAGE_BYTES
from app.session import ClientRequestedDisconnect, SessionManager
from app.settings import Settings
from tests.helpers import audio_message
from tests.test_protocol_v5_wire import reader


class Socket:
    def __init__(self):
        self.messages = []
        self.close_codes = []

    async def send_json(self, message):
        self.messages.append(dict(message))

    async def close(self, code):
        self.close_codes.append(code)


def drain(session):
    messages = [m for m, _ in session.outbound_queue if isinstance(m, dict)]
    session.queued_bytes -= sum(size for _, size in session.outbound_queue)
    session.outbound_queue.clear()
    return messages


class SessionHarness:
    def __init__(self):
        self.now = 10000
        self.manager = SessionManager(Settings(), now_ms=lambda: self.now)

    def transport(self):
        session = ClientSession(
            Socket(),
            now_ms=lambda: self.now,
            rate_limiter=MessageRateLimiter(now=lambda: self.now / 1000),
        )
        self.manager.sessions[session.session_id] = session
        return session

    async def control(self, session, kind, **fields):
        await self.manager.handle_text(session, json.dumps({"type": kind, **fields}))
        return drain(session)

    async def join(self):
        session = self.transport()
        messages = await self.control(session, "join", channel="ROOM")
        assert [m["type"] for m in messages] == ["snapshot"]
        return session, messages[0]

    async def grant(self, session, seq=1):
        replies = await self.control(session, "ping", id=seq, client_send_ms=self.now)
        pong = next(m for m in replies if m["type"] == "pong")
        messages = await self.control(
            session,
            "ptt_request",
            request_seq=seq,
            clock_sample={"id": seq, "client_receive_ms": pong["client_send_ms"]},
        )
        return next(m for m in messages if m["type"] == "ptt_granted")


@pytest_asyncio.fixture
async def h():
    value = SessionHarness()
    yield value
    for session in value.manager.sessions.values():
        await session.stop_outbound()


@pytest.mark.asyncio
async def test_policy_resume(h):
    session, snapshot = await h.join()
    replacement = h.transport()
    h.now = 11000
    messages = await h.control(
        replacement, "resume", resume_token=snapshot["resume_token"], generation=3
    )
    assert [m["type"] for m in messages] == ["snapshot"]
    assert messages[0]["generation"] == 3
    assert messages[0]["audio_policy"] == snapshot["audio_policy"] == reader.load("policy.json")
    assert messages[0]["resume_token"] == snapshot["resume_token"]
    assert not session.authoritative
    await h.manager.disconnect(session)
    assert replacement.member.transport_id == replacement.session_id


@pytest.mark.asyncio
async def test_terminal_order_and_last_frame_completion(h):
    session, _ = await h.join()
    grant = await h.grant(session)
    burst_id = grant["burst_id"]
    messages = await h.control(session, "burst_end", burst_id=burst_id, final_next_sequence=2)
    assert [m["state"] for m in messages if m["type"] == "ptt_ended"] == ["draining"]
    h.now = 10020
    await h.manager.handle_audio(
        session,
        audio_message(0, burst_id=burst_id, packets=(b"first", b"last"), timestamp_ms=10000),
    )
    messages = drain(session)
    assert [m["type"] for m in messages] == ["uplink_ack", "ptt_ended"]
    assert messages[0]["next_sequence"] == 2 and messages[0]["lease_expires_at_ms"] is None
    terminal = messages[1]
    assert terminal["result"] == "complete" and terminal["final_next_sequence"] == 2
    assert terminal["released_at_ms"] == 10000 and terminal["drain_until_ms"] == 15000
    assert terminal["result_expires_at_ms"] == 15000
    repeated = await h.control(session, "burst_end", burst_id=burst_id, final_next_sequence=2)
    assert repeated == messages


@pytest.mark.asyncio
async def test_activity_validation_and_fenced_callbacks(h):
    session, snapshot = await h.join()
    h.now = 11000
    await h.manager.handle_text(session, '{"type":"ping","type":"ping","id":1,"client_send_ms":1}')
    assert drain(session)[0]["code"] == "invalid_message"
    assert session.member.last_valid_inbound_ms == 10000
    h.now = 12000
    session.generation = 0
    assert (await h.control(session, "ping", id=1, client_send_ms=1))[0]["code"] == "not_joined"
    assert session.member.last_valid_inbound_ms == 10000
    session.generation = 1
    h.now = 12500
    assert (
        await h.control(
            session, "ptt_request", request_seq=1, clock_sample={"id": 99, "client_receive_ms": 1}
        )
    )[0]["reason"] == "clock_sync_required"
    assert session.member.last_valid_inbound_ms == 12500
    newer = h.transport()
    await h.control(newer, "resume", resume_token=snapshot["resume_token"], generation=4)
    session.intentional_close = True
    await h.manager.disconnect(session)
    assert newer.member.member_id in newer.channel.members


@pytest.mark.asyncio
async def test_failed_resume_cannot_join_or_resume_again_on_same_transport(h):
    session = h.transport()
    assert (await h.control(session, "resume", resume_token="bad", generation=2))[0][
        "reason"
    ] == "invalid_token"
    assert (await h.control(session, "join", channel="ROOM"))[0]["code"] == "not_joined"
    assert session.member is None


@pytest.mark.asyncio
async def test_duplicate_join_does_not_renew_and_ping_is_valid_before_join(h):
    session = h.transport()
    pong = (await h.control(session, "ping", id=1, client_send_ms=10000))[0]
    assert pong == {
        "type": "pong",
        "id": 1,
        "client_send_ms": 10000,
        "server_receive_ms": 10000,
        "server_send_ms": 10000,
    }
    await h.control(session, "join", channel="ROOM")
    assert (
        await h.control(
            session,
            "ptt_request",
            request_seq=1,
            clock_sample={"id": 1, "client_receive_ms": 10000},
        )
    )[0]["type"] == "ptt_granted"
    h.now = 11000
    assert (await h.control(session, "join", channel="OTHER"))[0]["code"] == "invalid_message"
    assert session.member.last_valid_inbound_ms == 10000


@pytest.mark.asyncio
async def test_pong_send_timestamp_and_two_record_retention(h, caplog):
    session, _ = await h.join()
    messages = await h.control(session, "ping", id=1, client_send_ms=9000)
    h.now = 10010
    await session.send_control(messages[0])
    assert session.websocket.messages[-1]["server_send_ms"] == 10010
    assert session.member.pongs[-1].s3 == 10010
    assert session.last_ping.pong_send_completed
    for ping_id in (2, 3):
        await h.control(session, "ping", id=ping_id, client_send_ms=10010)
    assert [s.ping_id for s in session.member.pongs] == [2, 3]
    assert (await h.control(session, "ping", id=3, client_send_ms=10010))[0][
        "code"
    ] == "invalid_message"
    with caplog.at_level("INFO", logger="zenptt.server"):
        await h.manager.disconnect(session)
    assert (
        "ping_id=3 ping_client_ms=10010 ping_received_ms=10010 "
        "pong_send_ms=None pong_send_completed=False"
    ) in caplog.text


@pytest.mark.asyncio
async def test_request_replay_uses_current_lease_and_ignores_evicted_sample(h):
    session, _ = await h.join()
    grant = await h.grant(session)
    h.now = 11000
    await h.manager.handle_audio(
        session, audio_message(0, burst_id=grant["burst_id"], timestamp_ms=11000)
    )
    drain(session)
    for ping_id in (2, 3):
        await h.control(session, "ping", id=ping_id, client_send_ms=11000)
    replay = (
        await h.control(
            session, "ptt_request", request_seq=1, clock_sample={"id": 99, "client_receive_ms": 0}
        )
    )[0]
    assert replay == {**grant, "lease_expires_at_ms": 14000}
    assert session.channel.next_burst_index == 1


@pytest.mark.asyncio
async def test_tail_timer_pushes_final_ack_without_further_audio(h):
    session, _ = await h.join()
    grant = await h.grant(session)
    await h.control(session, "burst_end", burst_id=grant["burst_id"], final_next_sequence=3)
    for at, ping_id in ((12000, 2), (14000, 3)):
        h.now = at
        await h.control(session, "ping", id=ping_id, client_send_ms=at)
    h.now = 15000
    await h.manager.emit_effects(await h.manager.registry.advance_deadlines(h.now))
    assert drain(session) == []
    h.now = 15001
    await h.manager.emit_effects(await h.manager.registry.advance_deadlines(h.now))
    messages = drain(session)
    assert [m["type"] for m in messages] == ["uplink_ack", "ptt_ended"]
    assert messages[0]["next_sequence"] == 3 and messages[1]["result"] == "partial"
    assert messages[1]["final_next_sequence"] == 3


@pytest.mark.asyncio
async def test_presence_uses_membership_and_resume_does_not_renew_burst(h):
    session, snapshot = await h.join()
    grant = await h.grant(session)
    h.now = 12000
    await h.manager.registry.transport_lost(session.member, session.session_id, h.now)
    assert h.manager.participant_count(session.channel) == 1
    replacement = h.transport()
    h.now = 13000
    messages = await h.control(
        replacement, "resume", resume_token=snapshot["resume_token"], generation=2
    )
    assert messages[0]["floor"]["lease_expires_at_ms"] == grant["lease_expires_at_ms"]
    h.now = 13001
    await h.manager.emit_effects(await h.manager.registry.advance_deadlines(h.now))
    terminal = next(m for m in drain(replacement) if m["type"] == "ptt_ended")
    assert terminal["released_at_ms"] == 13000 and terminal["release_reason"] == "lease_expired"
    assert terminal["final_next_sequence"] is None


@pytest.mark.asyncio
async def test_expired_membership_cannot_be_revived_by_valid_command(h):
    session, _ = await h.join()
    grant = await h.grant(session)
    h.now = 13001
    messages = await h.control(session, "ping", id=2, client_send_ms=13001)
    assert messages[0]["code"] == "not_joined"
    burst = session.channel.bursts[grant["burst_id"]]
    assert burst.result == "session_lost" and burst.released_at_ms == 13000
    assert not session.authoritative


@pytest.mark.asyncio
async def test_malformed_media_and_controls_do_not_change_burst_or_activity(h):
    session, _ = await h.join()
    grant = await h.grant(session)
    burst = session.channel.bursts[grant["burst_id"]]
    before = asdict(burst)
    h.now = 11000
    for raw in (
        "[]",
        '{"type":"ping","id":true,"client_send_ms":1}',
        "x" * (MAX_MESSAGE_BYTES + 1),
    ):
        await h.manager.handle_text(session, raw)
        assert drain(session)[0]["code"] == "invalid_message"
    await h.manager.handle_audio(session, b"bad")
    assert drain(session)[0]["code"] == "invalid_message"
    assert asdict(burst) == before and session.member.last_valid_inbound_ms == 10000


@pytest.mark.asyncio
async def test_owner_unknown_refusal_renews_membership_and_privacy(h, caplog):
    session, snapshot = await h.join()
    h.now = 11000
    with caplog.at_level("INFO", logger="zenptt.server"):
        await h.manager.handle_audio(
            session, audio_message(0, payload=b"SECRET_AUDIO", timestamp_ms=11000)
        )
    message = drain(session)[0]
    assert message["reason"] == "unknown_burst" and session.member.last_valid_inbound_ms == 11000
    assert "SECRET_AUDIO" not in caplog.text and snapshot["resume_token"] not in caplog.text


def test_ack_coalesces_latest_nullable_lease_with_exact_byte_accounting():
    session = ClientSession(Socket(), now_ms=lambda: 10000)
    for endpoint, lease in ((1, 13000), (3, 14000), (2, None)):
        assert session.queue_uplink_ack("00112233-4455-6677-8899-aabbccddeeff", endpoint, lease)
    session.flush_uplink_acks()
    assert session.queued_bytes == sum(size for _, size in session.outbound_queue)
    message = drain(session)[0]
    assert message["next_sequence"] == 3 and message["lease_expires_at_ms"] is None
    assert session.queued_bytes == 0


@pytest.mark.asyncio
async def test_explicit_disconnect_and_old_generation_are_fenced(h):
    session, _ = await h.join()
    grant = await h.grant(session)
    with pytest.raises(ClientRequestedDisconnect):
        await h.control(session, "disconnect")
    await h.manager.disconnect(session)
    burst = session.channel.bursts[grant["burst_id"]]
    assert burst.result == "session_lost" and burst.final_next_sequence is None
    with pytest.raises(NotJoined):
        await h.manager.registry.valid_activity(session.member, 1, h.now)


@pytest.mark.asyncio
async def test_cleanup_uses_injected_deadline_scheduler(h):
    session, _ = await h.join()
    await h.grant(session)
    wakes = []

    async def advance(deadline):
        wakes.append(deadline)
        if len(wakes) > 1:
            raise asyncio.CancelledError
        h.now = 13001

    h.manager.sleep_until_ms = advance
    await h.manager.run_cleanup()
    assert wakes[0] > 10000
    assert session.channel.current_burst is None


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1000, 1001])
async def test_websocket_close_code_preserves_membership_boundary(h, code):
    session, _ = await h.join()
    grant = await h.grant(session)

    async def connected(_websocket):
        return session

    async def receive():
        return {"type": "websocket.disconnect", "code": code}

    h.manager.connect = connected
    session.websocket.receive = receive
    h.now = 11000
    await h.manager.handle(session.websocket)
    burst = session.channel.bursts[grant["burst_id"]]
    if code == 1000:
        assert (
            burst.result == "session_lost"
            and session.member.member_id not in session.channel.members
        )
    else:
        assert burst.state == "open" and session.member.member_id in session.channel.members
        assert session.member.last_valid_inbound_ms == 10000
        assert session.member.transport_id is None


@pytest.mark.asyncio
async def test_wire_negotiation_rejects_v4_without_membership(h):
    socket = Socket()
    socket.scope = {"subprotocols": ["zenptt.v4"]}
    assert await h.manager.connect(socket) is None
    assert socket.close_codes == [1002] and not h.manager.registry.channels


@pytest.mark.asyncio
async def test_safe_errors_log_internal_details_only(h, caplog):
    session = h.transport()

    async def connected(_websocket):
        return session

    async def receive():
        raise RuntimeError("private internal diagnostic")

    captured = []

    async def disconnected(_session):
        captured.extend(drain(session))

    h.manager.connect = connected
    h.manager.disconnect = disconnected
    session.websocket.receive = receive
    await h.manager.handle(session.websocket)
    assert captured == [{"type": "error", "code": "internal_error", "message": "Server error"}]
    assert "private internal diagnostic" in caplog.text


@pytest.mark.asyncio
async def test_finish_racing_deadline_preserves_logical_release_and_one_sealed_transition(h):
    session, _ = await h.join()
    grant = await h.grant(session)
    h.now = 12000
    await h.control(session, "ping", id=2, client_send_ms=12000)
    h.now = 13001

    async def maintenance():
        await h.manager.emit_effects(await h.manager.registry.advance_deadlines(h.now))

    await asyncio.gather(
        h.manager.handle_text(
            session,
            json.dumps(
                {"type": "burst_end", "burst_id": grant["burst_id"], "final_next_sequence": 0}
            ),
        ),
        maintenance(),
    )
    sealed = [m for m in drain(session) if m["type"] == "ptt_ended" and m["state"] == "sealed"]
    assert len(sealed) == 1
    assert sealed[0]["released_at_ms"] == 13000 and sealed[0]["release_reason"] == "lease_expired"
    assert sealed[0]["result"] == "complete"


@pytest.mark.asyncio
async def test_maintenance_flushes_only_latest_reserved_ack(h):
    session, _ = await h.join()
    grant = await h.grant(session)
    for position in (3, 6, 4):
        session.queue_uplink_ack(grant["burst_id"], position, 13000)
    ticks = 0

    async def wake(_deadline):
        nonlocal ticks
        ticks += 1
        if ticks > 1:
            raise asyncio.CancelledError
        h.now = 10001

    h.manager.sleep_until_ms = wake
    await h.manager.run_cleanup()
    messages = drain(session)
    assert [m["next_sequence"] for m in messages if m["type"] == "uplink_ack"] == [6]
    assert session.queued_bytes == 0
