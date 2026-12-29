"""Managed client state and adapter regressions, with independent scripted peers."""
import asyncio
from dataclasses import asdict
import json

import pytest

from zenptt_headless.heartbeat import ClockSample, HeartbeatState
from zenptt_headless.protocol import AudioPolicy, AudioFrame, MediaEnvelope, DOWNLINK, encode_media, parse_control
from zenptt_headless.types import LossRange, PcmAudio, ReceivedBurst, ReceiveInterrupted
from v5_helpers import (ID, INC, TRACES, Socket, client, connected, outgoing,
                        grant, terminal, snapshot, frames, turns, Encoder)


def test_snapshot_channel_syntax_is_checked_by_parser():
    assert parse_control(json.dumps(snapshot(channel='ROOM.1')))['channel'] == 'ROOM.1'
    with pytest.raises(ValueError):
        parse_control(json.dumps(snapshot(channel='BAD..ROOM')))


@pytest.mark.asyncio
async def test_private_echo_snapshot_matches_join():
    c, _ = client(channel='echo')
    socket = Socket([json.dumps(snapshot(channel='ECHO'))])
    try:
        assert await c._handshake(c._attach_transport(socket))
        assert [m['type'] for m in socket.controls()] == ['join_echo', 'listen']
    finally:
        await c.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['TEST', 'BAD..ROOM', 'OTHER'])
@pytest.mark.parametrize('resume', [False, True])
async def test_snapshot_channel_binds_join_and_resume(name, resume):
    c, _ = client(channel='Test')
    first = c._attach_transport(Socket([json.dumps(snapshot())]))
    try:
        if resume:
            assert await c._handshake(first)
            c._assembler.start(ID, 0, incarnation=INC)
            c._assembler.media(ID, 0, frames(1))
            c._detach_transport(first)
            context = c._attach_transport(Socket())
        else:
            context = first
        previous = c._snapshot
        context.socket.inbound = [json.dumps(snapshot(channel=name, generation=2 if resume else 1))]
        if name == 'TEST':
            assert await c._handshake(context)
            assert c._ready.is_set()
            assert context.socket.controls()[-1]['type'] == 'listen'
        else:
            with pytest.raises(ValueError):
                await c._handshake(context)
            assert not c._ready.is_set()
            assert c._snapshot is previous
            assert all(m['type'] != 'listen' for m in context.socket.controls())
        if resume:
            assert c._assembler.cursor == (0, 1)
            assert c._assembler._burst.audio[0].byte_length == 640
    finally:
        await c.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['burst_gaps', 'burst_sealed'])
async def test_control_index_preserves_following_burst(kind):
    c, _ = client()
    socket = Socket([json.dumps(snapshot())])
    context = c._attach_transport(socket)

    def control(kind, burst_id, index, **fields):
        return json.dumps(dict(type=kind, burst_id=burst_id, burst_index=index, **fields))

    def audio(burst_id, seq):
        return encode_media(MediaEnvelope(DOWNLINK, burst_id, seq, frames(1, first=seq)))

    seal = dict(final_next_sequence=1, resolved_next_sequence=1, result='complete')
    invalid = (dict(reason='not_received', ranges=[dict(first_sequence=1, count=1)])
               if kind == 'burst_gaps' else seal)
    try:
        assert await c._handshake(context)
        socket.inbound = [control('burst_started', ID, 0), audio(ID, 0), control(kind, ID, 4, **invalid)]
        with pytest.raises(ValueError):
            await c._receive_loop(context)
        assert c._listen_cursor == c._assembler.cursor == (0, 1)
        assert not c._assembler._burst.losses
        c._detach_transport(context)
        socket = Socket([json.dumps(snapshot(generation=2))])
        context = c._attach_transport(socket)
        assert await c._handshake(context)
        assert socket.controls()[-1] == dict(type='listen', burst_index=0, next_sequence=1)
        socket.inbound = [audio(ID, 1), control('burst_sealed', ID, 0, result='complete',
                                                final_next_sequence=2, resolved_next_sequence=2),
                          control('burst_started', INC, 1), audio(INC, 0),
                          control('burst_sealed', INC, 1, **seal)]
        await c._receive_loop(context)
        assert c._listen_cursor == (2, 0)
        assert c._events.qsize() == 2
        first, following = await c.receive(), await c.receive()
        assert first.audio.chunks == (b'\x01' * 640, b'\x02' * 640)
        assert first.complete_local_audio and first.session_epoch == c.session_epoch
        assert following.burst_id == INC and following.audio.data == b'\x01' * 640
    finally:
        await c.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('replay_id', [ID, INC], ids=['previous', 'active'])
async def test_stale_start_preserves_active_burst(replay_id):
    c, _ = client()
    socket = Socket([json.dumps(snapshot())])
    context = c._attach_transport(socket)

    def start(uid, index):
        return json.dumps(dict(type='burst_started', burst_id=uid, burst_index=index))

    def packet(uid, seq, data):
        return encode_media(MediaEnvelope(DOWNLINK, uid, seq, (AudioFrame(10000 + seq, data),)))

    def seal(uid, index, end):
        return json.dumps(dict(type='burst_sealed', burst_id=uid, burst_index=index,
                               final_next_sequence=end, resolved_next_sequence=end, result='complete'))

    try:
        assert await c._handshake(context)
        socket.inbound = [start(ID, 0), packet(ID, 0, b'a'), seal(ID, 0, 1),
                          start(INC, 1), packet(INC, 0, b'b')]
        await c._receive_loop(context)
        socket.inbound = [start(replay_id, 0)]
        if replay_id == INC:
            with pytest.raises(ValueError, match='Burst index changed'):
                await c._receive_loop(context)
            assert c._listen_cursor == c._assembler.cursor == (1, 1)
            c._detach_transport(context)
            socket = Socket([json.dumps(snapshot(generation=2))])
            context = c._attach_transport(socket)
            assert await c._handshake(context)
            assert socket.controls()[-1] == dict(type='listen', burst_index=1, next_sequence=1)
        else:
            socket.inbound.append(packet(ID, 0, b'a'))
            await c._receive_loop(context)
        socket.inbound = [packet(INC, 1, b'c'), seal(INC, 1, 2)]
        await c._receive_loop(context)
        assert c._events.qsize() == 2 and c._listen_cursor == (2, 0)
        first, second = await c.receive(), await c.receive()
        assert (first.burst_id, first.audio.chunks) == (ID, (b'a' * 640,))
        assert (second.burst_id, second.audio.chunks) == (INC, (b'b' * 640, b'c' * 640))
    finally:
        await c.stop()


@pytest.mark.asyncio
async def test_ping_counter_exhaustion_retires_session_without_wrapping():
    c, _ = client()
    socket, context = connected(c)
    c._resume_token = 'old-session'
    c._ping_id = 0x7fffffff
    task = asyncio.create_task(c._ping_loop(context))
    try:
        await turns()
        assert socket.controls() == []
        assert socket.aborted and c._transport is None
        assert c.session_epoch == 1 and c._resume_token is None and c._ping_id == 0
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_wire_counter_exhaustion_starts_fresh_membership():
    c, _ = client()
    socket, _ = connected(c)
    c._resume_token = 'old-session'
    c._generation = 0x7fffffff
    c._reserve_attempt()
    await asyncio.gather(*c._close_tasks)
    assert c.session_epoch == 1 and c._resume_token is None
    assert c._reserved_generation == 1 and socket.aborted
    c._request_seq = (1 << 53) - 1
    assert c._new_request() == 1
    assert c.session_epoch == 2


