"""Controlled application ownership, outcome and actual supervisor-path checks."""

import asyncio
import gc
from dataclasses import replace
import logging
import weakref

import pytest

from zenptt_headless import (
    BotConfig,
    ClientConfig,
    NoResponse,
    PcmAudio,
    ReceivedBurst,
    SendResult,
    run_bot_session,
)
from zenptt_headless.bot import _BotRunner, _discard_owned_client
from zenptt_headless.echo_handler import make_echo_handler
from zenptt_headless.echo_supervisor import EchoSupervisor
from zenptt_headless.types import LossRange
from v5_helpers import INC, Clock
from app_v5_helpers import (
    Peer,
    make_client,
    settle,
    ID,
)


def test_public_bot_config_bounds():
    client = ClientConfig("ws://test")
    for size in (1, 1024):
        assert ClientConfig("ws://test", event_queue_size=size).event_queue_size == size
    for size in (0, 1025, True):
        with pytest.raises(ValueError):
            ClientConfig("ws://test", event_queue_size=size)
    for size in (1, 67_108_864):
        assert BotConfig(client, send_queue_bytes=size).send_queue_bytes == size
    assert BotConfig(client, busy_retry_seconds=1).busy_retry_seconds == 1
    for receive, send, timeout in [(1, 1, 0.01), (4, 32, 5.0)]:
        config = BotConfig(client, receive_queue_size=receive, send_queue_size=send, shutdown_seconds=timeout)
        assert (config.receive_queue_size, config.send_queue_size, config.shutdown_seconds) == (receive, send, timeout)
    for field, values in [
        ("shutdown_seconds", (0, 5.01, float("nan"), float("inf"))),
        ("receive_queue_size", (0, 5, 1.5)),
        ("send_queue_bytes", (0, 67_108_865)),
        ("busy_retry_seconds", (0.999, float("nan"), float("inf"))),
        ("send_queue_size", (0, 33, True)),
    ]:
        for value in values:
            with pytest.raises(ValueError):
                BotConfig(client, **{field: value})


def source(**changes):
    event = ReceivedBurst(
        ID,
        0,
        PcmAudio(chunks=(bytes([1]) * 640, bytes([2]) * 640)),
        (),
        (),
        "complete",
        channel_incarnation_id=INC,
        next_sequence=2,
        final_next_sequence=2,
        resolved_next_sequence=2,
        source_result="complete",
    )
    return replace(event, **changes)


@pytest.mark.asyncio
async def test_trace_preserves_pcm_and_separates_custody_decode_handler_consumption(tmp_path, monkeypatch):
    from test_debug_trace import controlled, records
    from v5_helpers import client, connected, frames

    c, _ = client()
    trace, sink = controlled(tmp_path, monkeypatch)
    c._debug_trace, c._trace_stream = trace, 1
    c._loop = asyncio.get_running_loop()
    c._trace_incarnation = trace.alias('incarnation', INC)
    c._configure_debug_owners()
    connected(c)
    c._assembler.start(ID, 0, incarnation=INC)
    c._assembler.media(ID, 0, frames(2))
    c._assembler.media(ID, 0, frames(2))  # Replay cannot reserve/decode a second copy.
    c._offer_event(c._assembler.seal(ID, 2, 'complete', 2))
    event = await c.receive()
    assert b''.join(event.audio.iter_chunks()) == bytes([1]) * 640 + bytes([2]) * 640
    assert c.consumed_cursor is None and c._pcm_budget.used_bytes >= 1280
    reference = weakref.ref(event.audio)
    event_id = id(event)

    async def handler(received):
        assert id(received) == event_id
        assert c.consumed_cursor is None
        return NoResponse('private application text')

    runner = _BotRunner(BotConfig(c.config), handler, c)
    await runner._handle_burst(event)
    assert c.consumed_cursor == (INC, 0, 2)
    assert runner.send_queue.empty()
    del event
    gc.collect()
    assert reference() is None and c._pcm_budget.used_bytes == 0
    await c.stop()
    await c.close_debug_trace()
    assert trace.status()['complete'], trace.status()
    data = records(sink)
    for sequence in (0, 1):
        reserve = next(v['ordinal'] for v in data if v['event'] == 'custody'
                       and v['values']['action'] == 'reserve' and v['values']['first_sequence'] == sequence)
        stored = next(v['ordinal'] for v in data if v['event'] == 'custody'
                      and v['values']['action'] == 'stored' and v['values']['first_sequence'] == sequence)
        decoded = next(v['ordinal'] for v in data if v['event'] == 'decode'
                       and v['values']['action'] == 'complete' and v['values']['sequence'] == sequence)
        assert reserve < stored < decoded
    consumed = next(v['ordinal'] for v in data if v['event'] == 'custody' and v['values']['action'] == 'consumed')
    returned = next(v['ordinal'] for v in data if v['event'] == 'application' and v['values']['action'] == 'handler_return')
    assert returned < consumed
    assert sum(v['event'] == 'decode' and v['values']['action'] == 'complete' for v in data) == 2
    assert sum(v['event'] == 'custody' and v['values']['action'] == 'replay' for v in data) == 2
    outcome = next(v['values'] for v in data if v['event'] == 'application' and v['values']['action'] == 'outcome')
    assert outcome['status'] == 'no_response' and outcome['cause'] == 'other_local_error'
    assert all('audio' not in v['values'] for v in data)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"final_next_sequence": None},
        {"source_result": "partial"},
        {"closes_burst": False},
        {"incomplete": True},
        {"first_sequence": 1},
        {"next_sequence": 1},
        {"resolved_next_sequence": 1},
        {"losses": (LossRange(0, 1),)},
        {"decode_errors": (0,)},
        {"audio": PcmAudio(bytes(640))},
    ],
)
async def test_incomplete_echo(changes):
    assert await make_echo_handler()(source(**changes)) == NoResponse("incomplete_input")


