"""Exercise controlled client adapters and the Linux child-pipe evidence path."""

import asyncio
import atexit
from collections import deque
import gc
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sysconfig
import sys
import weakref
from unittest.mock import patch
from types import SimpleNamespace

import pytest

from zenptt_headless import ClientConfig, PcmAudio, ReceiveInterrupted, ReceivedBurst
from zenptt_headless.bot import BotConfig, _BotRunner
from zenptt_headless.client import HeadlessClient
from zenptt_headless.diagnostics import Diagnostics
from zenptt_headless.echo_supervisor import EchoSupervisor


ROOT = Path(__file__).resolve().parents[2]


def load_fixture(monkeypatch, path):
    monkeypatch.syspath_prepend(str(ROOT / "examples/qrz_bot"))
    name = "fixture_" + path.stem.replace("-", "_")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def load_native_hook(monkeypatch):
    monkeypatch.setattr(atexit, 'register', lambda _: None)
    for target, name in ((_BotRunner, '__init__'), (_BotRunner, '_outcome'),
                         (_BotRunner, '_send_response'), (_BotRunner, '_retain'),
                         (HeadlessClient, '_attach_transport'), (HeadlessClient, '_handle_control'),
                         (HeadlessClient, 'send_audio'), (HeadlessClient, 'stop'),
                         (Diagnostics, '__init__')):
        monkeypatch.setattr(target, name, getattr(target, name))
    monkeypatch.setattr(signal, 'SIGUSR1', 1, raising=False)
    monkeypatch.setattr(signal, 'signal', lambda *_: None)
    monkeypatch.delenv('ZENPTT_V5_NATIVE_DIRECTORY', raising=False)
    return load_fixture(monkeypatch, ROOT / 'scripts/headless-test-hooks.py')



@pytest.mark.parametrize('outcome', ['timeout', 'eof', 'marker'])
def test_marker_wait_records_only_actual_expiration(monkeypatch, outcome):
    fixture = load_fixture(monkeypatch, ROOT / 'scripts/test-headless-signal.py')
    rows = []
    monkeypatch.setattr(fixture, 'retain_signal', lambda event, **values: rows.append(dict(event=event, **values)))
    ticks = iter([10.0, 10.1] if outcome == 'timeout' else [10.0, 10.01])
    monkeypatch.setattr(fixture.time, 'monotonic', lambda: next(ticks))
    child = SimpleNamespace(process=SimpleNamespace(pid=33, poll=lambda: None), eof=set(),
                            completed_stdout=lambda: b'NEVER\n' if outcome == 'marker' else b'partial output')

    def read_ready(_timeout):
        assert outcome == 'eof'
        child.eof.update(('stdout', 'stderr'))
        child.process.poll = lambda: 0

    child.read_ready = read_ready
    if outcome == 'marker':
        fixture.wait_for_marker(child, 'NEVER', .1)
        assert [row['event'] for row in rows] == ['marker_wait_started', 'marker']
    else:
        with pytest.raises(AssertionError, match='Child did not publish NEVER'):
            fixture.wait_for_marker(child, 'NEVER', .1)
        assert [row['event'] for row in rows] == (['marker_wait_started', 'wait_timeout']
                                                if outcome == 'timeout' else ['marker_wait_started'])
        if outcome == 'timeout':
            assert rows[-1] == dict(event='wait_timeout', pid=33, wait_kind='marker', marker='NEVER',
                                   timeout=.1, started=10., deadline=10.1, exit_code=None)


