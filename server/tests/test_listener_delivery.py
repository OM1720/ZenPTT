"""Delivery regressions migrated to v5 and controlled time."""

import pytest

from app.domain import StoredFrame
from app.listener_delivery import ListenerDelivery
from app.ordered_output import PendingMedia
from app.protocol import DOWNLINK_MEDIA_TYPE, AudioPolicy, decode_media
from tests.delivery_helpers import DeliveryHarness


def decoded(messages):
    return [decode_media(x, expected_type=DOWNLINK_MEDIA_TYPE) for x in messages
            if isinstance(x, bytes)]


@pytest.mark.asyncio
async def test_listener_pump_reconciles_expired_payload_with_retained_metadata():
    h = await DeliveryHarness().pair()
    await h.audio(0, [10000])
    await h.end(2)
    await h.advance(15001)
    await h.manager.listen(h.listener, 0, 0)
    output = await h.flush()
    gaps = [m for m in output if isinstance(m, dict) and m["type"] == "burst_gaps"]
    assert [(m["reason"], m["ranges"]) for m in gaps] == [
        ("expired", [{"first_sequence": 0, "count": 1}]),
        ("not_received", [{"first_sequence": 1, "count": 1}]),
    ]
    assert not any(isinstance(m, dict) and m["type"] == "listen_reset" for m in output)
    await h.finish()


@pytest.mark.asyncio
async def test_listener_pump_reads_only_frames_at_or_after_its_cursor():
    class CursorBoundedFrames(dict):
        def get(self, key, default=None):
            assert key >= 2
            return super().get(key, default)

    h = await DeliveryHarness().pair()
    await h.audio(0, [10000] * 3, [b"one", b"two", b"three"])
    await h.end(3)
    h.burst.frames = CursorBoundedFrames(h.burst.frames)
    await h.manager.listen(h.listener, 0, 2)
    assert [f.payload for e in decoded(await h.flush()) for f in e.frames] == [b"three"]
    await h.finish()


def test_downlink_messages_use_the_largest_prefix_that_fits_the_wire_envelope():
    frames = tuple(StoredFrame(i, bytes([i]) * n, 10000, 10000)
                   for i, n in enumerate((1275, 1275, 1275, 207, 1)))
    chunks = ListenerDelivery.frame_chunks(frames)
    work = [PendingMedia(1, "incarnation", "11111111-1111-4111-8111-111111111111",
                         0, c, 5000) for c in chunks]
    messages = [item.next_message(10000)[0] for item in work]
    assert len(messages) == 2
    assert len(messages[0]) == 4096
    assert [f.payload for e in decoded(messages) for f in e.frames] == [f.payload for f in frames]


def test_downlink_messages_preserve_nonzero_sequences_gaps_and_count_limit():
    frames = tuple(StoredFrame(i, b"a", 10000, 10000) for i in (*range(10, 61), 62))
    chunks = ListenerDelivery.frame_chunks(frames)
    assert [len(c) for c in chunks] == [50, 1, 1]
    assert [f.sequence for c in chunks for f in c] == [f.sequence for f in frames]


@pytest.mark.asyncio
async def test_listener_pump_serializes_positions_above_the_baseline_extent():
    h = DeliveryHarness()
    h.manager.registry.audio_policy = AudioPolicy(
        audio_lifetime_ms=4500, group_frames=4, initial_lease_ms=2200,
        active_lease_ms=3400, max_burst_ms=64000, resume_window_ms=2501,
    )
    await h.pair()
    await h.manager.registry.skip_audio(
        h.owner.member, h.owner.generation, h.burst.burst_id, 3000, h.now,
    )
    await h.audio(3000, [10000], [b"late position"])
    await h.manager.listen(h.listener, 0, 3000)
    media = [decode_media(x, expected_type=2, max_frames=3200) for x in await h.flush()
             if isinstance(x, bytes)]
    assert [(x.first_sequence, x.frames[0].payload) for x in media] == [(3000, b"late position")]
    await h.finish()


@pytest.mark.asyncio
async def test_listen_keeps_metadata_without_a_payload_history_floor():
    h = await DeliveryHarness().pair()
    await h.audio(0, [10000])
    await h.end(2)
    await h.advance(15001)
    assert not h.burst.frames and h.burst.burst_id in h.owner.channel.bursts
    result = await h.manager.registry.resolve_listen(h.listener.member, 0, 0, h.now, 1)
    assert (result.status, result.burst_index, result.next_sequence) == ("ready", 0, 0)
    await h.finish()


@pytest.mark.asyncio
async def test_listen_reset_and_cleanup_remove_expired_state():
    h = await DeliveryHarness().pair()
    await h.audio(0, [10000])
    await h.end(1)
    await h.advance(15001)
    assert h.burst.burst_id not in h.owner.channel.bursts
    await h.manager.listen(h.listener, 0, 0)
    reset = (await h.flush())[-1]
    assert reset == {"type": "listen_reset", "burst_index": 1,
                     "next_sequence": 0, "reason": "expired"}
    assert h.listener.listen_registration is None and h.listener.listen_burst_index is None
    await h.manager.listen(h.listener, 1, 0)
    assert h.listener.listen_registration == (1, 0)
    await h.finish()
