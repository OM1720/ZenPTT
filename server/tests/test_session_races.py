"""Session delivery regressions with explicit clock and scheduling steps."""

import asyncio
import json

import pytest

from app.media_timing import ServerMediaTimingDiagnostics
from app.protocol import AudioFrame, MediaEnvelope, encode_media, decode_media, DOWNLINK_MEDIA_TYPE
from tests.helpers import audio_message
from tests.delivery_helpers import DeliveryHarness
from tests.test_listener_delivery import decoded
from tests.test_protocol_v5_session import drain


@pytest.mark.asyncio
async def test_live_media_hooks_record_receive_gap_and_listener_handoff_delay():
    h = await DeliveryHarness().pair()
    owner_events, listener_events = [], []
    h.owner.media_timing = ServerMediaTimingDiagnostics(h.owner.session_id, emit=owner_events.append)
    h.listener.media_timing = ServerMediaTimingDiagnostics(h.listener.session_id, emit=listener_events.append)
    try:
        for seq, at in enumerate([10000, 10150]):
            h.now = at
            await h.manager.handle_audio(h.owner, encode_media(MediaEnvelope(
                1, h.burst.burst_id, seq, (AudioFrame(at, b"a"),))))
        await h.manager.listen(h.listener, 0, 0)
        assert any("server_receive_gap" in x and "gap=150ms" in x for x in owner_events)
        assert any("server_handoff_delay" in x and "oldest_age=150ms" in x for x in listener_events)
        await h.flush()
        assert any("server_public_send_invoked" in x and "live_frames=2" in x for x in listener_events)
        assert any("server_public_send_completed" in x and "live_frames=2" in x for x in listener_events)
        assert all("receipt" not in x and "playback" not in x for x in listener_events)
    finally:
        await h.finish()


@pytest.mark.asyncio
async def test_burst_delivery_stays_in_its_normal_channel():
    h = DeliveryHarness()
    owner, listener, other_listener = (h.transport() for _ in range(3))
    try:
        for session, channel in ((owner, "ROOM.A"), (listener, "ROOM.A"), (other_listener, "ROOM.B")):
            snapshot, = await h.control(session, "join", channel=channel)
            assert snapshot["channel"] == channel
        for session in (listener, other_listener):
            await h.manager.listen(session, 0, 0)
            assert session.listen_registration == (0, 0)
            await h.flush(session)
        await h.flush(owner)

        grant = await h.grant(owner)
        burst_id = grant["burst_id"]
        output = await h.flush(listener)
        await h.manager.handle_audio(owner, audio_message(0, burst_id=burst_id, timestamp_ms=h.now, payload=b"ROOM.A audio"))
        ack, = (m for m in drain(owner) if m["type"] == "uplink_ack")
        assert ack["next_sequence"] == 1 and ack["lease_expires_at_ms"] is not None
        output += await h.flush(listener)
        await h.manager.handle_text(owner, json.dumps({
            "type": "burst_end", "burst_id": burst_id, "final_next_sequence": 1,
        }))
        terminal, = (m for m in drain(owner) if m["type"] == "ptt_ended")
        assert terminal["result"] == "complete"
        after_end = await h.flush(listener)
        controls = [m["type"] for m in after_end if isinstance(m, dict)]
        assert controls.index("burst_released") < controls.index("channel_state")
        assert controls.index("burst_sealed") < controls.index("channel_state")
        output += after_end

        burst_output = [m for m in output if isinstance(m, bytes) or m["type"] != "channel_state"]
        start, media, release, seal = burst_output
        assert (start["type"], start["burst_id"]) == ("burst_started", burst_id)
        envelope = decode_media(media, expected_type=DOWNLINK_MEDIA_TYPE)
        assert (envelope.burst_id, envelope.first_sequence) == (burst_id, 0)
        assert [frame.payload for frame in envelope.frames] == [b"ROOM.A audio"]
        assert (release["type"], release["burst_id"]) == ("burst_released", burst_id)
        assert (seal["type"], seal["burst_id"], seal["result"], seal["final_next_sequence"]) == (
            "burst_sealed", burst_id, "complete", 1,
        )
        assert await h.flush(other_listener) == []
    finally:
        await h.finish()


@pytest.mark.asyncio
async def test_duplicate_audio_that_resolves_gaps_pumps_listener():
    h = await DeliveryHarness().pair()
    try:
        await h.manager.listen(h.listener, 0, 0)
        packet = encode_media(MediaEnvelope(1, h.burst.burst_id, 2, (AudioFrame(10000, b"a"),)))
        await h.manager.handle_audio(h.owner, packet)
        drain(h.owner)
        await h.flush()
        # Leave expiry processing to handle_audio's domain entry point.
        await h.advance(14000)
        h.now = 15001
        await h.manager.handle_audio(h.owner, packet)
        output = await h.flush()
        gaps = [m for m in output if isinstance(m, dict) and m["type"] == "burst_gaps"]
        assert [(m["reason"], m["ranges"]) for m in gaps] == [
            ("not_received", [{"first_sequence": 0, "count": 2}]),
            ("expired", [{"first_sequence": 2, "count": 1}]),
        ]
        assert next(m for m in drain(h.owner) if m["type"] == "uplink_ack")["next_sequence"] == 3
    finally:
        await h.finish()


