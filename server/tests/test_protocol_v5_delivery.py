"""Verify the current v5 behavior against independent fixture data."""

import asyncio

import pytest

from app.ordered_output import PendingMedia
from app.protocol import DOWNLINK_MEDIA_TYPE, decode_media
from tests.delivery_helpers import DeliveryHarness
from tests.test_protocol_v5_wire import reader

CASES = {c["id"]: c for c in reader.load("traces.json")}
DELIVERY_CASES = ["ordered_bursts", "writer_expiry", "continuous_listen", "own_index",
                  "listen_p_boundary", "listen_empty_history", "listen_invalid_future",
                  "gap_reasons", "slow_isolation"]


def ordered(messages):
    result = []
    for m in messages:
        if isinstance(m, bytes):
            e = decode_media(m, expected_type=DOWNLINK_MEDIA_TYPE)
            result.append(("media", e.burst_id, e.first_sequence, len(e.frames)))
        elif m["type"] in {"burst_started", "burst_gaps", "burst_sealed"}:
            result.append(m)
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", DELIVERY_CASES)
async def test_trace(case_id):
    case = CASES[case_id]
    h = await DeliveryHarness().pair()
    try:
        if case_id == "writer_expiry":
            data = case["setup"]["queued"]
            for seq, label, packet in data:
                h.now = label
                await h.audio(seq, [label], [bytes.fromhex(packet)])
            await h.end(3)
            await h.manager.listen(h.listener, 0, 0)
            items = [m for m, _ in h.listener.outbound_queue if isinstance(m, PendingMedia)]
            assert items and all(f is h.burst.frames[f.sequence] for m in items for f in m.frames)
            # At H the exact original work is live. At H+2 its first two positions expire.
            assert isinstance(items[0].next_message(15000)[0], bytes)
            await h.advance(case["steps"][-1]["at_ms"])
            output = ordered(await h.flush())
            gap = next(m for m in output if isinstance(m, dict) and m["type"] == "burst_gaps")
            media = next(m for m in output if isinstance(m, tuple))
            assert ["gap", gap["ranges"][0]["first_sequence"],
                    sum(r["count"] for r in gap["ranges"]), gap["reason"]] == case["expect"]["dispatch"][0]
            assert ["media", media[2], media[2] + media[3]] == case["expect"]["dispatch"][1]
            assert list(h.burst.frames) == case["expect"]["domain_live"]
            assert h.listener.dispatched_cursor == (1, 0)
        elif case_id in {"ordered_bursts", "continuous_listen"}:
            await h.manager.listen(h.listener, 0, 0)
            await h.audio(0, [h.now])
            await h.end(2 if case_id == "ordered_bursts" else 1)
            later = await h.create(h.owner, 2)
            await h.audio(0, [h.now], burst=later)
            await h.end(1, burst=later)
            await h.manager.listener_delivery.pump(h.listener)
            first = await h.flush()
            if case_id == "ordered_bursts":
                assert not any(isinstance(m, dict) and m.get("type") == "burst_started"
                               and m["burst_index"] == 1 for m in first)
                assert any(isinstance(m, dict) and m.get("type") == "burst_released"
                           and m["burst_index"] == 1 for m in first)
                await h.skip(2)
                await h.manager.listener_delivery.pump(h.listener)
                first += await h.flush()
                labels = []
                for m in ordered(first):
                    if isinstance(m, tuple):
                        labels.append("media" + str(0 if m[1] == h.burst.burst_id else 1))
                    else:
                        labels.append({"burst_started": "start", "burst_gaps": "gap",
                                       "burst_sealed": "seal"}[m["type"]] + str(m["burst_index"]))
                assert labels == case["expect"]["ordered"]
            else:
                assert sum(isinstance(m, bytes) for m in first) == 2
                revision = h.listener.subscription_revision
                await h.manager.listen(h.listener, 0, 0)
                assert await h.flush() == []
                assert h.listener.subscription_revision == revision
                await h.manager.listen(h.listener, 3, 0)
                assert (await h.flush())[-1]["type"] == "listen_reset"
                assert h.listener.listen_registration is None
                await h.manager.listen(h.listener, 2, 0)
                assert h.listener.listen_registration == (2, 0)
        elif case_id == "own_index":
            # The owner is the listener; its draining burst is excluded.
            await h.end(2)
            later = await h.create(h.listener)
            await h.audio(0, [h.now], burst=later, owner=h.listener)
            await h.end(1, burst=later, owner=h.listener)
            await h.manager.listen(h.owner, 0, 0)
            output = ordered(await h.flush(h.owner))
            assert [m["burst_index"] for m in output if isinstance(m, dict)
                    and m["type"] == "burst_started"] == [case["expect"]["first_delivered_index"]]
            assert h.burst.state == "draining"
        elif case_id == "listen_p_boundary":
            await h.skip(1)
            # A time-refused position announces A=3 without resolving the hole at 1.
            await h.audio(2, [h.now + 12])
            await h.advance(13001)
            assert (h.burst.announced_next_sequence, h.burst.resolved_next_sequence,
                    h.burst.final_next_sequence) == (3, 1, None)
            await h.manager.listen(h.listener, 0, 1)
            assert not any(isinstance(m, dict) and m["type"] == "burst_sealed" for m in await h.flush())
            await h.manager.listen(h.listener, 0, 2)
            reset = (await h.flush())[-1]
            assert [reset["burst_index"], reset["next_sequence"], reset["reason"]] == case["expect"]["second_reset"]
        elif case_id == "listen_empty_history":
            await h.end(0)
            second = await h.create(h.owner, 2)
            await h.end(0, burst=second)
            await h.advance(13001)
            third = await h.create(h.owner, 3)
            assert third.index == 2 and not third.frames
            await h.manager.listen(h.listener, 1, 0)
            reset = (await h.flush())[-1]
            assert [reset["burst_index"], reset["next_sequence"], reset["reason"]] == case["expect"]["reset"]
            await h.manager.listen(h.listener, 2, 0)
            assert h.listener.listen_burst_index == 2
            assert [m["type"] for m in ordered(await h.flush())] == ["burst_started"]
        elif case_id == "listen_invalid_future":
            await h.end(0)
            await h.end(0, burst=await h.create(h.owner, 2))
            late, _ = await h.join()
            await h.end(0, burst=await h.create(h.owner, 3))
            await h.advance(13001)
            resets = []
            for step in case["steps"]:
                await h.manager.listen(late, *step["cursor"])
                m = (await h.flush(late))[-1]
                resets.append([m["burst_index"], m["next_sequence"], m["reason"]])
            assert resets == case["expect"]["resets"]
        elif case_id == "gap_reasons":
            await h.audio(0, [10000])
            await h.skip(3)
            # Announce a later refused position; position 3 remains pending.
            await h.audio(4, [10012])
            await h.advance(15001)
            await h.manager.listen(h.listener, 0, 0)
            gaps = [m for m in await h.flush() if isinstance(m, dict) and m["type"] == "burst_gaps"]
            assert [[r["first_sequence"], r["first_sequence"] + r["count"], m["reason"]]
                    for m in gaps for r in m["ranges"]] == case["expect"]["gaps"]
            assert h.listener.listen_next_sequence == case["expect"]["pending"][0]
        elif case_id == "slow_isolation":
            # Two listeners are necessary to prove independent output budgets.
            slow, _ = await h.join()
            await h.end(0)
            h.burst = await h.create(h.owner, 2)
            await h.audio(0, [h.now])
            await h.end(1)
            await h.flush(slow)
            slow.max_outbound_bytes = case["setup"]["slow_budget"]
            await h.manager.listen(slow, 1, 0)
            await h.manager.listen(h.listener, 1, 0)
            assert any(isinstance(m, bytes) for m in await h.flush())
            assert slow.closing and slow.queued_bytes == 0
            assert not h.listener.closing
            await slow.close_task
            assert slow.websocket.close_codes == [1001]
    finally:
        await h.finish()


