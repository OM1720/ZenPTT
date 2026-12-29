"""Qualified Linux public-send, queue, registration and custody observations.

Local checks exercise capacity
recovery and registration with the same independent wire, server and PCM readers.
"""
import argparse
import asyncio
import base64
import gc
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid
import runpy
import zipfile

spec = importlib.util.spec_from_file_location('boundary_live', Path(__file__).with_name('test-headless-live.py'))
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)


class CapturedSocket:
    def __init__(self, socket, capture):
        self.socket, self.capture = socket, capture
        self.capture_peer = capture.peer()
        self.subprotocol = socket.subprotocol

    async def send(self, raw):
        self.capture.record(self.capture_peer, 'send', raw)
        await self.socket.send(raw)

    async def recv(self):
        raw = await self.socket.recv()
        self.capture.record(self.capture_peer, 'receive', raw)
        return raw

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return await self.recv()
        except live.ConnectionClosedOK:
            raise StopAsyncIteration from None

    async def close(self, **kwargs):
        await self.socket.close(**kwargs)


class CapturedConnection:
    def __init__(self, url, **kwargs):
        self.url = url
        self.manager = live.websocket_connect(url, **kwargs)

    async def __aenter__(self):
        socket = await self.manager.__aenter__()
        try:
            live.check_peer_connection(socket, self.url)
            return CapturedSocket(socket, live.WIRE_CAPTURE)
        except BaseException:
            await self.manager.__aexit__(*sys.exc_info())
            raise

    async def __aexit__(self, *args):
        return await self.manager.__aexit__(*args)


async def wait_until(predicate, seconds=10):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.02)


def frames(rows, peer, direction, media_type, burst):
    result = []
    for row in rows:
        if row['peer'] != peer or row['direction'] != direction or not row['binary']:
            continue
        raw = base64.b64decode(row['raw'], validate=True)
        if raw[:2] != bytes((5, media_type)):
            raise ValueError('Unexpected wire envelope type')
        actual, first, packets = live.decode_downlink(raw[:1] + b'\x02' + raw[2:])
        if actual != burst:
            continue
        offset = live.HEADER.size
        for index, payload in enumerate(packets):
            stamp, size = live.ENTRY.unpack_from(raw, offset)
            result.append((first + index, stamp, payload, row.get('observed_boottime_ms')))
            offset += live.ENTRY.size + size
    return result


def observed_lifetime(rows, peer):
    controls = (json.loads(r['raw']) for r in rows
                if r['peer'] == peer and not r['binary'] and r['direction'] == 'receive')
    lifetimes = {m['audio_policy']['audio_lifetime_ms'] for m in controls if m['type'] == 'snapshot'}
    assert len(lifetimes) == 1, 'Missing or inconsistent lifetime in the observed session'
    return lifetimes.pop()


def assess_queue_wire(rows, result):
    burst = result['burst_id']
    source = frames(rows, result['sender'], 'send', 1, burst)
    healthy = frames(rows, result['healthy'], 'receive', 2, burst)
    slow = frames(rows, result['slow'], 'receive', 2, burst)
    assert [f[0] for f in source] == [0, 1, 2]
    assert [f[:3] for f in healthy] == [f[:3] for f in source]
    assert [f[:3] for f in slow] == [f[:3] for f in source[1:]], 'Expired prefix leaked or live suffix changed'
    lifetime = observed_lifetime(rows, result['sender'])
    assert all(at - stamp <= lifetime for _, stamp, _, at in healthy)
    controls = [(row['ordinal'], json.loads(row['raw'])) for row in rows
                if row['peer'] == result['slow'] and row['direction'] == 'receive' and not row['binary']]
    gaps = [(n, v) for n, v in controls if v.get('type') == 'burst_gaps' and v.get('burst_id') == burst]
    assert len(gaps) == 1 and gaps[0][1]['reason'] == 'expired'
    assert gaps[0][1]['ranges'] == [dict(first_sequence=0, count=1)]
    seals = [(n, v) for n, v in controls if v.get('type') == 'burst_sealed' and v.get('burst_id') == burst]
    media_ordinals = [row['ordinal'] for row in rows if row['peer'] == result['slow']
                      and row['direction'] == 'receive' and row['binary']]
    assert len(seals) == 1 and media_ordinals
    assert gaps[0][0] < min(media_ordinals) <= max(media_ordinals) < seals[0][0]
    assert seals[0][1]['final_next_sequence'] == 3 and seals[0][1]['result'] == 'complete'
    assert result['source_receipt']['result'] == 'complete'
    assert result['source_receipt']['final_next_sequence'] == 3
    assert any(not r['binary'] and r['peer'] == result['sender'] and r['direction'] == 'receive'
               and json.loads(r['raw']) == result['source_receipt'] for r in rows)
    return dict(source_frames=3, healthy_frames=3, expired_prefix=1, live_suffix=2)