def test_native_observer_defers_pcm_io_and_retains_independent_exact_bytes(monkeypatch, tmp_path):
    hook = load_native_hook(monkeypatch)

    class Writer:
        def __init__(self, *, target, args, **kwargs):
            self.target, self.args = target, args
            self.alive = True

        def start(self):
            pass

        def join(self, seconds):
            assert seconds == 0.5
            self.target(*self.args)
            self.alive = False

        def is_alive(self):
            return self.alive

    def forbidden(_):
        raise AssertionError('Uncontrolled scheduling')

    hook.threading = SimpleNamespace(Thread=Writer)
    hook.time = SimpleNamespace(monotonic_ns=lambda: 1000000, CLOCK_BOOTTIME=7,
                                clock_gettime_ns=lambda _: 1000000, sleep=forbidden)
    monkeypatch.setenv('ZENPTT_V5_NATIVE_DIRECTORY', str(tmp_path))
    monkeypatch.setenv('ZENPTT_V5_NATIVE_IDENTITY', '{"job_id":"synthetic"}')
    monkeypatch.setenv('ZENPTT_V5_CAPTURE_CASE', 'controlled-pcm-observer')
    audio = PcmAudio(chunks=(b'\x01\x00' * 320, b'\x02\x00' * 320))
    reference = weakref.ref(audio)
    hook.native_event('local_input', audio=audio, client=1)
    del audio
    gc.collect()
    assert reference() is None and not list(tmp_path.iterdir())
    assert len(hook._native_queue) == 1 and hook._native_bytes <= hook.NATIVE_QUEUE_BYTES
    hook.native_closed()
    directory, = tmp_path.iterdir()
    rows = [json.loads(line) for line in (directory / 'events.jsonl').read_text().splitlines()]
    raw = b'\x01\x00' * 320 + b'\x02\x00' * 320
    assert (directory / rows[0]['pcm']).read_bytes() == raw
    assert rows[0]['pcm_sha256'] == hashlib.sha256(raw).hexdigest()
    assert rows[1]['event'] == 'process_closed'
    assert json.loads((directory / 'closed.json').read_text()) == {'records': 2, 'capture_error': None}


@pytest.mark.asyncio
@pytest.mark.parametrize("path, class_name", [
    ("headless/tests/test_bot.py", "FakeClient"),
    ("headless/tests/test_bot_session.py", "SessionClient"),
    ("scripts/test-headless-signal.py", "FakeClient"),
])
async def test_bot_adapters_handle_real_runner_diagnostic_paths(monkeypatch, path, class_name):
    module = load_fixture(monkeypatch, ROOT / path)
    config = ClientConfig("ws://test")
    client_type = getattr(module, class_name)
    client = client_type() if path.endswith("test_bot.py") else client_type(config)
    handled = []

    async def failing_handler(burst):
        handled.append(burst)
        raise ValueError("controlled handler failure")

    interrupted = asyncio.Event()
    def outcome(value):
        if value.reason == "payload_mismatch":
            interrupted.set()
    runner = _BotRunner(BotConfig(config, on_outcome=outcome), failing_handler, client)
    burst = ReceivedBurst("source", 0, PcmAudio(bytes(640)), (), (), "complete")
    collector = asyncio.create_task(runner._collect())
    try:
        await client.events.put(burst)
        assert await runner.receive_queue.get() is burst
        await runner._handle_burst(burst)
        assert handled == [burst]
        assert runner.current_handler is None and runner.send_queue.empty()
        await client.events.put(burst)
        assert await runner.receive_queue.get() is burst
        runner.receive_queue.put_nowait(burst)
        await client.events.put(ReceiveInterrupted(None, None, "payload_mismatch"))
        await interrupted.wait()
        await client.events.put(burst)
        assert await runner.receive_queue.get() is burst
        assert runner.receive_queue.empty()
        assert client._retained_bursts == [burst]
        client._retained_bursts.clear()
        # Let the collector finish the admitted event and wait for the next input.
        await asyncio.sleep(0)
        runner.stop_event.set()
        await client.events.put(burst)
        await collector
        assert client._retained_bursts == [burst]
        assert runner.receive_queue.empty()
    finally:
        collector.cancel()
        await asyncio.gather(collector, return_exceptions=True)



