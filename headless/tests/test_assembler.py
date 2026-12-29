"""Pure custody tests use a deterministic codec, never libopus."""
import gc

import pytest

from zenptt_headless.assembler import BurstAssembler, TRANSFER_BYTES, IDENTITY_BYTES
from zenptt_headless.memory import PcmBudget, PcmBudgetExceeded
from zenptt_headless.protocol import AudioFrame
from v5_helpers import Decoder, ID, INC, frames, TRACES


def assembler():
    a = BurstAssembler(Decoder)
    a.start(ID, 0, incarnation=INC)
    return a


def test_malformed_no_prefix():
    a = assembler()
    case = TRACES['malformed_no_prefix']['steps'][0]
    bad = tuple(AudioFrame(t, bytes.fromhex(p)) for t, p in zip(case['labels'],case['packets']))
    before = a._pcm_budget.used_bytes
    with pytest.raises(ValueError):
        a.media(ID, 0, bad)
    assert a.cursor == (0, 0) and a._pcm_budget.used_bytes == before
    assert a._burst.decoder.count == 0


def test_duplicate_conflict_is_atomic_and_replay_gap_once():
    a = assembler()
    a.media(ID, 0, frames(1))
    with pytest.raises(ValueError):
        a.media(ID, 0, (AudioFrame(10000, b'changed'), AudioFrame(10001,b'new')))
    assert a.cursor == (0, 1)
    a.media(ID, 0, frames(1))
    a.gaps(ID, [{'first_sequence': 0, 'count': 1}])
    assert a._burst.decoder.count == 1
    event = a.seal(ID, 1, 'complete', 1)
    assert event.audio.data == b'\1'*640 and event.losses == ()


@pytest.mark.parametrize('valid', [10000, 10001])
def test_timestamp_order_across_gap_is_atomic(valid):
    a = assembler()
    a.media(ID, 0, (AudioFrame(10000, b'a'),))
    a.gaps(ID, [{'first_sequence': 1, 'count': 1}])
    for labels in [(9999,), (10001, 9999)]:
        with pytest.raises(ValueError):
            a.media(ID, 2, tuple(AudioFrame(t, b'b') for t in labels))
        assert a.cursor == (0, 2) and a._burst.decoder.count == 1
    a.media(ID, 2, (AudioFrame(valid, b'b'),))
    assert a.cursor == (0, 3) and a._burst.decoder.count == 2


def test_late_gap_frame_checks_upper_neighbor_and_preserves_output():
    for gap_size in (1, 2):
        check_late_gap_frame(gap_size)


def check_late_gap_frame(gap_size):
    right = 1 + gap_size
    upper = 10000 + right * 10
    for timestamp in (10010, upper, upper + 1):
        a = assembler()
        a.media(ID, 0, (AudioFrame(10000, b'a'),))
        a.gaps(ID, [{'first_sequence': 1, 'count': gap_size}])
        a.media(ID, right, (AudioFrame(upper, b'c'),))
        late = (AudioFrame(timestamp, b'x'),)
        if timestamp > upper:
            with pytest.raises(ValueError):
                a.media(ID, 1, late)
        else:
            a.media(ID, 1, late)
        assert a.cursor == (0, right + 1) and a._burst.decoder.count == 2
        a.media(ID, right + 1, (AudioFrame(upper + 10, b'd'),))
        event = a.seal(ID, right + 2, 'partial', right + 2)
        assert [(r.first_sequence, r.count) for r in event.losses] == [(1, gap_size)]
        assert event.audio.chunks == (b'a'*640, bytes(640 * gap_size), b'c'*640, b'd'*640)


def test_neighbor_order_checked_before_storing_suffix():
    a = assembler()
    a.media(ID, 0, (AudioFrame(10000,b'a'),))
    with pytest.raises(ValueError):
        a.media(ID, 1, (AudioFrame(9999,b'b'),))
    assert a.cursor == (0, 1)


def test_partial_segments_no_full_copy_and_decoder_continuity():
    a = assembler()
    a.media(ID, 0, frames(3))
    decoder = a._burst.decoder
    held = tuple(audio.chunks[0] for audio in a._burst.audio)
    first = a.transfer('capacity')
    assert all(x is y for x,y in zip(held, first.audio.chunks))
    assert first.final_next_sequence is None and not first.closes_burst and first.incomplete
    a.media(ID, 0, frames(3))
    a.media(ID, 3, frames(2, first=3, label=10003))
    assert decoder.count == 5
    second = a.seal(ID, 5, 'complete', 5)
    assert [[first.first_sequence,first.next_sequence],[second.first_sequence,second.next_sequence]] == TRACES['partial_segments']['expect']['segments']
    assert second.closes_burst and second.incomplete and second.source_result == 'complete'
    assert second.final_next_sequence == 5
    assert first.audio.chunks == held