@pytest.mark.asyncio
async def test_trace_matches_literal_wire_labels_terminal_and_debug_off_result(tmp_path, monkeypatch):
    from test_debug_trace import controlled, records

    async def run(debug):
        c, clock = client()
        trace = sink = None
        if debug:
            trace, sink = controlled(tmp_path, monkeypatch)
            c._debug_trace, c._trace_stream = trace, 1
        socket, context = connected(c)
        assert await c._accept_snapshot(context, snapshot(), False)
        context.heartbeat.sent(8, 10000)
        await c._handle_control({'type': 'pong', 'id': 8, 'client_send_ms': 10000,
                                'server_receive_ms': 10000, 'server_send_ms': 10000}, context=context)
        o = outgoing(c)
        production = asyncio.create_task(c._produce_audio(PcmAudio(b'\x01\x00' * 960), o, Encoder()))
        await turns()
        await clock.advance(10020)
        await clock.advance(10040)
        await production
        await c._upload_retained(o)
        await c._handle_control({'type': 'uplink_ack', 'burst_id': ID,
                                'next_sequence': 3, 'lease_expires_at_ms': 13000}, context=context)
        await c._handle_control(terminal(o), context=context)
        result = await c._finish_outgoing(o)
        before = (c._request_seq, c._listen_cursor)
        with pytest.raises(ValueError):
            c._parse_control('{"type":"secret-ticket-wss://private"}')
        assert before == (c._request_seq, c._listen_cursor)
        c._outgoing = None
        o.buffer.trace = None
        await c.stop()
        await c.close_debug_trace()
        return socket.sent, result, records(sink) if debug else [], trace

    off_wire, off_result, _, _ = await run(False)
    on_wire, on_result, data, trace = await run(True)
    assert off_wire == on_wire and off_result == on_result
    assert on_result.status == 'sent' and on_result.produced_frames == 3
    expected = (b'\x05\x01' + bytes.fromhex(ID.replace('-', '')) + bytes(4) + b'\x00\x03'
                + b''.join(n.to_bytes(8, 'big') + b'\x00\x01\x01' for n in (10000, 10020, 10040)))
    assert [wire for wire in on_wire if isinstance(wire, bytes)] == [expected]
    assert trace.status()['complete'], trace.status()
    enqueued = [v['values'] for v in data if v['event'] == 'producer' and v['values']['action'] == 'enqueued']
    assert [(v['sequence'], v['ready_ms'], v['source_timestamp_ms']) for v in enqueued] == [
        (0, 10000, 10000), (1, 10020, 10020), (2, 10040, 10040)]
    assert any(v['event'] == 'clock_sample' and v['values']['action'] == 'accepted' for v in data)
    assert any(v['event'] == 'validation' and v['values']['accepted'] is False for v in data)
    assert any(v['event'] == 'terminal' and v['values'].get('status') == 'sent'
               and v['values']['final_next_sequence'] == 3 for v in data)
    media = [v for v in data if v['event'] == 'send' and v['values'].get('category') == 'media']
    assert [v['values']['action'] for v in media] == ['call', 'return']
    assert all(v['values']['bytes'] == len(expected) and v['values']['next_sequence'] == 3 for v in media)
    assert 'secret-ticket' not in json.dumps(data)


@pytest.mark.parametrize('case_id', ['clock_even','clock_odd'])
def test_clock_mapping(case_id):
    c = TRACES[case_id]
    sample = ClockSample(1,7,*c['setup']['sample'])
    assert sample.mapping(AudioPolicy()) == (c['expect']['offset_ms'],c['expect']['error_ms'])
    if case_id == 'clock_even':
        from zenptt_headless.outgoing import OutgoingBuffer
        b = OutgoingBuffer(offset_ms=sample.mapping(AudioPolicy())[0])
        b.append(0,b'\xaa',1040)
        b.begin_transport(replay=True)
        assert b.batch_at(0,transmitting=True).packets[0][1].source_timestamp_ms == 840


@pytest.mark.parametrize('case_id', ['clock_reject_order','clock_reject_negative_rtt','clock_reject_duration'])
def test_clock_reject(case_id):
    values = TRACES[case_id]['steps'][0]['sample']
    with pytest.raises(ValueError):
        ClockSample(1,7,*values).mapping(AudioPolicy())


def test_heartbeat_rounding():
    t = TRACES['heartbeat_rounding']
    policy = AudioPolicy(**t['setup'])
    expected = t['expect']
    for receive_pong in (True, False):
        h = HeartbeatState(1)

        def pong(ping_id, sent, received):
            return h.pong(dict(id=ping_id, client_send_ms=sent, server_receive_ms=sent,
                               server_send_ms=sent), received, policy, 1)

        h.sent(0, 0)
        assert pong(0, 0, 0)
        assert not h.due(t['steps'][1]['at_ms'], policy)
        next_ping = h.next_wake(policy)
        assert next_ping == expected['next_ping_ms']
        assert h.due(next_ping, policy)
        h.sent(1, next_ping)
        boundary = expected['last_timely_pong_ms']
        assert not h.expired(boundary, policy)
        if receive_pong:
            assert pong(1, next_ping, boundary)
        else:
            assert h.next_wake(policy) == expected['recover_without_pong_ms']
            assert h.expired(expected['recover_without_pong_ms'], policy)



def test_heartbeat_matching_and_clock_reject_transport():
    h = HeartbeatState(1)
    h.sent(7,10000)
    pong = {'id':7,'client_send_ms':10000,'server_receive_ms':10001,'server_send_ms':10002}
    assert not h.pong(pong,10500,AudioPolicy(),0)
    assert not h.pong({**pong,'id':8},10501,AudioPolicy(),1)
    assert not h.pong({**pong,'client_send_ms':10001},10502,AudioPolicy(),1)
    assert not h.expired(11000,AudioPolicy()) and h.expired(11001,AudioPolicy())
    assert h.samples == []


@pytest.mark.asyncio
async def test_heartbeat_immediate_overdue_and_strict_timeout():
    c,clock = client()
    socket,context = connected(c)
    task = asyncio.create_task(c._ping_loop(context))
    await turns()
    assert socket.controls() == [{'type':'ping','id':1,'client_send_ms':10000}]
    await clock.advance(10500)
    assert len(socket.sent) == 1
    await clock.advance(11000)
    await c._handle_control({'type':'pong','id':1,'client_send_ms':10000,
                             'server_receive_ms':10001,'server_send_ms':10002},context=context)
    await turns()
    assert [m['client_send_ms'] for m in socket.controls()] == TRACES['heartbeat']['expect']['ping_send_times']
    await c._handle_control({'type':'pong','id':1,'client_send_ms':10000,
                             'server_receive_ms':10001,'server_send_ms':10002},context=context)
    await clock.advance(12000)
    assert not socket.aborted
    await clock.advance(12001)
    assert socket.aborted and c._transport is None
    await task


@pytest.mark.asyncio
async def test_fenced_callbacks_failed_attempts_and_snapshot_identity():
    c,_ = client()
    old = c._attach_transport(Socket())
    assert await c._accept_snapshot(old,snapshot(),False)
    c._reserve_attempt()  # Failed dial still consumes generation 2.
    c._reserve_attempt()
    current = c._attach_transport(Socket(),reserved=True)
    assert current.membership_generation == 3
    with pytest.raises(ValueError):
        await c._accept_snapshot(current,snapshot(generation=2),True)
    assert await c._accept_snapshot(current,snapshot(generation=3),True)
    assert not c._detach_transport(old)
    await c._handle_control({'type':'error','code':'internal_error'},context=old)
    assert c._transport is current and c._resume_token == 'opaque'