@pytest.mark.asyncio
async def test_echo_signal_adapter_starts_both_real_supervisor_assignments(monkeypatch, capsys):
    fixture = load_fixture(monkeypatch, ROOT / "scripts/test-headless-signal.py")
    echo = fixture.echo_module
    # Let the existing fixture install its adapters, but replace the process entry point.
    monkeypatch.setattr(echo, "main", lambda: None)
    monkeypatch.setattr(echo, "HeadlessClient", echo.HeadlessClient)
    monkeypatch.setattr(echo, "connect", echo.connect)
    with patch.dict(os.environ):
        fixture.run_echo_child("echo-clean")
    clients = []

    async def run_session(config, _handler, client):
        assert client.config == config.client
        clients.append(client)
        await client.start()
        client.record_diagnostic("error", reason="protocol")
        client.diagnostic_voice_busy("handler", True)
        client.diagnostic_voice_busy("handler", False)
        await client.stop()

    monkeypatch.setattr(echo, "run_bot_session", run_session)
    supervisor = EchoSupervisor("ws://test", "ws://test/internal/echo/control", 2)
    await asyncio.gather(supervisor._run_session("1"), supervisor._run_session("2"))
    assert {client.index for client in clients} == {1, 2}
    output = capsys.readouterr().out.splitlines()
    assert output.count("ECHO_READY") == 1
    assert {"ECHO_STOPPED_1", "ECHO_STOPPED_2"} <= set(output)
    assert not supervisor.diagnostics.enabled


def test_snapshot_hook_tracks_shared_collector_without_live_sessions(monkeypatch, capsys):
    hook = load_native_hook(monkeypatch)
    retained = []
    monkeypatch.setattr(hook, "_retain", lambda owner, burst, reason: retained.append((owner, burst, reason)))
    monkeypatch.setenv("ZENPTT_TEST_HANDLER", "metadata")
    burst = ReceivedBurst("retained", 1, PcmAudio(bytes([1, 0]) * 320), (), (),
                          "session_lost", next_sequence=1, incomplete=True,
                          source_result=None)
    class Owner:
        pass

    owner = Owner()
    owner.client = owner
    hook.observed_retain(owner, burst, "session_lost")
    observation = json.loads(capsys.readouterr().out.removeprefix("tail_observer_result "))
    assert retained == [(owner, burst, "session_lost")]
    assert observation["frames"] == 1
    assert observation["pcm_sha256"] == hashlib.sha256(bytes([1, 0]) * 320).hexdigest()
    assert observation["incomplete"] and observation["source_result"] is None
    assert observation["final_next_sequence"] is None
    supervisor = EchoSupervisor("ws://test", "ws://test/internal/echo/control", 2)
    expected = supervisor.diagnostics.snapshot()

    def assert_single_snapshot():
        hook.snapshot_signal(None, None)
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1
        assert json.loads(lines[0].removeprefix("headless_diagnostic_snapshot "))["snapshot"] == expected
        assert supervisor.diagnostics.snapshot() == expected

    assert_single_snapshot()
    clients = [HeadlessClient(ClientConfig("ws://test"), diagnostics=supervisor.diagnostics)
               for _ in range(2)]
    references = [weakref.ref(client) for client in clients]
    assert_single_snapshot()
    clients.clear()
    gc.collect()
    assert all(reference() is None for reference in references)
    assert_single_snapshot()
    collector = weakref.ref(supervisor.diagnostics)
    supervisor = None
    gc.collect()
    assert collector() is None
    assert not hook._collectors


