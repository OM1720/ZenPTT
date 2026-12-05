"""Test-only outcome/snapshot observer, mounted as sitecustomize by compose.test.yaml."""

import asyncio
import contextvars
import json
import os
import signal
import weakref
import atexit
import hashlib
from dataclasses import asdict
from pathlib import Path
import uuid
import time
import itertools
from collections import deque
import threading

from zenptt_headless.bot import _BotRunner
from zenptt_headless.client import HeadlessClient
from zenptt_headless.diagnostics import Diagnostics
from zenptt_headless.types import PcmAudio

_source = contextvars.ContextVar("test_response_source", default=None)
_send_response = _BotRunner._send_response
_send_audio = HeadlessClient.send_audio
_stop = HeadlessClient.stop
_initialize = Diagnostics.__init__
_retain = _BotRunner._retain
_collectors = weakref.WeakSet()
_capture = None
_capture_error = None
_ordinal = 0
_clients = weakref.WeakKeyDictionary()
_client_numbers = itertools.count(1)
_native_queue = deque()
_native_lock = threading.Lock()
_native_bytes = 0
_native_worker = None
_native_stopping = False
_native_written = 0
# The writer may also retain one dequeued, bounded item during I/O.
NATIVE_QUEUE_BYTES = 8 * 1024 * 1024
NATIVE_METADATA_CHARGE = 512 * 1024


def freeze_native(value, depth=0, remaining=None):
    remaining = [NATIVE_METADATA_CHARGE] if remaining is None else remaining
    remaining[0] -= (96 + 4 * len(value) if type(value) is str else
                     64 + len(value) if type(value) is bytes else
                     96 + 80 * len(value) if type(value) in (dict, list, tuple) else 64)
    if remaining[0] < 0:
        raise ValueError('Native metadata capacity')
    if depth > 4:
        raise ValueError('Native metadata depth')
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is str and len(value) <= 256:
        return value
    if type(value) is bytes and len(value) <= 4096:
        return value
    if type(value) in (list, tuple) and len(value) <= 3000:
        return tuple(freeze_native(v, depth + 1, remaining) for v in value)
    if type(value) is dict and len(value) <= 32:
        if any(type(k) is not str or len(k) > 64 for k in value):
            raise ValueError('Native metadata key')
        return {freeze_native(k, depth + 1, remaining): freeze_native(v, depth + 1, remaining)
                for k, v in value.items()}
    raise ValueError('Native metadata bound')


def native_writer(directory):
    global _capture, _capture_error, _native_bytes, _native_written
    try:
        identity = json.loads(os.environ['ZENPTT_V5_NATIVE_IDENTITY'])
        _capture = Path(directory) / ('application-' + uuid.uuid4().hex)
        _capture.mkdir()
        (_capture / 'identity.json').write_text(json.dumps(dict(identity, format_version=1,
            case=os.environ['ZENPTT_V5_CAPTURE_CASE'], kind='application',
            handler=os.environ.get('ZENPTT_TEST_HANDLER', 'echo'))))
        with (_capture / 'events.jsonl').open('x', encoding='utf-8') as stream:
            while True:
                with _native_lock:
                    item = _native_queue.popleft() if _native_queue else None
                    if item is not None:
                        _native_bytes -= item[0]
                if item is None:
                    if _native_stopping:
                        break
                    time.sleep(0.01)
                    continue
                _, values, chunks = item
                if chunks is not None:
                    name = str(values['ordinal']) + '.pcm'
                    digest, count = hashlib.sha256(), 0
                    with (_capture / name).open('xb') as pcm:
                        for chunk in chunks:
                            pcm.write(chunk)
                            digest.update(chunk)
                            count += len(chunk)
                    values.update(pcm=name, pcm_bytes=count, pcm_sha256=digest.hexdigest())
                if 'raw_wire' in values:
                    import base64
                    values['base64'] = base64.b64encode(values.pop('raw_wire')).decode('ascii')
                stream.write(json.dumps(values) + '\n')
                stream.flush()
                _native_written += 1
    except Exception:
        _capture_error = _capture_error or 'writer_io'
    finally:
        if _capture is not None:
            try:
                (_capture / 'closed.json').write_text(json.dumps(dict(
                    records=_native_written, capture_error=_capture_error)))
            except Exception:
                _capture_error = 'close_error'


