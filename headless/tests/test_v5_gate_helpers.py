"""Controlled adapter checks; no sockets, libopus, processes or elapsed waits."""
import asyncio
import base64
import copy
import hashlib
from functools import partial
import importlib.util
import json
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from zenptt_headless import HeadlessClient, NoResponse, PcmAudio, ReceivedBurst
from zenptt_headless.protocol import parse_control

ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_meter_validates_entire_media_envelope(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'tests/local/sessions'))
    from read_originals import media

    def envelope(first, entries):
        header = struct.pack('>BB16sIH', 5, 2, UUID(int=1).bytes, first, len(entries))
        return header + b''.join(struct.pack('>QH', stamp, len(data)) + data for stamp, data in entries)

    entries = [(8, bytes(1008))] * 4  # 24 + 4 * (10 + 1008) = 4096
    valid = envelope(2, entries)
    assert len(media(valid, direction=2, max_frames=6)) == 4
    for raw, direction, limit in (
        (envelope(2, entries[:-1] + [(8, bytes(1009))]), 2, 6),
        (envelope(2, [(8, b'a'), (7, b'b')]), 2, 6),
        (envelope(0, [(2**53, b'a')]), 2, 6),
        (envelope(0xffffffff, [(1, b'a')]), 2, 0xffffffff),
        (valid, 2, 5), (valid, 1, 6), (valid[:-1], 2, 6),
    ):
        with pytest.raises(ValueError):
            media(raw, direction=direction, max_frames=limit)


def test_sealed_outcomes_match_every_source_and_grant(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'tests/local/sessions'))
    from full_review import completed_sources

    requests = [(None, dict(type='ptt_request', request_seq=i)) for i in (1, 2)]
    produced = {'first': 3, 'second': 6}
    grants, seals = [], []
    for i, (burst, count) in enumerate(produced.items()):
        identity = dict(request_seq=i+1, burst_id=burst, burst_index=i)
        grants.append((None, dict(type='ptt_granted', **identity)))
        seals.append((None, dict(type='ptt_ended', state='sealed', result='complete',
                                 final_next_sequence=count, resolved_next_sequence=count, **identity)))
    assert completed_sources(requests, grants + seals + seals, produced)
    assert not completed_sources(requests[:1], grants + seals, produced)
    assert not completed_sources(requests, grants + seals[1:], produced)
    for key, wrong in dict(request_seq=2, burst_id='second', burst_index=1, final_next_sequence=6,
                           resolved_next_sequence=6, result='partial').items():
        corrupted = (None, {**seals[0][1], key: wrong})
        assert not completed_sources(requests, grants + [corrupted, seals[1]], produced), key


@pytest.mark.asyncio
async def test_caddy_media_checks_each_timestamp_and_payload(monkeypatch):
    import runpy
    probe = runpy.run_path(str(ROOT / 'tests/deployment/test-idle-websocket.py'))
    peer = probe['PEER']
    burst = UUID(int=1)
    source = [(100 + i, bytes([i])) for i in range(30)]

    async def send(_socket, _codec, count, *, sent_frames):
        assert count == len(source)
        sent_frames.extend(source)
        return {'burst_id': str(burst)}

    monkeypatch.setattr(peer, 'send_source', send)
    monkeypatch.setattr(peer, 'Codec', lambda: None)
    monkeypatch.setattr(peer, 'control_until', AsyncMock(return_value={'burst_id': str(burst)}))
    seal = json.dumps(dict(type='burst_sealed', result='complete', burst_id=str(burst), final_next_sequence=30))
    for replacement in (source[12], (112, b'Z'), (111, source[12][1])):
        frames = source.copy()
        frames[12] = replacement
        raw = struct.pack('>BB16sIH', 5, 2, burst.bytes, 0, 30)
        raw += b''.join(struct.pack('>QH', ts, len(data)) + data for ts, data in frames)
        listener = SimpleNamespace(recv=AsyncMock(side_effect=[raw, seal]))
        if replacement == source[12]:
            await probe['verify_media'](None, listener)
        else:
            with pytest.raises(RuntimeError, match='differ from the sender'):
                await probe['verify_media'](None, listener)


@pytest.mark.asyncio
async def test_session_meter_matches_pong_in_the_reader(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / 'tests/local/sessions'))
    import meter

    times = iter(range(10_000_000, 100_000_000, 1_000_000))

    class Connection:
        def __init__(self):
            self.input = asyncio.Queue()

        def __aiter__(self):
            return self

        async def __anext__(self):
            message = await self.input.get()
            if message is None:
                raise StopAsyncIteration
            return json.dumps(message)

        async def send(self, raw):
            ping = json.loads(raw)
            pong = dict(ping, type='pong', server_receive_ms=80, server_send_ms=81)
            await stale.input.put(dict(pong, server_send_ms=82))
            await asyncio.sleep(0)
            await self.input.put(dict(pong, id=ping['id'] + 1))
            await self.input.put(dict(pong, client_send_ms=ping['client_send_ms'] - 1))
            await self.input.put({'type': 'burst_sealed'})
            await self.input.put(pong)

        async def close(self):
            await self.input.put(None)

    endpoint = meter.Endpoint(tmp_path, 'meter', clock_ns=lambda: next(times))
    stale, current = Connection(), Connection()
    endpoint.ws = stale
    old_reader = asyncio.create_task(endpoint.read())
    await asyncio.sleep(0)  # Start iteration on the old socket.
    endpoint.ws = current
    endpoint.task = asyncio.create_task(endpoint.read())
    endpoint.snapshot = {'audio_policy': {'resume_window_ms': 3000}}
    try:
        await endpoint.sample()
        assert endpoint.clock_sample['id'] == 1
        assert endpoint.messages.get_nowait() == {'type': 'burst_sealed'}
    finally:
        await stale.close()
        await old_reader
        await endpoint.close()
    records = [json.loads(line) for line in (tmp_path / 'meter.jsonl').read_text().splitlines()]
    accepted = next(row for row in records if row['event'] == 'receive'
                    and json.loads(row['data']).get('server_send_ms') == 81
                    and json.loads(row['data'])['id'] == 1
                    and json.loads(row['data'])['client_send_ms'] == 10)
    assert endpoint.clock_sample['client_receive_ms'] == accepted['monotonic_ns'] // 1_000_000


@pytest.mark.parametrize('fault', [None, 'missing', 'reordered', 'duplicate', 'short_tail'])
def test_session_meter_requires_full_ordered_pcm(monkeypatch, tmp_path, fault):
    monkeypatch.syspath_prepend(str(ROOT / 'tests/local/sessions'))
    from common import Capture
    from full_review import observed_output

    # The reader treats these distinct fixed byte sequences as the reference
    # decoder's outputs. The Linux session suite uses actual Opus and PCM.
    blocks = (b'\x10\x01' * 960, b'\x20\x02' * 960, b'\x30\x03' * 960)
    monkeypatch.setitem(observed_output.__globals__, 'decoded', lambda _: blocks)
    order = {
        'missing': [0, 2], 'reordered': [0, 2, 1], 'duplicate': [0, 1, 1, 2],
    }.get(fault, [0, 1, 2])
    raw = b''.join(blocks[n] for n in order)
    if fault == 'short_tail':
        raw = raw[:-2]
    capture = Capture(tmp_path / 'meter-events.jsonl')
    for n in order:
        capture.add('consumed', burst='burst', sequence=n)
    capture.close()
    (tmp_path / 'meter-output.s16le').write_bytes(raw)
    (tmp_path / 'meter-output.json').write_text(json.dumps(dict(
        format='s16le/48000/mono', tap='software-consumption', samples=len(raw) // 2,
        closed=True, lost=0, sha256=hashlib.sha256(raw).hexdigest(),
    )))
    frames = [dict(burst='burst', sequence=n, payload='00') for n in range(3)]
    result = observed_output(lambda name: (tmp_path / name).read_bytes(), 'send', frames,
                             'normal', headless=True)
    assert result['status'] == ('pass' if fault is None else 'fail')


def test_tls_fixture_changes_only_test_issuer_and_reuses_existing_owners(tmp_path):
    tls = load('headless-live-tls')
    directory = tls.prepare(ROOT, tmp_path / 'tls', 'owned-live')
    base = (ROOT / 'Caddyfile').read_bytes()
    derived = (directory / 'Caddyfile').read_bytes()
    newline = b'\r\n' if b'\r\n' in base else b'\n'
    access_log = b'\tlog {' + newline + b'\t\toutput stdout' + newline + b'\t\tformat json' + newline + b'\t}' + newline
    prefix = b'{' + newline
    assert base.startswith(prefix)
    assert derived == prefix + b'\tlocal_certs' + newline + b'\tskip_install_trust' + newline + base[len(prefix):]
    assert access_log in derived and b'v5_dispatch' not in derived
    overlay = json.loads((directory / 'compose.json').read_bytes())['services']
    assert set(overlay) == {'caddy', 'qrz-bot', 'fault-proxy'}
    assert overlay['caddy']['environment'] == {'ZENPTT_DOMAIN': 'headless.test'}
    for name in ('qrz-bot', 'fault-proxy'):
        mount = overlay[name]['volumes'][0]
        assert mount['source'] == str(directory / 'root.crt') and mount['read_only']
        assert not mount['bind']['create_host_path']
        assert overlay[name]['environment']['SSL_CERT_FILE'] == '/tls/root.crt'
    assert not (directory / 'root.crt').exists()  # Export must precede client creation.
    with pytest.raises(ValueError):
        tls.test_config(derived.replace(b'\r\n', b'\n'))
    for corrupt in (base.replace(access_log, b''), base + b'v5_dispatch', base + b'v5_final_write'):
        with pytest.raises(ValueError):
            tls.test_config(corrupt.replace(b'\r\n', b'\n'))
    with pytest.raises(ValueError):
        tls.prepare(ROOT, tmp_path, '../foreign')