@pytest.mark.asyncio
@pytest.mark.parametrize('late_first', [True, False])
async def test_timeout_source_is_recorded_once_and_correlates_with_resume(late_first):
    c, clock = client()
    c.set_diagnostics_enabled(True)
    context = c._attach_transport(Socket())
    assert await c._accept_snapshot(context, snapshot(audio_policy={
        **asdict(AudioPolicy()), 'resume_window_ms': 6000,
    }), False)
    sent = clock.now
    context.heartbeat.sent(8, sent)
    clock.now += 2001
    if not late_first:
        await c._heartbeat_loop(context)
    pong = dict(type='pong', id=8, client_send_ms=sent, server_receive_ms=sent, server_send_ms=sent)
    await c._handle_control(pong, context=context)
    await context.close_task
    replacement = c._attach_transport(Socket([json.dumps(snapshot(
        generation=2, audio_policy=asdict(c._policy)))]))
    assert replacement.heartbeat_policy.pong_timeout_ms == 2000
    assert await c._handshake(replacement)

    records = c.diagnostic_snapshot()['events']
    timeout, = [e['values'] for e in records if e['values'].get('reason') == 'pong_timeout']
    assert (timeout['operation'], timeout['pingSent'], timeout['waitMs'], timeout['generation']) == (8, sent, 2001, 1)
    assert timeout.get('kind') == ('late_pong' if late_first else None)
    assert [(e['event'], e['values']['action'], e['values']['generation']) for e in records
            if e['values'].get('kind') == 'resume'] == [('send', 'select', 2), ('transport', 'complete', 2)]
    await c._handle_control({'type': 'error', 'code': 'not_joined'}, context=replacement)
    assert c._resume_token is not None and c._transport is None
    rejected = c._attach_transport(Socket([json.dumps({'type': 'resume_rejected', 'reason': 'expired'})]))
    assert not await c._handshake(rejected)
    fresh = c._attach_transport(Socket())
    assert fresh.heartbeat_policy.pong_timeout_ms == 1000
    assert fresh.heartbeat_policy.heartbeat_interval_ms == 500
    floor = dict(burst_id=ID, burst_index=0, owned=False, granted_at_ms=clock.now,
                 lease_expires_at_ms=clock.now + 3000, burst_deadline_ms=clock.now + 60000)
    assert await c._accept_snapshot(fresh, snapshot(revision=3, floor=floor, next_burst_index=1), False)
    assert c.diagnostics._busy
    update = dict(type='channel_state', revision=2, participant_count=1, next_burst_index=1, floor=None)
    await c._handle_control(update, context=fresh)
    assert c.diagnostics._busy
    await c._handle_control(dict(update, revision=4), context=fresh)
    assert not c.diagnostics._busy
    with pytest.raises(ValueError, match='Unexpected resume rejection'):
        await c._handle_control({'type': 'resume_rejected', 'reason': 'expired'}, context=fresh)
    assert c._resume_token is not None
    epoch = c.session_epoch
    fresh.socket.inbound = [
        json.dumps(dict(type='burst_started', burst_id=ID, burst_index=0)),
        encode_media(MediaEnvelope(DOWNLINK, ID, 0, frames(1))),
    ]
    await c._receive_loop(fresh)
    c._interrupt_transport(fresh, 'websocket_close', code=1008)
    assert c._terminal_reason == 'websocket_close_1008' and c._resume_token is None
    assert c._events.qsize() == 1
    event = await c.receive()
    assert event.reason == 'websocket_close_1008'
    assert event.audio.data == b'\x01' * 640 and event.incomplete and event.closes_burst
    assert (event.channel_incarnation_id, event.burst_id, event.burst_index, event.session_epoch) == (
        INC, ID, 0, epoch)
    closed, = [e['values'] for e in c.diagnostic_snapshot()['events'] if e['values'].get('code') == 1008]
    assert closed['action'] == 'close'
    await c.stop()


@pytest.mark.asyncio
async def test_resume_snapshot_cannot_roll_back_acknowledged_request_seq():
    c, _ = client()
    c.set_diagnostics_enabled(True)
    first = c._attach_transport(Socket())
    assert await c._accept_snapshot(first, snapshot(last_request_seq=7), False)
    c._detach_transport(first)
    replacement = c._attach_transport(Socket())
    assert not await c._accept_snapshot(replacement, snapshot(generation=2, last_request_seq=6), True)
    await replacement.close_task
    assert c._resume_token is None
    assert [e['values'].get('reason') for e in c.diagnostic_snapshot()['events']].count('invalid_snapshot') == 1
    c.set_diagnostics_enabled(False)


@pytest.mark.asyncio
async def test_policy_resume_and_high_water():
    c,_ = client()
    _,context = connected(c)
    assert await c._accept_snapshot(context,snapshot(last_request_seq=7),False)
    c._detach_transport(context)
    context = c._attach_transport(Socket())
    assert await c._accept_snapshot(context,snapshot(generation=2,last_request_seq=7),True)
    assert asdict(c._policy) == TRACES['policy_resume']['expect']['policy']
    assert c._new_request() == 8
    changed = snapshot(generation=3,audio_policy={**asdict(AudioPolicy()),'audio_lifetime_ms':5001})
    next_context = c._attach_transport(Socket())
    assert not await c._accept_snapshot(next_context,changed,True)
    assert c._resume_token is None


@pytest.mark.asyncio
async def test_ticket_join_handles_pre_snapshot_pong():
    c,_ = client()
    c._echo_ticket = 'ticket'
    socket = Socket([json.dumps({'type':'pong','id':7,'client_send_ms':10000,
                                'server_receive_ms':10000,'server_send_ms':10000}),
                     json.dumps(snapshot(channel='ECHO'))])
    context = c._attach_transport(socket)
    context.heartbeat.sent(7,10000)
    assert await c._handshake(context)
    assert socket.controls()[0] == {'type':'join_echo_bot','ticket':'ticket'}
    assert socket.controls()[1]['type'] == 'listen'


@pytest.mark.asyncio
async def test_resume_rejected_closes_transport_and_preserves_old_custody():
    c, _ = client()
    start = json.dumps(dict(type='burst_started', burst_id=ID, burst_index=0))
    seal = json.dumps(dict(type='burst_sealed', burst_id=ID, burst_index=0,
                           final_next_sequence=1, resolved_next_sequence=1, result='complete'))

    try:
        old = Socket([json.dumps(snapshot())])
        context = c._attach_transport(old)
        assert await c._handshake(context)
        old_epoch = c.session_epoch
        old.inbound = [start, encode_media(MediaEnvelope(DOWNLINK, ID, 0, frames(1)))]
        await c._receive_loop(context)
        c._interrupt_transport(context, 'websocket_close', code=1006)
        await context.close_task
        assert c._events.empty() and c.session_epoch == old_epoch

        rejected = Socket([json.dumps(dict(type='resume_rejected', reason='expired'))])
        context = c._attach_transport(rejected)
        assert not await c._handshake(context)
        await context.close_task
        assert rejected.aborted and c._resume_token is None
        assert c._events.qsize() == 1
        event = await c.receive()
        assert event.audio.data == b'\x01' * 640
        assert event.reason == 'resume_rejected' and event.incomplete and event.closes_burst
        assert (event.channel_incarnation_id, event.burst_id, event.burst_index, event.session_epoch) == (
            INC, ID, 0, old_epoch)
        assert (event.first_sequence, event.next_sequence, event.final_next_sequence) == (0, 1, None)
        assert not c.diagnostics._busy

        fresh = Socket([json.dumps(snapshot(resume_token='fresh'))])
        context = c._attach_transport(fresh)
        assert await c._handshake(context)
        assert [m['type'] for m in fresh.controls()] == ['join', 'listen']
        fresh.inbound = [start, encode_media(MediaEnvelope(DOWNLINK, ID, 0, frames(1, first=1))), seal]
        await c._receive_loop(context)
        assert c._events.qsize() == 1
        following = await c.receive()
        assert following.complete_local_audio and following.audio.data == b'\x02' * 640
        assert (following.burst_id, following.burst_index, following.channel_incarnation_id) == (ID, 0, INC)
        assert following.session_epoch == c.session_epoch == old_epoch + 1
    finally:
        await c.stop()