def assess_server_queue(rows, wire_rows, result):
    assert rows and [r['ordinal'] for r in rows] == list(range(1, len(rows) + 1))
    rows = [r for r in rows if r.get('channel', 'V5QUEUE') == 'V5QUEUE']
    assert all(0 <= r['queue_bytes'] <= r['queue_limit'] == 16384 for r in rows)
    entered = [r for r in rows if r['action'] == 'hold_enter']
    exited = [r for r in rows if r['action'] == 'hold_exit']
    assert len(entered) == len(exited) == 1 and entered[0]['session'] == exited[0]['session']
    lifetime = observed_lifetime(wire_rows, result['sender'])
    first = frames(wire_rows, result['sender'], 'send', 1, result['burst_id'])[0]
    assert exited[0]['at_ms'] >= entered[0]['deadline_ms'] > first[1] + lifetime
    calls = [r for r in rows if r['action'] == 'invoke' and r.get('binary')]
    assert calls
    for row in calls:
        raw = base64.b64decode(row['raw'], validate=True)
        burst, _, packets = live.decode_downlink(raw)
        assert burst == result['burst_id']
        offset = live.HEADER.size
        for packet in packets:
            stamp, size = live.ENTRY.unpack_from(raw, offset)
            assert row['at_ms'] - stamp <= lifetime, 'Expired server public media send'
            offset += live.ENTRY.size + size
    healthy = frames(wire_rows, result['healthy'], 'receive', 2, result['burst_id'])
    assert healthy[0][3] < exited[0]['at_ms'], 'Healthy listener waited for blocked writer'
    assert not any(r['action'] == 'close' and r['session'] == entered[0]['session']
                   and r['at_ms'] <= exited[0]['at_ms'] for r in rows)
    healthy_sessions = {r['session'] for r in calls if r['session'] != entered[0]['session']}
    assert len(healthy_sessions) == 1
    for peer, session in ((result['slow'], entered[0]['session']), (result['healthy'], healthy_sessions.pop())):
        for arrival in wire_rows:
            if arrival['peer'] == peer and arrival['direction'] == 'receive' and arrival['binary']:
                matching = [r for r in calls if r['session'] == session and r['raw'] == arrival['raw']]
                assert len(matching) == 1 and matching[0]['at_ms'] <= arrival['observed_boottime_ms']
    return dict(public_calls=len(calls), queue_peak=max(r['queue_bytes'] for r in rows), held_ms=exited[0]['at_ms']-entered[0]['at_ms'])