@pytest.mark.asyncio
async def test_previous_segment_and_duplicate_never_answer():
    handler = make_echo_handler()
    assert await handler(source(closes_burst=False)) == NoResponse("incomplete_input")
    assert await handler(source()) == NoResponse("previous_segment")
    complete = source(burst_index=1)
    assert await handler(complete) is complete.audio
    assert await handler(complete) == NoResponse("previous_segment")
    new = source(session_epoch=1, channel_incarnation_id="new")
    assert await handler(new) is new.audio
    assert await handler(complete) == NoResponse("previous_segment")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result,expected", [("complete", "sent"), ("partial", "interrupted"), (None, "unconfirmed")]
)
async def test_fresh_response_through_supervisor(monkeypatch, tmp_path, result, expected):
    clock = Clock()
    peer = Peer(clock, result)
    clients, outcomes = [], []

    def factory(config, **kwargs):
        c = make_client(clock, peer, config, **kwargs)
        clients.append(c)
        return c

    monkeypatch.setattr("zenptt_headless.echo_supervisor.HeadlessClient", factory)
    monkeypatch.setattr(
        "zenptt_headless.echo_supervisor.BotConfig",
        lambda **kw: BotConfig(**kw, on_outcome=outcomes.append),
    )
    supervisor = EchoSupervisor("ws://test", "ws://test/internal", 1, now_ms=lambda: clock.now)
    trace = sink = None
    if result == 'complete':
        from test_debug_trace import controlled
        trace, sink = controlled(tmp_path, monkeypatch, role='supervisor')
        supervisor._debug_trace = trace
        supervisor._trace_clients = {}
    supervisor._handle_message(
        '{"type":"assign","assignment_id":"' + ID + '","ticket":"private-ticket"}'
    )
    await settle()
    assert clients[0]._ready.is_set()
    assert any(m == {"type": "join_echo_bot", "ticket": "private-ticket"} for m in peer.controls)
    peer.source()
    await settle()
    assert peer.frames == []
    await clock.advance(10020)
    await clock.advance(10040)
    await settle()
    assert peer.frames == [(0, 10000, b"\x01"), (1, 10020, b"\x02"), (2, 10040, b"\x03")]
    await clock.advance(10060)
    await settle()
    if result is None:
        # Walk heartbeat boundaries explicitly; only the final result is withheld.
        for at in range(10500, 19000, 500):
            await clock.advance(at)
            await settle()
    assert outcomes[-1].status == expected
    receipt = outcomes[-1].send_result
    assert receipt.requested_frames == receipt.produced_frames == 3
    assert receipt.source_result == result
    assert receipt.burst_id != ID
    supervisor._handle_message('{"type":"revoke","assignment_id":"' + ID + '"}')
    await supervisor._stop_sessions()
    assert not supervisor.sessions and not supervisor._retiring
    assert clients[0]._connection_task is None
    if trace is not None:
        from test_debug_trace import records
        await trace.close()
        assert trace.status()['complete'], trace.status()
        data = records(sink)
        assert {v['stream'] for v in data} == {1, 2}
        outcome = next(v['values'] for v in data if v['event'] == 'application'
                       and v['values']['action'] == 'outcome' and v['values']['status'] == 'sent')
        terminal = next(v['values'] for v in data if v['event'] == 'terminal'
                        and v['values'].get('status') == 'sent')
        assert outcome['response_operation'] == terminal['operation']
        assert outcome['request_seq'] == receipt.request_seq
        assert any(v['event'] == 'supervisor' and v['values']['action'] == 'revoked'
                   and v['values']['child_stream'] == 2 for v in data)
        assert 'private-ticket' not in str(data)