@pytest.mark.asyncio
async def test_continuous_listen_and_repeated_reset_registration():
    c,_ = client()
    socket,context = connected(c)
    for n in range(2):
        await c._handle_control({'type':'burst_started','burst_id':str(n),'burst_index':n})
        c._assembler.media(str(n),0,frames(1))
        await c._handle_control({'type':'burst_sealed','burst_id':str(n),'burst_index':n,
                                'final_next_sequence':1,'resolved_next_sequence':1,'result':'complete'})
    assert socket.sent == []
    for _ in range(2):
        await c._handle_control({'type':'listen_reset','burst_index':2,'next_sequence':0,
                                'reason':'expired'},context=context)
    assert [m['type'] for m in socket.controls()] == ['listen','listen']
    assert c._events.qsize() == 2


@pytest.mark.asyncio
async def test_reset_same_burst_preserves_decoder_and_replay():
    c,_ = client()
    socket,context = connected(c)
    await c._handle_control({'type':'burst_started','burst_id':ID,'burst_index':0})
    c._assembler.media(ID,0,frames(2))
    decoder = c._assembler._burst.decoder
    for _ in range(2):
        await c._handle_control({'type':'listen_reset','burst_index':0,'next_sequence':0,
                                'reason':'invalid_cursor'},context=context)
    c._assembler.media(ID,0,frames(2))
    assert decoder.count == 2 and not decoder.closed
    assert c._listen_cursor == (0,2) and len(socket.sent) == 2


@pytest.mark.asyncio
async def test_own_index_and_old_lifecycle_are_ignored():
    c,_ = client()
    await c._handle_control({'type':'burst_started','burst_id':ID,'burst_index':1})
    c._assembler.media(ID,0,frames(1))
    await c._handle_control({'type':'burst_sealed','burst_id':ID,'burst_index':1,
                            'final_next_sequence':1,'resolved_next_sequence':1,'result':'complete'})
    await c._handle_control({'type':'burst_started','burst_id':ID,'burst_index':1})
    assert c._assembler._burst is None and c._listen_cursor == (2,0)
    assert (await c.receive()).burst_index == 1


@pytest.mark.asyncio
async def test_sender_skip_transport_precedes_live_audio_and_repeats():
    c,clock = client()
    socket,context = connected(c)
    o = outgoing(c,5)
    for n in range(5):
        o.buffer.append(n,b'a',4000 if n<2 else 10000)
    o.buffer.freeze()
    o.producer_done = True
    await c._upload_retained(o)
    assert [json.loads(v)['type'] if isinstance(v,str) else 'media' for v in socket.sent] == ['uplink_skip','media']
    first_wire = socket.sent[1]
    o.buffer.acknowledge(1)
    await c._upload_retained(o)
    assert socket.controls()[-1]['next_sequence'] == 2
    c._detach_transport(context)
    newer,current = connected(c)
    o.buffer.begin_transport(replay=True)
    await c._upload_retained(o)
    assert newer.sent[1] == first_wire
    o.buffer.acknowledge(2)
    assert o.buffer.pending_skip == 0


@pytest.mark.asyncio
async def test_invalid_ack_and_exact_time_refusal_do_not_change_count():
    c,_ = client()
    o = outgoing(c,5)
    for n in range(5):
        o.buffer.append(n,b'a',10000+n)
    with pytest.raises(ValueError):
        await c._handle_control({'type':'uplink_ack','burst_id':ID,'next_sequence':6,
                                 'lease_expires_at_ms':13000})
    assert o.buffer.ack_next == 0
    await c._handle_control({'type':'audio_rejected','burst_id':ID,'first_sequence':2,
                             'next_sequence':3,'reason':'invalid_timestamp'})
    assert o.buffer.sequences() == (0,1,3,4) and o.buffer.pending_skip == 0
    assert o.buffer.next_sequence == 5


@pytest.mark.asyncio
async def test_producer_tail_and_early_terminal_never_invent_f():
    c,clock = client()
    o = outgoing(c,4)
    producer = asyncio.create_task(c._produce_audio(PcmAudio(b'a'*640*4),o,Encoder()))
    await turns()
    assert o.buffer.next_sequence == 1 and o.buffer.final_next_sequence is None
    await c._handle_control(terminal(o,1))
    assert o.buffer.final_next_sequence is None
    await clock.advance(10020)
    await producer
    assert o.buffer.final_next_sequence == 1
    result = await c._finish_outgoing(o)
    assert result.status == 'interrupted' and result.produced_frames == 1 and result.requested_frames == 4


@pytest.mark.asyncio
async def test_progressive_sender_groups_and_complete_receipt():
    c,clock = client()
    socket,context = connected(c)
    request = asyncio.get_running_loop().create_future()

    async def peer(value):
        if not isinstance(value,str):
            return
        message = json.loads(value)
        if message['type'] == 'ptt_request':
            request.set_result(message['request_seq'])
        elif message['type'] == 'burst_end':
            o = c._outgoing
            await c._handle_control({'type':'uplink_ack','burst_id':ID,'next_sequence':4,
                                     'lease_expires_at_ms':None},context=context)
            await c._handle_control(terminal(o,4),context=context)
    socket.on_send = peer
    task = asyncio.create_task(c.send_audio(PcmAudio(b'a'*2560)))
    try:
        request_seq = await asyncio.wait_for(request, 1)
        pending = await asyncio.wait_for(c.send_audio(PcmAudio(b'b'*640)), 1)
        assert (pending.status, pending.reason) == ('rejected', 'send_pending')
        assert not task.done()
        await c._handle_control(grant(request_seq), context=context)
        await turns()
        for now in (10020,10040,10060,10080,10100):
            await clock.advance(now)
        assert task.done()
        result = await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert [m['request_seq'] for m in socket.controls() if m['type'] == 'ptt_request'] == [request_seq]
    assert result.status == 'sent' and result.produced_frames == result.requested_frames == 4
    from zenptt_headless.protocol import decode_media
    media = [decode_media(v) for v in socket.sent if isinstance(v,bytes)]
    assert [len(m.frames) for m in media] == [3,1]
    assert [f.source_timestamp_ms for m in media for f in m.frames] == [10000,10020,10040,10060]


@pytest.mark.asyncio
async def test_new_request_after_retained_busy_denial():
    c,clock = client()
    socket,context = connected(c)
    o = outgoing(c)
    o.phase = 'waiting_grant'
    async def peer(value):
        m = json.loads(value)
        if m['type']=='ptt_request':
            reply = {'type':'ptt_denied','request_seq':m['request_seq'],'reason':'channel_busy'} if m['request_seq']==1 else grant(m['request_seq'])
            await c._handle_control(reply,context=context)
    socket.on_send = peer
    task = asyncio.create_task(c._request_floor(o))
    await turns()
    await clock.advance(11000)
    await turns()
    assert task.done()
    assert (await task)['request_seq'] == 2
    assert [m['request_seq'] for m in socket.controls()] == [1,2]


@pytest.mark.asyncio
@pytest.mark.parametrize('blocked_by', ['busy_retry', 'write_lock'])
async def test_grant_budget_includes_readiness_write_and_retry(blocked_by):
    c, clock = client()
    socket, context = connected(c)
    c._ready.clear()

    async def busy(raw):
        message = json.loads(raw)
        if message['type'] == 'ptt_request':
            await c._handle_control(dict(type='ptt_denied', request_seq=message['request_seq'],
                                         reason='channel_busy'), context=context)

    if blocked_by == 'write_lock':
        await context.write_lock.acquire()
    else:
        socket.on_send = busy
    task = asyncio.create_task(c.send_audio(PcmAudio(bytes(640))))
    try:
        await turns()
        c._ready.set()
        await clock.advance(14990)
        await clock.advance(15000)
        assert not task.done()
        await clock.advance(15001)
        assert task.done()
        result = await task
        assert (result.status, result.reason) == ('unconfirmed', 'grant_timeout')
        kinds = [message['type'] for message in socket.controls()]
        assert kinds == (['ptt_request', 'ptt_cancel'] if blocked_by == 'busy_retry' else [])
        assert not socket.aborted
    finally:
        if context.write_lock.locked():
            context.write_lock.release()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await c.stop()