def test_tls_export_rejects_foreign_owner_bad_public_root_and_expired_startup(tmp_path, monkeypatch):
    tls = load('headless-live-tls')
    directory = tls.prepare(ROOT, tmp_path / 'tls', 'owned-live')
    certificate = b'-----BEGIN CERTIFICATE-----\ncontrolled-public-root\n-----END CERTIFICATE-----\n'
    info = dict(Config=dict(Image=json.loads((directory / 'identity.json').read_bytes())['image_ref'],
                           Labels={'com.docker.compose.project': 'owned-live',
                                    'com.docker.compose.service': 'caddy'}),
                State=dict(Running=True), Image='sha256:' + 'a' * 64,
                HostConfig=dict(PortBindings={}),
                Mounts=[dict(Destination=tls.CONFIG, Source=str(directory / 'Caddyfile'), RW=False)])
    adapted = dict(apps=dict(http=dict(servers=dict(srv=dict(listen=[':443'],
        logs=dict(default_logger_name='log0'), routes=[dict(handler='reverse_proxy')]))),
        pki=dict(certificate_authorities=dict(local=dict(install_trust=False))),
        tls=dict(automation=dict(policies=[dict(issuers=[dict(module='internal')])]))))
    calls = []
    def execute(args, **kwargs):
        calls.append((args, kwargs))
        if 'inspect' in args:
            raw = json.dumps(info).encode()
        elif 'adapt' in args:
            raw = json.dumps(adapted).encode()
        elif args[-1] == tls.CONFIG:
            raw = (directory / 'Caddyfile').read_bytes()
        else:
            raw = b'0 ' + str(len(certificate)).encode() + b'\n' + certificate
        return SimpleNamespace(stdout=raw)
    with pytest.raises(TimeoutError):
        tls.export_root(directory, 'c' * 64, 10, execute=execute, clock=lambda: 10)
    assert not calls
    info['Config']['Labels']['com.docker.compose.project'] = 'foreign'
    with pytest.raises(ValueError, match='ownership'):
        tls.export_root(directory, 'c' * 64, 20, execute=execute, clock=lambda: 10)
    info['Config']['Labels']['com.docker.compose.project'] = 'owned-live'
    image = info['Config']['Image']
    info['Config']['Image'] = 'foreign-image'
    with pytest.raises(ValueError, match='ownership'):
        tls.export_root(directory, 'c' * 64, 20, execute=execute, clock=lambda: 10)
    info['Config']['Image'] = image
    mount = info['Mounts'][0]
    mount['Source'] += '.other'
    with pytest.raises(ValueError, match='ownership'):
        tls.export_root(directory, 'c' * 64, 20, execute=execute, clock=lambda: 10)
    source = directory / 'Caddyfile'
    mount['Source'] = ('/run/desktop/mnt/host/' + source.drive[0].lower() + source.as_posix()[2:]
                       if source.drive else str(source))
    adapted['apps']['http']['servers']['srv']['listener_wrappers'] = [dict(wrapper='v5_final_write')]
    with pytest.raises(ValueError, match='adapted TLS/proxy/logging'):
        tls.export_root(directory, 'c' * 64, 20, execute=execute, clock=lambda: 10)
    del adapted['apps']['http']['servers']['srv']['listener_wrappers']
    del adapted['apps']['http']['servers']['srv']['logs']
    with pytest.raises(ValueError, match='adapted TLS/proxy/logging'):
        tls.export_root(directory, 'c' * 64, 20, execute=execute, clock=lambda: 10)
    adapted['apps']['http']['servers']['srv']['logs'] = dict(default_logger_name='log0')
    certificate += b'PRIVATE KEY'
    with pytest.raises(ValueError, match='Public root'):
        tls.export_root(directory, 'c' * 64, 20, execute=execute, clock=lambda: 10)
    certificate = certificate.removesuffix(b'PRIVATE KEY')
    monkeypatch.setattr(tls.ssl, 'SSLContext', lambda _: SimpleNamespace(load_verify_locations=lambda **_: None))
    tls.export_root(directory, 'c' * 64, 20, execute=execute, clock=lambda: 10)
    assert (directory / 'root.crt').read_bytes() == certificate
    assert all(kwargs['timeout'] <= 10 for _, kwargs in calls)
    with pytest.raises(FileExistsError):
        tls.export_root(directory, 'c' * 64, 20, execute=execute, clock=lambda: 10)


def test_literal_peer_refuses_extensions_and_unverified_tls():
    live = load('test-headless-live')
    context = SimpleNamespace(verify_mode=2, check_hostname=True)
    secure = SimpleNamespace(context=context)
    socket = SimpleNamespace(subprotocol='zenptt.v5', protocol=SimpleNamespace(extensions=[]),
                             transport=SimpleNamespace(get_extra_info=lambda name: secure))
    live.check_peer_connection(socket, 'wss://headless.test/ws')
    for name, bad in (('verify_mode', 0), ('check_hostname', False)):
        old = getattr(context, name)
        setattr(context, name, bad)
        with pytest.raises(ValueError, match='verified WSS'):
            live.check_peer_connection(socket, 'wss://headless.test/ws')
        setattr(context, name, old)
    socket.protocol.extensions = ['unsupported']
    with pytest.raises(ValueError, match='extensions'):
        live.check_peer_connection(socket, 'wss://headless.test/ws')


@pytest.mark.parametrize('case', ['valid', 'missing_tail', 'missing_forward', 'changed_content',
                                'changed_label', 'wrong_burst', 'reordered', 'at_h',
                                'early_replay', 'receive_after_h', 'changed_source_label',
                                'changed_source_content'])
def test_late_delivery_wire_oracle_joins_originals_and_rejects_corruptions(case):
    import base64
    import uuid
    live = load('test-headless-live')
    burst = '00112233-4455-6677-8899-aabbccddeeff'
    rows, uplink = [], []
    for seq, label in enumerate((10000, 10020)):
        raw = struct.pack('!BB16sIHQH', 5, 2, uuid.UUID(burst).bytes, seq, 1, label, 1) + bytes([seq + 1])
        uplink.append(dict(binary=True, direction='send',
                          raw=base64.b64encode(raw[:1] + b'\x01' + raw[2:]).decode(),
                          observed_boottime_ms=label))
        encoded = base64.b64encode(raw).decode()
        for direction, at in [('late-receive', 10100), ('late-forward', label + 5001),
                              ('late-replay', label + 5002)]:
            rows.append(dict(binary=True, direction=direction, raw=encoded, observed_boottime_ms=at))
    if case == 'missing_tail':
        rows = rows[:3]
    elif case == 'missing_forward':
        rows.pop(1)
    elif case in {'changed_content', 'changed_label'}:
        raw = bytearray(base64.b64decode(rows[1]['raw']))
        raw[-1 if case == 'changed_content' else 31] ^= 1
        rows[1]['raw'] = base64.b64encode(raw).decode()
    elif case == 'wrong_burst':
        burst = '11223344-5566-7788-99aa-bbccddeeff00'
    elif case == 'reordered':
        rows = rows[3:] + rows[:3]
    elif case == 'at_h':
        rows[1]['observed_boottime_ms'] = 15000
    elif case == 'early_replay':
        rows[2]['observed_boottime_ms'] = 15000
    elif case == 'receive_after_h':
        rows[0]['observed_boottime_ms'] = 15001
    elif case in {'changed_source_label', 'changed_source_content'}:
        raw = bytearray(base64.b64decode(uplink[0]['raw']))
        raw[-1 if case == 'changed_source_content' else 31] ^= 1
        uplink[0]['raw'] = base64.b64encode(raw).decode()
    rows += uplink
    if case == 'valid':
        assert live.assess_late_delivery(rows, burst, 2, 5000) == ([b'\x01', b'\x02'], [10000, 10020])
    else:
        with pytest.raises(AssertionError):
            live.assess_late_delivery(rows, burst, 2, 5000)


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['expected', 'untrusted_success', 'wrong_success', 'dns_error'])
async def test_tls_probe_requires_certificate_negatives_not_connection_errors(tmp_path, monkeypatch, outcome):
    tls = load('headless-live-tls')
    root = tmp_path / 'root.crt'
    root.write_bytes(b'controlled public root')
    monkeypatch.setenv('SSL_CERT_FILE', str(root))
    monkeypatch.setattr(tls.os, 'geteuid', lambda: 10001, raising=False)
    monkeypatch.setattr(tls.os, 'getcwd', lambda: '/app')
    context = SimpleNamespace(verify_mode=2, check_hostname=True)
    monkeypatch.setattr(tls.ssl, 'create_default_context', lambda **kwargs: context)
    monkeypatch.setattr(tls.ssl, 'SSLContext', lambda *args: SimpleNamespace(verify_mode=2, check_hostname=True))
    async def closed():
        pass
    peer = dict(subjectAltName=[('DNS', 'headless.test')])
    secure = SimpleNamespace(getpeercert=lambda binary_form=False: b'peer' if binary_form else peer)
    writer = SimpleNamespace(get_extra_info=lambda name: secure, close=lambda: None, wait_closed=closed)
    calls = []
    async def opened(host, port, **kwargs):
        calls.append((host, port, kwargs))
        if len(calls) == 1:
            return None, writer
        if len(calls) == 2 and outcome == 'dns_error':
            raise OSError('DNS resolution failed')
        if (len(calls) == 2 and outcome == 'untrusted_success') or (len(calls) == 3 and outcome == 'wrong_success'):
            return None, writer
        error = tls.ssl.SSLCertVerificationError(1, 'controlled certificate rejection')
        error.verify_code = 18
        raise error
    monkeypatch.setattr(tls.asyncio, 'open_connection', opened)
    output = tmp_path / 'probe.json'
    if outcome == 'expected':
        await tls.probe(output)
        assert json.loads(output.read_bytes())['untrusted'] == dict(rejected=True, kind='certificate', code=18)
        assert len(calls) == 3 and calls[-1][2]['server_hostname'] == 'wrong.headless.test'
        calls.clear()
        route = tmp_path / 'route.json'
        await tls.probe(route, timing_route=True)
        assert len(calls) == 1 and json.loads(route.read_bytes())['scope'] == 'timing-route'
    else:
        with pytest.raises(OSError if outcome == 'dns_error' else ValueError):
            await tls.probe(output)
        assert not output.exists()