@pytest.mark.asyncio
async def test_mixed_expired_audio_acks_and_delivers_recoverable_suffix():
    h = await DeliveryHarness().pair()
    try:
        await h.manager.listen(h.listener, 0, 0)
        await h.advance(15001)
        packet = encode_media(MediaEnvelope(1, h.burst.burst_id, 0, tuple(
            AudioFrame(10000 + seq * 20, bytes([seq])) for seq in range(50))))
        await h.manager.handle_audio(h.owner, packet)
        output = await h.flush()
        gaps = [m for m in output if isinstance(m, dict) and m["type"] == "burst_gaps"]
        # First arrival after H was never accepted, so this is not an expired receipt.
        assert [(m["reason"], m["ranges"]) for m in gaps] == [
            ("not_received", [{"first_sequence": 0, "count": 1}])]
        assert [f.payload for e in decoded(output) for f in e.frames] == [bytes([s]) for s in range(1, 50)]
        assert h.burst.resolved_next_sequence == 50
        await h.manager.handle_audio(h.owner, packet)
        assert not decoded(await h.flush())
        await h.end(50)
        await h.manager.listener_delivery.pump(h.listener)
        seal = next(m for m in await h.flush() if isinstance(m, dict) and m["type"] == "burst_sealed")
        assert (seal["final_next_sequence"], seal["resolved_next_sequence"], seal["result"]) == (50, 50, "partial")
    finally:
        await h.finish()


@pytest.mark.asyncio
async def test_fast_history_dump_respects_budget_without_closing_healthy_socket():
    h = await DeliveryHarness().pair()
    try:
        for first in range(0, 200, 50):
            await h.audio(first, [10000] * 50, [b"x" * 40] * 50)
        await h.end(200)
        h.listener.max_outbound_bytes = 5000
        await h.manager.listen(h.listener, 0, 0)
        output = []
        for _ in range(30):
            assert h.listener.queued_bytes <= 5000
            output += await h.flush()
            await h.manager.listener_delivery.pump(h.listener)
            if h.listener.listen_burst_index == 1 and not h.listener.outbound_queue:
                break
        assert sum(len(e.frames) for e in decoded(output)) == 200
        assert not h.listener.closing
        assert h.listener.queued_bytes == 0
        assert len(h.burst.frames) == 200
    finally:
        await h.finish()


@pytest.mark.asyncio
async def test_presence_expiry_updates_each_personal_echo_channel_once():
    h = DeliveryHarness()
    owners = []
    try:
        for _ in range(2):
            owner = h.transport()
            await h.manager.echo.join(owner)
            bot = h.transport()
            channel, bot.member, bot.resume_token = await h.manager.registry.join_existing_echo(
                owner.member.channel_key, bot.session_id)
            bot.channel = channel
            h.manager.broadcast_channel_state(channel)
            owners.append(owner)
            drain(owner)
        await h.advance(13001, owners)
        await h.manager.emit_effects()
        assert [[m["participant_count"] for m in drain(owner) if m["type"] == "channel_state"]
                for owner in owners] == [[1], [1]]
        await h.manager.emit_effects()
        assert all(not drain(owner) for owner in owners)
    finally:
        await h.finish()


@pytest.mark.asyncio
async def test_stop_outbound_cancels_and_joins_the_blocked_send_child():
    h = await DeliveryHarness().pair()
    session = h.listener
    entered, canceled, retire = asyncio.Event(), asyncio.Event(), asyncio.Event()
    writer_stop = None
    send_bytes = session.websocket.send_bytes

    async def blocked(packet: bytes) -> None:
        envelope = decode_media(packet, expected_type=DOWNLINK_MEDIA_TYPE)
        if envelope.first_sequence == 0:
            await send_bytes(packet)
            return
        assert envelope.first_sequence == 1
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            canceled.set()
            await retire.wait()
            raise

    try:
        await h.flush()
        await h.audio(0, [h.now], [b"received"])
        await h.manager.listen(session, 0, 0)
        await h.audio(1, [h.now], [b"pending"])
        await h.end(2)
        await h.manager.listener_delivery.pump(session)
        session.websocket.send_bytes = blocked
        session.start_outbound()
        await asyncio.wait_for(entered.wait(), 1)
        assert session.listen_burst_index == 1 and session.dispatched_cursor == (0, 1)
        charged = session.queued_bytes
        assert charged > 0
        writer_stop = asyncio.create_task(session.stop_outbound())
        await asyncio.wait_for(canceled.wait(), 1)
        assert session.queued_bytes == charged and not writer_stop.done()
        assert session.ordered_inflight is not None
        retire.set()
        await asyncio.wait_for(writer_stop, 1)
        assert session.ordered_inflight is None and session.queued_bytes == 0
        assert session.dispatched_cursor == (0, 1)

        received, = decoded(session.websocket.messages)
        assert [f.payload for f in received.frames] == [b"received"]
        cursor = received.first_sequence + len(received.frames)
        await h.manager.disconnect(session)
        replacement = h.transport()
        snapshot, = await h.control(replacement, "resume", resume_token=session.resume_token, generation=2)
        assert snapshot["type"] == "snapshot" and snapshot["generation"] == 2
        await h.manager.listen(replacement, 0, cursor)
        replayed, = decoded(await h.flush(replacement))
        assert replayed.first_sequence == 1 and [f.payload for f in replayed.frames] == [b"pending"]
        assert replacement.dispatched_cursor == (1, 0)
    finally:
        retire.set()
        if writer_stop is not None:
            await asyncio.wait_for(writer_stop, 1)
        await h.finish()
