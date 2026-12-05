"""Independent protocol client for containerized headless bot acceptance."""

from __future__ import annotations

import asyncio
from array import array
import base64
import ctypes
import ctypes.util
import json
import hashlib
import math
import os
import ssl
from pathlib import Path
import struct
import sys
import time
import uuid

from websockets.asyncio.client import connect as websocket_connect
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK

HEADER = struct.Struct("!BB16sIH")
ENTRY = struct.Struct("!QH")
RECEIVE_BACKLOG: dict[int, list[str | bytes]] = {}
WS_URL = os.environ.get("ZENPTT_LIVE_WS_URL", "wss://headless.test/ws")
FRAME_DURATION_MS = 20
ACK_WINDOW_FRAMES = 25
DEBUG_OVERHEAD_FRAMES = 139
# Protocol v5 permits a 24-byte envelope and a 10-byte entry header with
# a 1275-byte Opus packet every 20 ms. Give that wire load one frame interval.
LIMITED_V5_BYTES_PER_SECOND = (24 + 10 + 1275) * (1000 // FRAME_DURATION_MS)
WIRE_RECORD_LIMIT = 20000
DEBUG_OVERHEAD_WIRE_RECORD_LIMIT = 50000
WIRE_FILE_LIMIT_BYTES = 64 * 1024 * 1024
WIRE_CAPTURE = None
_native_audio_count = 0
RETURNED_ENTRIES = set()

# Independent schema oracle from HEADLESS_DEBUG_CONTRACT, not a product import.
DEBUG_FIELDS = {
    'trace_start': 'source_sha256 method_sha256 package_version mode',
    'trace_limits': 'queue_slots record_bytes file_bytes streams drain_ms',
    'trace_end': 'attempted written dropped rejected errors last_data_ordinal open_streams cause',
    'stream_open': 'role', 'stream_close': 'cause pending_events retained_frames',
    'policy_applied': 'audio_lifetime_ms group_frames initial_lease_ms active_lease_ms max_burst_ms resume_window_ms',
    'validation': 'direction category message_type size_bytes accepted cause',
    'session': 'resuming eligible_from_index next_burst_index revision',
    'heartbeat': 'ping_id c1 deadline_ms',
    'clock_sample': 'ping_id c1 s2 s3 c4 offset_ms error_ms',
    'floor': 'grant_ms lease_ms burst_deadline_ms released_at_ms drain_until_ms',
    'producer': 'sequence ready_ms source_timestamp_ms payload_bytes produced_frames requested_frames final_next_sequence interrupted',
    'group': 'first_sequence next_sequence count bytes send_after_ms',
    'send': 'call_id category message_type first_sequence next_sequence bytes',
    'recovery': 'first_sequence next_sequence ack_next pending_skip produced_frames final_next_sequence',
    'terminal': 'state result final_next_sequence resolved_next_sequence produced_frames requested_frames interrupted status',
    'listen': 'next_sequence resolved_next_sequence',
    'custody': 'first_sequence next_sequence resolved_next_sequence final_next_sequence pcm_bytes incomplete closes_burst',
    'decode': 'sequence pcm_bytes',
    'budget': 'bytes used_bytes limit_bytes owner_alias shared',
    'application': 'source_burst response_operation first_sequence next_sequence pcm_bytes status',
    'supervisor': 'child_stream active retiring',
    'shutdown': 'pending_events retained_frames',
}
DEBUG_ACTIONS = {
    'session': 'attempt_reserved attached join_sent resume_sent snapshot_applied resume_rejected lost detached stale_callback',
    'heartbeat': 'ping pong timeout ignored', 'clock_sample': 'accepted rejected frozen invalidated',
    'floor': 'request cancel grant denial release producer_stop', 'producer': 'ready enqueued closed',
    'group': 'selected waiting', 'send': 'call return throw suppressed',
    'recovery': 'expired refused retry skip ack transport_replay',
    'terminal': 'received ignored local_result', 'listen': 'register reset advance excluded',
    'custody': 'reserve refused stored replay gap transfer retained consumed lost',
    'decode': 'start complete loss closed', 'budget': 'reserve refused admit release',
    'application': 'queued handler_enter handler_return response_queued response_send outcome retained',
    'supervisor': 'assignment_started revoked retiring joined failed stopping',
    'shutdown': 'requested cancelled client_stopped pending_transferred discarded complete',
}
DEBUG_CAUSES = frozenset(('normal disabled cancelled client_stopped session_lost session_changed '
    'clock_discontinuity invalid_clock invalid_message invalid_media invalid_timestamp expired server_busy '
    'unknown_burst payload_mismatch channel_busy clock_sync_required released lease_expired max_duration '
    'disconnected transport_lost resume_expired generation_exhausted counter_exhausted request_timeout '
    'write_timeout heartbeat_timeout stale_callback revoked producer_cancelled encoding_or_clock_error '
    'producer_stop full wait_elapsed byte_limit replay waiting explicit_discard queue_full capacity '
    'decode_error handler_error handler_timeout no_response complete partial intake_refused application_loss '
    'listen_reset burst_gaps unknown_total other_local_error shutdown stop reset unconfirmed not_ready '
    'socket_error invalid_resume invalid_generation invalid_channel not_member not_owner burst_limit '
    'sequence_limit invalid_sequence invalid_request floor_revoked result_expired range_refused before_grant '
    'clock_error timestamp_error resume_rejected invalid_token stale_generation invalid_state result_unavailable '
    'invalid_range canceled duration_limit member_left not_received not_eligible invalid_cursor '
    'production_deadline grant_timeout result_timeout encoding_or_protocol_error encoding_error '
    'capacity_exhausted decode_failure collector_cancelled handler_cancelled handler_failure rendering_failure '
    'send_cancelled response_capacity handler_declined invalid_response session_reset').split())
DEBUG_ENUMS = {
    'role': 'client supervisor', 'mode': 'debug', 'direction': 'in out', 'category': 'control media',
    'state': 'draining sealed', 'result': 'complete partial end_missing canceled session_lost',
    'status': 'sent interrupted denied rejected no_response handler_failed response_sent response_failed custody_lost unconfirmed failed retained intake_refused',
    'message_type': 'join join_echo join_echo_bot echo_join resume disconnect ping pong snapshot resume_rejected channel_state ptt_request ptt_cancel ptt_granted ptt_denied ptt_release burst_end burst_start burst_started burst_released burst_gaps burst_sealed ptt_ended uplink_ack uplink_skip audio_rejected listen listen_ack listen_reset downlink_gap error',
}


def _debug_hex(value, length):
    return type(value) is str and len(value) == length and all(c in '0123456789abcdef' for c in value)


def _debug_json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            assert key not in result, 'Duplicate debug key'
            result[key] = value
        return result

    def reject(_):
        raise AssertionError('Noninteger debug number')

    return json.loads(raw, object_pairs_hook=unique, parse_float=reject, parse_constant=reject)


def check_debug_trace(raw, status, expected):
    """Validate original bytes + independent final status against an outer binding."""
    assert type(raw) is bytes and raw.endswith(b'\n'), 'Truncated debug trace'
    assert len(raw) <= 64 * 1024 * 1024 and len(raw.splitlines()) > 3
    for key in ('run_id', 'source_sha256', 'method_sha256'):
        assert key in expected
    assert _debug_hex(expected['source_sha256'], 64) and _debug_hex(expected['method_sha256'], 64)
    assert str(uuid.UUID(expected['run_id'])) == expected['run_id']
    data, active, opened = [], set(), set()
    top = {'schema', 'run_id', 'segment_id', 'ordinal', 'stream', 'component',
           'clock_domain', 'at_ms', 'event', 'values'}
    common = set('epoch transport generation operation request_seq incarnation burst burst_index clock_valid'.split())
    aliases = {'incarnation', 'burst', 'source_burst', 'owner_alias'}
    booleans = {'accepted', 'resuming', 'interrupted', 'incomplete', 'closes_burst', 'shared', 'clock_valid'}
    nullable = {'result', 'final_next_sequence', 'send_after_ms'}
    segment = None
    for ordinal, line in enumerate(raw.splitlines(), 1):
        assert len(line) + 1 <= 2048
        record = _debug_json(line)
        assert type(record) is dict and set(record) == top
        assert type(record['schema']) is int and record['schema'] == 1
        assert type(record['ordinal']) is int and record['ordinal'] == ordinal
        assert record['run_id'] == expected['run_id']
        assert str(uuid.UUID(record['segment_id'])) == record['segment_id']
        segment = segment or record['segment_id']
        assert segment == record['segment_id']
        assert type(record['stream']) is int and 1 <= record['stream'] <= (1 << 53) - 1
        assert type(record['at_ms']) is int and 0 <= record['at_ms'] <= (1 << 53) - 1
        assert record['clock_domain'] == expected.get('clock_domain', 'boottime_ms')
        assert record['component'] in {'client', 'supervisor', 'trace'}
        event, values = record['event'], record['values']
        assert type(event) is str and event in DEBUG_FIELDS
        assert type(values) is dict and len(values) <= 16
        allowed = common | set(DEBUG_FIELDS[event].split())
        if event in DEBUG_ACTIONS:
            allowed |= {'action', 'cause'}
            assert values.get('action') in DEBUG_ACTIONS[event].split()
        assert values.keys() <= allowed
        for key, value in values.items():
            if value is None:
                assert key in nullable
            elif key in booleans:
                assert type(value) is bool
            elif key in aliases:
                assert _debug_hex(value, 32)
            elif key == 'cause':
                assert value in DEBUG_CAUSES
            elif key == 'action':
                assert value in DEBUG_ACTIONS[event].split()
            elif key in DEBUG_ENUMS:
                assert value in DEBUG_ENUMS[key].split()
            elif key in {'source_sha256', 'method_sha256'}:
                assert _debug_hex(value, 64) and value == expected[key]
            elif key == 'package_version':
                assert value == expected.get('package_version', '0.1.1')
            else:
                assert type(value) is int and (-((1 << 53) - 1) if key == 'offset_ms' else 0) <= value <= (1 << 53) - 1
        if event == 'stream_open':
            assert record['stream'] not in opened and 'role' in values
            active.add(record['stream'])
            opened.add(record['stream'])
            assert len(active) <= 17
        elif event == 'stream_close':
            assert record['stream'] in active
            active.remove(record['stream'])
        elif not event.startswith('trace_'):
            assert record['stream'] in active
        data.append(record)
    assert not active and data[0]['event'] == 'trace_start' and data[-1]['event'] == 'trace_end'
    assert set(data[0]['values']) == {'source_sha256', 'method_sha256', 'package_version', 'mode'}
    limits = [v['values'] for v in data if v['event'] == 'trace_limits']
    assert limits == [dict(queue_slots=2048, record_bytes=2048, file_bytes=67108864, streams=17, drain_ms=500)]
    assert status['segment_id'] == segment and status['file_bytes'] == len(raw)
    for key in ('file_bytes', 'attempted', 'written', 'last_data_ordinal'):
        assert type(status[key]) is int
    for key in ('closed', 'complete'):
        assert status[key] is True
    assert status['enabled'] is False and status['writer_alive'] is False
    assert status['failure_code'] is None and 'previous_failure' not in status
    end = data[-1]['values']
    assert end['cause'] == 'normal'
    for key in ('dropped', 'rejected', 'errors'):
        assert type(status[key]) is int and status[key] == end[key] == 0
    assert end['open_streams'] == 0
    assert status['attempted'] == end['attempted'] == end['last_data_ordinal'] == len(data) - 1
    assert status['last_data_ordinal'] == len(data) - 1
    assert status['written'] == len(data) and end['written'] == len(data) - 1
    for name, action in expected.get('required_events', ()):
        assert any(v['event'] == name and v['values'].get('action') == action for v in data), 'Required debug fact missing'
    return data


def debug_alias(run_id, kind, identity):
    assert str(uuid.UUID(identity)) == identity and kind in ('burst', 'incarnation')
    return hashlib.sha256((run_id + ':' + kind + ':' + identity).encode('ascii')).hexdigest()[:32]


def check_debug_sender(data, burst_id, wire, expected_frames, expected_status, expected_final):
    """Join production facts to an independent literal/native wire/PCM assertion."""
    alias = debug_alias(data[0]['run_id'], 'burst', burst_id)
    selected = [v for v in data if v['values'].get('burst') == alias]
    produced = [v['values'] for v in selected if v['event'] == 'producer' and v['values']['action'] == 'enqueued']
    assert [v['sequence'] for v in produced] == list(range(len(produced)))
    terminal = [v['values'] for v in selected if v['event'] == 'terminal' and v['values']['action'] == 'local_result']
    assert len(terminal) == 1 and terminal[0]['status'] == expected_status
    assert terminal[0]['final_next_sequence'] == expected_final
    assert terminal[0]['produced_frames'] == len(produced)
    if expected_status == 'sent':
        assert terminal[0]['interrupted'] is False and expected_final == len(produced)
        assert terminal[0]['requested_frames'] == expected_final and terminal[0]['result'] == 'complete'
    expected = {sequence: (label, packet) for sequence, label, packet in expected_frames}
    assert len(expected) == len(expected_frames)
    assert produced and expected and expected.keys() <= {v['sequence'] for v in produced}
    frozen = [v['values'] for v in selected if v['event'] == 'clock_sample'
              and v['values']['action'] == 'frozen']
    assert frozen and all(v['offset_ms'] == frozen[0]['offset_ms'] for v in frozen)
    assert all(v['source_timestamp_ms'] == v['ready_ms'] + frozen[0]['offset_ms'] for v in produced)
    observed = {}
    for raw in wire:
        assert type(raw) is bytes and 24 <= len(raw) <= 4096 and raw[:2] == b'\x05\x01'
        assert raw[2:18].hex() == burst_id.replace('-', '')
        first, count = struct.unpack('>IH', raw[18:24])
        assert 1 <= count <= 50
        offset = 24
        for sequence in range(first, first + count):
            label, size = struct.unpack('>QH', raw[offset:offset + 10])
            offset += 10
            packet = raw[offset:offset + size]
            offset += size
            assert 1 <= size <= 1275 and len(packet) == size
            assert expected[sequence] == (label, packet)
            assert (produced[sequence]['source_timestamp_ms'], produced[sequence]['payload_bytes']) == (label, size)
            assert observed.setdefault(sequence, (label, packet)) == (label, packet)
        assert offset == len(raw)
        calls = [v['values'] for v in selected if v['event'] == 'send' and v['values']['action'] == 'call'
                 and v['values'].get('category') == 'media' and v['values']['first_sequence'] == first
                 and v['values']['next_sequence'] == first + count and v['values']['bytes'] == len(raw)]
        assert calls, 'Wire without corresponding API call'
    assert observed == expected
    pending_skip = announced_skip = 0
    calls = set()
    for v in selected:
        if v['event'] == 'recovery' and v['values']['action'] == 'expired':
            pending_skip = max(pending_skip, v['values']['pending_skip'])
        if v['event'] == 'recovery' and v['values']['action'] == 'skip':
            announced_skip = v['values']['next_sequence']
            assert announced_skip >= pending_skip
        if v['event'] == 'send' and v['values'].get('category') == 'media':
            key = (v['values']['transport'], v['values']['call_id'])
            if v['values']['action'] == 'call':
                assert key not in calls and pending_skip <= announced_skip
                assert v['values']['first_sequence'] >= pending_skip
                calls.add(key)
            elif v['values']['action'] in {'return', 'throw'}:
                assert key in calls
        if v['event'] == 'recovery' and v['values']['action'] == 'ack':
            assert v['values']['ack_next'] <= len(produced)
        if v['event'] == 'terminal' and v['values']['action'] == 'received':
            assert v['values']['resolved_next_sequence'] <= len(produced)


def check_debug_custody(data, *, require_handler=False):
    """Store requires reserved capacity; application consumption needs actual handling."""
    reserved, stored, returned = set(), set(), set()
    for record in data:
        values = record['values']
        base = (record['stream'], values.get('epoch'), values.get('burst'))
        if record['event'] == 'application' and values['action'] == 'handler_return':
            returned.add((record['stream'], values.get('epoch'), values.get('source_burst'),
                          values['first_sequence'], values['next_sequence']))
        if record['event'] != 'custody':
            continue
        action = values['action']
        if action in {'reserve', 'stored', 'gap', 'consumed'}:
            first, end = values['first_sequence'], values['next_sequence']
            assert 0 <= first <= end <= (1 << 32) - 1 and end - first <= 3000
            keys = {(*base, sequence) for sequence in range(first, end)}
            if action == 'reserve':
                reserved.update(keys)
            elif action in {'stored', 'gap'}:
                assert keys <= reserved, 'Storage before reservation'
                stored.update(keys)
                if action == 'stored':
                    assert values['resolved_next_sequence'] == first
            else:
                assert keys <= stored, 'Consumption without accepted custody'
                if require_handler:
                    assert (*base, first, end) in returned, 'Consumption before handler return'


class WireCapture:
    """Retain originals before parsing or handing bytes to the socket API."""

    def __init__(self, path, identity, *, record_limit=WIRE_RECORD_LIMIT, observe_time=True):
        if type(record_limit) is not int or record_limit < 1:
            raise ValueError('Independent wire record limit must be a positive integer')
        self.path = Path(path)
        self.identity = identity
        self.record_limit = record_limit
        self.observe_time = observe_time
        self.stream = self.path.open('xb')
        self.ordinal = 0
        self.peers = 0
        self.file_bytes = 0
        self.failed = False

    def peer(self):
        self.peers += 1
        return self.peers

    def record(self, peer, direction, raw):
        try:
            if self.failed or self.ordinal >= self.record_limit:
                raise ValueError('Independent wire capture limit exceeded; no records may be dropped')
            binary = isinstance(raw, bytes)
            row = dict(ordinal=self.ordinal + 1, peer=peer, direction=direction, binary=binary,
                       raw=base64.b64encode(raw).decode() if binary else raw)
            if self.observe_time:
                row['observed_boottime_ms'] = elapsed_ms()
            line = (json.dumps(row, separators=(',', ':'))+'\n').encode('utf-8')
            if self.file_bytes + len(line) > WIRE_FILE_LIMIT_BYTES:
                raise ValueError('Independent wire file limit exceeded; no records may be dropped')
            if self.stream.write(line) != len(line):
                raise OSError('Incomplete independent wire write')
            self.stream.flush()
            self.ordinal += 1
            self.file_bytes += len(line)
        except Exception:
            self.failed = True
            raise

    def close(self, complete):
        self.stream.close()
        value = dict(media_protocol='zenptt.v5', identity=self.identity,
            execution_complete=complete and not self.failed, observer_closed=True, dropped_records=0,
            records=self.ordinal, peers=self.peers,
            record_limit=self.record_limit, file_limit_bytes=WIRE_FILE_LIMIT_BYTES,
            file_bytes=self.path.stat().st_size,
            wire_sha256=hashlib.sha256(self.path.read_bytes()).hexdigest())
        with self.path.with_suffix(self.path.suffix+'.receipt.json').open('x', encoding='utf-8') as output:
            json.dump(value, output, indent=2, sort_keys=True)
            output.write('\n')


def wire_capture():
    global WIRE_CAPTURE
    if WIRE_CAPTURE is None and os.environ.get('ZENPTT_V5_NATIVE_DIRECTORY'):
        directory=Path(os.environ['ZENPTT_V5_NATIVE_DIRECTORY'])/('peer-'+uuid.uuid4().hex)
        directory.mkdir()
        identity=dict(json.loads(os.environ['ZENPTT_V5_NATIVE_IDENTITY']),media_protocol='zenptt.v5',
            format_version=1,kind='peer',case=os.environ['ZENPTT_V5_CAPTURE_CASE'],argv=sys.argv[1:])
        (directory/'identity.json').write_text(json.dumps(identity))
        WIRE_CAPTURE=WireCapture(directory/'wire.jsonl',identity)
    if WIRE_CAPTURE is None and os.environ.get('ZENPTT_V5_WIRE'):
        identity = json.loads(Path(os.environ['ZENPTT_V5_WIRE_IDENTITY']).read_bytes())
        if (identity.get('media_protocol') != 'zenptt.v5'
                or any(not identity.get(key) for key in ('job_id', 'source_sha256', 'discovery_sha256', 'candidate_sha256'))):
            raise ValueError('Independent wire capture requires frozen same-job identities')
        WIRE_CAPTURE = WireCapture(os.environ['ZENPTT_V5_WIRE'], identity)
    return WIRE_CAPTURE


def retain_live_audio(event, raw, **values):
    global _native_audio_count
    capture=wire_capture()
    if capture is None or capture.identity.get('kind')!='peer':
        return
    _native_audio_count+=1
    name=str(_native_audio_count)+'.pcm'
    directory=capture.path.parent
    (directory/name).write_bytes(raw)
    with (directory/'audio.jsonl').open('a',encoding='utf-8') as stream:
        stream.write(json.dumps(dict(values,event=event,ordinal=_native_audio_count,pcm=name,
            pcm_sha256=hashlib.sha256(raw).hexdigest(),pcm_bytes=len(raw)))+'\n')


def elapsed_ms():
    if hasattr(time, 'CLOCK_BOOTTIME'):
        return time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000
    return time.monotonic_ns() // 1_000_000


def assess_late_delivery(rows, burst_id, frame_count, lifetime_ms):
    """Join independent original labels/bytes and both relay boundaries."""
    source_frames = {}
    for row in rows:
        if not row['binary'] or row['direction'] != 'send':
            continue
        raw = base64.b64decode(row['raw'], validate=True)
        assert raw[:2] == b'\x05\x01', 'Invalid source direction/version'
        actual_burst, first, payloads = decode_downlink(raw[:1] + b'\x02' + raw[2:])
        assert actual_burst == burst_id
        offset = HEADER.size
        for index, packet in enumerate(payloads):
            stamp, size = ENTRY.unpack_from(raw, offset)
            assert first + index not in source_frames, 'Duplicate source identity'
            source_frames[first + index] = (stamp, packet)
            offset += ENTRY.size + size
    assert set(source_frames) == set(range(frame_count)), 'Missing source wire original/tail'
    received = [r for r in rows if r['binary'] and r['direction'] == 'late-receive']
    forwarded = [r for r in rows if r['binary'] and r['direction'] == 'late-forward']
    replayed = [r for r in rows if r['binary'] and r['direction'] == 'late-replay']
    assert received and len(received) == len(forwarded) == len(replayed), 'Missing late wire original'
    packets, labels = [], []
    for before, after, replay in zip(received, forwarded, replayed):
        assert before['raw'] == after['raw'] == replay['raw'], 'Changed late wire identity/content'
        raw = base64.b64decode(before['raw'], validate=True)
        actual_burst, first, payloads = decode_downlink(raw)
        assert actual_burst == burst_id and first == len(packets), 'Late wire order/identity'
        offset = HEADER.size
        stamps = []
        for index, packet in enumerate(payloads):
            stamp, size = ENTRY.unpack_from(raw, offset)
            assert size == len(packet)
            assert source_frames[first + index] == (stamp, packet), 'Changed source labels/content'
            stamps.append(stamp)
            offset += ENTRY.size + size
        assert before['observed_boottime_ms'] <= min(stamps) + lifetime_ms, 'Missing pre-H relay witness'
        assert after['observed_boottime_ms'] > max(stamps) + lifetime_ms, 'Delivery did not cross H'
        assert replay['observed_boottime_ms'] >= after['observed_boottime_ms'], 'Replay precedes delivery'
        packets.extend(payloads)
        labels.extend(stamps)
    assert len(packets) == frame_count, 'Missing late final tail'
    return packets, labels


async def relay_late_delivery(downstream, capture, relay_errors, stopping):
    queue = asyncio.Queue(maxsize=16)  # Twelve frames plus start/seal; <= 16 * 4096 bytes.
    disconnect_forwarded = False
    try:
        async with websocket_connect(WS_URL, subprotocols=['zenptt.v5'], max_size=4096,
                                     ping_interval=None, compression=None, close_timeout=1) as upstream:
            check_peer_connection(upstream, WS_URL)
            async def up():
                nonlocal disconnect_forwarded
                try:
                    async for raw in downstream:
                        await upstream.send(raw)
                        if isinstance(raw, str) and json.loads(raw)['type'] == 'disconnect':
                            disconnect_forwarded = True
                except ConnectionClosedError as error:
                    if not (stopping.is_set() and disconnect_forwarded
                            and error.rcvd is None and error.sent is None):
                        raise
            lifetime_ms = None
            async def down():
                nonlocal lifetime_ms
                async for raw in upstream:
                    if isinstance(raw, str):
                        control = json.loads(raw)
                        if control['type'] == 'snapshot':
                            lifetime_ms = control['audio_policy']['audio_lifetime_ms']
                    if isinstance(raw, bytes) or json.loads(raw)['type'] in {
                        'burst_started', 'burst_gaps', 'burst_sealed'}:
                        if isinstance(raw, bytes):
                            capture.record(0, 'late-receive', raw)
                        queue.put_nowait(raw)
                    else:
                        # Heartbeat remains valid during the media hold. This
                        # observer doesn't change the product's ordered writer.
                        await downstream.send(raw)
            async def deliver():
                while True:
                    raw = await queue.get()
                    if isinstance(raw, bytes):
                        _, _, packets = decode_downlink(raw)
                        offset = HEADER.size
                        stamps = []
                        for packet in packets:
                            stamp, size = ENTRY.unpack_from(raw, offset)
                            stamps.append(stamp)
                            offset += ENTRY.size + size
                        assert lifetime_ms is not None, "Missing policy before media"
                        deadline = max(stamps) + lifetime_ms + 1
                        while elapsed_ms() < deadline:
                            await asyncio.sleep((deadline - elapsed_ms()) / 1000)
                        capture.record(0, 'late-forward', raw)
                        await downstream.send(raw)
                        capture.record(0, 'late-replay', raw)
                        await downstream.send(raw)
                    else:
                        await downstream.send(raw)
            tasks = [asyncio.create_task(up()), asyncio.create_task(down()), asyncio.create_task(deliver())]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    await task
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except Exception as error:
        # A public close can race the final forwarded control after owned stop.
        # Earlier normal closes and every abnormal remote/send failure still fail.
        if not (isinstance(error, ConnectionClosedOK) and stopping.is_set()
                and disconnect_forwarded):
            relay_errors.append(type(error).__name__)


async def run_late_delivery():
    """One real receiver and fixed independent sender; pongs bypass held media."""
    from websockets.asyncio.server import serve
    from zenptt_headless import ClientConfig, HeadlessClient
    from zenptt_headless.debug_trace import DebugTraceConfig

    global WIRE_CAPTURE
    directory = Path(os.environ['ZENPTT_LATE_DELIVERY_DIRECTORY'])
    config = DebugTraceConfig.from_environment()
    assert sys.platform == 'linux' and config is not None
    assert config.source_sha256 != 'unknown' and config.method_sha256 != 'unknown'
    assert WIRE_CAPTURE is None
    capture = WireCapture(directory / 'wire.jsonl', dict(kind='late-delivery', run_id=config.run_id,
        source_sha256=config.source_sha256, method_sha256=config.method_sha256))
    WIRE_CAPTURE = capture
    relay_errors = []
    stopping = asyncio.Event()
    client = None
    source = tone_pcm(12, varied=True)
    complete = False
    failure = None
    cleanup_errors = []
    result = dict(media_protocol='zenptt.v5', method='public-send-late-custody-v1', execution_complete=False,
                  run_id=config.run_id, source_sha256=config.source_sha256, method_sha256=config.method_sha256)
    try:
        async with serve(lambda downstream: relay_late_delivery(
                downstream, capture, relay_errors, stopping), '127.0.0.1', 0, subprotocols=['zenptt.v5'], max_size=4096,
                         ping_interval=None, compression=None, close_timeout=1) as server:
            port = server.sockets[0].getsockname()[1]
            client = HeadlessClient(ClientConfig(f'ws://127.0.0.1:{port}/ws',
                                                 channel='LATE', debug_trace=config))
            await client.start()
            async with connect(WS_URL, subprotocols=['zenptt.v5'], max_size=4096) as sender:
                await sender.send('{"type":"join","channel":"LATE"}')
                snapshot = await control_until(sender, {'snapshot'})
                result['lifetime_ms'] = snapshot['audio_policy']['audio_lifetime_ms']
                result['client_lifetime_ms'] = client._policy.audio_lifetime_ms
                await wait_for_participants(sender, snapshot, 2)
                receipt = await send_source(sender, Codec(), source)
                event = await asyncio.wait_for(client.receive(), 15)
                result.update(generation=client._generation, transport_generation=client._transport_generation,
                              epoch=client.session_epoch, cursor_before=client.consumed_cursor,
                              complete_audio=event.complete_local_audio)
                actual = b''.join(event.audio.iter_chunks())
                client.consumed(event)
                result.update(burst_id=event.burst_id, source_receipt=receipt, burst_index=event.burst_index,
                              incarnation=event.channel_incarnation_id, frames=len(actual) // 640,
                              cursor_after=client.consumed_cursor,
                              queues_empty=client._events.empty() and not client._pending_events)
                (directory / 'source.pcm').write_bytes(source)
                (directory / 'consumed.pcm').write_bytes(actual)
                await sender.send('{"type":"disconnect"}')
            stopping.set()
            await client.stop()
            await client.close_debug_trace()
        assert not relay_errors, relay_errors
        complete = True
    except BaseException as error:
        failure = error
    finally:
        if client is not None:
            for operation in (client.stop, client.close_debug_trace):
                try:
                    await operation()
                except Exception as error:
                    cleanup_errors.append(type(error).__name__)
        try:
            capture.close(complete and not cleanup_errors)
        except Exception as error:
            cleanup_errors.append('wire_close_' + type(error).__name__)
        WIRE_CAPTURE = None
        result.update(cleanup_errors=cleanup_errors, relay_errors=relay_errors,
                      failure=type(failure).__name__ if failure else None,
                      execution_complete=complete and not cleanup_errors)
        with (directory / 'execution.json').open('x') as output:
            json.dump(result, output, indent=2)
    if failure is not None:
        raise failure
    assert not cleanup_errors
    wire_receipt = json.loads(capture.path.with_suffix('.jsonl.receipt.json').read_bytes())
    assert wire_receipt['execution_complete'] and wire_receipt['observer_closed']
    assert wire_receipt['dropped_records'] == 0
    rows = [json.loads(line) for line in capture.path.read_text().splitlines()]
    packets = (packet for row in rows if row['binary'] and row['direction'] == 'late-receive'
               for packet in decode_downlink(base64.b64decode(row['raw'], validate=True))[2])
    decoder = Codec()
    expected = b''.join(decoder.decode(packet) for packet in packets)
    (directory / 'independent.pcm').write_bytes(expected)
    trace = client._debug_trace
    result.update(execution_complete=True,
        wire_sha256=wire_receipt['wire_sha256'], trace_sha256=hashlib.sha256(trace.path.read_bytes()).hexdigest(),
        pcm_sha256=hashlib.sha256(actual).hexdigest(), trace_status=trace.status())
    with (directory / 'result.json').open('x') as output:
        json.dump(result, output, indent=2)
    RETURNED_ENTRIES.add('scripts/test-headless-live.py::run_late_delivery')
    print('Late delivery observations collected', flush=True)


class Peer:
    """Independent test peer: one reader and one matched application heartbeat."""

    def __init__(self, socket, *, measure_pong=False):
        self.socket = socket
        self.measure_pong = measure_pong
        self.capture = wire_capture()
        self.capture_peer = self.capture.peer() if self.capture else None
        self.messages = asyncio.Queue(maxsize=512)
        self.sample = None
        self.pending = None
        self.pong = asyncio.Event()
        self.pong_received = asyncio.Condition()
        self.resume_window_ms = 3000  # Protocol default until the first snapshot.
        self.request_seq = 0
        self.tasks = [asyncio.create_task(self.read()), asyncio.create_task(self.heartbeat())]

    async def read(self):
        try:
            async for raw in self.socket:
                if self.capture:
                    self.capture.record(self.capture_peer, 'receive', raw)
                if isinstance(raw, str):
                    value = json.loads(raw)
                    if value['type'] == 'snapshot':
                        self.resume_window_ms = value['audio_policy']['resume_window_ms']
                    if value['type'] == 'pong':
                        assert self.pending == (value['id'], value['client_send_ms'])
                        c4 = elapsed_ms()
                        assert value['server_receive_ms'] <= value['server_send_ms']
                        if self.measure_pong:
                            assert 0 <= c4 - value['client_send_ms'] <= (self.resume_window_ms + 2) // 3
                        self.sample = {'id': value['id'], 'client_receive_ms': c4}
                        self.pending = None
                        self.pong.set()
                        async with self.pong_received:
                            self.pong_received.notify_all()
                        continue
                await self.messages.put(raw)
            await self.messages.put(EOFError('Peer transport ended'))
        except Exception as error:
            await self.messages.put(error)

    async def heartbeat(self):
        try:
            ping_id = 0
            while True:
                sent = elapsed_ms()
                self.pong.clear()
                self.pending = (ping_id, sent)
                await self.send(json.dumps({'type': 'ping', 'id': ping_id, 'client_send_ms': sent}))
                if self.measure_pong:
                    timeout_ms = (self.resume_window_ms + 2) // 3
                    await asyncio.wait_for(self.pong.wait(), (timeout_ms + 1) / 1000)
                else:
                    await self.pong.wait()
                interval_ms = (self.resume_window_ms + 5) // 6
                await asyncio.sleep(max(0, (sent + interval_ms - elapsed_ms()) / 1000))
                ping_id += 1
        except Exception as error:
            await self.messages.put(error)

    async def request(self):
        if self.sample is None:
            await asyncio.wait_for(self.pong.wait(), 2)
        self.request_seq += 1
        await self.send(json.dumps({'type': 'ptt_request', 'request_seq': self.request_seq,
                                    'clock_sample': self.sample}))
        return self.request_seq

    async def send(self, raw):
        if self.capture:
            self.capture.record(self.capture_peer, 'send', raw)
        await self.socket.send(raw)

    async def recv(self):
        value = await self.messages.get()
        if isinstance(value, Exception):
            raise value
        return value

    async def close(self, *, code=1000):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        RECEIVE_BACKLOG.pop(id(self), None)
        await self.socket.close(code=code)


class connect:
    """Keep the local harness's await/context-manager call sites explicit."""

    def __init__(self, url, *, measure_pong=False, **kwargs):
        self.url = url
        self.measure_pong = measure_pong
        self.connection = websocket_connect(url, ping_interval=None, compression=None, **kwargs)

    async def open(self):
        socket = await self.connection
        try:
            check_peer_connection(socket, self.url)
        except ValueError:
            await socket.close()
            raise
        self.peer = Peer(socket, measure_pong=self.measure_pong)
        return self.peer

    def __await__(self):
        return self.open().__await__()

    async def __aenter__(self):
        return await self.open()

    async def __aexit__(self, *args):
        await self.peer.close()


def check_peer_connection(socket, url):
    if socket.subprotocol != 'zenptt.v5' or socket.protocol.extensions:
        raise ValueError('Independent peer requires zenptt.v5 without extensions')
    if url.startswith('wss://'):
        secure = socket.transport.get_extra_info('ssl_object')
        if secure is None or secure.context.verify_mode != ssl.CERT_REQUIRED or not secure.context.check_hostname:
            raise ValueError('Independent peer requires verified WSS and hostname')


class Codec:
    def __init__(self) -> None:
        self.lib = ctypes.CDLL(ctypes.util.find_library("opus"))
        self.lib.opus_encoder_create.restype = ctypes.c_void_p
        self.lib.opus_decoder_create.restype = ctypes.c_void_p
        self.lib.opus_encode.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int16),
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_ubyte),
            ctypes.c_int32,
        ]
        self.lib.opus_decode.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ubyte),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int16),
            ctypes.c_int,
            ctypes.c_int,
        ]
        error = ctypes.c_int()
        self.encoder = self.lib.opus_encoder_create(16_000, 1, 2048, ctypes.byref(error))
        assert error.value == 0
        self.lib.opus_encoder_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int]
        for request, value in ((4002, 16000), (4006, 1), (4020, 1), (4016, 0)):
            assert self.lib.opus_encoder_ctl(self.encoder, request, value) == 0
        self.decoder = self.lib.opus_decoder_create(16_000, 1, ctypes.byref(error))
        assert error.value == 0

    def encode_silence(self) -> bytes:
        source = (ctypes.c_int16 * 320)()
        return self.encode(bytes(source))

    def encode(self, pcm: bytes) -> bytes:
        source = (ctypes.c_int16 * 320).from_buffer_copy(pcm)
        output = (ctypes.c_ubyte * 1275)()
        size = self.lib.opus_encode(self.encoder, source, 320, output, 1275)
        assert size > 0
        return bytes(output[:size])

    def decode(self, packet: bytes) -> bytes:
        source = (ctypes.c_ubyte * len(packet)).from_buffer_copy(packet)
        output = (ctypes.c_int16 * 320)()
        count = self.lib.opus_decode(self.decoder, source, len(packet), output, 320, 0)
        assert count == 320
        return bytes(output)