@pytest.mark.asyncio
async def test_supervisor_complete_receipt_incomplete_local_input(monkeypatch):
    clock = Clock()
    peer = Peer(clock)
    outcomes = []
    monkeypatch.setattr(
        "zenptt_headless.echo_supervisor.HeadlessClient",
        lambda config, **kw: make_client(clock, peer, config, **kw),
    )
    monkeypatch.setattr(
        "zenptt_headless.echo_supervisor.BotConfig",
        lambda **kw: BotConfig(**kw, on_outcome=outcomes.append),
    )
    supervisor = EchoSupervisor("ws://test", "ws://test/internal", 1)
    supervisor._handle_message('{"type":"assign","assignment_id":"' + ID + '","ticket":"secret"}')
    await settle()
    peer.source(incomplete=True)
    await settle()
    assert [(o.status, o.reason) for o in outcomes] == [("no_response", "incomplete_input")]
    assert not any(m["type"] == "ptt_request" for m in peer.controls)
    await supervisor._stop_sessions()


@pytest.mark.asyncio
async def test_cleanup_retains_active_queued_and_collector_custody():
    clock = Clock()
    peer = Peer(clock)
    c = make_client(clock, peer)
    entered = asyncio.Event()

    async def handler(_):
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        run_bot_session(BotConfig(c.config, receive_queue_size=1), handler, c)
    )
    await settle()
    events = [source(burst_index=i) for i in range(4)]
    for event in events:
        c._offer_event(event)
    await settle()
    assert entered.is_set()
    task.cancel()
    await settle()
    with pytest.raises(asyncio.CancelledError):
        await task
    pending = c.take_pending_events()
    assert [e.burst_index for e in pending] == [0, 1, 2, 3]
    assert all(a is b for a, b in zip(events, pending))
    assert c.consumed_cursor is None
    assert c.take_pending_events() == ()
    ref = weakref.ref(events[0].audio)
    del events, pending, event, task
    gc.collect()
    assert ref() is None and c._pcm_budget.used_bytes == 0


@pytest.mark.asyncio
async def test_stale_epoch_handler_failure_and_explicit_disposal(caplog):
    clock = Clock()
    peer = Peer(clock)
    c = make_client(clock, peer)
    outcomes = []

    async def fail(_):
        raise ValueError("never-log-private")

    config = BotConfig(c.config, on_outcome=outcomes.append)
    runner = _BotRunner(config, fail, c)
    old = source(session_epoch=0)
    c._logical_epoch = 1
    await runner._handle_burst(old)
    current = source(session_epoch=1)
    await runner._handle_burst(current)
    assert [o.reason for o in outcomes] == ["session_lost", "handler_failure"]
    assert c._retained_bursts == [old, current]
    await c.stop()
    with caplog.at_level(logging.WARNING):
        _discard_owned_client(c, config)
    assert [o.status for o in outcomes][-2:] == ["custody_lost", "custody_lost"]
    assert outcomes[-1].receive_result.channel_incarnation_id == INC
    assert outcomes[-1].receive_result.first_sequence == 0
    assert outcomes[-1].receive_result.next_sequence == 2
    assert "private" not in caplog.text
    assert c.take_pending_events() == ()


@pytest.mark.asyncio
async def test_send_outcomes_are_not_promoted():
    c = make_client(Clock(), Peer(Clock()))
    outcomes = []
    runner = _BotRunner(BotConfig(c.config, on_outcome=outcomes.append), None, c)
    result = SendResult("unconfirmed", "result_timeout", produced_frames=1)

    async def send(*_, **__):
        return result

    c.send_audio = send
    await runner._send_response(ID, PcmAudio(bytes(640)), 0)
    assert outcomes[0].status == "unconfirmed" and outcomes[0].send_result is result


