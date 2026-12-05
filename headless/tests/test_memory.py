"""Reference lifetime and capacity tests; no processes or real-time waits."""
import gc

import pytest

from zenptt_headless.memory import PcmBudget, PcmBudgetExceeded
from zenptt_headless.types import PcmAudio
from v5_helpers import client, connected, frames, ID, INC, turns


def test_shared_chunks_count_once_across_wrappers():
    budget = PcmBudget(2000)
    audio = PcmAudio(chunks=(bytes(640), bytes(640)))
    alias = PcmAudio(chunks=audio.chunks)
    assert budget.admit(audio) and budget.admit(alias)
    assert budget.used_bytes == 1280
    del audio
    gc.collect()
    assert budget.used_bytes == 1280
    del alias
    gc.collect()
    assert budget.used_bytes == 0


def test_budget_observer_runs_after_outer_lock_and_cannot_break_accounting():
    budget = PcmBudget(2000)
    observed = []

    def observer(event, **facts):
        observed.append((event, facts, budget._lock._is_owned()))
        raise RuntimeError('controlled observer failure')

    budget.trace = observer
    audio = PcmAudio(bytes(640))
    assert budget.admit(audio)
    alias = PcmAudio(chunks=audio.chunks)
    assert budget.admit(alias) and budget.used_bytes == 640
    assert not budget.admit(PcmAudio(bytes(1600)))
    del audio, alias
    gc.collect()
    assert budget.used_bytes == 0
    assert observed and not any(owned for _, _, owned in observed)
    assert any(facts['action'] == 'admit' and facts['shared'] for _, facts, _ in observed)
    assert any(facts['action'] == 'refused' for _, facts, _ in observed)


def test_explicit_copy_reserves_before_allocation():
    audio = PcmAudio(chunks=(bytes(640), bytes(640)))
    budget = PcmBudget(2000)
    assert budget.admit(audio)
    with pytest.raises(PcmBudgetExceeded):
        audio.to_bytes(budget)
    assert budget.used_bytes == 1280
    budget.set_limit(3000)
    assert len(audio.to_bytes(budget)) == 1280
    assert budget.used_bytes == 2560
    with pytest.raises(ValueError):
        _ = audio.data
    del audio
    gc.collect()
    assert budget.used_bytes == 0


def test_pcm_has_no_session_duration_limit_and_frames_cross_chunk_boundaries():
    audio = PcmAudio(chunks=(b'a'*2,b'b'*640,b'c'*2))
    output = tuple(audio.iter_frames())
    assert output == (b'aa'+b'b'*638, b'bbcc'+bytes(636))
    assert PcmAudio(bytes(640*3001)).byte_length == 640*3001


@pytest.mark.asyncio
async def test_queue_full_retains_pending_event_and_preserves_order():
    c,_ = client(event_queue_size=1)
    socket,context = connected(c)
    for n in range(2):
        c._assembler.start(str(n), n, incarnation=INC)
        c._assembler.media(str(n),0,frames(1))
        c._offer_event(c._assembler.seal(str(n),1,'complete',1))
    assert c._capacity_blocked and c._transport is None
    await context.close_task
    assert socket.close_codes == [1001]
    assert len(c._pending_events) == 1
    first = await c.receive()
    second = await c.receive()
    assert [first.burst_index,second.burst_index] == [0,1]
    assert first.audio.byte_length == second.audio.byte_length == 640


@pytest.mark.asyncio
async def test_capacity_pause_reserves_before_recovery_with_nonempty_queue():
    c,_ = client(event_queue_size=3)
    c._pcm_budget.set_limit(10000)
    for n in range(2):
        c._assembler.start(str(n),n,incarnation=INC)
        c._assembler.media(str(n),0,frames(1))
        c._offer_event(c._assembler.seal(str(n),1,'complete',1))
    used = c._pcm_budget.used_bytes
    c._pcm_budget.reserve(10000-used)
    c._block_intake()
    import asyncio
    recovery = asyncio.create_task(c._wait_capacity())
    await turns()
    assert not recovery.done()
    c._pcm_budget.release(4000)
    await turns()
    assert recovery.done() and not c._capacity_blocked
    assert c._events.qsize() == 2 and c._assembler.intake_credit > 0
    await recovery


@pytest.mark.asyncio
async def test_protocol_cleanup_and_stop_preserve_accepted_audio():
    c,_ = client()
    c._assembler.start(ID,0,incarnation=INC)
    c._assembler.media(ID,0,frames(2))
    c._lose_session('resume_rejected')
    event = await c.receive()
    assert event.channel_incarnation_id == INC and event.audio.byte_length == 1280
    assert event.session_epoch == 0 and c.session_epoch == 1
    assert event.incomplete and event.final_next_sequence is None
    c._assembler.start('new',0,incarnation='new',epoch=1)
    c._assembler.media('new',0,frames(1))
    await c.stop()
    newer = await c.receive()
    assert newer.audio.byte_length == 640
    assert c.consumed_cursor is None
    c.consumed(event)
    assert c.consumed_cursor == (INC,0,2)


@pytest.mark.asyncio
async def test_refused_prefix_remains_owned_by_handler():
    c,_ = client()
    c._pcm_budget.set_limit(2*512 + 3*(640+128)+1)
    c._assembler.start(ID,0,incarnation=INC)
    with pytest.raises(PcmBudgetExceeded):
        c._assembler.media(ID,0,frames(4))
    c._refused(ID,0,4)
    prefix = await c.receive()
    failure = await c.receive()
    assert (failure.first_sequence,failure.next_sequence,failure.phase) == (3,4,'intake_refused')
    assert prefix.audio.byte_length == 1920 and c._listen_cursor == (0,3)
    c._lose_session('expired')
    closing = await c.receive()
    assert closing.first_sequence == closing.next_sequence == 3
    assert prefix.audio.byte_length == 1920

@pytest.mark.asyncio
async def test_application_loss_reports_identity_without_releasing_alias():
    c,_ = client()
    c._assembler.start(ID,0,incarnation=INC)
    c._assembler.media(ID,0,frames(1))
    event = c._assembler.seal(ID,1,'complete',1)
    c.report_loss(event,'handler_failure')
    failure = await c.receive()
    assert failure.phase == 'custody_lost' and failure.reason == 'handler_failure'
    assert (failure.channel_incarnation_id,failure.first_sequence,failure.next_sequence) == (INC,0,1)
    assert event.audio.byte_length == 640 and c.consumed_cursor is None


def test_budget_zero_release_and_shared_owner_finalization_have_no_accounting_transition():
    import gc
    from zenptt_headless.memory import PcmBudget
    from zenptt_headless.types import PcmAudio
    budget = PcmBudget()
    rows = []
    budget.trace = lambda event, **values: rows.append((event, values))
    calls = []
    budget.on_capacity = lambda: calls.append('available')
    owners = [PcmAudio(chunks=(bytes([i % 256])*640,)) for i in range(2750)]
    assert all(budget.admit(audio) for audio in owners)
    combined = PcmAudio(chunks=tuple(audio.chunks[0] for audio in owners))
    assert budget.admit(combined)
    rows.clear()
    budget.release(0)
    owners.clear()
    gc.collect()
    assert not rows and not calls and budget.used_bytes == 2750*640
    del combined
    gc.collect()
    assert budget.used_bytes == 0 and calls == ['available']
    assert len(rows) == 1 and rows[0][1]['action'] == 'release' and rows[0][1]['bytes'] == 2750*640