@pytest.mark.asyncio
async def test_blocked_writer_replacement_fences_inflight_and_releases_reservation():
    h = await DeliveryHarness().pair()
    await h.flush()
    entered, release, canceled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def blocked(message):
        entered.set()
        try:
            await release.wait()
        finally:
            canceled.set()
    try:
        await h.audio(0, [10000] * 3)
        await h.manager.listen(h.listener, 0, 0)
        session = h.listener
        session.websocket.send_text = blocked
        session.start_outbound()
        await entered.wait()
        assert session.queued_bytes > 0
        await h.manager.listen(session, 0, 2)
        await session.close_task
        assert session.closing and session.queued_bytes > 0
        assert session.listen_registration == (0, 0)
        assert session.websocket.close_codes == [1001]
        await session.stop_outbound()
        assert canceled.is_set() and not session.websocket.messages
        assert session.dispatched_cursor is None
        assert session.queued_bytes == 0
    finally:
        await h.finish()


@pytest.mark.asyncio
async def test_writer_uses_public_socket_without_extensions():
    h = await DeliveryHarness().pair()
    await h.flush()
    try:
        await h.manager.listen(h.listener, 0, 0)
        assert not hasattr(h.listener.websocket, "scope")
        assert [m["type"] for m in await h.flush()] == ["burst_started"]
    finally:
        await h.finish()

@pytest.mark.asyncio
async def test_active_repeat_after_start_record_eviction_does_not_reset_or_rewind():
    h = await DeliveryHarness().pair()
    try:
        await h.audio(0, [h.now])
        await h.end(1)
        await h.manager.listen(h.listener, 0, 0)
        await h.flush()
        await h.advance(15001)
        assert not h.owner.channel.bursts
        revision = h.listener.subscription_revision
        await h.manager.listen(h.listener, 0, 0)
        assert h.listener.subscription_revision == revision
        assert await h.flush() == []
        assert h.listener.listen_burst_index == 1
    finally:
        await h.finish()


@pytest.mark.asyncio
async def test_source_departure_seal_and_dispatch_preserve_live_original_payload():
    h = await DeliveryHarness().pair()
    try:
        await h.audio(0, [10000])
        original = h.burst.frames[0]
        h.owner.intentional_close = True
        await h.manager.disconnect(h.owner)
        assert h.burst.result == "session_lost" and h.burst.final_next_sequence is None
        await h.manager.listen(h.listener, 0, 0)
        output = await h.flush()
        assert h.burst.frames[0] is original
        seal = next(m for m in output if isinstance(m, dict) and m["type"] == "burst_sealed")
        assert seal["final_next_sequence"] is None
        assert seal["resolved_next_sequence"] == 1 and seal["result"] == "session_lost"
        await h.advance(15000)
        assert h.burst.frames[0] is original
        await h.advance(15001)
        assert not h.burst.frames
    finally:
        await h.finish()
