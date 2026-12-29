"""Controlled trace scheduling/failures; no real-clock or throughput verdicts."""
import asyncio
import io
import json
from pathlib import Path

import pytest

from zenptt_headless import ClientConfig, DebugTraceConfig, HeadlessClient
import zenptt_headless.client as client_module
import zenptt_headless.debug_trace as trace_module
from zenptt_headless.debug_trace import DebugTrace, disabled_status
from v5_helpers import Clock

RUN = '00112233-4455-6677-8899-aabbccddeeff'


class Sink(io.BytesIO):
    def close(self):
        pass


class Writer:
    def __init__(self, *, target, **kwargs):
        self.target = target
        self.alive = False

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def join(self, timeout):
        assert not self.alive and timeout == 0

    def run(self):
        try:
            self.target()
        finally:
            self.alive = False


def controlled(tmp_path, monkeypatch, **kwargs):
    sink = kwargs.pop('sink', Sink())
    trace = None

    async def finish():
        trace._thread.run()

    trace = DebugTrace(DebugTraceConfig(str(tmp_path), RUN, 'a' * 64, 'b' * 64),
                       at_ms=1000, domain='controlled_ms', _thread_factory=Writer,
                       _open_file=kwargs.pop('_open_file', lambda: sink), _wait=finish, **kwargs)
    return trace, sink


def records(sink):
    return [json.loads(line) for line in sink.getvalue().splitlines()]


@pytest.mark.asyncio
async def test_order_identity_alias_scalar_capture_and_clean_close(tmp_path, monkeypatch):
    trace, sink = controlled(tmp_path, monkeypatch)
    alias = trace.alias('burst', RUN)
    trace.emit('producer', 1, 1001, action='ready', burst=alias, sequence=0, ready_ms=1001)
    await trace.close()
    data = records(sink)
    status = trace.status()
    assert status['complete'] and status['closed'] and not status['writer_alive']
    assert status['written'] == len(data) == status['attempted'] + 1
    assert [v['ordinal'] for v in data] == list(range(1, len(data) + 1))
    assert data[0]['event'] == 'trace_start' and data[-1]['event'] == 'trace_end'
    assert data[0]['values']['source_sha256'] == 'a' * 64
    assert data[3]['values']['burst'] == alias and len(alias) == 32
    assert data[-1]['values']['last_data_ordinal'] == status['attempted']
    assert data[-1]['values']['written'] + 1 == status['written']
    assert RUN not in json.dumps(data[3]['values'])
    assert not list(tmp_path.iterdir())  # Fake sink deliberately does no disk I/O.
    await trace.close()
    assert records(sink) == data


@pytest.mark.asyncio
async def test_queue_loss_has_missing_ordinal_and_external_count(tmp_path, monkeypatch):
    monkeypatch.setattr(trace_module, 'MAX_QUEUE', 4)
    trace, sink = controlled(tmp_path, monkeypatch)
    for sequence in range(3):
        trace.emit('producer', 1, 1001, action='ready', sequence=sequence)
    await trace.close()
    assert not trace.status()['complete'] and trace.status()['dropped'] == 3
    assert records(sink)[-1]['ordinal'] > len(records(sink))
    assert records(sink)[-1]['values']['dropped'] == 3


@pytest.mark.parametrize('values', [
    {'action': 'ready', 'sequence': True},
    {'action': 'ready', 'sequence': float('nan')},
    {'action': 'ready', 'sequence': [1]},
    {'action': 'ready', 'audio': b'secret audio'},
    {'action': 'ready', 'cause': 'wss://secret/channel?ticket=secret'},
    {'action': 'secret text'},
    {'action': 'ready', 'burst': RUN},
    {'action': 'ready', 'source_timestamp_ms': -1},
])
@pytest.mark.asyncio
async def test_invalid_or_private_fields_are_rejected_without_capture(tmp_path, monkeypatch, values):
    trace, sink = controlled(tmp_path, monkeypatch)
    trace.emit('producer', 1, 1001, **values)
    await trace.close()
    assert trace.status()['rejected'] == 1 and not trace.status()['complete']
    assert all(v['event'] != 'producer' for v in records(sink))
    assert b'secret' not in sink.getvalue()