def media(burst_id: str, sequence: int, frames: list[tuple[int, bytes]]) -> bytes:
    return HEADER.pack(5, 1, uuid.UUID(burst_id).bytes, sequence, len(frames)) + b''.join(
        ENTRY.pack(timestamp, len(packet)) + packet for timestamp, packet in frames)


def downlink_frames(raw: bytes) -> tuple[str, int, tuple[tuple[int, bytes], ...]]:
    version, direction, burst, first, count = HEADER.unpack_from(raw)
    assert version == 5 and direction == 2 and 0 < count <= 50 and len(raw) <= 4096
    assert first + count <= 3000
    offset = HEADER.size
    packets = []
    previous = -1
    for _ in range(count):
        timestamp, size = ENTRY.unpack_from(raw, offset)
        assert timestamp <= 2**53-1 and size > 0
        assert timestamp >= previous and size <= 1275
        previous = timestamp
        offset += ENTRY.size
        assert offset + size <= len(raw)
        packets.append((timestamp, raw[offset : offset + size]))
        offset += size
    assert offset == len(raw)
    return str(uuid.UUID(bytes=burst)), first, tuple(packets)


def decode_downlink(raw: bytes) -> tuple[str, int, tuple[bytes, ...]]:
    burst, first, frames = downlink_frames(raw)
    return burst, first, tuple(packet for _, packet in frames)


