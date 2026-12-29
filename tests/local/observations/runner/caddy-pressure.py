"""Observe Caddy delivery with a blocked listener on the local stack."""

import argparse
import asyncio
import base64
import ctypes
import hashlib
import importlib.util
import json
from pathlib import Path
import socket
import tempfile
import time
from uuid import uuid4

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]


def padded_codec(codec, size):
    """Use libopus packet padding, preserving the actual encoded signal."""
    if type(size) is not int or not 1 <= size <= 1275:
        raise ValueError('Explicit valid Opus pressure packet size required')
    pad = codec.lib.opus_packet_pad
    pad.argtypes = [ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int32, ctypes.c_int32]
    pad.restype = ctypes.c_int
    class Padded:
        def encode(self, pcm):
            original = codec.encode(pcm)
            if len(original) > size:
                raise ValueError('Native Opus packet exceeds frozen padding size')
            output = (ctypes.c_ubyte * size)()
            output[:len(original)] = original
            if pad(output, len(original), size) != 0:
                raise ValueError('Native Opus padding failed')
            return bytes(output)
    return Padded()


async def run_case(profile, live, output, clock=time.monotonic, codec_factory=padded_codec):
    """Send one burst through Caddy with three independent scripted participants."""
    policy = json.loads((ROOT/'tests/protocol_v5/policy.json').read_bytes())
    integers = ('total_ms', 'cleanup_ms', 'frames', 'receive_buffer_bytes', 'packet_bytes', 'record_limit')
    if (profile.get('media_protocol') != 'zenptt.v5'
            or any(not profile.get(k) for k in ('job_id', 'source_sha256', 'discovery_sha256',
                'url', 'channel', 'candidate_sha256'))
            or any(type(profile.get(k)) is not int or profile[k] <= 0 for k in integers)
            or profile['frames']*20 > policy['max_burst_ms']
            or profile['cleanup_ms'] >= profile['total_ms']):
        raise ValueError('Explicit same-job pressure profile and common bounds required')
    output.mkdir()
    record = dict(profile, complete=False, cleanup_complete=False, primary_failure=None,
                  cleanup_failures=[], product_gate_pass=False)
    peers, tasks, rows = [], [], []
    paused = None
    start = clock()
    def note(role, direction, raw):
        if len(rows) >= profile['record_limit']:
            raise ValueError('NET-12 wire capacity exceeded')
        rows.append(dict(ordinal=len(rows)+1, role=role, direction=direction,
                         binary=isinstance(raw, bytes), raw=base64.b64encode(raw).decode() if isinstance(raw, bytes) else raw))
    async def exercise():
        nonlocal paused
        for role in ('source', 'blocked', 'healthy'):
            peer = await live.connect(profile['url'], subprotocols=['zenptt.v5'], max_size=4096)
            peers.append(peer)
            send, recv = peer.send, peer.recv
            async def observed_send(raw, original=send, label=role):
                note(label, 'send', raw); return await original(raw)
            async def observed_recv(original=recv, label=role):
                raw = await original(); note(label, 'receive', raw); return raw
            peer.send, peer.recv = observed_send, observed_recv
            await peer.send(json.dumps(dict(type='join', channel=profile['channel'])))
            snapshot = await live.control_until(peer, {'snapshot'})
            if role != 'source':
                await peer.send(json.dumps(dict(type='listen', burst_index=snapshot['eligible_from_index'], next_sequence=0)))
        source, blocked, healthy = peers
        await live.wait_for_participants(source, dict(participant_count=1), 3)
        transport = blocked.socket.transport
        endpoint = transport.get_extra_info('socket')
        endpoint.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, profile['receive_buffer_bytes'])
        record['actual_receive_buffer_bytes'] = endpoint.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        transport.pause_reading()
        paused = transport
        reference = live.tone_pcm(profile['frames'], varied=True)
        async def receive_healthy():
            count, burst = 0, None
            while True:
                raw = await healthy.recv()
                if isinstance(raw, bytes):
                    identity, first, packets = live.decode_downlink(raw)
                    if first != count or (burst is not None and identity != burst):
                        raise ValueError('Healthy receiver lost or changed source sequence')
                    burst = identity
                    count += len(packets)
                else:
                    value = json.loads(raw)
                    if value['type'] == 'burst_sealed':
                        if value['burst_id'] != burst or value['result'] != 'complete' or value['final_next_sequence'] != count:
                            raise ValueError('Healthy receiver terminal differs')
                        record['healthy'] = dict(burst_id=burst, frames=count, result='complete')
                        return
        listener = asyncio.create_task(receive_healthy()); tasks.append(listener)
        async def transmit():
            record['source'] = await live.send_source(source, codec_factory(live.Codec(), profile['packet_bytes']), reference)
        producer = asyncio.create_task(transmit()); tasks.append(producer)
        await asyncio.gather(producer, listener)
        if (record['healthy']['burst_id'] != record['source']['burst_id']
                                or record['healthy']['frames'] != profile['frames']):
            raise ValueError('Independent receiver belongs to another source')
        record['complete'] = True
    try:
        await asyncio.wait_for(exercise(), (profile['total_ms']-profile['cleanup_ms'])/1000)
    except BaseException as error:
        record['primary_failure'] = type(error).__name__+': '+str(error)
        raise
    finally:
        deadline = min(start+profile['total_ms']/1000, clock()+profile['cleanup_ms']/1000)
        if paused is not None:
            # Closing this test participant must not drain the deliberately unread media.
            paused.abort()
        for task in tasks: task.cancel()
        if tasks:
            try:
                remaining = deadline-clock()
                if remaining <= 0: raise TimeoutError('Common task cleanup bound exhausted')
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), remaining)
            except BaseException as error:
                record['cleanup_failures'].append(type(error).__name__+': '+str(error))
        for peer in reversed(peers):
            try:
                remaining = deadline-clock()
                if remaining <= 0: raise TimeoutError('Common cleanup bound exhausted')
                await asyncio.wait_for(peer.close(), remaining)
            except BaseException as error:
                record['cleanup_failures'].append(type(error).__name__+': '+str(error))
        record['cleanup_complete'] = not record['cleanup_failures']
        (output/'wire.jsonl').write_bytes(''.join(json.dumps(r)+'\n' for r in rows).encode())
        record['wire_sha256'] = hashlib.sha256((output/'wire.jsonl').read_bytes()).hexdigest()
        (output/'pressure.json').write_text(json.dumps(record, indent=2)+'\n', encoding='utf8')
    if not record['cleanup_complete']:
        raise ValueError(f"Caddy probe cleanup failed: {record['cleanup_failures']}")
    return record


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--peer-source', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location('live_peer', args.peer_source)
    live = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(live)
    reader_spec = importlib.util.spec_from_file_location('caddy_dispatch', HERE.parent/'check-caddy-dispatch.py')
    reader = importlib.util.module_from_spec(reader_spec)
    reader_spec.loader.exec_module(reader)
    policy = json.loads((ROOT/'tests/protocol_v5/policy.json').read_bytes())
    job = uuid4().hex
    profile = dict(media_protocol='zenptt.v5', job_id=job, source_sha256='local',
                   discovery_sha256='local', candidate_sha256='local',
                   url='ws://caddy/ws', channel='PRESSURE.'+job.upper(),
                   frames=min(policy['audio_lifetime_ms'], policy['max_burst_ms'])//20,
                   packet_bytes=1275, receive_buffer_bytes=4096, record_limit=live.WIRE_RECORD_LIMIT,
                   total_ms=60_000, cleanup_ms=5000)
    with tempfile.TemporaryDirectory() as temporary:
        output = args.output or Path(temporary)/'pressure'
        result = asyncio.run(run_case(profile, live, output))
        facts = reader.assess_pressure_public(result, (output/'wire.jsonl').read_bytes(), profile)
        print(f"Caddy public pressure: passed ({facts['frames']} frames, wire SHA-256 {result['wire_sha256']})")