async def capacity_and_resume(config, directory):
    from zenptt_headless import ClientConfig, HeadlessClient, ReceivedBurst, ReceiveInterrupted
    client = HeadlessClient(ClientConfig(live.WS_URL, channel='V5CAPACITY', debug_trace=config), connector=CapturedConnection)
    client._pcm_budget.set_limit(24000)
    try:
        await client.start()
        async with live.connect(live.WS_URL, subprotocols=['zenptt.v5'], max_size=4096) as sender:
            await sender.send('{"type":"join","channel":"V5CAPACITY"}')
            snapshot = await live.control_until(sender, {'snapshot'})
            await live.wait_for_participants(sender, snapshot, 2)
            first_receipt = await live.send_source(sender, live.Codec(), live.tone_pcm(12, varied=True))
            first = await asyncio.wait_for(client.receive(), 10)
            assert isinstance(first, ReceivedBurst) and first.complete_local_audio
            assert first.burst_id == first_receipt['burst_id']
            source = live.tone_pcm(24, varied=True)
            second_receipt = await live.send_source(sender, live.Codec(), source)
            prefix = await asyncio.wait_for(client.receive(), 10)
            refused = await asyncio.wait_for(client.receive(), 10)
            assert isinstance(prefix, ReceivedBurst) and prefix.burst_id == second_receipt['burst_id']
            assert isinstance(refused, ReceiveInterrupted) and refused.phase == 'intake_refused'
            assert prefix.first_sequence == 0 and 0 < prefix.next_sequence < 24
            assert client._capacity_blocked and client._transport is None
            before = client._generation
            client.consumed(first)
            del first
            gc.collect()
            await wait_until(lambda: client._ready.is_set() and client._generation > before)
            assert client._pcm_budget.used_bytes > 0 and prefix.audio.byte_length > 0
            assert client.session_epoch == 0 and client._assembler.intake_credit >= 0
            tail = await asyncio.wait_for(client.receive(), 10)
            assert isinstance(tail, ReceivedBurst) and tail.closes_burst
            assert tail.burst_id == prefix.burst_id and tail.first_sequence == prefix.next_sequence
            assert tail.next_sequence == tail.final_next_sequence == 24
            assert not tail.losses and not tail.decode_errors and tail.source_result == 'complete'
            pcm = b''.join(prefix.audio.iter_chunks()) + b''.join(tail.audio.iter_chunks())
            assert len(pcm) == 24 * 640
            client.consumed(prefix)
            client.consumed(tail)
            (directory / 'capacity-source.pcm').write_bytes(source)
            (directory / 'capacity-consumed.pcm').write_bytes(pcm)
            await client.stop()
            await client.close_debug_trace()
            return dict(burst_id=prefix.burst_id, sender=sender.capture_peer, frames=24,
                        prefix_end=prefix.next_sequence, generation=client._generation,
                        trace_status=client._debug_trace.status(), pcm_sha256=hashlib.sha256(pcm).hexdigest())
    finally:
        await client.stop()
        await client.close_debug_trace()


def assess_registration_wire(rows, result):
    burst = result['burst_id']
    source = frames(rows, result['sender'], 'send', 1, burst)
    initial = frames(rows, result['listener'], 'receive', 2, burst)
    replay = frames(rows, result['resumed_listener'], 'receive', 2, burst)
    assert [f[0] for f in source] == [0, 1, 2]
    assert [f[:3] for f in initial] == [f[:3] for f in source], 'Repeated listen duplicated or lost audio'
    assert [f[:3] for f in replay] == [f[:3] for f in source]

    def controls(peer, direction, kind):
        return [(r['ordinal'], json.loads(r['raw'])) for r in rows
                if r['peer'] == peer and r['direction'] == direction and not r['binary']
                and json.loads(r['raw']).get('type') == kind]

    listen = dict(type='listen', burst_index=result['grant']['burst_index'], next_sequence=0)
    before = controls(result['listener'], 'send', 'listen')
    assert [v for _, v in before] == [listen, listen, dict(listen, next_sequence=1)]
    media = [r['ordinal'] for r in rows if r['peer'] == result['listener']
             and r['direction'] == 'receive' and r['binary']]
    assert before[0][0] < min(media) <= max(media) < before[1][0]
    pongs = controls(result['listener'], 'receive', 'pong')
    repeat_pong = [n for n, v in pongs if v['id'] == 10]
    assert len(repeat_pong) == 1 and before[1][0] < repeat_pong[0] < before[2][0]

    after = controls(result['resumed_listener'], 'send', 'listen')
    assert [v for _, v in after] == [listen, dict(listen, next_sequence=4), listen]
    resets = controls(result['resumed_listener'], 'receive', 'listen_reset')
    assert len(resets) == 1 and resets[0][1] == result['reset'] == dict(
        type='listen_reset', burst_index=listen['burst_index'], next_sequence=0, reason='invalid_cursor')
    assert after[0][0] < after[1][0] < resets[0][0] < after[2][0]
    ordered = []
    for row in rows:
        if row['peer'] != result['resumed_listener'] or row['direction'] != 'receive':
            continue
        if row['binary']:
            ordered.append((row['ordinal'], 'media'))
        else:
            value = json.loads(row['raw'])
            if value['type'] in {'burst_started', 'burst_sealed', 'burst_gaps', 'listen_reset'}:
                if value['type'] != 'listen_reset':
                    assert value['burst_id'] == burst
                ordered.append((row['ordinal'], value['type']))
    kinds = [kind for _, kind in ordered]
    assert kinds[:3] == ['burst_started', 'listen_reset', 'burst_started']
    assert kinds[-1] == 'burst_sealed' and kinds[3:-1] and set(kinds[3:-1]) == {'media'}
    assert after[0][0] < ordered[0][0] < resets[0][0]
    assert after[2][0] < ordered[2][0]
    return dict(initial_frames=3, replay_frames=3, active_reset=True)