@pytest.mark.parametrize('fault', [None, 'bytes', 'items', 'records', 'metadata', 'contention'])
def test_native_capture_accounts_actual_burst_and_rejects_pressure(monkeypatch, fault):
    hook = load_native_hook(monkeypatch)
    assert hook.NATIVE_METADATA_CHARGE == 512 * 1024
    assert hook.NATIVE_QUEUE_BYTES == 8 * 1024 * 1024
    monkeypatch.setenv('ZENPTT_V5_NATIVE_DIRECTORY', 'managed')
    hook.time = SimpleNamespace(monotonic_ns=lambda: 1000000, CLOCK_BOOTTIME=7,
                                clock_gettime_ns=lambda _: 1000000)
    hook._native_lock = SimpleNamespace(acquire=lambda _: fault != 'contention',
                                        release=lambda: None)
    hook._native_worker = object()
    if fault == 'items':
        hook._native_queue.extend([None] * 256)
    elif fault == 'records':
        hook._ordinal = 20000
    elif fault == 'bytes':
        hook._native_bytes = hook.NATIVE_QUEUE_BYTES
    if fault:
        hook.native_event('receive_control', control={'type': 'x'*257 if fault == 'metadata' else 'channel_state'})
        assert hook._capture_error == dict(bytes='queue_capacity', items='queue_capacity',
            records='record_capacity', metadata='metadata', contention='contention')[fault]
        count = hook._ordinal
        hook.native_event('process_closed')
        assert hook._ordinal == count
        return
    # Retain a burst without permitting the writer to run, including three PCM events.
    for i in range(17):
        hook.native_event('local_input' if i in (5, 7, 13) else 'receive_control',
            client=2, audio=SimpleNamespace(chunks=(bytes(25600),)) if i in (5, 7, 13) else None,
            control={'type': 'channel_state'})
    assert hook._capture_error is None and hook._ordinal == 17
    assert hook._native_bytes < 128*1024
    assert [item[1]['ordinal'] for item in hook._native_queue] == list(range(1, 18))
    # A single oversized PCM cannot bypass the same finite byte admission.
    hook.native_event('local_input', audio=SimpleNamespace(chunks=(bytes(8*1024*1024),)))
    assert hook._capture_error == 'queue_capacity' and hook._ordinal == 17


@pytest.mark.parametrize('fault', ['write', 'flush'])
def test_native_writer_failure_cannot_publish_clean_closure(tmp_path, monkeypatch, fault):
    hook = load_native_hook(monkeypatch)
    original_open = Path.open
    class Stream:
        def __init__(self, path, *args, **kwargs):
            self.stream = original_open(path, *args, **kwargs)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.stream.close()
        def write(self, value):
            if fault == 'write':
                raise OSError('private exception detail')
            return self.stream.write(value)
        def flush(self):
            raise OSError('private exception detail')
    def opened(path, *args, **kwargs):
        return Stream(path,*args,**kwargs) if path.name == 'events.jsonl' else original_open(path,*args,**kwargs)
    monkeypatch.setattr(Path,'open',opened)
    class Lock:
        def __enter__(self):
            return self
        def __exit__(self,*args):
            pass
    monkeypatch.setenv('ZENPTT_V5_NATIVE_IDENTITY', '{}')
    monkeypatch.setenv('ZENPTT_V5_CAPTURE_CASE', 'managed')
    hook.uuid = SimpleNamespace(uuid4=lambda: SimpleNamespace(hex='a' * 32))
    hook._native_bytes = 1024
    hook._native_stopping = True
    hook._native_lock = Lock()
    hook._native_queue = deque([(1024, dict(event='process_closed', ordinal=1), None)])
    hook.native_writer(tmp_path)
    assert hook._capture_error == 'writer_io' and hook._native_written == 0
    closed=json.loads((tmp_path/('application-'+'a'*32)/'closed.json').read_bytes())
    assert closed == dict(records=0,capture_error='writer_io')


def test_child_marker_stream_preserves_partial_lines_until_eof(monkeypatch):
    fixture = load_fixture(monkeypatch, ROOT / 'scripts/test-headless-signal.py')
    child = fixture.Child(SimpleNamespace(pid=1, poll=lambda: None), None)
    data = child.output['stdout']
    data.extend(b'FRAG')
    assert child.completed_stdout() == b''
    data.extend(b'MENTED_MARKER\nFIRST_MARKER\nSECOND_MARKER\nEOF_MARKER')
    assert child.completed_stdout().splitlines() == [b'FRAGMENTED_MARKER', b'FIRST_MARKER', b'SECOND_MARKER']
    child.eof.add('stderr')
    assert b'EOF_MARKER' not in child.completed_stdout()
    def final_read(_timeout):
        child.eof.add('stdout')
        child.process.poll = lambda: 0
    child.read_ready = final_read
    fixture.wait_for_marker(child, 'EOF_MARKER')
    assert child.completed_stdout().splitlines()[-1] == b'EOF_MARKER'