def native_event(event, *, audio=None, **values):
    """Retain synthetic PCM and actual application boundaries in the same job."""
    global _capture_error, _ordinal, _native_bytes, _native_worker
    directory=os.environ.get('ZENPTT_V5_NATIVE_DIRECTORY')
    if not directory or _capture_error is not None:
        return
    cause = 'record_capacity'
    try:
        if _ordinal>=20000:
            raise ValueError('Native application observer capacity exceeded')
        chunks = None if audio is None else audio.chunks
        cause = 'metadata'
        remaining = [NATIVE_METADATA_CHARGE]
        frozen = freeze_native(values, remaining=remaining)
        charge = NATIVE_METADATA_CHARGE - remaining[0] + 1024
        if chunks is not None:
            charge += sum(map(len, chunks)) + 64 + 41 * len(chunks)
        captured = dict(frozen, event=event, ordinal=_ordinal + 1,
                        monotonic_ms=time.monotonic_ns() / 1_000_000,
                        boottime_ms=time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000)
        cause = 'contention'
        if not _native_lock.acquire(False):
            raise ValueError('Native capture contention')
        try:
            cause = 'queue_capacity'
            if _native_stopping or len(_native_queue) >= 256 or _native_bytes + charge > NATIVE_QUEUE_BYTES:
                raise ValueError('Native capture capacity')
            _native_queue.append((charge, captured, chunks))
            _native_bytes += charge
            _ordinal += 1
        finally:
            _native_lock.release()
        cause = 'writer_start'
        if _native_worker is None:
            _native_worker = threading.Thread(target=native_writer, args=(directory,), daemon=True,
                                               name='zenptt-native-observer')
            _native_worker.start()
    except Exception:
        _capture_error = cause


def burst_fields(burst):
    return dict(burst_id=burst.burst_id,burst_index=burst.burst_index,session_epoch=burst.session_epoch,
        incarnation=burst.channel_incarnation_id,first_sequence=burst.first_sequence,next_sequence=burst.next_sequence,
        final_next_sequence=burst.final_next_sequence,resolved_next_sequence=burst.resolved_next_sequence,
        source_result=burst.source_result,closes_burst=burst.closes_burst,incomplete=burst.incomplete,
        complete_local_audio=burst.complete_local_audio,decode_errors=list(burst.decode_errors),losses=[asdict(r) for r in burst.losses])


def native_closed():
    global _native_stopping, _capture_error
    if _native_worker is None or _native_stopping:
        return
    native_event('process_closed')
    _native_stopping = True
    _native_worker.join(0.5)
    if _native_worker.is_alive():
        _capture_error = 'close_timeout'
    print('headless_native_observer_status ' + json.dumps(dict(records=_native_written,
        queued=len(_native_queue), queue_bytes=_native_bytes, worker_alive=_native_worker.is_alive(),
        capture_error=_capture_error)), flush=True)


atexit.register(native_closed)
_runner_init=_BotRunner.__init__
_outcome=_BotRunner._outcome
_attach=HeadlessClient._attach_transport
_control=HeadlessClient._handle_control


def observed_runner(self, config, handler, client, *args, **kwargs):
    if client not in _clients:
        _clients[client]=next(_client_numbers)
    async def observed_handler(burst):
        native_event('local_input',client=_clients[client],audio=burst.audio,**burst_fields(burst))
        result=await handler(burst)
        native_event('policy_return',client=_clients[client],burst_id=burst.burst_id,
            response=isinstance(result,PcmAudio),reason=getattr(result,'reason',None))
        return result
    return _runner_init(self,config,observed_handler,client,*args,**kwargs)


def observed_outcome(self,status,reason,source_id,epoch,result=None,receive_result=None):
    native_event('bot_outcome',client=_clients.get(self.client),status=status,reason=reason,source_burst_id=source_id,
        session_epoch=epoch,result=asdict(result) if result is not None else None)
    return _outcome(self,status,reason,source_id,epoch,result,receive_result)


def safe_control(message):
    return {key:message[key] for key in ('type','id','client_send_ms','server_receive_ms','server_send_ms',
        'channel','member_id','channel_incarnation_id','burst_id','burst_index','request_seq','final_next_sequence',
        'state','result','reason','first_sequence','count','eligible_from_index','audio_policy',
        'clock_offset_ms','clock_error_ms','granted_at_ms','burst_deadline_ms','lease_expires_at_ms') if key in message}