def assess_server_registration(rows, wire_rows, result):
    enter = [r for r in rows if r['action'] == 'registration_hold_enter']
    leave = [r for r in rows if r['action'] == 'registration_hold_exit']
    assert len(enter) == len(leave) == 1
    first, last = enter[0], leave[0]
    assert first['session'] == last['session'] and first['channel'] == last['channel'] == 'V5REG'
    assert first['registration'] == [result['grant']['burst_index'], 0] and last['registration'] is None
    assert last['revision'] == first['revision'] + 1 and first['queue_bytes'] > 0
    invalid = [r for r in wire_rows if r['peer'] == result['resumed_listener']
               and r['direction'] == 'send' and not r['binary']
               and json.loads(r['raw']) == dict(type='listen', burst_index=result['grant']['burst_index'], next_sequence=4)]
    reset = [r for r in wire_rows if r['peer'] == result['resumed_listener']
             and r['direction'] == 'receive' and not r['binary'] and json.loads(r['raw']) == result['reset']]
    assert len(invalid) == len(reset) == 1
    held = [r for r in wire_rows if r['peer'] == result['resumed_listener'] and r['direction'] == 'observer'
            and json.loads(r['raw']) == dict(type='writer_held', session=first['session'], ordinal=first['ordinal'])]
    sends = [r for r in rows if r['action'] == 'invoke' and r['session'] == first['session']
             and not r['binary'] and json.loads(r['raw']) == result['reset']]
    assert len(held) == len(sends) == 1
    assert held[0]['ordinal'] < invalid[0]['ordinal'] < reset[0]['ordinal']
    assert first['ordinal'] < last['ordinal'] < sends[0]['ordinal']
    assert not any(r['action'] == 'invoke' and r.get('binary') and r['session'] == first['session']
                   and r['ordinal'] < last['ordinal'] for r in rows)
    return dict(active_revision=first['revision'], reset_revision=last['revision'], held_queue_bytes=first['queue_bytes'])