@pytest.mark.parametrize('failure', ['open', 'write', 'flush', 'short'])
@pytest.mark.asyncio
async def test_sink_failure_remains_outside_sink_and_warning_cannot_crash(tmp_path, monkeypatch, failure):
    class FailedSink(Sink):
        def write(self, data):
            if failure == 'write':
                raise OSError('private path/secret')
            return 1 if failure == 'short' else super().write(data)

        def flush(self):
            if failure == 'flush':
                raise OSError('private path/secret')

    def open_file():
        if failure == 'open':
            raise OSError('private path/secret')
        return FailedSink()

    def bad_logger(*args, **kwargs):
        raise RuntimeError('custom logging handler')

    monkeypatch.setattr(trace_module.logging.getLogger('zenptt.debug'), 'warning', bad_logger)
    trace, _ = controlled(tmp_path, monkeypatch, _open_file=open_file)
    await trace.close()
    assert trace.status()['failure_code'] == 'sink_error'
    assert trace.status()['errors'] >= 1 and not trace.status()['complete']


@pytest.mark.parametrize('limit,value', [('MAX_RECORD_BYTES', 10), ('MAX_FILE_BYTES', 10)])
@pytest.mark.asyncio
async def test_byte_bounds_invalidate_without_oversized_write(tmp_path, monkeypatch, limit, value):
    monkeypatch.setattr(trace_module, limit, value)
    trace, sink = controlled(tmp_path, monkeypatch)
    await trace.close()
    assert not trace.status()['complete'] and trace.status()['file_bytes'] <= value
    assert not sink.getvalue()


@pytest.mark.asyncio
async def test_stream_isolation_open_balance_and_exhaustion(tmp_path, monkeypatch):
    trace, sink = controlled(tmp_path, monkeypatch, role='supervisor')
    child = trace.open_stream('client', 1001)
    trace.emit('session', child, 1002, action='attached', transport=1)
    trace.close_stream(child, 1003)
    next_child = trace.open_stream('client', 1004)
    assert next_child > child
    trace.close_stream(next_child, 1005)
    await trace.close()
    assert trace.status()['complete']
    assert records(sink)[3]['stream'] == child
    assert records(sink)[0]['component'] == 'trace'
    assert records(sink)[2]['component'] == 'supervisor'
    assert records(sink)[3]['component'] == 'client'
    trace, _ = controlled(tmp_path, monkeypatch)
    assert all(trace.open_stream('client', 1001) for _ in range(16))
    assert trace.open_stream('client', 1001) is None
    await trace.close()
    assert trace.status()['failure_code'] == 'stream_limit'


@pytest.mark.asyncio
async def test_unclosed_child_cannot_be_claimed_complete(tmp_path, monkeypatch):
    trace, _ = controlled(tmp_path, monkeypatch)
    trace.open_stream('client', 1001)
    await trace.close()
    assert trace.status()['failure_code'] == 'streams_open'


@pytest.mark.asyncio
async def test_close_uses_existing_deadline_and_cannot_reenable_stuck_writer(tmp_path, monkeypatch):
    trace, _ = controlled(tmp_path, monkeypatch)
    trace._wait = None
    c = HeadlessClient(ClientConfig('ws://test', debug_trace=trace.config))
    c._debug_trace, c._trace_stream = trace, 1
    await c.close_debug_trace(deadline=asyncio.get_running_loop().time())
    assert trace.status()['failure_code'] == 'close_timeout'
    await c.set_debug_trace_enabled(True)
    assert c._debug_trace is trace  # No accumulating abandoned writer threads.
    trace._thread.run()
    assert not trace.status()['complete']


@pytest.mark.asyncio
async def test_cancelled_close_marks_incomplete_and_propagates_cancellation(tmp_path, monkeypatch):
    trace, _ = controlled(tmp_path, monkeypatch)

    async def cancelled():
        raise asyncio.CancelledError

    trace._wait = cancelled
    with pytest.raises(asyncio.CancelledError):
        await trace.close()
    trace._thread.run()
    assert trace.status()['failure_code'] == 'close_cancelled'


