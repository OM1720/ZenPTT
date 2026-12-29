"""One independent live caller for an existing isolated headless job; import is inert."""

import argparse
import asyncio
import base64
import importlib.util
import hashlib
import json
from pathlib import Path
import time
from urllib.parse import urlsplit

SERVER_PORT = 8000


async def run_case(profile, live, output, clock=time.monotonic):
    """Use the existing protocol peer, real codec and paced complete-source sender."""
    local = profile.get('completion') == 'closed-input-outcome'
    bounds = ('total_ms', 'cleanup_ms', 'frames', 'record_limit')
    if not local:
        bounds += ('quiet_ms',)
    if (profile.get('media_protocol') != 'zenptt.v5' or profile.get('bot') not in {'echo', 'qrz'}
            or profile.get('fault') != {'echo': 'decode_loss', 'qrz': 'fragment'}[profile['bot']]
            or any(not profile.get(k) for k in ('job_id', 'source_sha256', 'discovery_sha256', 'url'))
            or any(type(profile.get(k)) is not int or profile[k] <= 0
                   for k in bounds)
            or profile['frames'] * 20 > json.loads((Path(__file__).resolve().parents[4] /
                'tests/protocol_v5/policy.json').read_bytes())['max_burst_ms']
            or profile.get('quiet_ms', 0) + profile['cleanup_ms'] >= profile['total_ms']):
        raise ValueError('Exact isolated bot case and explicit bounds required')
    output.mkdir()
    (output/'caller-wire.jsonl').touch(exist_ok=False)
    record = dict(profile, complete=False, cleanup_complete=False, responses=[],
                  primary_failure=None, cleanup_failure=None, product_gate_pass=False)
    peer = None
    count = 0
    def note(raw,direction='receive'):
        nonlocal count
        count += 1
        if count > profile['record_limit']:
            raise ValueError('Caller wire observer overflow')
        row = dict(ordinal=count, direction=direction,
                   binary=isinstance(raw, bytes),
                   raw=base64.b64encode(raw).decode() if isinstance(raw, bytes) else raw)
        if not local:
            row['elapsed_ms'] = int((clock()-start)*1000)
        with (output/'caller-wire.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row)+'\n')
    async def receive():
        raw = await original_recv()
        note(raw)
        if isinstance(raw, bytes):
            record['responses'].append(dict(kind='media', ordinal=count))
        elif json.loads(raw).get('type') == 'burst_started':
            record['responses'].append(dict(kind='burst_started', ordinal=count))
        return raw
    start = None if local else clock()
    async def exercise():
        nonlocal peer, original_recv
        peer = await live.connect(profile['url'], subprotocols=['zenptt.v5'], max_size=4096)
        original_recv = peer.recv
        peer.recv = receive
        join = dict(type='join_echo') if profile['bot'] == 'echo' else dict(type='join', channel=profile['channel'])
        await peer.send(json.dumps(join))
        snapshot = await live.control_until(peer, {'snapshot'})
        await live.wait_for_participants(peer, snapshot, 2)
        await peer.send(json.dumps(dict(type='listen', burst_index=snapshot['eligible_from_index'], next_sequence=0)))
        pcm = live.tone_pcm(profile['frames'], varied=True)
        (output/'source.pcm').write_bytes(pcm)
        record['source_pcm_sha256'] = hashlib.sha256(pcm).hexdigest()
        record['source'] = await live.send_source(peer, live.Codec(), pcm)
        before = None if local else clock()
        note(json.dumps(dict(type='quiet_start')),'observer')
        if local:
            fence = output.parent / 'outcome.json'
            while not fence.is_file():
                await asyncio.sleep(.01)
            outcome = json.loads(fence.read_bytes())
            if outcome['source_burst_id'] != record['source']['burst_id'] or outcome['status'] != 'no_response':
                raise ValueError('Closed input lacks its own no-response decision')
            await live.assert_quiet(peer)
            record['outcome_ordinal'] = outcome['ordinal']
        else:
            await live.assert_quiet(peer, profile['quiet_ms']/1000)
            record['quiet_observed_ms'] = (clock()-before)*1000
        note(json.dumps(dict(type='quiet_end')),'observer')
        record['complete'] = True
    original_recv = None
    try:
        await asyncio.wait_for(exercise(), (profile['total_ms'] - profile['cleanup_ms'])/1000)
    except BaseException as error:
        record['primary_failure'] = type(error).__name__+': '+str(error)
        raise
    finally:
        try:
            if peer is not None:
                # Stop once within the separately reserved cleanup allowance.
                remaining = profile['cleanup_ms']/1000
                if not local:
                    remaining = min(remaining, start + profile['total_ms']/1000 - clock())
                if remaining <= 0:
                    raise ValueError('Original caller deadline exhausted before cleanup')
                await asyncio.wait_for(peer.close(), remaining)
            record['cleanup_complete'] = True
        except BaseException as error:
            record['cleanup_failure'] = type(error).__name__+': '+str(error)
        if not local:
            record['elapsed_ms'] = (clock()-start)*1000
        record['wire_sha256'] = hashlib.sha256((output/'caller-wire.jsonl').read_bytes()).hexdigest()
        (output/'caller.json').write_text(json.dumps(record, indent=2)+'\n', encoding='utf-8')
    if record['cleanup_failure']:
        raise ValueError('Caller cleanup failed; original outcome retained')
    return record


def overlay(source_root, job, bot, fault, record_limit, url, channel):
    """A Compose override for exactly the existing isolated bot service."""
    if bot not in {'echo', 'qrz'} or fault != {'echo': 'decode_loss', 'qrz': 'fragment'}[bot]:
        raise ValueError('Only the two selected local-input cases are prepared')
    if not job or type(record_limit) is not int or record_limit <= 0:
        raise ValueError('Exact job and observation capacity required')
    root = str(source_root).rstrip('/')
    endpoint=urlsplit(url)
    if (endpoint.scheme!='ws' or endpoint.hostname!='127.0.0.1' or not endpoint.port
            or endpoint.port<1024 or endpoint.path!='/ws' or endpoint.username or endpoint.password
            or endpoint.query or endpoint.fragment):
        raise ValueError('One explicit isolated loopback caller endpoint required')
    service = 'echo-supervisor' if bot == 'echo' else 'qrz-bot'
    packet = root+'/tests/local/observations'
    return {'services': {
        'zenptt-server': {'image':job+'-live-zenptt-server:latest', 'restart':'no',
            'ports':['127.0.0.1:'+str(endpoint.port)+':'+str(SERVER_PORT)]},
        service: {'image':job+'-native:latest','restart':'no','environment': {
        'ZENPTT_SERVER_URL':'ws://zenptt-server:'+str(SERVER_PORT)+'/ws', 'ZENPTT_CHANNEL':channel,
        'PYTHONPATH': '/test-hooks:/app/src', 'ZENPTT_TEST_JOB': job,
        'ZENPTT_V5_INPUT_FAULT': fault, 'ZENPTT_V5_OBSERVER_RECORD_LIMIT': str(record_limit)},
        'volumes': [root+'/scripts/headless-test-hooks.py:/base-hooks/headless-test-hooks.py:ro',
                    packet+'/bot-input-sitecustomize.py:/test-hooks/sitecustomize.py:ro',
                    packet+'/bot-input-observer.py:/observer/bot-input-observer.py:ro']}}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--peer-source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    import hashlib
    profile = json.loads(args.profile.read_bytes())
    if hashlib.sha256(args.peer_source.read_bytes()).hexdigest() != profile['peer_source_sha256']:
        raise SystemExit('Frozen independent peer differs')
    spec = importlib.util.spec_from_file_location('live_peer', args.peer_source)
    live = importlib.util.module_from_spec(spec); spec.loader.exec_module(live)
    asyncio.run(run_case(profile, live, args.output))