async def registration(directory):
    sender = await live.connect(live.WS_URL, subprotocols=['zenptt.v5'], max_size=4096)
    replacement = None
    try:
        await sender.send('{"type":"join","channel":"V5REG"}')
        source_snapshot = await live.control_until(sender, {'snapshot'})
        async with CapturedConnection(live.WS_URL, subprotocols=['zenptt.v5'], max_size=4096,
                                      ping_interval=None, compression=None) as listener:
            await listener.send('{"type":"join","channel":"V5REG"}')
            snapshot = await live.control_until(listener, {'snapshot'})
            listen = dict(type='listen', burst_index=snapshot['eligible_from_index'], next_sequence=0)
            await listener.send(json.dumps(listen))
            await sender.request()
            grant = await live.control_until(sender, {'ptt_granted'})
            codec = live.Codec()
            pcm = live.tone_pcm(3)
            await sender.send(live.media(grant['burst_id'], 0,
                [(live.elapsed_ms() + grant['clock_offset_ms'], codec.encode(pcm[n*640:(n+1)*640])) for n in range(3)]))
            ack = await live.control_until(sender, {'uplink_ack'})
            assert ack['next_sequence'] == 3
            # Drain original delivery before repeating registration; the next
            # pong fences everything queued by that repeat on the same writer.
            await listener.send(json.dumps(dict(type='ping', id=9, client_send_ms=live.elapsed_ms())))
            assert (await live.control_until(listener, {'pong'}))['id'] == 9
            await listener.send(json.dumps(listen))
            await listener.send(json.dumps(dict(type='ping', id=10, client_send_ms=live.elapsed_ms())))
            pong = await live.control_until(listener, {'pong'})
            assert pong['id'] == 10
            await listener.send(json.dumps(dict(listen, next_sequence=1)))
            await asyncio.wait_for(listener.socket.wait_closed(), 2)
            assert listener.socket.close_code == 1001
            listener.capture.record(listener.capture_peer, 'observer', json.dumps(dict(type='transport_closed', code=1001)))
            # Replace the source transport while its original floor is live.
            await sender.close(code=1001)
            replacement = await live.connect(live.WS_URL, subprotocols=['zenptt.v5'], max_size=4096)
            await replacement.send(json.dumps(dict(type='resume', resume_token=source_snapshot['resume_token'], generation=2)))
            resumed = await live.control_until(replacement, {'snapshot'})
            floor = resumed['floor']
            assert resumed['generation'] == 2 and floor['owned']
            assert floor['burst_id'] == grant['burst_id']
            assert floor['granted_at_ms'] == grant['granted_at_ms']
            assert floor['lease_expires_at_ms'] == ack['lease_expires_at_ms']
            assert floor['burst_deadline_ms'] == grant['burst_deadline_ms']
            async with CapturedConnection(live.WS_URL, subprotocols=['zenptt.v5'], max_size=4096,
                                          ping_interval=None, compression=None) as resumed_listener:
                await resumed_listener.send(json.dumps(dict(type='resume', resume_token=snapshot['resume_token'], generation=2)))
                after = await live.control_until(resumed_listener, {'snapshot'})
                assert after['member_id'] == snapshot['member_id'] and after['generation'] == 2
                await resumed_listener.send(json.dumps(listen))
                def held():
                    raw = (directory / 'server/server.jsonl').read_bytes()
                    rows = [json.loads(line) for line in raw.split(b'\n')[:-1]]
                    for row in rows:
                        if row['action'] == 'registration_hold_enter':
                            resumed_listener.capture.record(resumed_listener.capture_peer, 'observer', json.dumps(
                                dict(type='writer_held', session=row['session'], ordinal=row['ordinal'])))
                            return True
                    return False
                await wait_until(held, seconds=2)
                # Retained P is 3. This invalid cursor resets to the same burst,
                # ending an active registration while its start is in flight.
                await resumed_listener.send(json.dumps(dict(listen, next_sequence=4)))
                reset = await live.control_until(resumed_listener, {'listen_reset'})
                assert reset == dict(type='listen_reset', burst_index=listen['burst_index'],
                                     next_sequence=0, reason='invalid_cursor')
                await resumed_listener.send(json.dumps(dict(type='listen', burst_index=reset['burst_index'],
                                                            next_sequence=reset['next_sequence'])))
                await replacement.send(json.dumps(dict(type='burst_end', burst_id=grant['burst_id'], final_next_sequence=3)))
                ended = await live.control_until(replacement, {'ptt_ended'})
                while ended['state'] != 'sealed':
                    ended = await live.control_until(replacement, {'ptt_ended'})
                await live.control_until(resumed_listener, {'burst_sealed'})
                assert ended['result'] == 'complete'
                return dict(burst_id=grant['burst_id'], sender=sender.capture_peer,
                    listener=listener.capture_peer, resumed_listener=resumed_listener.capture_peer,
                    close_code=listener.socket.close_code, resumed_sender=replacement.capture_peer,
                    floor=floor, grant=grant, ack=ack,
                    reset=reset, source_receipt=ended)
    finally:
        await sender.close()
        if replacement is not None:
            await replacement.close()


def boundary_trace(trace_directory, result, identity):
    status = result['trace_status']
    path = trace_directory / status['segment_id'] / 'events.jsonl'
    data = live.check_debug_trace(path.read_bytes(), status, identity)
    live.check_debug_custody(data)
    return data