@pytest.mark.asyncio
async def test_default_off_no_writer_file_hash_clock_or_payload_work(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('debug work while disabled')

    monkeypatch.setattr(client_module, 'DebugTrace', forbidden)
    monkeypatch.setattr(trace_module.hashlib, 'sha256', forbidden)
    c = HeadlessClient(ClientConfig('ws://test'), now_ms=forbidden)
    assert c.debug_trace_status() == disabled_status()
    await c.set_debug_trace_enabled(False)
    await c.close_debug_trace()
    assert c._debug_trace is None and not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_public_start_toggle_generations_and_shared_ownership(tmp_path, monkeypatch):
    made = []

    def factory(config, **kwargs):
        trace, _ = controlled(tmp_path, monkeypatch)
        made.append(trace)
        return trace

    monkeypatch.setattr(client_module, 'DebugTrace', factory)
    clock = Clock(1000)
    c = HeadlessClient(ClientConfig('ws://test', debug_trace=DebugTraceConfig(str(tmp_path), RUN)),
                       now_ms=lambda: clock.now, sleep_until_ms=clock.sleep_until)

    async def connection():
        c._ready.set()

    c._connection_loop = connection
    await c.start()
    assert c.debug_trace_status()['enabled']
    await c.set_debug_trace_enabled(True)
    assert len(made) == 1
    await c.set_debug_trace_enabled(False)
    assert made[0].status()['complete']
    await c.set_debug_trace_enabled(True)
    assert len(made) == 2 and made[0].segment_id != made[1].segment_id
    child = HeadlessClient(c.config, _debug_trace=made[1], now_ms=lambda: 1000)
    await child._start_debug_trace()
    assert child._trace_stream != c._trace_stream
    with pytest.raises(ValueError, match='supervisor'):
        await child.set_debug_trace_enabled(False)
    await child.close_debug_trace()
    assert made[1].status()['writer_alive']
    await c.close_debug_trace()
    assert made[1].status()['complete']
    await c.stop()


def test_config_validation_environment_and_exclusive_segment(tmp_path, monkeypatch):
    monkeypatch.delenv('ZENPTT_DEBUG_TRACE_DIRECTORY', raising=False)
    assert DebugTraceConfig.from_environment() is None
    with pytest.raises(ValueError):
        DebugTraceConfig('', RUN)
    with pytest.raises(ValueError):
        DebugTraceConfig(str(tmp_path), RUN.upper())
    with pytest.raises(ValueError):
        DebugTraceConfig(str(tmp_path), RUN, 'secret')
    monkeypatch.setenv('ZENPTT_DEBUG_TRACE_DIRECTORY', str(tmp_path))
    config = DebugTraceConfig.from_environment()
    assert config.directory == str(tmp_path)
    trace = DebugTrace(config, at_ms=0, domain='controlled_ms', _thread_factory=Writer)
    with trace._create_file() as sink:
        sink.write(b'original')
    with pytest.raises(FileExistsError):
        trace._create_file()
    assert Path(trace.path).read_bytes() == b'original'


@pytest.mark.asyncio
async def test_foreign_finalizers_use_bounded_scalar_bridge_and_one_callback(tmp_path, monkeypatch):
    trace, sink = controlled(tmp_path, monkeypatch)
    callbacks = []

    class Loop:
        def call_soon_threadsafe(self, callback):
            callbacks.append(callback)

    with monkeypatch.context() as foreign:
        foreign.setattr(trace_module.threading, 'get_ident', lambda: -1)
        for used in (640, 0):
            trace.post(Loop(), 'budget', 1, 1001, action='release', bytes=640,
                       used_bytes=used, limit_bytes=2000, shared=False)
    assert len(callbacks) == 1 and len(trace._deferred) == 2
    callbacks[0]()
    await trace.close()
    assert trace.status()['complete']
    assert [v['values']['used_bytes'] for v in records(sink) if v['event'] == 'budget'] == [640, 0]


@pytest.mark.asyncio
async def test_scalar_bridge_overflow_or_publication_contention_invalidates(tmp_path, monkeypatch):
    monkeypatch.setattr(trace_module, 'MAX_QUEUE', 4)
    trace, _ = controlled(tmp_path, monkeypatch)

    class Loop:
        def call_soon_threadsafe(self, callback):
            pass

    with monkeypatch.context() as foreign:
        foreign.setattr(trace_module.threading, 'get_ident', lambda: -1)
        for _ in range(2):
            trace.post(Loop(), 'budget', 1, 1001, action='release', bytes=0,
                       used_bytes=0, limit_bytes=2000, shared=False)
    assert len(trace._queue) + len(trace._deferred) <= 4
    await trace.close()
    assert not trace.status()['complete'] and trace.status()['failure_code'] == 'foreign_thread'