def energy_envelope(pcm: bytes) -> list[float]:
    samples = array("h", pcm)
    return [sum(abs(value) for value in samples[offset : offset + 320]) / 320 for offset in range(0, len(samples), 320)]


def correlation(left: list[float], right: list[float]) -> float:
    assert left and len(left) == len(right), "Correlation requires nonempty aligned samples"
    left_mean = sum(left) / len(left)
    right_mean = sum(right) / len(right)
    numerator = sum((a - left_mean) * (b - right_mean) for a, b in zip(left, right))
    left_size = sum((value - left_mean) ** 2 for value in left) ** 0.5
    right_size = sum((value - right_mean) ** 2 for value in right) ** 0.5
    return numerator / (left_size * right_size) if left_size and right_size else 0


def spectral_profile(pcm: bytes) -> list[float]:
    # Average short-window Goertzel spectra: magnitudes tolerate Opus phase and
    # delay, while the full Nyquist range distinguishes another carrier or noise.
    samples = array("h", pcm)
    windows = [samples[offset:offset+128] for offset in range(0, len(samples)-127, 640)]
    powers = []
    for band in range(1, 65):
        coefficient = 2 * math.cos(2 * math.pi * band / 128)
        power = 0.0
        for window in windows:
            previous, older = 0.0, 0.0
            for sample in window:
                current = sample + coefficient * previous - older
                older, previous = previous, current
            power += max(0, previous*previous + older*older - coefficient*previous*older)
        powers.append(power)
    return powers