async def debug_sample(tmp_path, monkeypatch):
    from test_debug_trace import controlled, records
    trace, sink = controlled(tmp_path, monkeypatch)
    identity = '00112233-4455-6677-8899-aabbccddeeff'
    alias = trace.alias('burst', identity)
    labels = dict(burst=alias, operation=1, request_seq=1, transport=1, epoch=0)
    trace.emit('clock_sample', 1, 1000, action='frozen', offset_ms=-100, error_ms=1, **labels)
    for sequence in range(2):
        trace.emit('producer', 1, 1000 + 20 * sequence, action='enqueued', sequence=sequence,
                   ready_ms=1000 + 20 * sequence, source_timestamp_ms=900 + 20 * sequence,
                   payload_bytes=1, **labels)
        trace.emit('custody', 1, 1000, action='reserve', first_sequence=sequence,
                   next_sequence=sequence + 1, pcm_bytes=640, **labels)
        trace.emit('custody', 1, 1000, action='stored', first_sequence=sequence,
                   next_sequence=sequence + 1, resolved_next_sequence=sequence, pcm_bytes=0, **labels)
    trace.emit('application', 1, 1020, action='handler_return', source_burst=alias,
               epoch=0, first_sequence=0, next_sequence=2, pcm_bytes=1280)
    trace.emit('custody', 1, 1020, action='consumed', first_sequence=0,
               next_sequence=2, pcm_bytes=1280, **labels)
    for action in ('call', 'return'):
        trace.emit('send', 1, 1020, action=action, category='media', call_id=1,
                   first_sequence=0, next_sequence=2, bytes=46, **labels)
    trace.emit('terminal', 1, 1020, action='received', state='sealed', result='complete',
               final_next_sequence=2, resolved_next_sequence=2, **labels)
    trace.emit('terminal', 1, 1020, action='local_result', status='sent', result='complete',
               produced_frames=2, requested_frames=2, interrupted=False, final_next_sequence=2, **labels)
    await trace.close()
    assert trace.status()['complete']
    expected = dict(run_id=trace.config.run_id, source_sha256='a' * 64,
                    method_sha256='b' * 64, clock_domain='controlled_ms')
    wire = (b'\x05\x01' + bytes.fromhex(identity.replace('-', '')) + bytes(4) + b'\x00\x02'
            + (900).to_bytes(8, 'big') + b'\x00\x01\x01'
            + (920).to_bytes(8, 'big') + b'\x00\x01\x02')
    return records(sink), trace.status(), expected, wire, identity


def repack_debug(data, status):
    data, status = copy.deepcopy(data), dict(status)
    for ordinal, record in enumerate(data, 1):
        record['ordinal'] = ordinal
    end = data[-1]['values']
    end.update(attempted=len(data) - 1, written=len(data) - 1, last_data_ordinal=len(data) - 1)
    status.update(attempted=len(data) - 1, written=len(data), last_data_ordinal=len(data) - 1)
    raw = b''.join((json.dumps(v, separators=(',', ':')) + '\n').encode() for v in data)
    status['file_bytes'] = len(raw)
    return raw, status


def queue_originals():
    boundary = load('test-headless-boundaries')
    live = boundary.live
    burst = '00112233-4455-6677-8899-aabbccddeeff'
    rows, server = [], []
    def wire(peer, direction, raw, at):
        rows.append(dict(ordinal=len(rows)+1, peer=peer, direction=direction,
                         binary=isinstance(raw, bytes), observed_boottime_ms=at,
                         raw=base64.b64encode(raw).decode() if isinstance(raw, bytes) else raw))
    def observed(action, at, session='slow', **values):
        server.append(dict(ordinal=len(server)+1, action=action, at_ms=at, session=session,
                           queue_bytes=1000, queue_limit=16384, **values))
    observed('hold_enter', 10005, deadline_ms=15205)
    wire(1, 'receive', json.dumps(dict(type='snapshot', audio_policy=dict(audio_lifetime_ms=5000))), 9999)
    for sequence, stamp in enumerate((10000, 12000, 14000)):
        uplink = live.media(burst, sequence, [(stamp, bytes([sequence+1]))])
        downlink = uplink[:1] + b'\x02' + uplink[2:]
        wire(1, 'send', uplink, stamp+10)
        wire(2, 'receive', downlink, stamp+20)
        observed('invoke', stamp+15, session='healthy', binary=True,
                 raw=base64.b64encode(downlink).decode())
    source_receipt = dict(type='ptt_ended', result='complete', final_next_sequence=3)
    wire(1, 'receive', json.dumps(source_receipt), 14030)
    gap = dict(type='burst_gaps', burst_id=burst, reason='expired', ranges=[dict(first_sequence=0, count=1)])
    wire(3, 'receive', json.dumps(gap), 15206)
    observed('hold_exit', 15205)
    for sequence, stamp in ((1, 12000), (2, 14000)):
        raw = live.media(burst, sequence, [(stamp, bytes([sequence+1]))])
        raw = raw[:1] + b'\x02' + raw[2:]
        wire(3, 'receive', raw, 15210+sequence)
        observed('invoke', 15207, binary=True, raw=base64.b64encode(raw).decode())
    wire(3, 'receive', json.dumps(dict(type='burst_sealed', burst_id=burst,
         final_next_sequence=3, result='complete')), 15220)
    result = dict(burst_id=burst, sender=1, healthy=2, slow=3,
                  source_receipt=source_receipt)
    return boundary, rows, server, result


@pytest.mark.parametrize('fault', [None, 'tail', 'label', 'payload', 'expired_prefix',
                                  'gap', 'seal', 'late_call', 'queue_limit',
                                  'release', 'healthy_wait', 'closed'])
def test_public_queue_oracle_rejects_missing_or_changed_independent_facts(fault):
    boundary, rows, server, result = queue_originals()
    live = boundary.live
    burst = result['burst_id']
    gap = json.loads(rows[8]['raw'])
    def observed(action, at):
        server.append(dict(ordinal=len(server)+1, action=action, at_ms=at, session='slow', queue_bytes=1000, queue_limit=16384))
    if fault == 'tail':
        del rows[-2]
    elif fault in ('label', 'payload'):
        raw = live.media(burst, 2, [(14001 if fault == 'label' else 14000, b'bad' if fault == 'payload' else b'\x03')])
        rows[-2]['raw'] = base64.b64encode(raw[:1]+b'\x02'+raw[2:]).decode()
    elif fault == 'expired_prefix':
        rows[-2]['raw'] = rows[2]['raw']
    elif fault == 'gap':
        rows[8]['raw'] = json.dumps(dict(gap, ranges=[]))
    elif fault == 'seal':
        rows[-1]['ordinal'] = 1
    elif fault == 'late_call':
        server[-1]['at_ms'] = 20000
    elif fault == 'queue_limit':
        server[0]['queue_bytes'] = 16385
    elif fault == 'release':
        server[4]['at_ms'] = 15204
    elif fault == 'healthy_wait':
        rows[2]['observed_boottime_ms'] = 15206
    elif fault == 'closed':
        observed('close', 11000)
    def assess():
        boundary.assess_queue_wire(rows, result)
        boundary.assess_server_queue(server, rows, result)
    if fault is None:
        assess()
    else:
        with pytest.raises(AssertionError):
            assess()


