"""Public WebSocket boundary checks with explicit barriers and injected time."""

import asyncio
import json

import pytest

from app.protocol import decode_media
from tests.delivery_helpers import DeliveryHarness


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", ["writer_unsafe", "replace_subscription"])
async def test_trace(case_id):
    h = await DeliveryHarness().pair()
    await h.flush()
    session = h.listener
    try:
        await h.audio(0, [h.now])
        await h.manager.listen(session, 0, 0)
        if case_id == "replace_subscription":
            await h.manager.listen(session, 0, 1)
            assert session.listen_registration == (0, 0)
            assert session.subscription_revision == 1
            last_activity = session.member.last_valid_inbound_ms
            h.now += 1
            await h.manager.handle_text(session, '{"type":"ping","id":1,"client_send_ms":10001}')
            await h.manager.handle_text(session, '{"type":"ptt_cancel","request_seq":1}')
            await h.manager.handle_text(session, '{"type":"disconnect"}')
            assert session.member.last_valid_inbound_ms == last_activity
            assert session.member.last_request_seq == 0
            assert not session.intentional_close and not session.member.pongs
        else:
            async def failed(_):
                raise OSError("Uncertain public send")
            session.websocket.send_text = failed
            session.start_outbound()
            await session.outbound_task
        assert session.closing
        await session.close_task
        assert session.websocket.close_codes == [1001]
        assert not session.websocket.messages
        assert session.dispatched_cursor is None
    finally:
        await h.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["generation", "incarnation"])
async def test_changed_authority_after_wait_suppresses_next_public_message(changed):
    h = await DeliveryHarness().pair()
    await h.flush()
    entered, release = asyncio.Event(), asyncio.Event()
    original = h.listener.websocket.send_text
    async def blocked(message):
        entered.set()
        await release.wait()
        await original(message)
    task = None
    try:
        await h.audio(0, [10000])
        await h.manager.listen(h.listener, 0, 0)
        h.listener.websocket.send_text = blocked
        task = asyncio.create_task(h.flush())
        await entered.wait()
        if changed == "generation":
            replacement = h.transport()
            await h.control(replacement, "resume", resume_token=h.listener.resume_token, generation=2)
        else:
            h.listener.channel.incarnation_id = "10213243-5465-7687-98a9-bacbdcedfe0f"
        release.set()
        data = await task
        assert not any(isinstance(m, bytes) for m in data)
        assert h.listener.dispatched_cursor in {None, (0, 0)}
        assert h.listener.closing or not h.listener.authoritative
        assert h.listener.queued_bytes == 0
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await h.finish()
    assert h.listener.queued_bytes == 0


@pytest.mark.asyncio
async def test_failed_public_send_never_retries_or_commits_uncertain_cursor():
    h = await DeliveryHarness().pair()
    await h.flush()
    calls = []
    try:
        await h.audio(0, [10000])
        await h.manager.listen(h.listener, 0, 0)
        async def uncertain(message):
            calls.append(message)
            raise OSError("Completion unknown")
        h.listener.websocket.send_bytes = uncertain
        h.listener.start_outbound()
        await h.listener.outbound_task
        await h.listener.close_task
        assert len(calls) == 1
        assert h.listener.dispatched_cursor == (0, 0)
        assert h.listener.ordered_inflight is None
        assert h.listener.queued_bytes == 0
        assert h.listener.websocket.close_codes == [1001]
    finally:
        await h.finish()


@pytest.mark.asyncio
async def test_timeout_joins_send_before_releasing_inflight_reservation(monkeypatch):
    h = await DeliveryHarness().pair()
    await h.flush()
    entered, canceled, retire = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []
    async def blocked(message):
        calls.append(message)
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            canceled.set()
            await retire.wait()
            raise
    async def timeout(tasks, **kwargs):
        await entered.wait()
        return set(), set(tasks)
    try:
        await h.audio(0, [10000])
        await h.manager.listen(h.listener, 0, 0)
        charged = h.listener.queued_bytes
        h.listener.websocket.send_text = blocked
        monkeypatch.setattr(asyncio, "wait", timeout)
        h.listener.start_outbound()
        await canceled.wait()
        assert h.listener.queued_bytes == charged
        assert h.listener.ordered_inflight is not None
        assert h.listener.dispatched_cursor is None
        retire.set()
        await h.listener.outbound_task
        await h.listener.close_task
        assert len(calls) == 1 and h.listener.websocket.close_codes == [1001]
        assert h.listener.ordered_inflight is None
        await h.listener.stop_outbound()
        assert h.listener.queued_bytes == 0
    finally:
        retire.set()
        await h.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatch_ms,expired", [(14999, 0), (15000, 0), (15001, 1), (15002, 2)])