def test_custody_prefix_only_resource_failure_allows_partial_acceptance():
    budget = PcmBudget(2*TRANSFER_BYTES + 3*(640+IDENTITY_BYTES) + 1)
    a = BurstAssembler(Decoder, pcm_budget=budget)
    a.start(ID,0,incarnation=INC)
    with pytest.raises(PcmBudgetExceeded):
        a.media(ID,0,frames(4))
    assert a.cursor == (0,3) and a._burst.decoder.count == 3
    event = a.transfer('capacity')
    assert event.audio.byte_length == 1920 and event.next_sequence == 3
    assert event.channel_incarnation_id == INC
    # Closing an unknown tail uses the separately pre-reserved terminal slot.
    closed = a.interrupt('new_session')
    assert closed.first_sequence == closed.next_sequence == 3
    assert closed.final_next_sequence is None and closed.closes_burst
    assert event.audio.byte_length == 1920


def test_decode_failure_after_custody_preserves_source_outcome():
    a = assembler()
    observed = []
    a.trace = lambda event, **facts: observed.append((event, facts))
    a.media(ID,0,(AudioFrame(1,b'bad'),))
    assert a.cursor == (0,1)
    event = a.seal(ID,1,'complete',1)
    assert event.incomplete and event.decode_errors == (0,)
    assert event.source_result == 'complete' and event.audio.byte_length == 640
    assert [(name, facts['action']) for name, facts in observed][:4] == [
        ('custody', 'reserve'), ('custody', 'stored'), ('decode', 'start'), ('decode', 'loss')]
    assert not any(name == 'decode' and facts['action'] == 'complete' for name, facts in observed)


def test_unknown_total_is_not_fabricated():
    a = assembler()
    a.media(ID,0,frames(1))
    event = a.seal(ID,None,'end_missing',1)
    assert event.final_next_sequence is None and event.resolved_next_sequence == 1
    assert event.incomplete and event.closes_burst


def test_gap_validation_is_atomic_and_cannot_overwrite_audio():
    a = assembler()
    a.media(ID,0,frames(1))
    with pytest.raises(ValueError):
        a.gaps(ID,[{'first_sequence':1,'count':1},{'first_sequence':3,'count':1}])
    assert a.cursor == (0,1)
    a.gaps(ID,[{'first_sequence':0,'count':3}])
    event = a.seal(ID,3,'complete',3)
    assert event.audio.chunks[0] == b'\1'*640
    assert [(r.first_sequence,r.count) for r in event.losses] == [(1,2)]
    assert event.incomplete


def test_history_tail_empty_and_nonempty_are_explicitly_incomplete():
    a = BurstAssembler(Decoder)
    a.reset_cursor(4,10)
    a.start(ID,4)
    a.media(ID,10,frames(2,label=20))
    event = a.seal(ID,12,'complete',12)
    assert event.first_sequence == 10 and event.next_sequence == 12 and event.incomplete
    assert a.seal(ID,12,'complete',12) is None


def test_reset_session_transfers_old_audio_and_new_incarnation_cannot_collide():
    a = assembler()
    a.media(ID,0,frames(1))
    event = a.reset_session('resume_rejected')
    assert event.reason == 'resume_rejected'
    assert a.reset_session('resume_rejected') is None
    a.start(ID,0,incarnation='new')
    a.media(ID,0,frames(1))
    newer = a.seal(ID,1,'complete',1)
    assert event.channel_incarnation_id == INC and newer.channel_incarnation_id == 'new'
    assert event.audio.data == newer.audio.data
    del event, newer
    gc.collect()
    assert a._pcm_budget.used_bytes == 0


def test_ordered_bursts_and_seal_watermark():
    a = assembler()
    a.media(ID,0,frames(1))
    with pytest.raises(ValueError):
        a.start('other',1)
    with pytest.raises(ValueError):
        a.seal(ID,2,'complete',2)
    assert a.cursor == (0,1)
    event = a.seal(ID,1,'complete',1)
    a.start('other',1)
    assert event.audio.byte_length == 640