def registration_originals(live, burst):
    rows = []
    def wire(peer, direction, value):
        rows.append(dict(ordinal=len(rows)+1, peer=peer, direction=direction,
                         binary=isinstance(value, bytes), observed_boottime_ms=10000+len(rows),
                         raw=base64.b64encode(value).decode() if isinstance(value, bytes) else json.dumps(value)))
    grant = dict(type='ptt_granted', burst_index=0, granted_at_ms=900, burst_deadline_ms=60900)
    ack = dict(type='uplink_ack', lease_expires_at_ms=4000)
    floor = dict(granted_at_ms=900, lease_expires_at_ms=4000, burst_deadline_ms=60900)
    reset = dict(type='listen_reset', burst_index=0, next_sequence=0, reason='invalid_cursor')
    ended = dict(type='ptt_ended', result='complete')
    listen = dict(type='listen', burst_index=0, next_sequence=0)
    started = dict(type='burst_started', burst_id=burst, burst_index=0)
    raw = live.media(burst, 0, [(1000, b'x'), (1020, b'y'), (1040, b'z')])
    wire(5, 'receive', grant)
    wire(8, 'send', listen)
    wire(5, 'send', raw)
    wire(5, 'receive', ack)
    wire(8, 'receive', started)
    wire(8, 'receive', raw[:1]+b'\x02'+raw[2:])
    wire(8, 'send', listen)
    wire(8, 'receive', dict(type='pong', id=10))
    wire(8, 'send', dict(listen, next_sequence=1))
    wire(8, 'observer', dict(type='transport_closed', code=1001))
    wire(6, 'receive', dict(type='snapshot', generation=2, floor=floor))
    wire(7, 'send', listen)
    wire(7, 'observer', dict(type='writer_held', session='resumed', ordinal=1))
    wire(7, 'send', dict(listen, next_sequence=4))
    wire(7, 'receive', started)
    wire(7, 'receive', reset)
    wire(7, 'send', listen)
    wire(7, 'receive', started)
    wire(7, 'receive', raw[:1]+b'\x02'+raw[2:])
    wire(6, 'receive', ended)
    wire(7, 'receive', dict(type='burst_sealed', burst_id=burst, burst_index=0))
    registered = dict(burst_id=burst, sender=5, listener=8, resumed_sender=6, resumed_listener=7,
                      floor=floor, grant=grant, ack=ack, reset=reset, source_receipt=ended, close_code=1001)
    server = [dict(ordinal=1, action='registration_hold_enter', channel='V5REG', session='resumed',
                   registration=[0,0], revision=1, queue_bytes=1000),
              dict(ordinal=2, action='registration_hold_exit', channel='V5REG', session='resumed',
                   registration=None, revision=2, queue_bytes=100),
              dict(ordinal=3, action='invoke', session='resumed', binary=False, raw=json.dumps(reset))]
    return rows, server, registered


@pytest.mark.parametrize('fault', [None, 'duplicate', 'late_reset', 'inactive_reset', 'wrong_reregister',
                                  'old_media_after_reset', 'missing_hold', 'unchanged_revision'])
def test_registration_originals_reject_duplicate_order_and_inactive_reset(fault):
    boundary = load('test-headless-boundaries')
    rows, server, result = registration_originals(boundary.live, '30415263-7485-498a-9bcb-dcedfe0f1021')
    if fault == 'duplicate':
        rows.insert(6, copy.deepcopy(rows[5]))
    elif fault == 'late_reset':
        reset = rows.pop(15)
        rows.insert(18, reset)
    elif fault == 'inactive_reset':
        rows.pop(11)
    elif fault == 'wrong_reregister':
        rows[16]['raw'] = json.dumps(dict(type='listen', burst_index=1, next_sequence=0))
    elif fault == 'old_media_after_reset':
        rows.insert(16, copy.deepcopy(rows[18]))
    elif fault == 'missing_hold':
        server.pop(0)
    elif fault == 'unchanged_revision':
        server[1]['revision'] = 1
    for n, row in enumerate(rows, 1):
        row['ordinal'] = n
    def assess():
        boundary.assess_registration_wire(rows, result)
        boundary.assess_server_registration(server, rows, result)
    if fault is None:
        assess()
        for row in rows:
            row.pop('observed_boottime_ms', None)
        assess()
        marker = next(r for r in rows if r['direction'] == 'observer' and 'writer_held' in r['raw'])
        marker['raw'] = json.dumps(dict(type='writer_held', session='different', ordinal=1))
        with pytest.raises(AssertionError):
            boundary.assess_server_registration(server, rows, result)
    else:
        with pytest.raises(AssertionError):
            assess()


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', [None, 'pcm', 'encoded', 'generation', 'overlap', 'expiry_count',
                                  'source_result', 'floor', 'reset', 'forged_close', 'trace', 'forged_consumption'])
async def test_boundary_original_replay_requires_wire_pcm_trace_and_distinct_consumption(tmp_path, monkeypatch, fault):
    from test_debug_trace import controlled
    boundary, rows, _, queue = queue_originals()
    live = boundary.live
    traces = tmp_path / 'traces'
    cap = '10213243-5465-4768-98a9-bacbdcedfe0f'
    expiry = '20314253-6475-4879-89ba-cbdcedfe0f10'
    registration = '30415263-7485-498a-9bcb-dcedfe0f1021'
    def wire(peer, direction, raw, at=10000):
        rows.append(dict(ordinal=len(rows)+1, peer=peer, direction=direction, binary=isinstance(raw, bytes),
                         observed_boottime_ms=at, raw=base64.b64encode(raw).decode() if isinstance(raw, bytes) else raw))
    source = live.tone_pcm(24, varied=True)
    for name in ('source', 'consumed', 'independent'):
        (tmp_path / ('capacity-' + name + '.pcm')).write_bytes(source)
    packets = [bytes([n+1]) for n in range(24)]
    for n, packet in enumerate(packets):
        wire(4, 'send', live.media(cap, n, [(1000+20*n, packet)]))
    registration_rows, _, registered = registration_originals(live, registration)
    for row in registration_rows:
        wire(row['peer'], row['direction'], base64.b64decode(row['raw']) if row['binary'] else row['raw'])
    wire(9, 'receive', json.dumps(dict(type='snapshot', audio_policy=dict(audio_lifetime_ms=5000))))
    wire(9, 'send', json.dumps(dict(type='uplink_skip', burst_id=expiry, next_sequence=12)))
    statuses = {}
    for kind, burst in (('capacity', cap), ('sender_expiry', expiry)):
        trace, sink = controlled(traces, monkeypatch)
        alias = trace.alias('burst', burst)
        if kind == 'capacity':
            trace.emit('budget', 1, 1000, action='refused', bytes=640, used_bytes=24000, limit_bytes=24000)
            trace.emit('session', 1, 1000, action='resume_sent', generation=2)
            for action in ('reserve', 'stored'):
                trace.emit('custody', 1, 1000, action=action, burst=alias, epoch=0,
                           first_sequence=0, next_sequence=24, pcm_bytes=15360,
                           **(dict(resolved_next_sequence=0) if action == 'stored' else {}))
            for first, end in ((0, 12), (12, 24)):
                trace.emit('custody', 1, 1020, action='consumed', burst=alias, epoch=0,
                           first_sequence=first, next_sequence=end, pcm_bytes=640*(end-first))
        else:
            trace.emit('clock_sample', 1, 1000, action='frozen', burst=alias, offset_ms=0, error_ms=0)
            for n in range(12):
                trace.emit('producer', 1, 1000+20*n, action='enqueued', burst=alias, sequence=n,
                           ready_ms=1000+20*n, source_timestamp_ms=1000+20*n, payload_bytes=1)
            for n in range(12):
                trace.emit('recovery', 1, 7000, action='expired', burst=alias, first_sequence=n, next_sequence=n+1, pending_skip=n+1)
        await trace.close()
        status = trace.status()
        path = traces / status['segment_id'] / 'events.jsonl'
        path.parent.mkdir(parents=True)
        path.write_bytes(sink.getvalue())
        statuses[kind] = status
    identity = dict(kind='public-boundaries-v1', run_id=trace.config.run_id,
                    source_sha256='a'*64, method_sha256='b'*64, clock_domain='controlled_ms')
    capacity = dict(burst_id=cap, sender=4, frames=24, generation=2, prefix_end=12,
                    pcm_sha256=hashlib.sha256(source).hexdigest(),
                    encoded_sha256=hashlib.sha256(b''.join(packets)).hexdigest(), trace_status=statuses['capacity'])
    expired = dict(burst_id=expiry, status='interrupted', held=True, requested_frames=12, produced_frames=12, source_result='partial',
                   final_next_sequence=12, trace_status=statuses['sender_expiry'])
    result = dict(identity, execution_complete=True, queue=queue, capacity=capacity,
                  sender_expiry=expired, registration=registered)
    if fault == 'pcm':
        (tmp_path / 'capacity-consumed.pcm').write_bytes(source[:-640])
    elif fault == 'encoded':
        capacity['encoded_sha256'] = 'f'*64
    elif fault == 'generation':
        capacity['generation'] = 1
    elif fault == 'overlap':
        capacity['prefix_end'] = 13
    elif fault == 'expiry_count':
        expired['produced_frames'] = 11
    elif fault == 'source_result':
        expired['source_result'] = 'complete'
    elif fault == 'floor':
        registered['floor'] = dict(registered['floor'], lease_expires_at_ms=4001)
    elif fault == 'reset':
        registered['reset'] = dict(type='listen_ack')
    elif fault == 'forged_close':
        rows[:] = [r for r in rows if r['direction'] != 'observer']
    elif fault == 'trace':
        statuses['capacity']['complete'] = False
    elif fault == 'forged_consumption':
        path = traces / statuses['capacity']['segment_id'] / 'events.jsonl'
        data = [json.loads(line) for line in path.read_text().splitlines()]
        next(r for r in data if r['event'] == 'custody' and r['values']['action'] == 'stored')['values']['next_sequence'] = 1
        raw, updated = repack_debug(data, statuses['capacity'])
        path.write_bytes(raw)
        statuses['capacity'].update(updated)
    if fault is None:
        assert boundary.assess_boundary_originals(tmp_path, traces, rows, result, identity)['capacity_frames'] == 24
        timing = dict(identity, execution_complete=True, timing_only=True, queue=queue, sender_expiry=expired)
        timing_rows = [row for row in rows if row['peer'] in (queue['sender'], queue['healthy'], queue['slow'], 9)]
        facts = boundary.assess_boundary_originals(tmp_path, traces, timing_rows, timing, identity, timing_only=True)
        assert set(facts) == {'queue', 'sender_expired_frames'}
        assert facts['sender_expired_frames'] == 12
        with pytest.raises(AssertionError):
            boundary.assess_boundary_originals(tmp_path, traces, timing_rows, timing, identity)
        with pytest.raises(AssertionError):
            boundary.assess_boundary_originals(tmp_path, traces, timing_rows, dict(timing, registration=registered),
                                               identity, timing_only=True)
    else:
        with pytest.raises(AssertionError):
            boundary.assess_boundary_originals(tmp_path, traces, rows, result, identity)