def assess_sender_expiry(trace_directory, rows, expiry, identity):
    assert expiry['held'] is True and expiry['requested_frames'] == 12
    assert expiry['produced_frames'] == 12 and expiry['status'] == 'interrupted'
    assert expiry['source_result'] == 'partial' and expiry['final_next_sequence'] == 12
    assert not any(r['binary'] and r['direction'] == 'send' and
                   str(uuid.UUID(bytes=base64.b64decode(r['raw'])[2:18])) == expiry['burst_id'] for r in rows)
    controls = [json.loads(r['raw']) for r in rows if not r['binary']]
    skips = [v for v in controls if v.get('type') == 'uplink_skip' and v.get('burst_id') == expiry['burst_id']]
    assert skips and skips[-1]['next_sequence'] == 12
    data = boundary_trace(trace_directory, expiry, identity)
    alias = live.debug_alias(identity['run_id'], 'burst', expiry['burst_id'])
    own = [r for r in data if r['values'].get('burst') == alias]
    produced = [r['values'] for r in own if r['event'] == 'producer' and r['values'].get('action') == 'enqueued']
    assert [v['sequence'] for v in produced] == list(range(12))
    frozen = [r['values'] for r in own if r['event'] == 'clock_sample' and r['values'].get('action') == 'frozen']
    assert frozen and all(v['source_timestamp_ms'] == v['ready_ms'] + frozen[0]['offset_ms'] for v in produced)
    expired = [r for r in own if r['event'] == 'recovery' and r['values'].get('action') == 'expired']
    assert {n for r in expired for n in range(r['values']['first_sequence'], r['values']['next_sequence'])} == set(range(12))
    peer, = {r['peer'] for r in rows if not r['binary'] and r['direction'] == 'send'
             and json.loads(r['raw']) in skips}
    lifetime = observed_lifetime(rows, peer)
    assert all(r['at_ms'] - produced[r['values']['first_sequence']]['ready_ms'] > lifetime for r in expired)
    assert not any(r['event'] == 'send' and r['values'].get('category') == 'media' for r in own)


def assess_boundary_originals(directory, trace_directory, rows, result, identity, *,
                              timing_only=False, functional_only=False, package_version=None):
    """Replay collected originals without starting a codec, transport or clock."""
    assert result['execution_complete'] is True
    assert all(result[k] == identity[k] for k in identity)
    assert result.get('timing_only', False) is timing_only
    assert result.get('functional_only', False) is functional_only
    trace_identity = identity if package_version is None else dict(identity, package_version=package_version)
    facts = {}
    if functional_only:
        assert not timing_only and not {'queue', 'sender_expiry'} & result.keys()
    else:
        facts['queue'] = assess_queue_wire(rows, result['queue'])
        assess_sender_expiry(trace_directory, rows, result['sender_expiry'], trace_identity)
        facts['sender_expired_frames'] = 12
    if timing_only:
        assert not {'capacity', 'registration'} & result.keys()
        return facts
    capacity = result['capacity']
    selected = frames(rows, capacity['sender'], 'send', 1, capacity['burst_id'])
    assert [f[0] for f in selected] == list(range(24))
    assert capacity['frames'] == 24 and capacity['generation'] >= 2
    assert 0 < capacity['prefix_end'] < 24
    assert hashlib.sha256(b''.join(f[2] for f in selected)).hexdigest() == capacity['encoded_sha256']
    pcm = (directory / 'capacity-consumed.pcm').read_bytes()
    assert len(pcm) == 24 * 640 and pcm == (directory / 'capacity-independent.pcm').read_bytes()
    assert hashlib.sha256(pcm).hexdigest() == capacity['pcm_sha256']
    live.assert_audio((directory / 'capacity-source.pcm').read_bytes(), pcm, 'Collected capacity recovery')
    registered = result['registration']
    original = frames(rows, registered['sender'], 'send', 1, registered['burst_id'])
    replay = frames(rows, registered['resumed_listener'], 'receive', 2, registered['burst_id'])
    assert [f[:3] for f in replay] == [f[:3] for f in original] and len(replay) == 3
    assert registered['close_code'] == 1001 and registered['source_receipt']['result'] == 'complete'
    assert registered['floor']['granted_at_ms'] == registered['grant']['granted_at_ms']
    assert registered['floor']['lease_expires_at_ms'] == registered['ack']['lease_expires_at_ms']
    assert registered['floor']['burst_deadline_ms'] == registered['grant']['burst_deadline_ms']
    assert registered['reset']['type'] == 'listen_reset'
    def controls(peer, direction):
        return [json.loads(r['raw']) for r in rows if r['peer'] == peer and r['direction'] == direction and not r['binary']]
    assert registered['grant'] in controls(registered['sender'], 'receive')
    assert registered['ack'] in controls(registered['sender'], 'receive')
    assert registered['reset'] in controls(registered['resumed_listener'], 'receive')
    assert registered['source_receipt'] in controls(registered['resumed_sender'], 'receive')
    assert dict(type='transport_closed', code=1001) in controls(registered['listener'], 'observer')
    snapshots = [v for v in controls(registered['resumed_sender'], 'receive') if v['type'] == 'snapshot']
    assert len(snapshots) == 1 and snapshots[0]['generation'] == 2 and snapshots[0]['floor'] == registered['floor']
    assess_registration_wire(rows, registered)
    data = boundary_trace(trace_directory, capacity, trace_identity)
    assert any(r['event'] == 'budget' and r['values'].get('action') == 'refused' for r in data)
    assert any(r['event'] == 'session' and r['values'].get('action') == 'resume_sent' for r in data)
    consumed = [r['values'] for r in data if r['event'] == 'custody' and r['values'].get('action') == 'consumed'
                and r['values'].get('burst') == live.debug_alias(identity['run_id'], 'burst', capacity['burst_id'])]
    assert [(v['first_sequence'], v['next_sequence']) for v in consumed] == [(0, capacity['prefix_end']), (capacity['prefix_end'], 24)]
    return dict(facts, capacity_frames=24, registration_replay_frames=3)