async def test_public_send_rechecks_after_previous_message_wait(dispatch_ms, expired):
    h = await DeliveryHarness().pair()
    await h.flush()
    entered, release = asyncio.Event(), asyncio.Event()
    original = h.listener.websocket.send_text
    async def blocked(message):
        if json.loads(message)["type"] == "burst_started":
            entered.set()
            await release.wait()
        await original(message)
    task = None
    try:
        for seq in range(3):
            h.now = 10000 + seq
            await h.audio(seq, [h.now], [bytes([seq])])
        await h.end(3)
        await h.manager.listen(h.listener, 0, 0)
        h.listener.websocket.send_text = blocked
        task = asyncio.create_task(h.flush())
        await entered.wait()
        assert h.listener.queued_bytes > 0
        await h.advance(dispatch_ms)
        release.set()
        data = await task
        media = [decode_media(m, expected_type=2) for m in data if isinstance(m, bytes)]
        assert [(e.first_sequence, len(e.frames)) for e in media] == [(expired, 3 - expired)]
        assert [f.payload for e in media for f in e.frames] == [bytes([s]) for s in range(expired, 3)]
        gaps = [m["ranges"] for m in data if isinstance(m, dict) and m["type"] == "burst_gaps"]
        assert gaps == ([[{"first_sequence": 0, "count": expired}]] if expired else [])
        assert h.listener.dispatched_cursor == (1, 0)
        assert h.listener.queued_bytes == 0
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await h.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_synchronous_diagnostics_cannot_delay_fresh_public_invocation(failed):
    h = await DeliveryHarness().pair()
    calls, diagnostics = [], []
    try:
        await h.flush()
        await h.audio(0, [10000])
        await h.end(1)
        await h.manager.listen(h.listener, 0, 0)
        await h.advance(15000)

        def delayed_log(event):
            diagnostics.append(event)
            if "server_public_send_invoked" in event:
                h.now = 15001

        async def send(raw):
            envelope = decode_media(raw, expected_type=2)
            calls.append((h.now, envelope.frames[0].source_timestamp_ms))
            if failed:
                raise OSError("Uncertain completion")

        h.listener.media_timing.emit = delayed_log
        h.listener.websocket.send_bytes = send
        if failed:
            with pytest.raises(OSError):
                await h.flush()
        else:
            await h.flush()
        assert calls == [(15000, 10000)]
        invoked = [d for d in diagnostics if "server_public_send_invoked" in d]
        completed = [d for d in diagnostics if "server_public_send_completed" in d]
        assert len(invoked) == 1 and "source_enqueue_age=5000ms" in invoked[0]
        assert len(completed) == (0 if failed else 1)
        if completed:
            assert "source_enqueue_age=5000ms" in completed[0]
    finally:
        await h.finish()


@pytest.mark.asyncio
async def test_next_run_is_reclassified_after_first_gap_send_blocks():
    h = await DeliveryHarness().pair()
    await h.flush()
    entered, release = asyncio.Event(), asyncio.Event()
    original = h.listener.websocket.send_text
    async def blocked(message):
        if json.loads(message)["type"] == "burst_gaps" and not entered.is_set():
            entered.set()
            await release.wait()
        await original(message)
    task = None
    try:
        for seq, stamp in enumerate((10000, 10020, 10040)):
            h.now = stamp
            await h.audio(seq, [stamp], [bytes([seq])])
        await h.end(3)
        await h.manager.listen(h.listener, 0, 0)
        await h.advance(15001)
        h.listener.websocket.send_text = blocked
        task = asyncio.create_task(h.flush())
        await entered.wait()
        assert h.listener.dispatched_cursor == (0, 0)
        await h.advance(15021)
        release.set()
        data = await task
        ordered = [m for m in data if isinstance(m, bytes) or m["type"] == "burst_gaps"]
        assert [m["ranges"] for m in ordered[:2]] == [
            [{"first_sequence": 0, "count": 1}], [{"first_sequence": 1, "count": 1}]]
        envelope = decode_media(ordered[2], expected_type=2)
        assert envelope.first_sequence == 2
        assert [(f.source_timestamp_ms, f.payload) for f in envelope.frames] == [(10040, b"\x02")]
        assert h.listener.dispatched_cursor == (1, 0)
        assert h.listener.queued_bytes == 0
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await h.finish()


@pytest.mark.asyncio
async def test_reset_fences_remaining_old_work_and_allows_ordered_reregistration():
    h = await DeliveryHarness().pair()
    await h.flush()
    entered, release = asyncio.Event(), asyncio.Event()
    original = h.listener.websocket.send_text
    async def blocked(message):
        if not entered.is_set():
            entered.set()
            await release.wait()
        await original(message)
    task = None
    try:
        await h.audio(0, [10000])
        await h.manager.listen(h.listener, 0, 0)
        h.listener.websocket.send_text = blocked
        task = asyncio.create_task(h.flush())
        await entered.wait()
        await h.manager.listen(h.listener, 0, 2)
        assert h.listener.listen_registration is None
        await h.manager.listen(h.listener, 0, 0)
        release.set()
        data = await task
        assert ["media" if isinstance(m, bytes) else m["type"] for m in data] == [
            "burst_started", "listen_reset", "burst_started", "media"]
        assert h.listener.dispatched_cursor == (0, 1)
        assert not h.listener.closing and h.listener.queued_bytes == 0
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await h.finish()