@pytest.mark.asyncio
async def test_busy_denial_uses_fresh_request_after_controlled_retry():
    clock = Clock()
    peer = Peer(clock)
    peer.denials = 3
    c = make_client(clock, peer)
    start = asyncio.create_task(c.start())
    await settle()
    await start
    outcomes = []
    runner = _BotRunner(
        BotConfig(c.config, busy_retry_seconds=2, on_outcome=outcomes.append), None, c
    )
    task = asyncio.create_task(runner._send_response(ID, PcmAudio(bytes(640)), 0))
    await settle()
    assert [m["request_seq"] for m in peer.controls if m["type"] == "ptt_request"] == [1]
    await clock.advance(12000)
    await settle()
    assert [m["request_seq"] for m in peer.controls if m["type"] == "ptt_request"] == [1, 2]
    await clock.advance(14000)
    await settle()
    await task
    assert [m["request_seq"] for m in peer.controls if m["type"] == "ptt_request"] == [1, 2, 3]
    assert outcomes[-1].status == "denied"
    await c.stop()


@pytest.mark.asyncio
async def test_cancel_finalizes_before_disconnect():
    clock = Clock()
    peer = Peer(clock)
    peer.cancel_release = asyncio.Event()
    c = make_client(clock, peer)
    runner = _BotRunner(BotConfig(c.config), None, c)
    task = asyncio.create_task(runner.run())
    runner.send_queue.put_nowait((ID, PcmAudio(bytes(6400)), 0))
    await settle()
    await clock.advance(10040)
    await settle()
    assert c._outgoing and not c._outgoing.producer_done
    runner.request_stop()
    await settle()
    assert peer.cancel_started.is_set()
    assert "disconnect" not in peer.order
    saved = runner._shutdown_send
    assert saved is not None and not saved.done()
    assert runner.current_send is None
    runner.request_stop()
    assert not saved.done()
    peer.cancel_release.set()
    await settle()
    await task
    assert peer.order.index("cancel_finished") < peer.order.index("disconnect")
    assert sum(m["type"] == "ptt_cancel" for m in peer.controls) == 1
    assert c._outgoing is None and c._connection_task is None

@pytest.mark.asyncio
async def test_session_change_cancels_handler_without_receive_notification():
    clock = Clock()
    c = make_client(clock, Peer(clock))

    async def start():
        pass

    c.start = start
    entered = asyncio.Event()
    canceled = asyncio.Event()
    handled = []

    async def handler(event):
        if event.session_epoch:
            handled.append(event)
            return None
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            canceled.set()

    task = asyncio.create_task(run_bot_session(BotConfig(c.config), handler, c))
    c._offer_event(source())
    await settle()
    assert entered.is_set()
    c._lose_session("resume_rejected")
    assert c._events.empty()  # No audio prefix and no receive notification.
    await settle()
    assert canceled.is_set()
    newer = source(session_epoch=1)
    c._offer_event(newer)
    await settle()
    assert handled == [newer]
    task.cancel()
    await settle()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(c.take_pending_events()) == 1


@pytest.mark.asyncio
async def test_cancellation_suppression_retains_input_without_queueing_response():
    c = make_client(Clock(), Peer(Clock()))

    async def ignores_cancel(event):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return event.audio

    runner = _BotRunner(BotConfig(c.config), ignores_cancel, c)
    event = source()
    task = asyncio.create_task(runner._handle_burst(event))
    await settle()
    runner._cancel_handler_for_session_loss(runner.current_handler)
    await settle()
    await task
    assert runner.send_queue.empty()
    assert c._retained_bursts == [event] and c.consumed_cursor is None
    await c.stop()
    c.take_pending_events()


@pytest.mark.asyncio
async def test_revoke_waits_for_cleanup_and_counts_retiring_capacity(monkeypatch):
    supervisor = EchoSupervisor("ws://test", "ws://test/internal", 2)
    release = asyncio.Event()
    canceled = asyncio.Event()

    async def session(ticket):
        try:
            await asyncio.Event().wait()
        finally:
            if ticket == "first":
                canceled.set()
                await release.wait()

    monkeypatch.setattr(supervisor, "_run_session", session)
    for key, ticket in [(ID, "first"), (INC, "second")]:
        supervisor._handle_message(
            '{"type":"assign","assignment_id":"' + key + '","ticket":"' + ticket + '"}'
        )
    await settle()
    sibling = supervisor.sessions[INC]
    supervisor._handle_message('{"type":"revoke","assignment_id":"' + ID + '"}')
    await settle()
    assert canceled.is_set() and not sibling.done()
    assert len(supervisor._retiring) == 1
    with pytest.raises(ValueError, match="assignment"):
        supervisor._handle_message(
            '{"type":"assign","assignment_id":"' + ID + '","ticket":"third"}'
        )
    stopping = asyncio.create_task(supervisor._stop_sessions())
    await settle()
    assert not stopping.done()
    release.set()
    await stopping
    assert not supervisor._retiring and sibling.done()