def local_bot_originals(root, archive, source_sha256, sources, session_id):
    observer = runpy.run_path(str(root / 'tests/local/observations/bot-input-observer.py'))
    facts = {}
    with zipfile.ZipFile(archive) as bundle:
        for bot, fault in observer['SCENARIOS'].items():
            folder = zipfile.Path(bundle) / 'bots' / bot
            profile = json.loads((folder / 'profile.json').read_bytes())
            caller = json.loads((folder / 'driver' / 'caller.json').read_bytes())
            outcome = json.loads((folder / 'outcome.json').read_bytes())
            if (profile['completion'] != 'closed-input-outcome' or profile['bot'] != bot or profile['fault'] != fault
                    or profile['source_sha256'] != source_sha256 or profile['job_id'] != session_id
                    or profile['discovery_sha256'] != sources['tests/protocol_v5/discovery.json']
                    or profile['peer_source_sha256'] != sources['scripts/test-headless-live.py']
                    or outcome['source_burst_id'] != caller['source']['burst_id']
                    or outcome['ordinal'] != caller['outcome_ordinal'] or outcome['status'] != 'no_response'
                    or hashlib.sha256((folder / 'driver' / 'source.pcm').read_bytes()).hexdigest() != caller['source_pcm_sha256']):
                raise ValueError('Local bot source, decision or method identity differs')
            facts[bot] = observer['assess_case']((folder / 'bot.log').read_text(encoding='utf8'), caller, profile,
                                                 (folder / 'driver' / 'caller-wire.jsonl').read_bytes())
    return facts


def archived_package_version(root, sources, source_sha256):
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib

    build = runpy.run_path(str(root / 'scripts/build-inputs.py'))
    if hashlib.sha256(build['canonical'](sources)).hexdigest() != source_sha256:
        raise ValueError('Archived Headless source inventory digest differs')

    name = 'headless/pyproject.toml'
    expected = sources.get(name)
    if expected is None:
        raise ValueError('Headless project metadata is missing from the source inventory')
    path = root / name
    raw = path.read_bytes() if path.is_file() else b''
    if hashlib.sha256(raw).hexdigest() != expected:
        # The input manifest binds raw file bytes. A different checkout version
        # can only be used to find the original blob by its recorded digest.
        objects = subprocess.check_output(
            ['git', 'rev-list', '--all', '--objects', '--', name], cwd=root, timeout=20)
        for line in objects.splitlines():
            blob, _, path_name = line.partition(b' ')
            if path_name != name.encode():
                continue
            raw = subprocess.check_output(
                ['git', 'cat-file', 'blob', blob.decode('ascii')], cwd=root, timeout=20)
            if hashlib.sha256(raw).hexdigest() == expected:
                break
        else:
            raise ValueError('Headless project metadata does not match the archived input digest')

    version = tomllib.loads(raw.decode('utf-8')).get('project', {}).get('version')
    if not isinstance(version, str) or not version:
        raise ValueError('Verified Headless project metadata has no package version')
    return version