@pytest.mark.asyncio
async def test_late_terminal_and_unconfirmed_closed():
    c,clock = client()
    o = outgoing(c)
    for n in range(3):
        o.buffer.append(n,b'a',10000+n)
    o.buffer.freeze()
    o.producer_done = True
    o.finalization_deadline = 20000
    clock.now = 19999
    await c._handle_control(terminal(o))
    assert (await c._finish_outgoing(o)).status == 'sent'
    o.terminal = None
    clock.now = 20001
    assert (await c._finish_outgoing(o)).status == 'unconfirmed'
    o.active = False
    c._outgoing = None
    await c._handle_control(terminal(o))
    assert c._outgoing is None


@pytest.mark.asyncio
async def test_duration_and_session_admission():
    c,_ = client()
    assert (await c.send_audio(PcmAudio(bytes(640*3001)))).reason == 'duration_limit'
    assert (await c.send_audio(PcmAudio(b'aa'),expected_session_epoch=3)).reason == 'session_lost'


@pytest.mark.asyncio
async def test_grant_lease_b_boundaries_and_resume_never_renew():
    c,clock = client()
    o = outgoing(c,20)
    clock.now = 13000
    assert c._production_allowed(o)
    clock.now = 13001
    assert not c._production_allowed(o)
    o.phase = 'transmitting'
    o.lease_expires_at_ms = 70000
    clock.now = 70000
    assert c._production_allowed(o)
    clock.now = 70001
    assert not c._production_allowed(o)
    assert o.buffer.next_sequence == 0


@pytest.mark.asyncio
async def test_clock_discontinuity_preserves_custody_and_labels():
    c,clock = client()
    o = outgoing(c)
    o.buffer.append(0,b'a',10000)
    c._assembler.start(ID,0,incarnation=INC)
    c._assembler.media(ID,0,frames(1))
    c._time()
    clock.now = 9999
    with pytest.raises(ValueError):
        c._time()
    assert o.stop_reason == 'clock_discontinuity'
    assert o.buffer.retained[0].source_timestamp_ms == 10000
    assert c._assembler.cursor == (0,1)


@pytest.mark.asyncio
async def test_custom_profile_and_capacity_retry_preserve_wire_identity():
    c, clock = client()
    profile = dict(audio_lifetime_ms=4500, group_frames=4, initial_lease_ms=2200,
                   active_lease_ms=3400, max_burst_ms=64000, resume_window_ms=2501)
    socket = Socket([json.dumps(snapshot(audio_policy=profile))])
    try:
        context = c._attach_transport(socket)
        assert await c._handshake(context)
        assert asdict(c._policy) == profile
        assert (c._policy.max_frames, c._policy.group_wait_ms, c._policy.heartbeat_interval_ms,
                c._policy.pong_timeout_ms) == (3200, 60, 417, 834)
        o = outgoing(c, 1)
        o.buffer.append(0, b'a', 10000)
        o.producer_done = True
        await c._upload_retained(o)
        first = [raw for raw in socket.sent if isinstance(raw, bytes)]
        assert len(first) == 1
        clock.now = 10100
        await c._handle_control(dict(type='audio_rejected', burst_id=ID, reason='server_busy',
                                     first_sequence=0, next_sequence=1), context=context)
        await c._upload_retained(o)
        assert [raw for raw in socket.sent if isinstance(raw, bytes)] == first * 2
        assert o.buffer.ack_next == 0 and o.buffer.next_sequence == 1

        # A real reset can point beyond the default extent. An invalid
        # reset must fail before it can interrupt or advance custody.
        reset = dict(type='listen_reset', burst_index=2, next_sequence=3001, reason='cursor_ahead')
        await c._handle_control(reset, context=context)
        await c._handle_control(dict(type='burst_started', burst_id=ID, burst_index=2), context=context)
        assert c._assembler.cursor == (2, 3001)
        with pytest.raises(ValueError, match='Invalid integer'):
            await c._handle_control(dict(reset, next_sequence=3201), context=context)
        assert c._assembler.cursor == (2, 3001)
    finally:
        await c.stop()


@pytest.mark.asyncio
async def test_wire_receiver_has_no_h_ttl_and_no_progress_listen():
    c,clock = client()
    await c._handle_control({'type':'burst_started','burst_id':ID,'burst_index':0})
    clock.now = 20000
    socket = Socket([encode_media(MediaEnvelope(DOWNLINK,ID,0,(AudioFrame(10000,b'a'),)))])
    context = c._attach_transport(socket)
    c._ready.set()
    await c._receive_loop(context)
    assert c._listen_cursor == (0,1) and socket.sent == [] and not socket.aborted
    # The labels are already beyond H, yet exact replay neither loses custody
    # nor decodes/consumes the same position twice.
    socket.inbound = [encode_media(MediaEnvelope(DOWNLINK,ID,0,(AudioFrame(10000,b'a'),)))]
    clock.now = 30000
    await c._receive_loop(context)
    await c._handle_control({'type':'burst_sealed','burst_id':ID,'burst_index':0,
                             'result':'complete','final_next_sequence':1,
                             'resolved_next_sequence':1},context=context)
    event = await c.receive()
    assert event.audio.data == b'a' * 640 and not event.incomplete
    assert c.consumed_cursor is None
    c.consumed(event)
    assert c.consumed_cursor == (INC,0,1)


@pytest.mark.asyncio
async def test_write_lock_expiry_and_ack_fence_selected_media():
    c,clock = client()
    socket,context = connected(c)
    o = outgoing(c,1)
    o.buffer.append(0,b'a',10000)
    o.producer_done = True
    await context.write_lock.acquire()
    task = asyncio.create_task(c._upload_retained(o))
    await turns()
    o.buffer.acknowledge(1)
    context.write_lock.release()
    await turns()
    await task
    assert socket.sent == []


@pytest.mark.asyncio
async def test_stalled_write_timeout_immediate_abort_and_late_completion_fenced():
    c,clock = client()
    socket,context = connected(c)
    gate = asyncio.Event()
    async def blocked(_):
        try:
            await gate.wait()
        except asyncio.CancelledError:
            await gate.wait()
    socket.on_send = blocked
    task = asyncio.create_task(c._write_json({'type':'ping','id':1,'client_send_ms':10000},context=context))
    await turns()
    await clock.advance(11001)
    assert task.done() and not await task and socket.aborted
    newer,current = connected(c)
    gate.set()
    await turns()
    assert c._transport is current and not newer.aborted


@pytest.mark.asyncio
async def test_cancelled_lock_wait_never_writes_or_aborts():
    c,_ = client()
    socket,context = connected(c)
    await context.write_lock.acquire()
    task = asyncio.create_task(c._write_json({'type':'disconnect'},context=context))
    await turns()
    task.cancel()
    await asyncio.gather(task,return_exceptions=True)
    context.write_lock.release()
    await turns()
    assert socket.sent == [] and not socket.aborted