@pytest.mark.asyncio
async def test_debug_checker_joins_identity_wire_terminal_and_custody(tmp_path, monkeypatch):
    live = load('test-headless-live')
    data, status, expected, wire, identity = await debug_sample(tmp_path, monkeypatch)
    raw, status = repack_debug(data, status)
    checked = live.check_debug_trace(raw, status, expected)
    assert checked[0]['values']['package_version'] == '0.1.1'
    data[0]['values']['package_version'] = '1.2.3'
    alternate, alternate_status = repack_debug(data, status)
    with pytest.raises(AssertionError):
        live.check_debug_trace(alternate, alternate_status, expected)
    live.check_debug_trace(alternate, alternate_status, dict(expected, package_version='1.2.3'))
    live.check_debug_sender(checked, identity, [wire], [(0, 900, b'\1'), (1, 920, b'\2')], 'sent', 2)
    live.check_debug_custody(checked, require_handler=True)


@pytest.mark.asyncio
async def test_debug_checker_rejects_structural_privacy_and_binding_corruption(tmp_path, monkeypatch):
    live = load('test-headless-live')
    data, status, expected, _, _ = await debug_sample(tmp_path, monkeypatch)
    raw, status = repack_debug(data, status)
    for broken in (raw[:-1], b'\n'.join(raw.splitlines()[1:]) + b'\n',
                   b'\n'.join(raw.splitlines()[:-1]) + b'\n',
                   b'\n'.join(raw.splitlines()[:5] + raw.splitlines()[6:]) + b'\n',
                   b'\n'.join(raw.splitlines()[:5] + list(reversed(raw.splitlines()[5:7])) + raw.splitlines()[7:]) + b'\n'):
        with pytest.raises((AssertionError, ValueError)):
            live.check_debug_trace(broken, status, expected)
    for key in ('run_id', 'source_sha256', 'method_sha256'):
        wrong = dict(expected, **{key: 'f' * 64 if key != 'run_id' else '11223344-5566-7788-99aa-bbccddeeff00'})
        with pytest.raises(AssertionError):
            live.check_debug_trace(raw, status, wrong)
    for key, value in [('audio', 'secret'), ('url', 'wss://secret'), ('sequence', True),
                       ('sequence', float('nan')), ('cause', 'secret_token')]:
        changed = copy.deepcopy(data)
        produced = next(v for v in changed if v['event'] == 'producer')
        produced['values'][key] = value
        malformed, final = repack_debug(changed, status)
        with pytest.raises((AssertionError, ValueError)):
            live.check_debug_trace(malformed, final, expected)
    wrong = dict(status, dropped=1)
    with pytest.raises(AssertionError):
        live.check_debug_trace(raw, wrong, expected)


@pytest.mark.asyncio
async def test_debug_semantics_reject_forged_labels_cursor_F_storage_and_consumption(tmp_path, monkeypatch):
    live = load('test-headless-live')
    data, status, expected, wire, identity = await debug_sample(tmp_path, monkeypatch)
    frames = [(0, 900, b'\1'), (1, 920, b'\2')]
    for event, action, field, wrong in [
        ('producer', 'enqueued', 'source_timestamp_ms', 901),
        ('terminal', 'local_result', 'final_next_sequence', 1),
        ('terminal', 'received', 'resolved_next_sequence', 3),
    ]:
        changed = copy.deepcopy(data)
        record = next(v for v in changed if v['event'] == event and v['values']['action'] == action)
        record['values'][field] = wrong
        raw, final = repack_debug(changed, status)
        parsed = live.check_debug_trace(raw, final, expected)
        with pytest.raises(AssertionError):
            live.check_debug_sender(parsed, identity, [wire], frames, 'sent', 2)
    changed = copy.deepcopy(data)
    reserve = next(i for i, v in enumerate(changed) if v['event'] == 'custody' and v['values']['action'] == 'reserve')
    changed[reserve], changed[reserve + 1] = changed[reserve + 1], changed[reserve]
    raw, final = repack_debug(changed, status)
    with pytest.raises(AssertionError, match='reservation'):
        live.check_debug_custody(live.check_debug_trace(raw, final, expected), require_handler=True)
    changed = copy.deepcopy(data)
    returned = next(i for i, v in enumerate(changed) if v['event'] == 'application')
    changed[returned], changed[returned + 1] = changed[returned + 1], changed[returned]
    raw, final = repack_debug(changed, status)
    with pytest.raises(AssertionError, match='handler'):
        live.check_debug_custody(live.check_debug_trace(raw, final, expected), require_handler=True)
    for wrong in (wire[:-1], wire[:-1] + b'\3'):
        with pytest.raises((AssertionError, struct.error)):
            live.check_debug_sender(data, identity, [wrong], frames, 'sent', 2)
    changed = copy.deepcopy(data)
    media = next(i for i, v in enumerate(changed) if v['event'] == 'send')
    labels = {k: changed[media]['values'][k] for k in ('burst', 'operation', 'request_seq', 'transport', 'epoch')}
    expired = dict(changed[media], event='recovery', values=dict(labels, action='expired',
                   first_sequence=0, next_sequence=1, pending_skip=1))
    skip = dict(changed[media], event='recovery', values=dict(labels, action='skip', next_sequence=1))
    changed.insert(media, expired)
    changed.insert(media + 2, skip)
    raw, final = repack_debug(changed, status)
    with pytest.raises(AssertionError):
        live.check_debug_sender(live.check_debug_trace(raw, final, expected), identity, [wire], frames, 'sent', 2)
    required = dict(expected, required_events=[('validation', 'rejected')])
    with pytest.raises(AssertionError, match='Required debug fact'):
        live.check_debug_trace(*repack_debug(data, status), required)
    reference = (ROOT / 'examples/qrz_bot/assets/QRZ.pcm').read_bytes()
    reference += bytes((-len(reference)) % 640)
    assert live.assert_audio(reference, reference, 'controlled reference') == pytest.approx(1)
    reversed_frames = b''.join(reversed([reference[n:n + 640] for n in range(0, len(reference), 640)]))
    for broken in (bytes(len(reference)), reversed_frames, reference[:-640]):
        with pytest.raises(AssertionError):
            live.assert_audio(reference, broken, 'controlled corrupt PCM')


def test_independent_live_wire_has_timestamp_and_rejects_v4():
    live = load('test-headless-live')
    identity = '00112233-4455-6677-8899-aabbccddeeff'
    expected = bytes.fromhex('050100112233445566778899aabbccddeeff000000000001'
                             '00010203040506070003aabbcc')
    assert live.media(identity, 0, [(283686952306183, bytes.fromhex('aabbcc'))]) == expected
    down = expected[:1] + b'\x02' + expected[2:]
    assert live.decode_downlink(down) == (identity, 0, (bytes.fromhex('aabbcc'),))
    for wrong in (b'\x04' + down[1:], down[:-1], down + b'x'):
        with pytest.raises((AssertionError, struct.error)):
            live.decode_downlink(wrong)


@pytest.mark.asyncio
async def test_peer_request_uses_recorded_clock_and_monotone_sequence():
    live = load('test-headless-live')
    peer = object.__new__(live.Peer)
    peer.sample = {'id': 7, 'client_receive_ms': 100}
    peer.request_seq = 0
    sent = []

    async def send(raw):
        sent.append(json.loads(raw))

    peer.send = send
    assert await peer.request() == 1
    assert await peer.request() == 2
    assert sent == [{'type': 'ptt_request', 'request_seq': n,
                     'clock_sample': {'id': 7, 'client_receive_ms': 100}} for n in (1, 2)]