def local_originals(root, archive, source_sha256, sources, session_id):
    """Replay both functional properties from frozen local wire, PCM, trace and server originals."""
    package_version = archived_package_version(root, sources, source_sha256)
    wire_reader = runpy.run_path(str(root / 'tests/local/observations/check-caddy-dispatch.py'))
    with zipfile.ZipFile(archive) as bundle:
        base = zipfile.Path(bundle)
        result = json.loads((base / 'result.json').read_bytes())
        identity = dict(kind='public-boundaries-v1', run_id=str(uuid.UUID(session_id)), source_sha256=source_sha256,
                        method_sha256=sources['scripts/test-headless-boundaries.py'])
        receipt = json.loads((base / 'wire.jsonl.receipt.json').read_bytes())
        rows = wire_reader['wire_rows']((base / 'wire.jsonl').read_bytes(), receipt, identity, 7)
        facts = assess_boundary_originals(base, base / 'traces', rows, result, identity,
                                          functional_only=True, package_version=package_version)
        if not result.get('assessment_complete') or facts != result['assessment']:
            raise ValueError('Local capacity or registration result differs from original evidence')
        server = (base / 'server' / 'server.jsonl').read_bytes()
        closure = json.loads((base / 'server' / 'server.jsonl.receipt.json').read_bytes())
        records = [json.loads(line) for line in server.splitlines()]
        if (closure['execution_complete'] is not True or closure['observer_closed'] is not True
                or closure['dropped_records'] != 0 or closure['records'] != len(records)
                or not 0 < len(records) <= closure['record_limit'] == 1024
                or not 0 < len(server) <= closure['file_limit_bytes'] == 1024 * 1024
                or closure['file_bytes'] != len(server) or closure['source_sha256'] != source_sha256
                or closure['method_sha256'] != sources['tests/local/observations/server-observer.py']
                or closure['sha256'] != hashlib.sha256(server).hexdigest()):
            raise ValueError('Local server registration observer did not close over these originals')
        facts['bot_inputs'] = local_bot_originals(root, archive, source_sha256, sources, session_id)
        facts['server_registration'] = assess_server_registration(records, rows, result['registration'])
        return facts


async def run():
    from zenptt_headless.debug_trace import DebugTraceConfig
    assert sys.platform == 'linux'
    directory = Path(os.environ['ZENPTT_BOUNDARY_DIRECTORY'])
    config = DebugTraceConfig.from_environment()
    assert config is not None and config.source_sha256 != 'unknown' and config.method_sha256 != 'unknown'
    identity = dict(kind='public-boundaries-v1', run_id=config.run_id,
                    source_sha256=config.source_sha256, method_sha256=config.method_sha256)
    capture = live.WireCapture(directory / 'wire.jsonl', identity, observe_time=False)
    assert live.WIRE_CAPTURE is None
    live.WIRE_CAPTURE = capture
    complete = False
    result = dict(identity, execution_complete=False, functional_only=True)
    try:
        result['capacity'] = await capacity_and_resume(config, directory)
        result['registration'] = await registration(directory)
        complete = True
    finally:
        capture.close(complete)
        live.WIRE_CAPTURE = None
        result['execution_complete'] = complete
        with (directory / 'execution.json').open('x') as output:
            json.dump(result, output, indent=2)
    rows = [json.loads(line) for line in capture.path.read_text().splitlines()]
    capacity = result['capacity']
    selected = frames(rows, capacity['sender'], 'send', 1, capacity['burst_id'])
    assert [f[0] for f in selected] == list(range(24))
    decoder = live.Codec()
    expected = b''.join(decoder.decode(f[2]) for f in selected)
    assert expected == (directory / 'capacity-consumed.pcm').read_bytes()
    (directory / 'capacity-independent.pcm').write_bytes(expected)
    capacity['encoded_sha256'] = hashlib.sha256(b''.join(f[2] for f in selected)).hexdigest()
    result['assessment'] = assess_boundary_originals(directory, Path(config.directory), rows, result, identity,
                                                     functional_only=True)
    result['assessment_complete'] = True
    with (directory / 'result.json').open('x') as output:
        json.dump(result, output, indent=2)
    print('Public boundary native observations completed', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--functional-only', action='store_true')
    parser.parse_args()
    asyncio.run(asyncio.wait_for(run(), 90))