@pytest.mark.asyncio
async def test_supervisor_cancellation_joins_control_children():
    supervisor = EchoSupervisor("ws://test", "ws://test/internal")

    class Control:
        async def recv(self):
            await asyncio.Event().wait()

    before = set(asyncio.all_tasks())
    task = asyncio.create_task(supervisor._serve(Control()))
    await settle()
    task.cancel()
    await settle()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert set(asyncio.all_tasks()) == before


@pytest.mark.asyncio
async def test_cleanup_timeout_stops_supervision_and_arms_watchdog(monkeypatch):
    from zenptt_headless.echo_supervisor import _run_supervisor

    supervisor = EchoSupervisor("ws://test", "ws://test/internal", 1)
    starts = []

    class Watchdog:
        def start(self):
            starts.append(True)

    async def failed():
        raise TimeoutError("private cleanup detail")

    async def run():
        task = asyncio.create_task(failed())
        await settle()
        supervisor._retired(task)

    monkeypatch.setattr(supervisor, "run", run)
    await _run_supervisor(supervisor, Watchdog())
    assert supervisor.stop_event.is_set() and supervisor._cleanup_failed
    assert starts == [True]


@pytest.mark.asyncio
async def test_host_and_sibling_survive_session_failure():
    clients = [make_client(Clock(), Peer(Clock())) for _ in range(2)]

    async def start():
        pass

    for c in clients:
        c.start = start
    tasks = [
        asyncio.create_task(run_bot_session(BotConfig(c.config), make_echo_handler(), c))
        for c in clients
    ]
    await settle()
    tasks[0].cancel()
    await settle()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    assert not tasks[1].done() and not clients[1]._stopping.is_set()
    event = source(incomplete=True)
    clients[1]._offer_event(event)
    await settle()
    assert clients[1].consumed_cursor == (INC, 0, 2)
    tasks[1].cancel()
    await settle()
    with pytest.raises(asyncio.CancelledError):
        await tasks[1]


@pytest.mark.asyncio
async def test_corpus_application_cases():
    import struct
    from v5_helpers import TRACES

    fresh = TRACES["fresh_response"]
    clock = Clock(fresh["steps"][0]["at_ms"])
    peer = Peer(clock)
    c = make_client(clock, peer)
    outcomes = []
    task = asyncio.create_task(
        run_bot_session(BotConfig(c.config, on_outcome=outcomes.append), make_echo_handler(), c)
    )
    await settle()
    peer.feed(dict(type="burst_started", burst_id=ID, burst_index=0))
    wire = bytes.fromhex("050200112233445566778899aabbccddeeff000000000002")
    for label in fresh["setup"]["source_labels"]:
        wire += struct.pack(">QH", label, 1) + b"\x01"
    peer.feed(wire)
    peer.feed(
        dict(
            type="burst_sealed",
            burst_id=ID,
            burst_index=0,
            result="complete",
            final_next_sequence=2,
            resolved_next_sequence=2,
        )
    )
    await settle()
    await clock.advance(20020)
    await clock.advance(20040)
    await settle()
    assert [f[1] for f in peer.frames] == fresh["expect"]["response_labels"]
    assert outcomes[-1].send_result.burst_id != ID
    incomplete = TRACES["incomplete_echo"]
    handler = make_echo_handler()
    event = source(
        audio=PcmAudio(bytes(1920)),
        next_sequence=3,
        final_next_sequence=3,
        resolved_next_sequence=3,
        losses=tuple(LossRange(a, b - a) for a, b in incomplete["setup"]["local_gaps"]),
    )
    result = await handler(event)
    assert isinstance(result, NoResponse) and incomplete["expect"]["responses"] == 0
    assert result.reason == "incomplete_input"  # API name for corpus incomplete_source.
    task.cancel()
    await settle()
    with pytest.raises(asyncio.CancelledError):
        await task