@pytest.mark.asyncio
async def test_native_audio_adapter_preserves_decoder_and_detects_reset(monkeypatch, tmp_path):
    live = load('test-headless-live')
    monkeypatch.setitem(sys.modules, 'test', live)
    adapter = load('test-headless-audio')
    monkeypatch.setenv('ZENPTT_V5_NATIVE_DIRECTORY', str(tmp_path))

    class Encoder:
        def encode(self, pcm):
            return pcm[:1]

        def close(self):
            pass

    class Decoder:
        def __init__(self):
            self._state = 0

        def decode(self, packet):
            self._state += 1
            return bytes([self._state]) + packet * 639

        def close(self):
            self._state = None

    async def sleep_until(_deadline):
        await asyncio.Future()

    monkeypatch.setattr(adapter, 'OpusEncoder', Encoder)
    monkeypatch.setattr(adapter, 'OpusDecoder', Decoder)
    monkeypatch.setattr(adapter, 'HeadlessClient', partial(
        HeadlessClient, decoder_factory=Decoder, now_ms=lambda: 10000,
        sleep_until_ms=sleep_until))
    parse_control(await adapter.Socket().recv())
    await adapter.verify_resume_decoder()
    with pytest.raises(AssertionError, match='Resumed PCM differs'):
        await adapter.verify_resume_decoder(reset_decoder=True)
    for name in ('resume', 'new-burst', 'reset-decoder'):
        record = json.loads((tmp_path/name/'binding.json').read_bytes())
        assert record['case'] == name
        assert (tmp_path/name/'reference.pcm').read_bytes() == (tmp_path/'resume/reference.pcm').read_bytes()
    assert (tmp_path/'resume/received.pcm').read_bytes() == (tmp_path/'resume/reference.pcm').read_bytes()
    assert (tmp_path/'reset-decoder/received.pcm').read_bytes() != (tmp_path/'resume/reference.pcm').read_bytes()


@pytest.mark.asyncio
async def test_metadata_observer_never_answers_partial_or_repeated_input(monkeypatch, capsys):
    adapter = load('headless-tail-handler')
    monkeypatch.setenv('ZENPTT_PCM_PATH', 'controlled')
    monkeypatch.setenv('ZENPTT_SERVER_URL', 'ws://controlled')
    monkeypatch.setenv('ZENPTT_DEBUG_TRACE_DIRECTORY', '/controlled-traces')
    monkeypatch.setenv('ZENPTT_DEBUG_RUN_ID', '11111111-1111-4111-8111-111111111111')
    monkeypatch.setenv('ZENPTT_DEBUG_SOURCE_SHA256', 'a' * 64)
    monkeypatch.setenv('ZENPTT_DEBUG_METHOD_SHA256', 'b' * 64)
    response = PcmAudio(bytes(640))
    monkeypatch.setattr(adapter, 'load_pcm', lambda _: response)

    async def run(config, handler):
        assert config.client.debug_trace.directory == '/controlled-traces'
        assert config.client.debug_trace.run_id == '11111111-1111-4111-8111-111111111111'
        assert config.client.debug_trace.source_sha256 == 'a' * 64
        assert config.client.debug_trace.method_sha256 == 'b' * 64
        partial_input = ReceivedBurst('one', 0, PcmAudio(b''), (), (), 'session_lost',
                                      incomplete=True, source_result=None)
        result = await handler(partial_input)
        assert isinstance(result, NoResponse) and result.reason == 'incomplete_input'
        complete = ReceivedBurst('two', 1, PcmAudio(chunks=(bytes(320), bytes(320))), (), (),
                                 'complete', next_sequence=1, final_next_sequence=1,
                                 resolved_next_sequence=1, source_result='complete')
        assert await handler(complete) is response
        assert isinstance(await handler(complete), NoResponse)

    monkeypatch.setattr(adapter, 'run_bot', run)
    await adapter.main()
    rows = [json.loads(line.split(' ', 1)[1]) for line in capsys.readouterr().out.splitlines()]
    assert rows[0]['incomplete'] and rows[0]['source_result'] is None
    assert rows[1]['frames'] == 1 and rows[1]['closes_burst']


@pytest.mark.asyncio
async def test_proxy_classifies_v5_only(monkeypatch):
    proxy = load('headless-live-proxy')
    header = bytes.fromhex('050100112233445566778899aabbccddeeff000000140003')
    assert list(proxy.media_range(header, 1)) == [20, 21, 22]
    assert proxy.media_range(b'\x04' + header[1:], 1) is None
    captured = []
    proxy.capture = SimpleNamespace(record=lambda *values: captured.append(values))
    proxy.record_proxy(1, 'receive-up', header)
    assert captured == [(1, 'receive-up', header)]

    def failed(*_):
        raise OSError('controlled independent capture failure')

    proxy.capture = SimpleNamespace(record=failed)
    with pytest.raises(OSError):
        proxy.record_proxy(1, 'receive-up', header)
    assert proxy.capture_failed

    policy = json.loads((ROOT / 'tests/protocol_v5/policy.json').read_bytes())
    snapshot = json.dumps(dict(type='snapshot', resume_token='original', audio_policy=policy))
    resume = json.dumps(dict(type='resume', resume_token='original'))
    downlink = header[:1] + b'\x02' + header[2:]
    for mode in ('leave', 'expiry'):
        def clock():
            assert mode == 'expiry', 'Local membership loss must be independent of elapsed time'
            return now

        now = 0
        monkeypatch.setattr(proxy, 'time', SimpleNamespace(monotonic=clock))
        fault = proxy.Fault('downlink:20', mode)
        await fault.matches('down', snapshot)
        assert await fault.matches('down', downlink)
        echo = proxy.Fault('echo_bot', mode)
        assert await echo.select_echo_bot('{"type":"join_echo_bot"}')
        assert not await echo.select_echo_bot('{"type":"join_echo_bot"}')
        assert await echo.capture_echo_snapshot(snapshot)
        now = policy['resume_window_ms'] / 1000
        assert fault.blocks_reconnect() == (mode == 'expiry')
        assert await echo.blocks_echo_resume(resume) == (mode == 'expiry')
        now = (policy['resume_window_ms'] + 1) / 1000
        assert not fault.blocks_reconnect()
        assert not await echo.blocks_echo_resume(resume)


@pytest.mark.asyncio
async def test_contract_adapter_keeps_response_length_across_late_join_and_restart(monkeypatch):
    live = load('test-headless-live')
    monkeypatch.setitem(sys.modules, 'test', live)
    adapter = load('test-headless-contract')
    sent, replies, waits = [], [], []

    class Socket:
        async def send(self, raw):
            sent.append(raw)

        async def request(self):
            return 1

        async def recv(self):
            raise EOFError('controlled restart')

        async def close(self):
            pass

    joins = 0

    async def join():
        nonlocal joins
        joins += 1
        return Socket(), {'channel_incarnation_id': 'old' if joins <= 2 else 'new',
                          'participant_count': 3, 'eligible_from_index': 4}

    async def control(_socket, types, *_args):
        if types == {'ptt_granted'}:
            return {'burst_id': '00112233-4455-6677-8899-aabbccddeeff',
                    'burst_index': 0, 'clock_offset_ms': 0}
        if types == {'ptt_denied'}:
            return {'request_seq': 1, 'reason': 'channel_busy'}
        if types == {'ptt_ended'}:
            return {'state': 'sealed'}
        return next(events)

    events = iter([{'type': 'channel_state', 'participant_count': 3},
                   {'type': 'uplink_ack', 'next_sequence': 3}])

    async def sleep(delay):
        waits.append(delay)

    async def source(_socket, _codec, count, *, verify_input_pcm=False):
        assert verify_input_pcm == functional
        return {'burst_id': str(count)}

    async def response(_socket, reference, count, source_id):
        assert (reference, count) == ((bytes(640), 1) if functional else (None, None))
        replies.append(source_id)

    async def quiet(*_args):
        pass

    monkeypatch.setattr(adapter, 'join', join)
    monkeypatch.setattr(adapter, 'control_until', control)
    monkeypatch.setattr(adapter, 'send_source', source)
    monkeypatch.setattr(adapter, 'receive_qrz', response)
    monkeypatch.setattr(adapter, 'assert_quiet', quiet)
    monkeypatch.setattr(adapter, 'Codec', lambda: SimpleNamespace(encode_silence=lambda: b'opus'))
    monkeypatch.setattr(adapter, 'Path', lambda _: SimpleNamespace(read_bytes=lambda: bytes(640)))
    monkeypatch.setattr(adapter, 'time', SimpleNamespace(monotonic=lambda: 0))
    monkeypatch.setattr(adapter, 'elapsed_ms', lambda: 10000)
    monkeypatch.setattr(adapter.asyncio, 'sleep', sleep)
    functional = True
    await adapter.main()
    assert replies == ['32', '64'] and waits == [0.02, 0.02, 0.02]
    envelopes = [raw for raw in sent if isinstance(raw, bytes)]
    assert len(envelopes) == 1 and live.HEADER.unpack_from(envelopes[0])[-1] == 3
    functional = False
    joins = 0
    sent.clear()
    replies.clear()
    async def ready(_socket, _snapshot, count):
        assert count == 2
    monkeypatch.setattr(adapter, 'wait_for_participants', ready)
    await adapter.measure_restart()
    assert joins == 2 and replies == ['1', '1']
    assert [json.loads(raw)['type'] for raw in sent] == ['listen', 'listen']