@pytest.mark.asyncio
async def test_decode_loss_event_distinguishes_custody_from_refusal():
    frames = (AudioFrame(1, b'bad'), AudioFrame(2, b'ok'))
    packet = encode_media(MediaEnvelope(DOWNLINK, ID, 0, frames))
    for budget in (4096, 2048):
        c, _ = client()
        c._pcm_budget.set_limit(budget)
        await c._handle_control({'type': 'burst_started', 'burst_id': ID, 'burst_index': 0})
        context = c._attach_transport(Socket([packet]))
        c._ready.set()
        try:
            await c._receive_loop(context)
            events = []
            while not c._events.empty():
                events.append(await c.receive())
        finally:
            await c.stop()
        loss = events[0]
        assert isinstance(loss, ReceiveInterrupted)
        assert (loss.phase, loss.reason) == ('custody_lost', 'decode_failure')
        assert (loss.channel_incarnation_id, loss.first_sequence, loss.next_sequence) == (INC, 0, 1)
        assert loss.losses == (LossRange(0, 1),)
        if budget == 4096:
            assert len(events) == 1
            assert c._listen_cursor == (0, 2)
        else:
            _, prefix, refusal = events
            assert isinstance(prefix, ReceivedBurst)
            assert (prefix.first_sequence, prefix.next_sequence, prefix.decode_errors) == (0, 1, (0,))
            assert isinstance(refusal, ReceiveInterrupted)
            assert (refusal.phase, refusal.reason) == ('intake_refused', 'capacity_exhausted')
            assert (refusal.first_sequence, refusal.next_sequence) == (1, 2)
            assert c._listen_cursor == (0, 1)


@pytest.mark.asyncio
async def test_stop_with_full_queue_transfers_all_events_in_order():
    c, _ = client(event_queue_size=1)
    c._pcm_budget.set_limit(2560)
    previous_id = '00000000-0000-0000-0000-000000000001'
    previous = dict(burst_id=previous_id, burst_index=0)
    frames = (AudioFrame(1, b'bad'), AudioFrame(2, b'ok'))
    socket = Socket([
        json.dumps(dict(type='burst_started', **previous)),
        json.dumps(dict(type='burst_sealed', **previous, final_next_sequence=0,
                        resolved_next_sequence=0, result='complete')),
        json.dumps(dict(type='burst_started', burst_id=ID, burst_index=1)),
        encode_media(MediaEnvelope(DOWNLINK, ID, 0, frames)),
    ])
    context = c._attach_transport(socket)
    c._ready.set()
    await c._receive_loop(context)
    assert c._events.full()
    await c.stop()

    events = c.take_pending_events()
    assert [(e.burst_id, e.reason, e.first_sequence, e.next_sequence) for e in events] == [
        (previous_id, 'complete', 0, 0),
        (ID, 'decode_failure', 0, 1),
        (ID, 'capacity_exhausted', 0, 1),
        (ID, 'capacity_exhausted', 1, 2),
        (ID, 'client_stopped', 1, 1),
    ]
    previous_burst, loss, prefix, refusal, closing = events
    assert previous_burst.closes_burst and closing.closes_burst
    assert loss.phase == 'custody_lost' and refusal.phase == 'intake_refused'
    assert not prefix.closes_burst and prefix.decode_errors == (0,)
    assert prefix.audio.byte_length == 640 and closing.audio.byte_length == 0
    assert c.take_pending_events() == ()


@pytest.mark.asyncio
async def test_timeout_ignores_late_terminal_before_waiter_resumes():
    c,clock = client()
    o = outgoing(c,1)
    o.buffer.append(0,b'a',10000)
    o.producer_done = True
    o.buffer.freeze()
    o.finalization_deadline = 20000
    clock.now = 20001
    await c._handle_control(terminal(o,1))
    assert o.terminal is None
    assert (await c._finish_outgoing(o)).status == 'unconfirmed'


@pytest.mark.asyncio
async def test_repeated_grant_updates_lease_but_keeps_frozen_mapping():
    c,_ = client()
    o = outgoing(c)
    o.buffer.append(0,b'a',10000)
    c._accept_grant(o,grant(lease_expires_at_ms=14000))
    assert o.lease_expires_at_ms == 14000
    with pytest.raises(ValueError):
        c._accept_grant(o,grant(clock_offset_ms=100))
    assert o.buffer.retained[0].source_timestamp_ms == 10000


@pytest.mark.asyncio
async def test_encoder_failure_and_short_source_cannot_report_success():
    c,clock = client()
    o = outgoing(c,3)
    class FailingEncoder:
        def encode(self, frame):
            raise RuntimeError('test')
    await c._produce_audio(PcmAudio(bytes(1920)),o,FailingEncoder())
    await c._handle_control(terminal(o,0))
    result = await c._finish_outgoing(o)
    assert result.status == 'interrupted' and result.produced_frames == 0


@pytest.mark.asyncio
async def test_snapshot_without_owned_floor_stops_production_preserves_tail():
    c,_ = client()
    socket,context = connected(c)
    await c._accept_snapshot(context,snapshot(),False)
    o = outgoing(c)
    o.buffer.append(0,b'a',10000)
    c._detach_transport(context)
    newer = c._attach_transport(Socket())
    await c._accept_snapshot(newer,snapshot(generation=2),True)
    assert o.phase == 'finalizing' and o.buffer.next_sequence == 1
    assert o.buffer.final_next_sequence is None


@pytest.mark.asyncio
async def test_incarnation_preserves_queue_order_and_fences_sender():
    c,_ = client()
    _,context = connected(c)
    await c._accept_snapshot(context,snapshot(),False)
    o = outgoing(c)
    c._assembler.start(ID,0,incarnation=INC)
    c._assembler.media(ID,0,frames(2))
    resumed = c._attach_transport(Socket())
    assert not await c._accept_snapshot(resumed,snapshot(generation=2,channel_incarnation_id=ID),True)
    assert not o.active
    fresh = c._attach_transport(Socket())
    await c._accept_snapshot(fresh,snapshot(channel_incarnation_id=ID),False)
    await c._handle_control({'type':'burst_started','burst_id':ID,'burst_index':0})
    c._assembler.media(ID,0,frames(1))
    await c._handle_control({'type':'burst_sealed','burst_id':ID,'burst_index':0,
                            'final_next_sequence':1,'resolved_next_sequence':1,'result':'complete'})
    old,new = await c.receive(),await c.receive()
    assert [old.channel_incarnation_id,new.channel_incarnation_id] == [INC,ID]
    assert old.audio.byte_length == 1280 and old.incomplete


@pytest.mark.asyncio
async def test_unknown_total_close_and_gap_reasons_preserve_local_loss():
    c,_ = client()
    await c._handle_control({'type':'burst_started','burst_id':ID,'burst_index':0})
    for reason,first,count in [('expired',0,1),('not_received',1,2)]:
        await c._handle_control({'type':'burst_gaps','burst_id':ID,'burst_index':0,'reason':reason,
                                'ranges':[{'first_sequence':first,'count':count}]})
    await c._handle_control({'type':'burst_sealed','burst_id':ID,'burst_index':0,
                            'final_next_sequence':None,'resolved_next_sequence':3,'result':'end_missing'})
    event = await c.receive()
    assert event.final_next_sequence is None and event.next_sequence == 3 and event.incomplete
    assert [(r.first_sequence,r.count) for r in event.losses] == [(0,1),(1,2)]


@pytest.mark.asyncio
async def test_active_write_cancellation_fences_old_transport():
    c,_ = client()
    socket,context = connected(c)
    gate = asyncio.Event()
    socket.on_send = lambda _: gate.wait()
    task = asyncio.create_task(c._write_json({'type':'disconnect'},context=context))
    await turns()
    task.cancel()
    await asyncio.gather(task,return_exceptions=True)
    newer,current = connected(c)
    gate.set()
    await turns()
    assert socket.aborted and c._transport is current and not newer.aborted