def assert_audio(reference: bytes, received: bytes, label: str) -> float:
    reference += bytes((-len(reference)) % 640)
    assert len(received) == len(reference), f"{label} frame count mismatch"
    source_energy = energy_envelope(reference)
    response_energy = energy_envelope(received)
    assert source_energy and any(source_energy) and any(response_energy), f"{label} empty signal"

    def aligned_score(observed):
        # Frame integration places an onset in its own or the adjacent frame.
        scores = [correlation(source_energy, observed)]
        if len(observed) > 2:
            scores.extend((correlation(source_energy[:-1], observed[1:]),
                           correlation(source_energy[1:], observed[:-1])))
        return max(scores)

    best = aligned_score(response_energy)
    if source_energy != source_energy[::-1]:
        assert best > aligned_score(response_energy[::-1]), f"{label} energy envelope order mismatch"
    source_spectrum, response_spectrum = spectral_profile(reference), spectral_profile(received)
    # A changed carrier displaces the spectrum. The original bands must give
    # the unique best match, independently of the signal's gain.
    matches = [sum(a * response_spectrum[(i + shift) % len(response_spectrum)]
                   for i, a in enumerate(source_spectrum)) for shift in range(len(source_spectrum))]
    assert matches[0] > max(matches[1:]), f"{label} spectrum mismatch"
    return best