def observed_attach(self,socket,*args,**kwargs):
    if self not in _clients:
        _clients[self]=next(_client_numbers)
    send=socket.send
    async def observed(raw):
        if isinstance(raw,bytes):
            values=dict(binary=True,raw_wire=raw)
        else:
            values=dict(binary=False,control=safe_control(json.loads(raw)))
        native_event('send_attempt',client=_clients[self],**values)
        try:
            result=await send(raw)
        except BaseException as error:
            native_event('send_throw',client=_clients[self],error_type=type(error).__name__,**values)
            raise
        native_event('send_return',client=_clients[self],**values)
        return result
    socket.send=observed
    return _attach(self,socket,*args,**kwargs)


async def observed_control(self,message,**kwargs):
    native_event('receive_control',client=_clients.get(self),control=safe_control(message))
    return await _control(self,message,**kwargs)


def observed_retain(self, burst, reason):
    native_event('retained_input',client=_clients.get(self.client),reason=reason,audio=burst.audio,**burst_fields(burst))
    if os.environ.get('ZENPTT_TEST_HANDLER') == 'metadata':
        pcm_digest = hashlib.sha256()
        for chunk in burst.audio.iter_chunks():
            pcm_digest.update(chunk)
        print('tail_observer_result ' + json.dumps({
            'burst_id': burst.burst_id, 'burst_index': burst.burst_index,
            'first_sequence': burst.first_sequence, 'next_sequence': burst.next_sequence,
            'final_next_sequence': burst.final_next_sequence,
            'resolved_next_sequence': burst.resolved_next_sequence,
            'frames': burst.audio.byte_length // 640, 'incomplete': burst.incomplete,
            'closes_burst': burst.closes_burst, 'source_result': burst.source_result,
            'losses': [{'first_sequence': loss.first_sequence, 'count': loss.count} for loss in burst.losses],
            'decode_errors': list(burst.decode_errors), 'session_epoch': burst.session_epoch,
            "pcm_sha256": pcm_digest.hexdigest(),
        }), flush=True)
    return _retain(self, burst, reason)


async def observed_response(self, source_id, audio, epoch):
    token = _source.set(source_id)
    try:
        return await _send_response(self, source_id, audio, epoch)
    finally:
        _source.reset(token)


async def observed_send(self, audio, **kwargs):
    source = _source.get()
    if source is not None:
        native_event('response_audio',client=_clients.get(self),source_burst_id=source,audio=audio)
    try:
        result = await _send_audio(self, audio, **kwargs)
    except asyncio.CancelledError:
        if source is not None:
            native_event('response_cancelled',client=_clients.get(self),source_burst_id=source)
            print(f"response_finished source={source} status=interrupted reason=canceled", flush=True)
        raise
    if source is not None:
        native_event('response_result',client=_clients.get(self),source_burst_id=source,result=asdict(result))
        print(f"response_finished source={source} status={result.status} reason={result.reason}", flush=True)
    return result


async def observed_stop(self):
    snapshot(self.diagnostics)
    result=await _stop(self)
    native_event('client_stopped',client=_clients.get(self),connection_joined=self._connection_task is None or self._connection_task.done())
    return result


def snapshot(collector):
    print("headless_diagnostic_snapshot " + json.dumps({
        "jobId": os.environ.get("ZENPTT_TEST_JOB", "unknown"),
        "buildId": os.environ.get("ZENPTT_BUILD_ID", "unknown"),
        "snapshot": collector.snapshot(),
    }, separators=(",", ":")), flush=True)


def observed_initialize(self, *args, **kwargs):
    _initialize(self, *args, **kwargs)
    # A supervisor retains its shared collector even with no live client sessions.
    _collectors.add(self)


def snapshot_signal(_signum, _frame):
    for collector in list(_collectors):
        snapshot(collector)


_BotRunner._send_response = observed_response
if os.environ.get('ZENPTT_V5_NATIVE_DIRECTORY'):
    _BotRunner.__init__ = observed_runner
    _BotRunner._outcome = observed_outcome
    HeadlessClient._attach_transport=observed_attach
    HeadlessClient._handle_control=observed_control
_BotRunner._retain = observed_retain
HeadlessClient.send_audio = observed_send
HeadlessClient.stop = observed_stop
Diagnostics.__init__ = observed_initialize
signal.signal(signal.SIGUSR1, snapshot_signal)
