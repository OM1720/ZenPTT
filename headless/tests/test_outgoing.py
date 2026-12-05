"""Sender state against literal times; no elapsed-time measurements."""
import pytest

from zenptt_headless.outgoing import OutgoingBuffer
from zenptt_headless.protocol import AudioPolicy, MediaEnvelope, UPLINK, encode_media
from v5_helpers import ID, TRACES


def filled(count=5):
    b = OutgoingBuffer()
    for n in range(count):
        b.append(n, bytes([n % 256]), 10000 + 20*n)
    return b


def test_enqueue_irregular():
    case = TRACES['enqueue_irregular']
    b = OutgoingBuffer()
    for step in case['steps'][:2]:
        b.append(b.next_sequence, bytes.fromhex(step['packet_hex']), step['at_ms'])
    batch = b.batch_at(0, transmitting=True)
    assert batch.send_after == case['expect']['fresh_send_at']
    assert [f.source_timestamp_ms for _, f in batch.packets] == case['expect']['labels']
    b.begin_transport(replay=True)
    retry = b.batch_at(0, transmitting=True)
    assert retry.send_after is None
    assert retry.packets == batch.packets


def test_group_full_stop():
    b = OutgoingBuffer()
    for step in TRACES['group_full_stop']['steps'][:4]:
        b.append(b.next_sequence, bytes.fromhex(step['packet_hex']), step['at_ms'])
    first = b.batch_at(0, transmitting=True)
    assert first.send_after is None
    b.mark_sent(first.packets)
    assert b.batch_at(3, transmitting=True).send_after == 10061
    b.freeze()
    tail = b.batch_at(3, transmitting=False)
    assert [len(first.packets), len(tail.packets)] == [3, 1]
    assert tail.send_after is None and b.final_next_sequence == 4


def test_group_n1_helper():
    b = OutgoingBuffer(AudioPolicy(**TRACES['group_n1_helper']['setup']['policy']))
    b.append(0, b'a', 10000)
    assert b.batch_at(0, transmitting=True).send_after is None
    assert b.policy.group_wait_ms == 0


def test_lifetime():
    b = OutgoingBuffer()
    b.append(0, b'a', 10000)
    for now in TRACES['lifetime']['expect']['live_at']:
        b.prune(now)
        assert b.sequences() == (0,)
    b.prune(15001)
    assert b.sequences() == () and b.pending_skip == 1 and b.next_sequence == 1


def test_ack_is_not_receipt():
    b = filled(3)
    b.acknowledge(3)
    assert not b.retained and b.next_sequence == 3 and b.final_next_sequence is None
    with pytest.raises(ValueError):
        b.acknowledge(4)
    assert b.ack_next == 3


def test_range_refusal_sender():
    b = filled()
    b.reject_range(2, 3)
    assert list(b.retained) == TRACES['range_refusal_sender']['expect']['recovery']
    assert b.pending_skip == 0 and b.next_sequence == 5
    b.freeze()
    assert b.final_next_sequence == 5


def test_byte_limit_group():
    case = TRACES['byte_limit_group']
    b = OutgoingBuffer(AudioPolicy(**case['setup']['policy']))
    for step in case['steps']:
        b.append(b.next_sequence, bytes(step['packet_bytes']), step['at_ms'])
    batch = b.batch_at(0, transmitting=True)
    assert len(batch.packets) == case['expect']['first_batch_frames']
    assert batch.send_after is None
    assert len(encode_media(MediaEnvelope(UPLINK, ID, 0, tuple(f for _, f in batch.packets)))) == 3879


def test_retry_no_group_wait_and_original_identity():
    b = filled(52)
    batch = b.batch_at(0, transmitting=False)
    b.mark_sent(batch.packets)
    b.retry(1, 2)
    assert b.batch_at(1, transmitting=True).send_after is None
    b.begin_transport(replay=True)
    assert len(b.batch_at(0, transmitting=True).packets) == 50
    assert b.batch_at(0, transmitting=True).packets[:3] == batch.packets


def test_m_before_b():
    b = filled(3000)
    with pytest.raises(ValueError):
        b.append(3000, b'x', 70000)
    b.freeze()
    assert b.final_next_sequence == 3000


def test_selected_batch_invalidated_by_ack_expiry_and_clear():
    b = filled(3)
    batch = b.batch_at(0, transmitting=False)
    b.acknowledge(1)
    assert not b.sendable(batch.packets)
    batch = b.batch_at(1, transmitting=False)
    b.prune(15021)
    assert not b.sendable(batch.packets)
    assert b.sequences() == (2,)
    b.freeze()
    b.clear_packets()
    assert b.final_next_sequence == 3


def test_mixed_time_refusal_and_skip_ack():
    b = filled(3)
    b.reject_range(0, 1)
    b.reject_range(2, 3)
    assert b.sequences() == (1,) and b.pending_skip == 0
    b.prune(15021)
    assert b.pending_skip == 2
    b.acknowledge(1)
    assert b.pending_skip == 2
    b.acknowledge(2)
    assert b.pending_skip == 0

@pytest.mark.parametrize('case_id', ['tail_at','tail_after'])
def test_tail_lifetime_keeps_frozen_f(case_id):
    case = TRACES[case_id]
    b = OutgoingBuffer()
    b.append(0,b'a',20000)
    b.append(1,b'b',20000)
    b.freeze()
    b.prune(case['steps'][-1]['at_ms'])
    assert bool(b.retained) == bool(case['expect']['accepted'])
    assert b.final_next_sequence == 2