@pytest.mark.asyncio
async def test_contract_peer_uses_shared_verified_endpoint(monkeypatch):
    configured = 'wss://configured.invalid/ws'
    calls, sent = [], []
    async def send(raw):
        sent.append(json.loads(raw))
    socket = SimpleNamespace(send=send)
    async def connect(url, **options):
        calls.append((url, options))
        return socket
    expected = {'type': 'snapshot'}
    async def until(actual, kinds):
        assert actual is socket and kinds == {'snapshot'}
        return expected
    peer = SimpleNamespace(WS_URL=configured, Codec=object, assert_quiet=None, connect=connect,
        control_until=until, elapsed_ms=None, media=None, receive_qrz=None, send_source=None, wait_for_participants=None)
    monkeypatch.setitem(sys.modules, 'test', peer)
    contract = load('test-headless-contract')
    monkeypatch.setattr(contract, 'time', SimpleNamespace(monotonic=lambda: 100))
    assert await contract.join() == (socket, expected)
    assert calls == [(configured, {'subprotocols': ['zenptt.v5'], 'open_timeout': 2, 'measure_pong': True})]
    monkeypatch.setattr(sys, 'argv', ['contract', '--functional-only'])
    assert await contract.join() == (socket, expected)
    assert calls[-1][1]['measure_pong'] is False
    assert sent == [{'type': 'join', 'channel': 'Test'}] * 2


def test_headless_fixture_sets_finite_capacity_before_existing_server_launcher(monkeypatch):
    text = (ROOT/'headless/compose.test.yaml').read_text(encoding='utf-8')
    section = text.split('  zenptt-server:', 1)[1].split('\n\n', 1)[0]
    argv = json.loads(next(line.split('command: ', 1)[1] for line in section.splitlines() if 'command: ' in line))
    assert argv[:2] == ['python', '-c']
    registry = SimpleNamespace(channel_audio_limit=1024**2, global_audio_limit=160*1024**2)
    app = SimpleNamespace(state=SimpleNamespace(session_manager=SimpleNamespace(registry=registry)))
    started = []
    def main():
        assert registry.channel_audio_limit == 16*1024**2
        assert registry.global_audio_limit == 160*1024**2
        started.append(True)
    monkeypatch.setitem(sys.modules, 'app.main', SimpleNamespace(app=app))
    monkeypatch.setitem(sys.modules, 'app.run', SimpleNamespace(main=main))
    exec(argv[2], {})
    assert started == [True]


@pytest.mark.asyncio
async def test_literal_source_reports_rejection_instead_of_waiting_for_impossible_ack(monkeypatch):
    live = load('test-headless-live')
    sent = []
    async def request():
        return 1
    async def send(raw):
        sent.append(raw)
    socket = SimpleNamespace(request=request, send=send)
    async def control(actual, wanted, *args):
        assert actual is socket
        if wanted == {'ptt_granted'}:
            return dict(type='ptt_granted', request_seq=1,
                        burst_id='00112233-4455-6677-8899-aabbccddeeff', clock_offset_ms=0)
        assert wanted == {'uplink_ack', 'audio_rejected', 'ptt_ended'}
        return dict(type='audio_rejected', reason='server_busy')
    monkeypatch.setattr(live, 'control_until', control)
    monkeypatch.setattr(live, 'time', SimpleNamespace(monotonic=lambda: 0))
    monkeypatch.setattr(live, 'elapsed_ms', lambda: 10000)
    with pytest.raises(AssertionError, match='Source stopped before ACK 1: audio_rejected server_busy'):
        await live.send_source(socket, SimpleNamespace(encode=lambda pcm: b'opus'), bytes(640))
    assert len(sent) == 1 and isinstance(sent[0], bytes)