@pytest.mark.asyncio
async def test_connection_requests_v5_without_fallback_or_library_heartbeat():
    c,clock = client()
    seen = []
    class Connection:
        async def __aenter__(self):
            socket = Socket()
            socket.subprotocol = 'zenptt.v4'
            return socket
        async def __aexit__(self,*args):
            c._stopping.set()
    def connector(url,**options):
        seen.append(options)
        return Connection()
    c._connector = connector
    await c._connection_loop()
    assert seen[0]['subprotocols'] == ['zenptt.v5'] and seen[0]['ping_interval'] is None
    assert not c._ready.is_set() and c._resume_token is None
    assert c._terminal_reason == 'subprotocol_mismatch'
    await c.stop()

    c, clock = client()
    attempted_at = []

    def rejected_connector(*_args, **_options):
        attempted_at.append(clock.now)
        raise OSError('immediate dial failure')

    c._connector = rejected_connector
    start = clock.now
    c._connection_task = asyncio.create_task(c._connection_loop())
    try:
        await turns()
        assert attempted_at == [start, start]
        for elapsed in (250, 750, 1750, 3750, 8750, 13750):
            await clock.advance(start + elapsed - 1)
            assert attempted_at[-1] < start + elapsed
            await clock.advance(start + elapsed)
            assert attempted_at[-1] == start + elapsed
    finally:
        await c.stop()
    await clock.advance(start + 18750)
    assert attempted_at[-1] == start + 13750

@pytest.mark.asyncio
async def test_snapshot_wait_is_bounded_by_injected_clock():
    c,clock = client()
    socket = Socket()
    forever = asyncio.Event()
    socket.recv = forever.wait
    context = c._attach_transport(socket)
    task = asyncio.create_task(c._handshake(context))
    await turns()
    await clock.advance(15000)
    assert not task.done()
    await clock.advance(15001)
    assert task.done() and not await task and socket.aborted


@pytest.mark.asyncio
@pytest.mark.parametrize('at_ms,live', [(14999,True),(15000,True),(15001,False)])
async def test_expiry_at_public_send_after_lock_wait(at_ms,live):
    c,clock = client()
    socket,context = connected(c)
    o = outgoing(c,1)
    frame = o.buffer.append(0,b'a',10000)
    packets = ((0,frame),)
    raw = encode_media(MediaEnvelope(1,ID,0,(frame,)))
    entered,release = asyncio.Event(),asyncio.Event()
    class Lock:
        async def __aenter__(self):
            entered.set()
            await release.wait()
        async def __aexit__(self,*_):
            return False
    context.write_lock = Lock()
    task = asyncio.create_task(c._write(context,raw,audio=(o,packets)))
    try:
        await entered.wait()
        clock.now = at_ms
        release.set()
        assert await task is live
        assert socket.sent == ([raw] if live else [])
        assert frame.source_timestamp_ms == 10000 and o.buffer.next_sequence == 1
        assert o.buffer.pending_skip == (0 if live else 1)
    finally:
        release.set()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_recovery_enters_new_transport_before_old_public_close_completes():
    c,_ = client()
    second_entered,close_started,close_release,close_finished = (
        asyncio.Event(),asyncio.Event(),asyncio.Event(),asyncio.Event())
    peers = []
    class Peer(Socket):
        def __init__(self):
            super().__init__()
            self.queue = asyncio.Queue()
        async def recv(self):
            return await self.queue.get()
        def __aiter__(self):
            return self
        async def __anext__(self):
            return await self.recv()
        async def send(self,raw):
            await super().send(raw)
            command = json.loads(raw)
            if command['type'] in {'join','resume'}:
                self.queue.put_nowait(json.dumps(snapshot(generation=command.get('generation',1))))
        async def close(self,code=1000):
            self.close_codes.append(code)
            if self is peers[0]:
                close_started.set()
                await close_release.wait()
                close_finished.set()
    class Connection:
        async def __aenter__(self):
            peer = Peer()
            peers.append(peer)
            if len(peers) == 2:
                second_entered.set()
            return peer
        async def __aexit__(self,*_):
            return False
    def connector(*_,**options):
        assert options['close_timeout'] == 0
        return Connection()
    c._connector = connector
    task = asyncio.create_task(c._connection_loop())
    try:
        await c._ready.wait()
        old = c._transport
        c._detach_transport(old)
        c._retire_transport(old)
        await second_entered.wait()
        await c._ready.wait()
        assert close_started.is_set() and not close_finished.is_set()
        assert peers[0].close_codes == [1001, 1001]
        assert c._transport.socket is peers[1] and c._generation == 2
        close_release.set()
        await old.close_task
        assert c._transport.socket is peers[1]
    finally:
        close_release.set()
        c._stopping.set()
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        await asyncio.gather(*c._close_tasks,return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('paused,code', [(True,1001),(False,1001),(True,1000)])
async def test_pinned_public_close_retires_repeated_transports_and_stop(paused,code):
    from websockets.asyncio.client import ClientConnection
    from websockets.client import ClientProtocol
    from websockets.protocol import OPEN
    from websockets.uri import parse_uri

    c,_ = client()
    sockets = []
    class Transport(asyncio.Transport):
        def __init__(self, socket):
            self.socket = socket
            self.aborted = False
        def write(self,raw):
            pass
        def is_closing(self):
            return self.aborted
        def abort(self):
            if not self.aborted:
                self.aborted = True
                asyncio.get_running_loop().call_soon(self.socket.connection_lost,None)
        def close(self):
            self.abort()
        def can_write_eof(self):
            return False
        def pause_reading(self):
            pass
        def resume_reading(self):
            pass
        def set_write_buffer_limits(self,*args):
            pass

    try:
        for _ in range(3):
            socket = ClientConnection(ClientProtocol(parse_uri('ws://controlled.invalid'),state=OPEN),
                                      close_timeout=0,ping_interval=None)
            transport = Transport(socket)
            socket.connection_made(transport)
            if paused:
                socket.pause_writing()
            context = c._attach_transport(socket)
            c._detach_transport(context)
            c._retire_transport(context,code=code)
            sockets.append((socket,transport,context))
        # Watchdog only: no elapsed-time verdict. Completion must come from the
        # real public close calling transport.abort, never a test release signal.
        await asyncio.wait_for(c.stop(),1)
        assert not c._close_tasks
        for socket,transport,context in sockets:
            assert transport.aborted and socket.connection_lost_waiter.done()
            assert context.close_task.done() and not context.close_task.cancelled()
            assert socket.protocol.close_sent.code == code
            assert not socket.drain_waiters
    finally:
        for _,transport,_ in sockets:
            transport.abort()
        await asyncio.gather(*(ctx.close_task for _,_,ctx in sockets),return_exceptions=True)


@pytest.mark.asyncio
async def test_pending_request_reuses_numeric_identity_after_lost_reply():
    c,clock = client()
    socket,context = connected(c)
    from zenptt_headless.client import _Outgoing
    o = _Outgoing(c._new_request(),0,1)
    c._outgoing = o
    task = asyncio.create_task(c._request_floor(o))
    await turns()
    c._detach_transport(context)
    newer,current = connected(c)
    async def peer(value):
        message = json.loads(value)
        await c._handle_control(grant(message['request_seq']),context=current)
    newer.on_send = peer
    o.changed.set()
    await turns()
    assert task.done()
    assert socket.controls()[0]['request_seq'] == newer.controls()[0]['request_seq'] == 1
    assert (await task)['burst_id'] == ID


@pytest.mark.asyncio
async def test_end_missing_unknown_terminal_and_no_automatic_regrant():
    c,_ = client()
    o = outgoing(c,1)
    o.buffer.append(0,b'a',10000)
    o.buffer.freeze()
    o.producer_done = True
    await c._handle_control(terminal(o,None,'end_missing',resolved_next_sequence=1))
    result = await c._finish_outgoing(o)
    assert result.status == 'interrupted' and result.final_next_sequence is None
    assert result.produced_frames == 1 and result.source_result == 'end_missing'
    assert o.request_seq == 1


@pytest.mark.asyncio
async def test_new_burst_mapping_does_not_relabel_old_frames():
    c,_ = client()
    o = outgoing(c,1)
    o.buffer.offset_ms = -200
    o.buffer.append(0,b'a',1040)
    original = o.buffer.retained[0]
    c._outgoing = None
    from zenptt_headless.client import _Outgoing
    new = _Outgoing(c._new_request(),0,1)
    c._outgoing = new
    c._accept_grant(new,grant(new.request_seq,clock_offset_ms=100))
    new.buffer.append(0,b'b',1140)
    assert new.buffer.retained[0].source_timestamp_ms == 1240
    assert original.source_timestamp_ms == o.buffer.retained[0].source_timestamp_ms == 840


@pytest.mark.asyncio
async def test_encoder_creation_failure_never_requests_floor():
    c,_ = client()
    socket,_ = connected(c)
    def broken():
        raise RuntimeError('encoder')
    c._encoder_factory = broken
    result = await c.send_audio(PcmAudio(bytes(640)))
    assert result.status == 'rejected' and socket.sent == []


@pytest.mark.asyncio
async def test_progressive_producer_includes_codec_work_and_rebases_after_late_wake():
    c, clock = client()
    costs = (3, 3, 3, 1, 3, 3, 3, 3)
    o = outgoing(c, len(costs))

    class TimedEncoder(Encoder):
        def encode(self, frame):
            clock.now += costs[o.buffer.next_sequence]
            return super().encode(frame)

    # Recover a small oversleep, abandon a missed slot, and test both sides of half a frame.
    delays = iter((2, 0, 35, 9, 0, 10, 0))
    async def wake(deadline):
        clock.now = deadline + next(delays)

    c._sleep_until = wake
    await c._produce_audio(PcmAudio(bytes(640 * len(costs))), o, TimedEncoder())
    assert list(o.buffer.ready_at.values()) == [10003, 10025, 10043, 10098, 10127, 10138, 10168, 10188]
    assert o.buffer.final_next_sequence == len(costs)


@pytest.mark.asyncio
async def test_floor_ending_while_prepared_frame_waits_for_release():
    c, clock = client()
    o = outgoing(c, 2)

    class FirstEncodeTakesTime(Encoder):
        def encode(self, frame):
            if o.buffer.next_sequence == 0:
                clock.now += 5
            return super().encode(frame)

    producer = asyncio.create_task(c._produce_audio(PcmAudio(bytes(640 * 2)), o, FirstEncodeTakesTime()))
    try:
        await turns()
        await clock.advance(10020)
        assert [deadline for deadline, _ in clock.waiters] == [10025]
        await c._handle_control(terminal(o, 1))
        await clock.advance(10025)
        await asyncio.wait_for(producer, 1)
        assert o.buffer.final_next_sequence == 1
    finally:
        producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)