@pytest.mark.parametrize('failure', [None, 'action', 'cleanup'], ids=['success', 'failed-action', 'failed-cleanup'])
def test_child_harness_binds_result_and_closes_once(monkeypatch, failure):
    fixture = load_fixture(monkeypatch, ROOT / 'scripts/test-headless-signal.py')
    process = SimpleNamespace(pid=42, poll=lambda: 72)
    child = SimpleNamespace(process=process)
    events = []
    monkeypatch.setattr(fixture, 'start_child', lambda mode, delay: child)
    monkeypatch.setattr(fixture, 'wait_for_marker', lambda *args, **kwargs: events.append('ready'))
    def cleanup(actual):
        assert actual is child
        events.append('cleanup')
        return 'own stdout', 'own stderr', 'bad cleanup' if failure == 'cleanup' else ''
    monkeypatch.setattr(fixture, 'terminate_child', cleanup)
    monkeypatch.setattr(fixture, 'retain_signal', lambda event, **values: events.append((event, values)))
    def action(actual):
        assert actual is child
        events.append('action')
        if failure == 'action':
            raise ValueError('expected 1, got 72')
    if failure:
        with pytest.raises(AssertionError) as caught:
            fixture.check_child('controlled', 'exit=1', action)
        for part in ('controlled', 'exit=1', '72', 'own stdout', 'own stderr',
                     'expected 1, got 72' if failure == 'action' else 'bad cleanup'):
            assert part in str(caught.value)
    else:
        assert fixture.check_child('controlled', 'exit=1', action) == ('own stdout', 'own stderr')
    assert events[:3] == ['ready', 'action', 'cleanup']
    assert events[3:] == [('case_closed', dict(pid=42, mode='controlled', expected='exit=1',
        exit_code=72, cleanup_error='bad cleanup' if failure == 'cleanup' else '',
        primary_failure='ValueError' if failure == 'action' else None))]

def test_linux_child_pipe_originals(monkeypatch, record_property):
    script = ROOT / 'scripts/test-headless-signal.py'
    env = os.environ.copy()
    if sys.platform.startswith('linux'):
        env['PYTHONPATH'] = os.pathsep.join(str(ROOT / p) for p in ('headless/src', 'examples/qrz_bot'))
        args = [sys.executable, str(script)]
    else:
        # Use the same pinned Python base as the product. Only this harness and its
        # import dependencies are mounted; the two synthetic children need no services.
        image = (ROOT / 'headless/Dockerfile').read_text().splitlines()[0].split()[1]
        args = ['docker', 'run', '--rm', '--network=none', '--read-only', '--tmpfs', '/tmp',
                '-e', 'PYTHONDONTWRITEBYTECODE=1', '-e', 'PYTHONPATH=/app:/example:/deps']
        for source, target in ((script, '/test-signal.py'), (ROOT / 'headless/src', '/app'),
                               (ROOT / 'examples/qrz_bot', '/example'), (sysconfig.get_path('purelib'), '/deps')):
            args.extend(['--mount', f'type=bind,source={source},target={target},readonly'])
        args.extend([image, 'python', '/test-signal.py'])
    raw = subprocess.check_output([*args, '--local-pipe-controls'], env=env, timeout=90)
    reader = load_fixture(monkeypatch, ROOT / 'tests/local/observations/assess-runtime-traces.py')
    assert reader.shutdown(raw, json.loads, local_pipes=True)['cases'] == 2
    rows = [json.loads(line) for line in raw.splitlines()]
    for marker in ('FRAGMENTED_MARKER', 'SECOND_MARKER', 'EOF_MARKER'):
        altered = [dict(row, marker='CHILD_READY') if row['event'] == 'marker' and row['marker'] == marker
                   else row for row in rows]
        with pytest.raises(ValueError, match='marker stream'):
            reader.shutdown('\n'.join(map(json.dumps, altered)).encode(), json.loads, local_pipes=True)
    record_property('linux_child_pipe_trace', raw.decode('utf-8'))