def test_paired_audio_uses_complete_reference_and_rejects_corruptions():
    from array import array
    import random
    live = load('test-headless-live')
    original = (ROOT/'examples/qrz_bot/assets/QRZ.pcm').read_bytes()
    source = original + bytes((-len(original)) % 640)
    assert len(source) == live.DEBUG_OVERHEAD_FRAMES * 640
    assert live.assert_audio(source, source, 'exact') == pytest.approx(1)
    gain = array('h', (round(n*.7) for n in array('h', source))).tobytes()
    live.assert_audio(source, bytes(640)+gain[:-640], 'gain-delay')
    rng = random.Random(5)
    corruptions = dict(silence=bytes(len(source)), truncated=source[:-640],
        reordered=b''.join(source[n:n+640] for n in reversed(range(0, len(source), 640))),
        wrong_tone=live.tone_pcm(live.DEBUG_OVERHEAD_FRAMES, frequency=1200, varied=True),
        noise=array('h', (rng.randrange(-8000, 8001) for _ in range(len(source)//2))).tobytes())
    for label, pcm in corruptions.items():
        with pytest.raises(AssertionError):
            live.assert_audio(source, pcm, label)
    with pytest.raises(AssertionError, match='nonempty aligned'):
        live.correlation([], [])
    with pytest.raises(AssertionError, match='empty signal'):
        live.assert_audio(b'', b'', 'empty input')


def test_paired_audio_assessment_preserves_limits_and_rejects_bad_evidence():
    live = load('test-headless-live')
    rows = []
    for profile in ('normal', 'limited'):
        for pair in range(20):
            for debug in ([False, True] if pair % 2 == 0 else [True, False]):
                delay = 20 if debug else 0
                rows.append(dict(profile=profile, pair=pair, debug=debug, status='sent',
                    frames=live.DEBUG_OVERHEAD_FRAMES, produced_first_ns=1000000,
                    decoded_first_ns=1000000+delay*1000000, delay_ms=delay,
                    rss_bytes=1024**2, cpu_seconds=.01, payload_sha256='a'*64,
                    pcm_sha256='b'*64, trace_complete=True if debug else None))
    assert all(v['p95_additional_ms'] == 20 for v in live.assess_debug_overhead(rows).values())
    corruptions = [('frames', 10), ('pcm_sha256', 'c'*64), ('payload_sha256', 'c'*64),
                   ('rss_bytes', 128*1024**2), ('cpu_seconds', -1), ('trace_complete', False)]
    for key, value in corruptions:
        damaged = copy.deepcopy(rows)
        damaged[1][key] = value
        with pytest.raises(AssertionError):
            live.assess_debug_overhead(damaged)
    with pytest.raises(AssertionError):
        live.assess_debug_overhead(rows[:-1])
    late = copy.deepcopy(rows)
    for row in late:
        if row['debug']:
            row['decoded_first_ns'] += 1000000
            row['delay_ms'] += 1
    assessment = live.assess_debug_overhead(late)
    assert all(v['p95_additional_ms'] == 21 for v in assessment.values())
    saved = json.loads(json.dumps({'rows': late, 'assessment': assessment}))
    assert live.assess_debug_overhead(saved['rows']) == saved['assessment']


def test_wire_capture_retains_literal_bytes_and_exclusive_identity(tmp_path, monkeypatch):
    import base64
    import hashlib
    live = load('test-headless-live')
    monkeypatch.setattr(live, 'elapsed_ms', lambda: 123)
    path = tmp_path/'wire.jsonl'
    capture = live.WireCapture(path, {'run': 'literal'}, record_limit=2)
    assert capture.peer() == 1
    capture.record(1, 'send', 'text\n"\\\u0430')
    capture.record(1, 'receive', b'\x00\xff\n')
    raw = path.read_bytes()
    assert capture.file_bytes == len(raw)
    assert [r['ordinal'] for r in map(json.loads, raw.splitlines())] == [1, 2]
    assert json.loads(raw.splitlines()[0])['raw'] == 'text\n"\\\u0430'
    assert base64.b64decode(json.loads(raw.splitlines()[1])['raw']) == b'\x00\xff\n'
    with pytest.raises(ValueError, match='limit exceeded'):
        capture.record(1, 'send', 'overflow')
    assert path.read_bytes() == raw
    capture.close(True)
    receipt = json.loads(path.with_suffix('.jsonl.receipt.json').read_bytes())
    assert receipt['execution_complete'] is False
    assert receipt['file_bytes'] == len(raw) and receipt['record_limit'] == 2
    assert receipt['wire_sha256'] == hashlib.sha256(raw).hexdigest()
    with pytest.raises(FileExistsError):
        live.WireCapture(path, {})
    default = live.WireCapture(tmp_path/'default', {})
    assert default.record_limit == 20000 and live.DEBUG_OVERHEAD_WIRE_RECORD_LIMIT == 50000
    default.close(True)


def test_wire_capture_exact_byte_boundary_and_failure_latch(tmp_path, monkeypatch):
    live = load('test-headless-live')
    monkeypatch.setattr(live, 'elapsed_ms', lambda: 123)
    first = live.WireCapture(tmp_path/'first', {})
    first.record(1, 'send', 'escaped\n"\\\u0430')
    size = first.file_bytes
    first.close(True)
    monkeypatch.setattr(live, 'WIRE_FILE_LIMIT_BYTES', size)
    exact = live.WireCapture(tmp_path/'exact', {})
    exact.record(1, 'send', 'escaped\n"\\\u0430')
    assert exact.file_bytes == size
    exact.close(True)
    assert json.loads((tmp_path/'exact.receipt.json').read_bytes())['execution_complete'] is True
    monkeypatch.setattr(live, 'WIRE_FILE_LIMIT_BYTES', size-1)
    short = live.WireCapture(tmp_path/'short', {})
    with pytest.raises(ValueError, match='file limit'):
        short.record(1, 'send', 'escaped\n"\\\u0430')
    assert short.ordinal == 0 and (tmp_path/'short').read_bytes() == b''
    short.close(True)
    assert json.loads((tmp_path/'short.receipt.json').read_bytes())['execution_complete'] is False


@pytest.mark.parametrize('failure', ['write', 'flush', 'short'])
def test_wire_capture_io_failure_cannot_publish_complete(tmp_path, monkeypatch, failure):
    live = load('test-headless-live')
    monkeypatch.setattr(live, 'elapsed_ms', lambda: 1)
    capture = live.WireCapture(tmp_path/'wire', {})
    stream = capture.stream
    def write(raw):
        if failure == 'write':
            raise OSError('controlled write failure')
        if failure == 'short':
            return stream.write(raw[:3])
        return stream.write(raw)
    def flush():
        if failure == 'flush':
            raise OSError('controlled flush failure')
        stream.flush()
    capture.stream = SimpleNamespace(write=write, flush=flush, close=stream.close)
    with pytest.raises(OSError):
        capture.record(1, 'send', 'literal')
    assert capture.ordinal == capture.file_bytes == 0
    capture.close(True)
    assert json.loads((tmp_path/'wire.receipt.json').read_bytes())['execution_complete'] is False


@pytest.mark.asyncio
@pytest.mark.parametrize('code', [1000, 1001])
async def test_independent_peer_close_joins_tasks_and_preserves_requested_code(code):
    live = load('test-headless-live')
    entered, retired, blocked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def child():
        entered.set()
        try:
            await blocked.wait()
        finally:
            retired.set()
    task = asyncio.create_task(child())
    await entered.wait()
    closed = []
    async def close(**kwargs):
        assert retired.is_set() and task.done()
        closed.append(kwargs)
    peer = object.__new__(live.Peer)
    peer.tasks = [task]
    peer.socket = SimpleNamespace(close=close)
    live.RECEIVE_BACKLOG[id(peer)] = ['retained-control']
    try:
        if code == 1000:
            await peer.close()
        else:
            await peer.close(code=1001)
        assert closed == [dict(code=code)] and task.cancelled()
        assert id(peer) not in live.RECEIVE_BACKLOG
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        live.RECEIVE_BACKLOG.pop(id(peer), None)


@pytest.mark.asyncio
@pytest.mark.parametrize('normal', [True, False])
async def test_boundary_socket_iterator_captures_once_and_propagates_abnormal_close(normal):
    from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
    from websockets.frames import Close

    boundary = load('test-headless-boundaries')
    values, captured = ['{"type":"channel_state"}', b'literal-media'], []
    pending = iter(values)

    async def recv():
        value = next(pending, None)
        if value is not None:
            return value
        if normal:
            raise ConnectionClosedOK(Close(1000, ''), Close(1000, ''), True)
        raise ConnectionClosedError(None, None)

    socket = boundary.CapturedSocket(SimpleNamespace(subprotocol='zenptt.v5', recv=recv),
        SimpleNamespace(peer=lambda: 7, record=lambda *args: captured.append(args)))
    received = []
    async def consume():
        async for raw in socket:
            received.append(raw)
    if normal:
        await consume()
    else:
        with pytest.raises(ConnectionClosedError):
            await consume()
    assert received == values
    assert captured == [(7, 'receive', raw) for raw in values]


@pytest.mark.asyncio
async def test_boundary_socket_drives_actual_shared_receive_loop_and_custody():
    from websockets.exceptions import ConnectionClosedOK
    from websockets.frames import Close
    from v5_helpers import client, Socket, ID, INC
    from zenptt_headless.protocol import AudioFrame, DOWNLINK, encode_media, MediaEnvelope

    boundary = load('test-headless-boundaries')
    captured = []
    values = [json.dumps(dict(type='burst_started', burst_id=ID, burst_index=0)),
              encode_media(MediaEnvelope(DOWNLINK, ID, 0, (AudioFrame(10000, b'a'),))),
              json.dumps(dict(type='burst_sealed', burst_id=ID, burst_index=0,
                              result='complete', final_next_sequence=1, resolved_next_sequence=1))]
    class Peer(Socket):
        async def recv(self):
            if not self.inbound:
                raise ConnectionClosedOK(Close(1000, ''), Close(1000, ''), True)
            return await super().recv()
    c, _ = client()
    socket = boundary.CapturedSocket(Peer(values),
        SimpleNamespace(peer=lambda: 2, record=lambda *args: captured.append(args)))
    context = c._attach_transport(socket)
    c._ready.set()
    try:
        await c._receive_loop(context)
        event = await c.receive()
        assert event.complete_local_audio and event.audio.data == b'a' * 640
        assert c._listen_cursor == (1, 0) and c.consumed_cursor is None
        c.consumed(event)
        assert c.consumed_cursor == (INC, 0, 1)
        assert [row for row in captured if row[1] == 'receive'] == [(2, 'receive', raw) for raw in values]
    finally:
        await c.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['owned_normal', 'owned_abort', 'active_normal',
                                 'missing_disconnect', 'send_failure', 'upstream_abort', 'close_frame'])
async def test_late_relay_closure_requires_owned_stop_and_forwarded_disconnect(case, monkeypatch):
    from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
    from websockets.frames import Close

    live = load('test-headless-live')
    forwarded, blocked, stopping = asyncio.Event(), asyncio.Event(), asyncio.Event()
    if case != 'active_normal':
        stopping.set()
    sent, errors = [], []

    class Downstream:
        calls = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            self.calls += 1
            if case == 'missing_disconnect':
                raise ConnectionClosedOK(Close(1000, ''), Close(1000, ''), True)
            if self.calls == 1:
                return '{"type":"disconnect"}'
            if case == 'owned_abort':
                raise ConnectionClosedError(None, None)
            if case == 'close_frame':
                raise ConnectionClosedError(Close(1001, ''), None)
            await blocked.wait()

        async def send(self, raw):
            raise ConnectionClosedOK(Close(1000, ''), Close(1000, ''), True)

    class Upstream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            await forwarded.wait()
            if case == 'upstream_abort':
                raise ConnectionClosedError(None, None)
            if case in {'owned_abort', 'close_frame'}:
                await blocked.wait()
            return '{"type":"channel_state"}'

        async def send(self, raw):
            if case == 'send_failure':
                raise ConnectionClosedOK(Close(1000, ''), Close(1000, ''), True)
            sent.append(raw)
            forwarded.set()

    class Context:
        async def __aenter__(self):
            return Upstream()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(live, 'websocket_connect', lambda *args, **kwargs: Context())
    monkeypatch.setattr(live, 'check_peer_connection', lambda *args: None)
    await live.relay_late_delivery(Downstream(), None, errors, stopping)
    expected = ([] if case in {'owned_normal', 'owned_abort'} else
                ['ConnectionClosedError' if case in {'upstream_abort', 'close_frame'} else 'ConnectionClosedOK'])
    assert errors == expected
    assert sent == ([] if case in {'send_failure', 'missing_disconnect'} else ['{"type":"disconnect"}'])


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['owned_stop', 'active', 'missing_disconnect',
                                 'upstream', 'send_failure', 'close_frame'])
async def test_paired_relay_only_accepts_owned_abort_after_forwarded_disconnect(case):
    import ast
    from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
    from websockets.frames import Close
    tree = ast.parse((ROOT/'scripts/test-headless-live.py').read_text(encoding='utf-8'))
    owner = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'run_debug_overhead')
    relay = next(n for n in owner.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'relay')
    sent, captured, errors = [], [], []
    forwarded = asyncio.Event()
    blocked = asyncio.Event()
    calls = 0
    async def downstream_recv():
        nonlocal calls
        calls += 1
        if calls == 1 and case != 'missing_disconnect':
            return '{"type":"disconnect"}'
        if case == 'upstream':
            await blocked.wait()
        raise ConnectionClosedError(Close(1001, 'fixture') if case == 'close_frame' else None, None)
    async def upstream_recv():
        if case == 'upstream':
            await forwarded.wait()
            raise ConnectionClosedError(None, None)
        await blocked.wait()
    async def upstream_send(raw):
        if case == 'send_failure':
            raise ConnectionClosedError(None, None)
        sent.append(raw)
        forwarded.set()
    class Context:
        async def __aenter__(self):
            return SimpleNamespace(recv=upstream_recv, send=upstream_send)
        async def __aexit__(self, *args):
            return False
    namespace = dict(asyncio=asyncio, json=json, comparison_stopping=case != 'active',
        ConnectionClosedError=ConnectionClosedError, ConnectionClosedOK=ConnectionClosedOK,
        WIRE_CAPTURE=SimpleNamespace(peer=lambda: 3, record=lambda *args: captured.append(args)),
        websocket_connect=lambda *args, **kwargs: Context(), WS_URL='unused',
        check_peer_connection=lambda *args: None, uplinks={}, limited=False, relay_errors=errors)
    exec(compile(ast.Module(body=[relay], type_ignores=[]), 'actual-paired-relay', 'exec'), namespace)
    await namespace['relay'](SimpleNamespace(recv=downstream_recv, send=lambda raw: None))
    assert errors == ([] if case == 'owned_stop' else ['ConnectionClosedError'])
    assert len(captured) == (0 if case == 'missing_disconnect' else 1)
    if case == 'owned_stop':
        assert sent == ['{"type":"disconnect"}']