@pytest.mark.asyncio
async def test_full_duration_progressive_producer_uses_actual_count():
    c,clock = client()
    o = outgoing(c,3000)
    async def advance(deadline):
        # Alternate punctual wakes with two milliseconds of scheduler jitter.
        clock.now = deadline + (o.buffer.next_sequence % 2) * 2
        # Model authoritative lease ACK, without inventing it from outbound bytes.
        await c._handle_control({'type':'uplink_ack','burst_id':ID,
                                'next_sequence':o.buffer.next_sequence,
                                'lease_expires_at_ms':min(deadline+3000,70000)})
    c._sleep_until = advance
    await c._produce_audio(PcmAudio(bytes(640*3000)),o,Encoder())
    assert o.buffer.final_next_sequence == o.buffer.next_sequence == 3000
    assert o.stop_reason is None and clock.now == 69982

@pytest.mark.asyncio
async def test_payload_mismatch_requires_manual_reconnect_but_keeps_downlink():
    c,_ = client()
    _,context = connected(c)
    o = outgoing(c)
    c._assembler.start(ID,0,incarnation=INC)
    c._assembler.media(ID,0,frames(1))
    await c._handle_control({'type':'audio_rejected','burst_id':ID,'first_sequence':0,
                            'next_sequence':1,'reason':'payload_mismatch'},context=context)
    assert not o.active and c._terminal_reason == 'payload_mismatch'
    assert (await c.receive()).audio.byte_length == 640
    c._outgoing = None
    assert (await c.send_audio(PcmAudio(bytes(640)))).reason == 'payload_mismatch'


@pytest.mark.asyncio
async def test_clock_failure_in_heartbeat_aborts_instead_of_leaving_an_unmonitored_receiver():
    c,clock = client()
    socket,context = connected(c)
    o = outgoing(c)
    task = asyncio.create_task(c._ping_loop(context))
    await turns()
    clock.now = 9999
    context.changed.set()
    await turns()
    assert task.done() and socket.aborted and o.stop_reason == 'clock_discontinuity'
    await task


@pytest.mark.asyncio
async def test_forgotten_request_denial_never_becomes_a_new_grant():
    c, _ = client()
    socket, context = connected(c)
    async def peer(raw):
        message = json.loads(raw)
        assert message['type'] == 'ptt_request'
        await c._handle_control(dict(type='ptt_denied', request_seq=message['request_seq'],
                                    reason='result_unavailable'), context=context)
    socket.on_send = peer
    task = asyncio.create_task(c.send_audio(PcmAudio(b'\x01\x00' * 320)))
    await turns()
    if not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        pytest.fail(str((socket.controls(), c._outgoing)))
    result = await task
    assert result.status == 'denied' and result.reason == 'result_unavailable'
    assert result.produced_frames == 0 and result.final_next_sequence is None
    assert [m['request_seq'] for m in socket.controls()] == [1]
    assert not any(isinstance(m, bytes) for m in socket.sent)
    assert c.session_epoch == 0 and c._request_seq == 1


@pytest.mark.asyncio
async def test_unknown_association_preserves_prior_ack_without_fabricating_terminal():
    c, clock = client()
    socket, context = connected(c)
    o = outgoing(c, 1)
    o.buffer.append(0, b'a', 10000)
    o.buffer.freeze()
    o.producer_done = True
    await c._handle_control(dict(type='uplink_ack', burst_id=ID, next_sequence=1,
                                lease_expires_at_ms=13000), context=context)
    await c._handle_control(dict(type='audio_rejected', burst_id=ID, first_sequence=0,
                                next_sequence=1, reason='unknown_burst'), context=context)
    assert o.buffer.ack_next == 1 and o.buffer.next_sequence == 1
    assert o.buffer.final_next_sequence == 1 and o.terminal is None
    o.finalization_deadline = 10000
    task = asyncio.create_task(c._finish_outgoing(o))
    try:
        await turns()
        assert not task.done()
        await clock.advance(10020)
        assert task.done()
        result = await task
        assert result.status == 'unconfirmed' and result.reason == 'result_timeout'
        assert result.produced_frames == 1 and result.final_next_sequence is None
        assert result.source_result is None
        assert not any(m['type'] == 'ptt_request' for m in socket.controls())
        assert c._request_seq == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_single_participant_snapshot_can_request_without_bot_presence():
    c, clock = client()
    socket, context = connected(c)
    assert await c._accept_snapshot(context, snapshot(participant_count=1), False)
    async def peer(raw):
        if not isinstance(raw, str):
            return
        message = json.loads(raw)
        if message['type'] == 'ptt_request':
            await c._handle_control(grant(message['request_seq']), context=context)
        elif message['type'] == 'burst_end':
            await c._handle_control({'type': 'uplink_ack', 'burst_id': ID,
                'next_sequence': 1, 'lease_expires_at_ms': None}, context=context)
            await c._handle_control(terminal(c._outgoing, 1), context=context)
    socket.on_send = peer
    task = asyncio.create_task(c.send_audio(PcmAudio(b'\x01\x00' * 320)))
    try:
        await turns()
        for now in (10020, 10040, 10060):
            await clock.advance(now)
        assert task.done()
        result = await task
        assert result.status == 'sent' and result.produced_frames == 1
        assert c._snapshot['participant_count'] == 1
        assert [m['request_seq'] for m in socket.controls() if m['type'] == 'ptt_request'] == [1]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