def assert_qrz_audio(reference: bytes, received: bytes) -> float:
    """Keep the independent QRZ audio gate available to the container codec checks."""

    return assert_audio(reference, received, "QRZ")


async def control_until(socket, wanted: set[str], forbidden_burst: str | None = None) -> dict:
    backlog = RECEIVE_BACKLOG.setdefault(id(socket), [])

    def matching_control() -> dict | None:
        for index, raw in enumerate(backlog):
            if not isinstance(raw, str):
                continue
            message = json.loads(raw)
            if message["type"] in wanted:
                backlog.pop(index)
                return message
        return None

    matching = matching_control()
    if matching is not None:
        return matching
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        raw = await asyncio.wait_for(socket.recv(), deadline - time.monotonic())
        if isinstance(raw, bytes) and forbidden_burst is not None:
            assert decode_downlink(raw)[0] != forbidden_burst, "Own media reached the listener"
        if isinstance(raw, str):
            message = json.loads(raw)
            if message["type"] == "burst_started" and forbidden_burst is not None:
                assert message["burst_id"] != forbidden_burst, "Own burst reached the listener"
            if message["type"] in wanted:
                return message
        backlog.append(raw)
    raise AssertionError(f"Timed out waiting for {wanted}")


def tone_pcm(frame_count: int, *, frequency: int = 700, varied: bool = False) -> bytes:
    pcm = bytearray()
    amplitudes = (1_500, 7_000, 3_000, 8_000, 2_500, 6_500, 4_000, 7_500)
    for frame in range(frame_count):
        amplitude = 8_000
        if varied:
            amplitude = amplitudes[(frame // 4) % len(amplitudes)]
        pcm.extend(
            array(
                "h",
                (
                    round(
                        amplitude
                        * math.sin(2 * math.pi * frequency * (frame * 320 + sample) / 16000)
                    )
                    for sample in range(320)
                ),
            ).tobytes()
        )
    return bytes(pcm)


async def send_source(socket, codec: Codec, source: int | bytes, *, verify_input_pcm=False,
                      sent_frames: list[tuple[int, bytes]] | None = None) -> dict:
    source_pcm = tone_pcm(source) if isinstance(source, int) else source
    assert source_pcm and len(source_pcm) % 640 == 0
    source_frames = len(source_pcm) // 640
    decoded = hashlib.sha256() if verify_input_pcm else None
    request_seq = await socket.request()
    grant = await control_until(socket, {"ptt_granted"})
    assert grant["request_seq"] == request_seq
    target = time.monotonic()
    batch = []
    for sequence in range(source_frames):
        if target > time.monotonic():
            await asyncio.sleep(target - time.monotonic())
        frame = source_pcm[sequence * 640 : (sequence + 1) * 640]
        packet = codec.encode(frame)
        if decoded is not None:
            decoded.update(codec.decode(packet))
        batch.append((elapsed_ms() + grant['clock_offset_ms'], packet))
        target = time.monotonic() + 0.02
        expected_ack = sequence + 1
        if len(batch) == 3 or expected_ack == source_frames:
            await socket.send(media(grant["burst_id"], expected_ack-len(batch), batch))
            if sent_frames is not None:
                sent_frames.extend(batch)
            batch = []
        if expected_ack % (ACK_WINDOW_FRAMES * 3) == 0 or expected_ack == source_frames:
            while True:
                ack = await control_until(socket, {"uplink_ack", "audio_rejected", "ptt_ended"}, grant["burst_id"])
                assert ack['type'] == 'uplink_ack', (
                    f"Source stopped before ACK {expected_ack}: {ack['type']} "
                    f"{ack.get('reason') or ack.get('release_reason')}"
                )
                if ack["next_sequence"] >= expected_ack:
                    break
    await socket.send(
        json.dumps(
            {
                "type": "burst_end",
                "burst_id": grant["burst_id"],
                "final_next_sequence": source_frames,
            }
        )
    )
    while True:
        ended = await control_until(socket, {"ptt_ended"}, grant["burst_id"])
        if ended["burst_id"] == grant["burst_id"] and ended["state"] == "sealed":
            assert ended["burst_index"] == grant["burst_index"]
            assert ended["final_next_sequence"] == source_frames
            assert ended["result"] == "complete"
            result={key: ended[key] for key in (
                "burst_id", "burst_index", "final_next_sequence", "result",
            )}
            if decoded is not None:
                result['decoded_pcm_sha256'] = decoded.hexdigest()
            retain_live_audio('source_audio',source_pcm,peer=getattr(socket,'capture_peer',None),**result)
            return result


async def receive_response(
    socket, reference: bytes | None, expected_frames: int | None, source_id: str, label: str
) -> float | None:
    started = await control_until(socket, {"burst_started"})
    assert started["burst_id"] != source_id
    functional = "--functional-only" in sys.argv
    codec = Codec() if functional else None
    received_frames = 0
    response_pcm = bytearray()
    next_slot = None
    while True:
        backlog = RECEIVE_BACKLOG.setdefault(id(socket), [])
        raw = backlog.pop(0) if backlog else await asyncio.wait_for(socket.recv(), 15)
        if isinstance(raw, bytes):
            response_id, first, frames = downlink_frames(raw)
            assert response_id == started["burst_id"]
            assert first == received_frames
            for timestamp, packet in frames:
                if not functional:
                    if next_slot is not None:
                        assert timestamp >= next_slot, "Response producer released before its scheduled slot"
                    if next_slot is None or timestamp - next_slot >= FRAME_DURATION_MS // 2:
                        next_slot = timestamp
                    next_slot += FRAME_DURATION_MS
                if functional:
                    response_pcm.extend(codec.decode(packet))
                received_frames += 1
        else:
            message = json.loads(raw)
            if message["type"] == "burst_sealed" and message["burst_id"] == started["burst_id"]:
                assert message["final_next_sequence"] == received_frames
                assert message["result"] == 'complete'
                break
    if functional:
        assert reference is not None
        assert received_frames == expected_frames
        retain_live_audio('response_audio',bytes(response_pcm),peer=getattr(socket,'capture_peer',None),
            source_burst_id=source_id,burst_id=started['burst_id'],burst_index=started['burst_index'],
            frames=received_frames,label=label)
        return assert_audio(reference, bytes(response_pcm), label)
    assert received_frames >= 2, "Response cadence requires two adjacent frame labels"
    return None


async def receive_qrz(socket, decoded: bytes | None, expected_frames: int | None, source_id: str) -> float | None:
    """Keep the QRZ contract helper stable for the independent restart scenario."""

    return await receive_response(socket, decoded, expected_frames, source_id, "QRZ")


async def assert_quiet(socket, seconds: float | None = None) -> None:
    if seconds is None:
        # Drain through a heartbeat sent after the observation began.
        async with socket.pong_received:
            previous = socket.pending[0] if socket.pending else (socket.sample or {'id': -1})['id']
            await socket.pong_received.wait_for(lambda: socket.sample is not None and socket.sample['id'] > previous)
        backlog = RECEIVE_BACKLOG.setdefault(id(socket), [])
        while backlog or not socket.messages.empty():
            raw = backlog.pop(0) if backlog else await socket.recv()
            if isinstance(raw, bytes) or json.loads(raw)['type'] == 'burst_started':
                raise AssertionError("Unexpected extra bot response")
        return
    deadline = time.monotonic() + seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        backlog = RECEIVE_BACKLOG.setdefault(id(socket), [])
        if backlog:
            raw = backlog.pop(0)
        else:
            try:
                raw = await asyncio.wait_for(socket.recv(), remaining)
            except asyncio.TimeoutError:
                return
        if isinstance(raw, bytes):
            raise AssertionError("Unexpected extra bot audio")
        message = json.loads(raw)
        if message["type"] == "burst_started":
            raise AssertionError("Unexpected extra bot response")


async def wait_for_live_ready(socket, deadline: float, *, now=time.monotonic) -> dict:
    """Wait on the transmitting connection without triggering a fault-proxy burst."""

    snapshot = None
    ping_id = 0
    while True:
        remaining = deadline - now()
        if remaining <= 0:
            raise TimeoutError("Live peer readiness exceeded startup budget")
        try:
            raw = await asyncio.wait_for(socket.recv(), min(1, remaining))
        except asyncio.TimeoutError:
            await socket.send(json.dumps({"type": "ping", "id": ping_id,
                                          "client_send_ms": int(now() * 1000)}))
            ping_id += 1
            continue
        if now() > deadline:
            raise TimeoutError("Live peer readiness exceeded startup budget")
        assert isinstance(raw, str), "Unexpected media before live readiness"
        message = json.loads(raw)
        if message["type"] == "snapshot":
            assert snapshot is None and message["channel"] == "TEST", "Invalid live snapshot"
            snapshot = message
            await socket.send(json.dumps({"type": "listen",
                                          "burst_index": snapshot["eligible_from_index"],
                                          "next_sequence": 0}, separators=(",", ":")))
        elif message["type"] != "channel_state" or snapshot is None:
            continue
        count = message["participant_count"]
        assert count in (1, 2), "Live channel is not isolated"
        if count == 2 and message["floor"] is None:
            return snapshot


async def run_live_when_ready(socket, startup_deadline: float, exchange,
                              *, now=time.monotonic):
    await wait_for_live_ready(socket, startup_deadline, now=now)
    return await asyncio.wait_for(exchange(), 60)


async def wait_for_participants(socket, snapshot, count):
    current = snapshot
    while current['participant_count'] != count:
        current = await control_until(socket, {'channel_state'})


async def run_echo_client(index: int) -> dict:
    codec = Codec()
    async with connect(WS_URL, subprotocols=["zenptt.v5"], max_size=4096,
                       measure_pong="--functional-only" not in sys.argv) as socket:
        await socket.send('{"type":"join_echo"}')
        snapshot = await control_until(socket, {"snapshot"})
        assert snapshot["channel"] == "ECHO"
        functional = "--functional-only" in sys.argv
        first_frames = 20 + index * 4
        if not functional:
            policy = snapshot["audio_policy"]
            first_frames = max(1, (policy["max_burst_ms"] - policy["audio_lifetime_ms"]) // 20)
        sources_pcm = (
            tone_pcm(first_frames, frequency=500 + index * 300, varied=True),
            tone_pcm(12 + index * 3 if functional else 2, frequency=650 + index * 300, varied=True),
        )
        await wait_for_participants(socket, snapshot, 2)
        await socket.send(
            json.dumps(
                {"type": "listen", "burst_index": snapshot["eligible_from_index"], "next_sequence": 0},
                separators=(",", ":"),
            )
        )
        sources = []
        for source_pcm in sources_pcm:
            source = await send_source(socket, codec, source_pcm)
            await receive_response(
                socket,
                source_pcm,
                len(source_pcm) // 640,
                source["burst_id"],
                f"Echo client {index}",
            )
            sources.append(source)
        if "--functional-only" in sys.argv:
            await assert_quiet(socket)
        await socket.send('{"type":"disconnect"}')
        return {
            "member_id": snapshot["member_id"],
            "incarnation": snapshot["channel_incarnation_id"],
            "sources": sources,
        }


async def open_echo_client() -> tuple[object, dict]:
    deadline = time.monotonic() + 30
    while True:
        socket = None
        try:
            socket = await connect(
                WS_URL, subprotocols=["zenptt.v5"], max_size=4096,
                measure_pong="--functional-only" not in sys.argv,
            )
            await socket.send('{"type":"join_echo"}')
            snapshot = await control_until(socket, {"snapshot"})
            assert snapshot["channel"] == "ECHO"
            await wait_for_participants(socket, snapshot, 2)
            await socket.send(
                json.dumps(
                    {
                        "type": "listen",
                        "burst_index": snapshot["eligible_from_index"],
                        "next_sequence": 0,
                    },
                    separators=(",", ":"),
                )
            )
            return socket, snapshot
        except Exception:
            if socket is not None:
                await socket.close()
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(0.5)


async def wait_for_echo_replacement(socket) -> None:
    lost = False
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        raw = await asyncio.wait_for(socket.recv(), deadline - time.monotonic())
        if isinstance(raw, bytes):
            continue
        message = json.loads(raw)
        if message["type"] in {"snapshot", "channel_state"}:
            count = message["participant_count"]
            lost = lost or count == 1
            if lost and count == 2:
                return
    raise AssertionError("Echo replacement did not restore two participants")


async def verify_echo_response(socket, index: int, frames: int) -> None:
    source_pcm = tone_pcm(frames, frequency=550 + index * 250, varied=True)
    codec = Codec()
    source = await send_source(socket, codec, source_pcm)
    await receive_response(
        socket,
        source_pcm,
        frames,
        source["burst_id"],
        f"Echo restart client {index}",
    )
    RETURNED_ENTRIES.add('scripts/test-headless-live.py::verify_echo_response')


async def wait_for_first_echo_replacement(sockets) -> None:
    tasks = [asyncio.create_task(wait_for_echo_replacement(socket)) for socket in sockets]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_echo_restarts() -> None:
    functional = "--functional-only" in sys.argv
    callers = 2 if functional else 1
    clients = [await open_echo_client() for _ in range(callers)]
    sockets = [entry[0] for entry in clients]
    frames = 40 if functional else 2
    if functional:
        before = {entry[1]["channel_incarnation_id"] for entry in clients}
        assert len(before) == 2
    await wait_for_first_echo_replacement(sockets)
    await asyncio.gather(*(verify_echo_response(socket, index, frames) for index, socket in enumerate(sockets)))
    print("echo_bot_fault_recovered", flush=True)
    print("echo_supervisor_restart_ready", flush=True)
    await asyncio.gather(*(wait_for_echo_replacement(socket) for socket in sockets))
    await asyncio.gather(*(verify_echo_response(socket, index, frames) for index, socket in enumerate(sockets)))
    print("echo_server_restart_ready", flush=True)
    await asyncio.wait_for(asyncio.gather(*(socket.socket.wait_closed() for socket in sockets)), 30)
    await asyncio.gather(*(socket.close() for socket in sockets), return_exceptions=True)

    restarted = [await open_echo_client() for _ in range(callers)]
    restarted_sockets = [entry[0] for entry in restarted]
    if functional:
        after = {entry[1]["channel_incarnation_id"] for entry in restarted}
        assert len(after) == 2
        assert before.isdisjoint(after)
    await asyncio.gather(
        *(
            verify_echo_response(socket, index, frames + index * 4)
            for index, socket in enumerate(restarted_sockets)
        )
    )
    await asyncio.gather(*(socket.close() for socket in restarted_sockets))
    print(f"Echo restart recovery passed: clients={callers} supervisor=ready server=new-incarnations")


def assess_debug_overhead(rows):
    """Validate native observations and report paired latency differences for information."""
    assert len(rows) == 80
    result = {}
    for profile in ('normal', 'limited'):
        selected = [r for r in rows if r['profile'] == profile]
        assert len(selected) == 40
        differences = []
        for pair in range(20):
            values = [r for r in selected if r['pair'] == pair]
            assert [r['debug'] for r in values] == ([False, True] if pair % 2 == 0 else [True, False])
            off, on = sorted(values, key=lambda r: r['debug'])
            assert off['payload_sha256'] == on['payload_sha256']
            assert off['pcm_sha256'] == on['pcm_sha256']
            for row in values:
                assert row['status'] == 'sent' and row['frames'] == DEBUG_OVERHEAD_FRAMES
                assert row['decoded_first_ns'] >= row['produced_first_ns'] > 0
                assert row['rss_bytes'] < 128 * 1024 * 1024 and row['cpu_seconds'] >= 0
                assert row['delay_ms'] == (row['decoded_first_ns'] - row['produced_first_ns']) / 1e6
                assert row['trace_complete'] is (True if row['debug'] else None)
            differences.append(on['delay_ms'] - off['delay_ms'])
        p95 = sorted(differences)[math.ceil(0.95 * len(differences)) - 1]
        result[profile] = dict(paired_additional_ms=differences, p95_additional_ms=p95)
    return result


async def run_debug_overhead():
    """One Linux-only sender/independent peer comparison, normal and 256kbit/s link."""
    from websockets.asyncio.server import serve
    from zenptt_headless import ClientConfig, HeadlessClient, PcmAudio
    from zenptt_headless.codec import OpusEncoder
    from zenptt_headless.debug_trace import DebugTraceConfig
    import resource

    global WIRE_CAPTURE
    directory = Path(os.environ['ZENPTT_DEBUG_OVERHEAD_DIRECTORY'])
    config = DebugTraceConfig.from_environment()
    assert sys.platform == 'linux' and config is not None
    identity = dict(media_protocol='zenptt.v5', kind='debug-overhead',
                    run_id=config.run_id, source_sha256=config.source_sha256,
                    method_sha256=config.method_sha256)
    WIRE_CAPTURE = WireCapture(directory / 'wire.jsonl', identity,
                               record_limit=DEBUG_OVERHEAD_WIRE_RECORD_LIMIT)
    original = Path('/audio/QRZ.pcm').read_bytes()
    source = original + bytes((-len(original)) % 640)
    assert len(source) == DEBUG_OVERHEAD_FRAMES * 640
    (directory / 'source.pcm').write_bytes(source)
    rows, produced = [], []
    limited = False
    locks = [asyncio.Lock(), asyncio.Lock()]
    relay_errors = []
    started = time.monotonic()
    client = None
    complete = False
    comparison_stopping = False

    class ObservedEncoder:
        def __init__(self):
            self.encoder = OpusEncoder()
            self.first = True

        def encode(self, pcm):
            if self.first:
                produced.append(time.clock_gettime_ns(time.CLOCK_BOOTTIME))
                self.first = False
            return self.encoder.encode(pcm)

        def close(self):
            self.encoder.close()

    async def relay(downstream):
        try:
            capture_peer = WIRE_CAPTURE.peer()
            disconnect_forwarded = False
            async with websocket_connect(WS_URL, subprotocols=['zenptt.v5'],
                                         ping_interval=None, compression=None, max_size=4096) as upstream:
                check_peer_connection(upstream, WS_URL)
                async def forward(left, right, direction):
                    nonlocal disconnect_forwarded
                    while True:
                        try:
                            raw = await left.recv()
                        except ConnectionClosedOK:
                            return
                        except ConnectionClosedError as error:
                            # stop() sends disconnect then aborts its owned socket.
                            # Only this local receive boundary may end without a close frame.
                            if (direction == 0 and comparison_stopping and disconnect_forwarded
                                    and error.rcvd is None and error.sent is None):
                                return
                            raise
                        WIRE_CAPTURE.record(capture_peer, 'relay-up' if direction == 0 else 'relay-down', raw)
                        if limited:
                            size = len(raw.encode() if isinstance(raw, str) else raw)
                            async with locks[direction]:
                                await asyncio.sleep(size / LIMITED_V5_BYTES_PER_SECOND)
                        await right.send(raw)
                        if direction == 0 and isinstance(raw, str) and json.loads(raw).get('type') == 'disconnect':
                            disconnect_forwarded = True
                tasks = [asyncio.create_task(forward(downstream, upstream, 0)),
                         asyncio.create_task(forward(upstream, downstream, 1))]
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        await task
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except Exception as error:
            if type(error).__name__ != 'ConnectionClosedOK':
                relay_errors.append(type(error).__name__)

    async def receive_burst(peer):
        begun = await control_until(peer, {'burst_started'})
        decoder, packets, pcm = Codec(), [], bytearray()
        first = None
        while True:
            backlog = RECEIVE_BACKLOG.setdefault(id(peer), [])
            raw = backlog.pop(0) if backlog else await peer.recv()
            if isinstance(raw, bytes):
                burst, sequence, payloads = decode_downlink(raw)
                assert burst == begun['burst_id'] and sequence == len(packets)
                for packet in payloads:
                    decoded = decoder.decode(packet)
                    if first is None:
                        first = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
                    packets.append(packet)
                    pcm.extend(decoded)
            else:
                value = json.loads(raw)
                if value['type'] == 'burst_sealed' and value['burst_id'] == begun['burst_id']:
                    assert value['result'] == 'complete' and value['final_next_sequence'] == len(packets) == DEBUG_OVERHEAD_FRAMES
                    return begun['burst_id'], first, packets, bytes(pcm)

    try:
        async with serve(relay, '127.0.0.1', 0, subprotocols=['zenptt.v5'], max_size=4096,
                         close_timeout=2, compression=None, ping_interval=None) as server:
            url = f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/ws'
            channel = 'Debug' + uuid.UUID(config.run_id).hex[:16]
            async with connect(url, subprotocols=['zenptt.v5'], max_size=4096) as peer:
                await peer.send(json.dumps(dict(type='join', channel=channel)))
                snapshot = await control_until(peer, {'snapshot'})
                await peer.send(json.dumps(dict(type='listen', burst_index=snapshot['eligible_from_index'], next_sequence=0)))
                client = HeadlessClient(ClientConfig(url, channel, debug_trace=config), encoder_factory=ObservedEncoder)
                await client.start()
                await client.set_debug_trace_enabled(False)
                initial_status = client.debug_trace_status()
                assert initial_status['complete']
                for profile in ('normal', 'limited'):
                    limited = profile == 'limited'
                    for pair in range(20):
                        for debug in ([False, True] if pair % 2 == 0 else [True, False]):
                            await client.set_debug_trace_enabled(debug)
                            before = resource.getrusage(resource.RUSAGE_SELF)
                            task = asyncio.create_task(client.send_audio(PcmAudio(source)))
                            burst, first, payloads, pcm = await asyncio.wait_for(receive_burst(peer), 10)
                            sent = await asyncio.wait_for(task, 5)
                            assert sent.status == 'sent' and sent.burst_id == burst and sent.produced_frames == DEBUG_OVERHEAD_FRAMES
                            await client.set_debug_trace_enabled(False)
                            status = client.debug_trace_status() if debug else None
                            after = resource.getrusage(resource.RUSAGE_SELF)
                            name = f'pcm-{len(rows)}.pcm'
                            (directory / name).write_bytes(pcm)
                            row = dict(profile=profile, pair=pair, debug=debug, burst_id=burst,
                                produced_first_ns=produced[-1], decoded_first_ns=first,
                                delay_ms=(first - produced[-1]) / 1e6, frames=len(payloads), status=sent.status,
                                payload_sha256=hashlib.sha256(b''.join(payloads)).hexdigest(),
                                pcm=name, pcm_sha256=hashlib.sha256(pcm).hexdigest(),
                                cpu_seconds=after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime,
                                rss_bytes=after.ru_maxrss * 1024, trace_status=status,
                                trace_complete=status['complete'] if debug else None)
                            rows.append(row)
                comparison_stopping = True
                await client.stop()
                for event in client.take_pending_events():
                    if hasattr(event, 'audio'):
                        client.report_loss(event, 'client_stopped')
                await client.close_debug_trace()
                client = None
        assert not relay_errors and WIRE_CAPTURE.peers == 3
        assert time.monotonic() - started <= 300
        complete = True
    finally:
        if client is not None:
            await client.stop()
            await client.close_debug_trace()
        value = dict(identity, execution_complete=complete, rows=rows, relay_errors=relay_errors,
                     elapsed_seconds=time.monotonic() - started,
                     initial_trace_status=locals().get('initial_status'))
        with (directory / 'result.json').open('x') as stream:
            json.dump(value, stream, indent=2)
    print('Paired debug timing observations collected', flush=True)


async def main() -> None:
    if '--late-delivery' in sys.argv:
        await asyncio.wait_for(run_late_delivery(), 60)
        return
    if '--debug-overhead' in sys.argv:
        await asyncio.wait_for(run_debug_overhead(), 300)
        return
    echo = "--echo" in sys.argv
    echo_restarts = "--echo-restarts" in sys.argv
    membership_loss = "--membership-loss" in sys.argv
    if echo_restarts:
        await run_echo_restarts()
        return
    if echo:
        callers = 2 if "--functional-only" in sys.argv else 1
        results = await asyncio.gather(*(run_echo_client(index) for index in range(callers)))
        if "--functional-only" in sys.argv:
            assert len({result["member_id"] for result in results}) == 2
            assert len({result["incarnation"] for result in results}) == 2
            assert len({source["burst_id"] for result in results for source in result["sources"]}) == 4
            print("Echo live isolation passed: clients=2 responses=4")
        else:
            print("Echo response cadence measured")
        print("echo_live_result " + json.dumps(results, separators=(",", ":")))
        return
    functional = "--functional-only" in sys.argv
    qrz_pcm = Path("/audio/QRZ.pcm").read_bytes() if functional else None
    qrz_frames = (len(qrz_pcm) + 639) // 640 if functional else None
    channel = "TEST"
    sources_pcm = (tone_pcm(1), tone_pcm(1))
    codec = Codec()
    startup_seconds = next((float(arg.split("=", 1)[1]) for arg in sys.argv
                            if arg.startswith("--startup-seconds=")), 90.0)
    startup_deadline = time.monotonic() + startup_seconds
    async with connect(WS_URL, subprotocols=["zenptt.v5"], max_size=4096,
                       open_timeout=min(10, startup_seconds), measure_pong="--functional-only" not in sys.argv) as socket:
        await socket.send(json.dumps({"type": "join", "channel": channel}))
        sources = []
        correlations = []

        async def exchange():
            for index, source_pcm in enumerate(sources_pcm):
                source = await send_source(socket, codec if index == 0 else Codec(), source_pcm)
                if membership_loss and index == 0:
                    # The server publishes both transitions for this isolated bot.
                    for count in (1, 2):
                        state = await control_until(socket, {"channel_state"})
                        await wait_for_participants(socket, state, count)
                    if "--functional-only" in sys.argv:
                        await assert_quiet(socket)
                    correlation = None
                else:
                    correlation = await receive_response(
                        socket, qrz_pcm, qrz_frames, source["burst_id"], "QRZ",
                    )
                sources.append(source)
                correlations.append(correlation)
            if "--functional-only" in sys.argv:
                await assert_quiet(socket)
            await socket.send('{"type":"disconnect"}')

        await run_live_when_ready(socket, startup_deadline, exchange)
    result = {"sources": sources}
    if functional:
        result["response_frames"] = [qrz_frames for value in sources_pcm]
        print(f"QRZ live round trips passed: response_frames={result['response_frames']}, correlations={correlations}")
    print("headless_live_result " + json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    completed = False
    try:
        asyncio.run(main())
        completed = True
    finally:
        if WIRE_CAPTURE is not None:
            WIRE_CAPTURE.close(completed)
    print('V5_ENTRY_RESULT '+json.dumps(dict(media_protocol='zenptt.v5',complete=True,argv=sys.argv[1:],
        executed_entries=sorted(RETURNED_ENTRIES))),flush=True)
