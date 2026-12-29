"""Shared v5 session, progressive sender and receiver custody owner."""

# Coordinates WebSocket join and resume, grant-gated Opus sends, and delivery of received bursts.

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .assembler import BurstAssembler
from .codec import OpusEncoder
from .diagnostics import Diagnostics
from .debug_trace import DebugTrace, DebugTraceConfig, clock_domain, disabled_status, safe_cause
from .elapsed import elapsed_ms
from .heartbeat import HeartbeatState, LatePong
from .memory import PcmBudget, PcmBudgetExceeded
from .outgoing import OutgoingBuffer
from .protocol import (AUDIO_FRAME_DURATION_MS, AudioPolicy, DOWNLINK, ECHO_CHANNEL, UPLINK,
                       MAX_MESSAGE_BYTES, MAX_SAFE_INTEGER,
                       SUBPROTOCOL, MediaEnvelope, decode_media, encode_media,
                       encode_control, parse_control, integer)
from .types import FRAME_BYTES, PcmAudio, ReceivedBurst, ReceiveInterrupted, SendResult, LossRange

WRITE_TIMEOUT_MS = 1000
REQUEST_TIMEOUT_MS = 5000
SNAPSHOT_TIMEOUT_MS = 5000
RECONNECT_DELAYS_MS = (0, 250, 500, 1000, 2000, 5000)
TERMINAL_CLOSE_CODES = frozenset((1002, 1008, 1009))
GRANT_POLL_INTERVAL_MS = 50
END_RETRY_MS = 500
SENDER_POLL_INTERVAL_MS = 20
START_READY_TIMEOUT_MS = 15_000
DEFAULT_EVENT_QUEUE_SIZE = 8
MAX_EVENT_QUEUE_SIZE = 1024
MAX_PENDING_INTAKE_EVENTS = 3  # Decode loss, accepted prefix, and refused range.


@dataclass(frozen=True)
class ClientConfig:
    server_url: str
    channel: str = 'Test'
    event_queue_size: int = DEFAULT_EVENT_QUEUE_SIZE
    diagnostics_enabled: bool = False
    debug_trace: DebugTraceConfig | None = None

    def __post_init__(self):
        if not self.server_url.startswith(('ws://', 'wss://')) or not self.channel:
            raise ValueError('Invalid server URL or channel')
        if type(self.event_queue_size) is not int or not 0 < self.event_queue_size <= MAX_EVENT_QUEUE_SIZE:
            raise ValueError('Invalid event queue size')
        if self.debug_trace is not None and not isinstance(self.debug_trace, DebugTraceConfig):
            raise ValueError('Invalid debug trace configuration')


@dataclass
class _TransportContext:
    socket: object
    generation: int  # Callback token is distinct from membership generation.
    epoch: int
    membership_generation: int
    heartbeat: HeartbeatState
    heartbeat_policy: AudioPolicy
    revision: int | None = None
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    retired: asyncio.Event = field(default_factory=asyncio.Event)
    connection_manager: object = None
    close_task: asyncio.Task | None = None


class InvalidElapsedClock(ValueError):
    pass


class InvalidSnapshot(ValueError):
    pass


@dataclass
class _Outgoing:
    request_seq: int
    epoch: int
    requested_frames: int = 0
    incarnation: str | None = None
    burst_id: str | None = None
    burst_index: int | None = None
    phase: str = 'waiting_grant'
    buffer: OutgoingBuffer = field(default_factory=OutgoingBuffer)
    grant: dict | None = None
    lease_expires_at_ms: int | None = None
    terminal: dict | None = None
    stop_reason: str | None = None
    active: bool = True
    producer_done: bool = False
    sent_transport: int = -1
    skip_sent: int = 0
    request_started: bool = False
    reply: dict | None = None
    sample: dict | None = None
    deadline: int | None = None
    finalization_deadline: int | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    operation: int = 0
    trace_burst: str | None = None


class HeadlessClient:
    def __init__(self, config: ClientConfig, *, echo_ticket=None, diagnostics=None,
                 now_ms=elapsed_ms, sleep_until_ms=None, decoder_factory=None,
                 encoder_factory=OpusEncoder, connector=connect, _debug_trace=None):
        self.config = config
        if echo_ticket is not None and not 1 <= len(echo_ticket) <= 256:
            raise ValueError('Invalid Echo ticket')
        self._echo_ticket = echo_ticket
        self.diagnostics = diagnostics or Diagnostics(config.server_url)
        self._owns_diagnostics = diagnostics is None
        self._diagnostic_stream = self.diagnostics.stream()
        self._now = now_ms
        self._debug_trace = _debug_trace
        self._owns_debug_trace = _debug_trace is None
        self._trace_stream = None
        self._trace_previous_failure = None
        self._trace_incarnation = None
        self._operation_seq = 0
        self._send_call_id = 0
        self._last_now = None
        self._sleep_until = sleep_until_ms or self._production_sleep
        self._encoder_factory = encoder_factory
        self._connector = connector
        self._events = asyncio.Queue(config.event_queue_size)
        self._pending_events = deque()
        self._retained_bursts = []
        self._queued_audio = 0
        self._capacity_changed = asyncio.Event()
        self._capacity_blocked = False
        self._loop = None
        self._pcm_budget = PcmBudget()
        self._pcm_budget.on_capacity = self._capacity_available
        options = {} if decoder_factory is None else {'decoder_factory': decoder_factory}
        self._assembler = BurstAssembler(pcm_budget=self._pcm_budget, **options)
        self._ready = asyncio.Event()
        self._stopping = asyncio.Event()
        self._connection_task = None
        self._transport = None
        self._close_tasks = set()
        self._transport_generation = 0
        self._generation = 0
        self._reserved_generation = 1
        self._logical_epoch = 0
        self._session_changed = asyncio.Event()
        self._resume_token = None
        self._incarnation = None
        self._snapshot = None
        self._policy = AudioPolicy()
        self._request_seq = 0
        self._listen_cursor = (0, 0)
        self._delivered_next_index = 0
        self._stale_burst_id = None
        self._outgoing = None
        self._terminal_reason = None
        self._ping_id = 0
        self._busy_retry_seconds = 1.0
        self._consumed_cursor = None

    @property
    def session_epoch(self):
        return self._logical_epoch

    @property
    def consumed_cursor(self):
        return self._consumed_cursor

    async def _production_sleep(self, deadline):
        await asyncio.sleep(max(0, deadline - self._now()) / 1000)

    def _time(self):
        try:
            now = integer(self._now(), 0, MAX_SAFE_INTEGER)
        except ValueError as error:
            raise InvalidElapsedClock('Invalid elapsed clock') from error
        if self._last_now is not None and now < self._last_now:
            if self._tracing:
                self._trace('clock_sample', action='invalidated', clock_valid=False,
                            cause='clock_discontinuity')
            if self._outgoing:
                self._stop_producer(self._outgoing, 'clock_discontinuity')
            raise InvalidElapsedClock('Discontinuous elapsed clock')
        self._last_now = now
        return now

    async def _wait(self, event, deadline):
        waiter = asyncio.create_task(event.wait())
        timer = asyncio.create_task(self._sleep_until(deadline))
        try:
            await asyncio.wait((waiter, timer), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (waiter, timer):
                if not task.done():
                    task.cancel()
            await asyncio.gather(waiter, timer, return_exceptions=True)

    async def start(self):
        if self._terminal_reason:
            raise RuntimeError(self._terminal_reason)
        self._loop = asyncio.get_running_loop()
        started_at = self._time()
        if self.config.debug_trace is not None or not self._owns_debug_trace:
            await self._start_debug_trace()
        if self._owns_diagnostics:
            self.diagnostics.set_enabled(self.config.diagnostics_enabled)
        if self._connection_task is None:
            self._connection_task = asyncio.create_task(self._connection_loop())
        ready = asyncio.create_task(self._wait(self._ready, started_at + START_READY_TIMEOUT_MS))
        try:
            await asyncio.wait((ready, self._connection_task), return_when=asyncio.FIRST_COMPLETED)
            if ready.done():
                await ready
        finally:
            ready.cancel()
            await asyncio.gather(ready, return_exceptions=True)
        if self._terminal_reason:
            raise RuntimeError(self._terminal_reason)
        if not self._ready.is_set():
            raise TimeoutError('Connection not ready')

    async def stop(self):
        if self._tracing:
            self._trace('shutdown', action='requested')
        self._stopping.set()
        if self._outgoing:
            self._outgoing.stop_reason = 'client_stopped'
            self._outgoing.active = False
            self._outgoing.changed.set()
        context = self._transport
        if context:
            await self._write_json({'type': 'disconnect'}, context=context, require_ready=False)
            self._detach_transport(context)
            self._retire_transport(context, code=1000)
        if self._connection_task:
            self._connection_task.cancel()
            await asyncio.gather(self._connection_task, return_exceptions=True)
            self._connection_task = None
        if self._close_tasks:
            await asyncio.gather(*self._close_tasks, return_exceptions=True)
        # Stop may still owe one closing segment after intake has filled every slot.
        self._offer_event(self._assembler.interrupt('client_stopped'),
                          pending_limit=MAX_PENDING_INTAKE_EVENTS + 1)
        if self._assembler.intake_credit:
            credit = self._assembler.intake_credit
            self._assembler.intake_credit = 0
            self._pcm_budget.release(credit)
        if self._owns_diagnostics:
            self.diagnostics.set_enabled(False)
        for source in ('send', 'receive', 'handler', 'floor', 'queue'):
            self.diagnostic_voice_busy(source, False)
        if self._tracing:
            self._trace('shutdown', action='client_stopped',
                        pending_events=self._events.qsize() + len(self._pending_events))

    def record_diagnostic(self, event, **values):
        self.diagnostics.record(event, stream=self._diagnostic_stream, **values)

    def diagnostic_voice_busy(self, source, busy):
        self.diagnostics.voice_busy((self._diagnostic_stream, source), busy)

    def set_diagnostics_enabled(self, enabled):
        self.diagnostics.set_enabled(enabled)

    def diagnostic_snapshot(self):
        return self.diagnostics.snapshot()

    async def _start_debug_trace(self):
        if self._owns_debug_trace:
            await self.set_debug_trace_enabled(True)
        elif self._trace_stream is None and self._debug_trace.enabled:
            self._trace_stream = self._debug_trace.open_stream('client', self._last_now or 0)
            self._configure_debug_owners()

    async def set_debug_trace_enabled(self, enabled):
        if type(enabled) is not bool:
            raise ValueError('Debug enabled must be boolean')
        if not self._owns_debug_trace:
            raise ValueError('Shared trace is owned by the supervisor')
        if not enabled:
            if self._transport is not None:
                self._transport.heartbeat.trace = None
            if self._outgoing is not None:
                self._outgoing.buffer.trace = None
            await self.close_debug_trace()
            self._configure_debug_owners()
            return
        if self.config.debug_trace is None:
            raise ValueError('Debug trace configuration is required')
        if self._debug_trace is not None:
            status = self._debug_trace.status()
            if status['enabled'] or status['writer_alive'] or not self._debug_trace._closing:
                return
            if not status['complete']:
                self._trace_previous_failure = status
        self._debug_trace = DebugTrace(self.config.debug_trace,
                                       at_ms=self._last_now if self._last_now is not None else self._now(),
                                       domain=clock_domain(self._now))
        self._trace_stream = 1
        if self._incarnation:
            self._trace_incarnation = self._debug_trace.alias('incarnation', self._incarnation)
        if self._transport is not None:
            self._transport.heartbeat.trace = self._trace
        if self._outgoing is not None and self._outgoing.grant is not None:
            self._bind_outgoing_trace(self._outgoing)
        self._configure_debug_owners()

    def _configure_debug_owners(self):
        self._assembler.trace = self._trace if self._tracing else None
        self._assembler.trace_alias = self._debug_trace.alias if self._tracing else None
        self._pcm_budget.trace = self._trace_budget if self._tracing else None
        if self._tracing and self._assembler._burst is not None:
            burst = self._assembler._burst
            burst.trace_burst = self._debug_trace.alias('burst', burst.burst_id)

    def _trace_budget(self, event, **values):
        if self._tracing:
            self._debug_trace.post(self._loop, event, self._trace_stream,
                                   self._last_now or 0, epoch=self._logical_epoch, **values)

    def debug_trace_status(self):
        status = self._debug_trace.status() if self._debug_trace is not None else disabled_status()
        if self._trace_previous_failure is not None:
            status['previous_failure'] = dict(self._trace_previous_failure)
        return status

    async def close_debug_trace(self, *, deadline=None):
        if self._debug_trace is not None:
            if self._trace_stream is not None:
                self._debug_trace.close_stream(self._trace_stream,
                    self._last_now if self._last_now is not None else self._debug_trace._last_at,
                    pending_events=self._events.qsize() + len(self._pending_events),
                    retained_frames=sum(b.next_sequence - b.first_sequence for b in self._retained_bursts))
                self._trace_stream = None
                self._configure_debug_owners()
            if self._owns_debug_trace:
                await self._debug_trace.close(deadline=deadline)

    @property
    def _tracing(self):
        return (self._debug_trace is not None and self._debug_trace.enabled
                and self._trace_stream is not None)

    def _trace(self, event, **values):
        if self._tracing:
            try:
                common = {'epoch': self._logical_epoch}
                if self._transport is not None:
                    common['transport'] = self._transport.generation
                if self._trace_incarnation is not None:
                    common['incarnation'] = self._trace_incarnation
                common.update(values)
                if 'cause' in common:
                    common['cause'] = safe_cause(common['cause'])
                self._debug_trace.emit(event, self._trace_stream,
                    self._last_now if self._last_now is not None else self._debug_trace._last_at, **common)
            except Exception:
                self._debug_trace._fail('capture_error')

    def _trace_outgoing(self, outgoing, event, **values):
        if self._tracing:
            common = dict(operation=outgoing.operation, request_seq=outgoing.request_seq)
            if outgoing.trace_burst is not None:
                common['burst'] = outgoing.trace_burst
            common.update(values)
            self._trace(event, **common)

    def _bind_outgoing_trace(self, outgoing):
        outgoing.trace_burst = self._debug_trace.alias('burst', outgoing.burst_id)
        outgoing.buffer.trace = lambda event, **values: self._trace_outgoing(outgoing, event, **values)

    def _trace_received(self, event, family, action, **values):
        if self._tracing:
            alias = self._debug_trace.alias('burst', event.burst_id)
            facts = dict(epoch=event.session_epoch, burst_index=event.burst_index,
                         first_sequence=event.first_sequence, next_sequence=event.next_sequence,
                         pcm_bytes=event.audio.byte_length, action=action)
            if alias is not None:
                facts['burst' if family == 'custody' else 'source_burst'] = alias
            if event.channel_incarnation_id and event.channel_incarnation_id != self._incarnation:
                incarnation = self._debug_trace.alias('incarnation', event.channel_incarnation_id)
                if incarnation is not None:
                    facts['incarnation'] = incarnation
            facts.update(values)
            self._trace(family, **facts)

    def _capacity_available(self):
        if self._loop and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._capacity_changed.set)
        else:
            self._capacity_changed.set()

    def _offer_event(self, event, *, pending_limit=MAX_PENDING_INTAKE_EVENTS):
        if event is None:
            return
        if isinstance(event, ReceivedBurst) and not self._pcm_budget.admit(event.audio):
            raise PcmBudgetExceeded('Unreserved application event')
        if self._pending_events or self._events.full():
            if len(self._pending_events) >= pending_limit:
                raise RuntimeError('Intake continued after capacity closure')
            self._pending_events.append(event)
            self._block_intake()
        else:
            self._events.put_nowait(event)
        if isinstance(event, ReceivedBurst):
            self._queued_audio += 1
            if self._tracing:
                self._trace_received(event, 'application', 'queued')
        self.diagnostic_voice_busy('queue', self._queued_audio > 0 or bool(self._retained_bursts))

    async def receive(self):
        if self._stopping.is_set() and self._retained_bursts:
            event = self._retained_bursts.pop(0)
            self._record_receive_delivery(event)
            self.diagnostic_voice_busy('queue', self._queued_audio > 0 or bool(self._retained_bursts))
            return event
        event = await self._events.get()
        while self._pending_events and not self._events.full():
            self._events.put_nowait(self._pending_events.popleft())
        self._capacity_changed.set()
        if isinstance(event, ReceivedBurst):
            self._queued_audio -= 1
            self._record_receive_delivery(event)
            if self._tracing:
                self._trace_received(event, 'custody', 'transfer')
        self.diagnostic_voice_busy('queue', self._queued_audio > 0 or bool(self._retained_bursts))
        return event

    def _record_receive_delivery(self, burst):
        self.record_diagnostic('playback_finished', frames=burst.audio.byte_length // FRAME_BYTES,
                               lostFrames=sum(loss.count for loss in burst.losses) + len(burst.decode_errors),
                               result='accepted' if burst.complete_local_audio else 'interrupted')

    def _retain_received(self, event: ReceivedBurst):
        # Runner cancellation transfers the existing reservation, never copies PCM.
        if not any(old is event for old in self._retained_bursts):
            self._retained_bursts.append(event)
            self._retained_bursts.sort(key=lambda item: (
                item.session_epoch, item.burst_index, item.first_sequence))
            self.diagnostic_voice_busy('queue', True)
            if self._tracing:
                self._trace_received(event, 'custody', 'retained', cause='cancelled')

    def take_pending_events(self):
        """After stop/session cleanup, transfer all unconsumed custody to the caller."""
        if not self._stopping.is_set():
            raise RuntimeError('Stop the client before draining pending events')
        events = self._retained_bursts
        self._retained_bursts = []
        while not self._events.empty():
            events.append(self._events.get_nowait())
        events.extend(self._pending_events)
        self._pending_events.clear()
        self._queued_audio = 0
        self.diagnostic_voice_busy('queue', False)
        if self._tracing:
            self._trace('shutdown', action='pending_transferred', pending_events=len(events))
        return tuple(events)

    def consumed(self, event: ReceivedBurst):
        """Declare actual application handling; receive/enqueue is not consumption."""
        self._consumed_cursor = (event.channel_incarnation_id, event.burst_index, event.next_sequence)
        if self._tracing:
            self._trace_received(event, 'custody', 'consumed',
                                 resolved_next_sequence=event.resolved_next_sequence)

    def report_loss(self, event: ReceivedBurst, cause: str):
        """Report exceptional application loss without releasing another owner's memory."""
        if cause not in {'handler_failure', 'explicit_discard', 'rendering_failure'}:
            raise ValueError('Unknown application loss cause')
        failure = ReceiveInterrupted(
            event.burst_id, event.burst_index, cause, event.session_epoch,
            event.channel_incarnation_id, event.first_sequence, event.next_sequence, 'custody_lost')
        self._offer_event(failure)
        if self._tracing:
            self._trace_received(event, 'custody', 'lost', cause=cause)
        self.record_diagnostic('error', reason='handler',
                               lostFrames=event.next_sequence-event.first_sequence)
        return failure

    def _block_intake(self):
        self._capacity_blocked = True
        self._capacity_changed.clear()
        if self._transport:
            self._interrupt_transport(self._transport, 'queue_full')

    def _preserve_prefix(self, reason, *, closes=False):
        burst = self._assembler._burst
        if burst is not None and (closes or burst.slot):
            self._offer_event(self._assembler.transfer(reason, closes_burst=closes))
            if closes:
                self.diagnostic_voice_busy('receive', False)

    def _refused(self, burst_id, first, end):
        self._listen_cursor = max(self._listen_cursor, self._assembler.cursor)
        burst = self._assembler._burst
        index = None if burst is None else burst.burst_index
        cursor = self._assembler.cursor[1] if burst else first
        self._preserve_prefix('capacity_exhausted')
        if burst and not burst.slot:
            self._assembler.capacity_required += 512
        self._offer_event(ReceiveInterrupted(burst_id, index, 'capacity_exhausted',
                                           self._logical_epoch, self._incarnation,
                                           cursor, end, 'intake_refused'))
        self._block_intake()

    async def _wait_capacity(self):
        while self._capacity_blocked and not self._stopping.is_set():
            self._capacity_changed.clear()
            if not self._pending_events and not self._events.full():
                try:
                    self._assembler.reserve_intake()
                    self._capacity_blocked = False
                    return
                except PcmBudgetExceeded:
                    pass
            await self._capacity_changed.wait()

    def _reserve_attempt(self):
        if self._resume_token and self._generation >= 0x7fffffff:
            self._lose_session('counter_exhausted')
        if self._resume_token:
            self._generation = integer(self._generation + 1, 1, 0x7fffffff)
            self._reserved_generation = self._generation
        else:
            self._reserved_generation = 1
        self._transport_generation += 1
        if self._tracing:
            self._trace('session', action='attempt_reserved', transport=self._transport_generation,
                        generation=self._reserved_generation, resuming=bool(self._resume_token))

    def _attach_transport(self, socket, *, reserved=False):
        if not reserved:
            self._reserve_attempt()
        context = _TransportContext(socket, self._transport_generation, self._logical_epoch,
                                    self._reserved_generation,
                                    HeartbeatState(self._transport_generation),
                                    self._policy if self._resume_token else AudioPolicy())
        self._transport = context
        if self._tracing:
            context.heartbeat.trace = self._trace
            self._trace('session', action='attached', generation=context.membership_generation)
        return context

    def _transport_current(self, context):
        return self._transport is context and context.epoch == self._logical_epoch

    def _detach_transport(self, context):
        if not self._transport_current(context):
            if self._tracing:
                self._trace('session', action='stale_callback', transport=context.generation)
            return False
        if self._tracing:
            self._trace('session', action='detached', transport=context.generation)
        self._transport = None
        self._ready.clear()
        self.diagnostic_voice_busy('floor', False)
        context.retired.set()
        context.changed.set()
        if self._outgoing:
            self._outgoing.changed.set()
        return True

    def _interrupt_transport(self, context, reason, *, code=None, now=None, late=False, terminal=None):
        if not self._transport_current(context):
            return
        facts = {}
        if code is not None:
            facts['code'] = code
        if now is not None:
            operation, sent = context.heartbeat.outstanding
            facts.update(operation=operation, pingSent=sent, waitMs=now - sent)
            if late:
                facts['kind'] = 'late_pong'
        if context.heartbeat.samples:
            sample = context.heartbeat.samples[-1]
            facts.update(timestamp=sample.c4, rtt=sample.rtt)
        self.record_diagnostic('transport', action='close' if reason == 'websocket_close' else 'retry',
                               reason=reason, generation=context.membership_generation, **facts)
        if code in TERMINAL_CLOSE_CODES:
            terminal = f'websocket_close_{code}'
        if terminal is not None:
            self._terminal_reason = terminal
            self._lose_session(terminal, context)
        else:
            self._detach_transport(context)
            self._retire_transport(context)

    async def _connection_loop(self):
        failures = 0
        while not self._stopping.is_set() and not self._terminal_reason:
            await self._wait_capacity()
            if self._stopping.is_set():
                return
            self._reserve_attempt()
            context = None
            try:
                manager = self._connector(self.config.server_url, subprotocols=[SUBPROTOCOL],
                                          max_size=MAX_MESSAGE_BYTES, ping_interval=None,
                                          open_timeout=5, close_timeout=0, compression=None)
                socket = await manager.__aenter__()
                context = self._attach_transport(socket, reserved=True)
                context.connection_manager = manager
                if socket.subprotocol != SUBPROTOCOL:
                    self._interrupt_transport(context, 'protocol', terminal='subprotocol_mismatch')
                else:
                    await self._run_transport(context)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if context is None:
                    self.record_diagnostic(
                        'transport', action='throw', generation=self._reserved_generation,
                        reason='open_timeout' if isinstance(error, asyncio.TimeoutError) else 'websocket_error')
                elif isinstance(error, ConnectionClosed):
                    if error.rcvd:
                        self._interrupt_transport(context, 'websocket_close', code=error.rcvd.code)
                    else:
                        self._interrupt_transport(context, 'websocket_error')
                elif isinstance(error, InvalidElapsedClock):
                    self._interrupt_transport(context, 'clock')
                elif isinstance(error, InvalidSnapshot):
                    self._interrupt_transport(context, 'invalid_snapshot')
                else:
                    self._interrupt_transport(context, 'protocol' if isinstance(error, ValueError) else 'websocket_error')
            finally:
                if context:
                    if self._transport_current(context) and not self._stopping.is_set():
                        code = getattr(context.socket, 'close_code', None)
                        if code is None or code == 1006:
                            self._interrupt_transport(context, 'websocket_error')
                        else:
                            self._interrupt_transport(context, 'websocket_close', code=code)
                    else:
                        self._detach_transport(context)
                        self._retire_transport(context)
            if self._stopping.is_set() or self._terminal_reason:
                return
            if context is not None and context.revision is not None:
                failures = 0
            delay = RECONNECT_DELAYS_MS[failures]
            failures = min(failures + 1, len(RECONNECT_DELAYS_MS) - 1)
            if delay:
                await self._wait(self._stopping, self._time() + delay)
            else:
                # Yield to retirement without delaying the first recovery attempt.
                await asyncio.sleep(0)

    async def _run_transport(self, context):
        async def receive():
            if await self._handshake(context):
                await self._receive_loop(context)
        reader = asyncio.create_task(receive())
        pinger = asyncio.create_task(self._ping_loop(context))
        retired = asyncio.create_task(context.retired.wait())
        try:
            done, _ = await asyncio.wait((reader, retired), return_when=asyncio.FIRST_COMPLETED)
            if reader in done:
                await reader
        finally:
            for task in (reader, pinger, retired):
                task.cancel()
            await asyncio.gather(reader, pinger, retired, return_exceptions=True)

    async def _handshake(self, context):
        resuming = self._resume_token is not None
        if resuming:
            command = {'type': 'resume', 'resume_token': self._resume_token,
                       'generation': context.membership_generation}
        elif self._echo_ticket is not None:
            command = {'type': 'join_echo_bot', 'ticket': self._echo_ticket}
        elif self.config.channel.upper() == ECHO_CHANNEL:
            command = {'type': 'join_echo'}
        else:
            command = {'type': 'join', 'channel': self.config.channel}
        self.record_diagnostic('send', action='select', kind=command['type'], generation=context.membership_generation)
        if not await self._write_json(command, context=context, require_ready=False):
            return False
        if self._tracing:
            self._trace('session', action='resume_sent' if resuming else 'join_sent',
                        generation=context.membership_generation, resuming=resuming)
        snapshot_deadline = self._time() + SNAPSHOT_TIMEOUT_MS
        while self._transport_current(context):
            receive = asyncio.create_task(context.socket.recv())
            timer = asyncio.create_task(self._sleep_until(snapshot_deadline + 1))
            try:
                done, _ = await asyncio.wait((receive, timer), return_when=asyncio.FIRST_COMPLETED)
                if receive not in done or self._time() > snapshot_deadline:
                    self._interrupt_transport(context, 'snapshot_timeout')
                    return False
                raw = receive.result()
            finally:
                for task in (receive, timer):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(receive, timer, return_exceptions=True)
            if not self._transport_current(context):
                return False
            message = self._parse_control(raw)
            if message['type'] == 'pong':
                await self._handle_control(message, context=context)
                continue
            if message['type'] == 'resume_rejected':
                if not resuming:
                    raise ValueError('Unexpected resume rejection')
                self.record_diagnostic('transport', action='receive', kind='resume_rejected',
                                       reason=message['reason'], generation=context.membership_generation)
                if self._echo_ticket is not None:
                    self._terminal_reason = 'resume_rejected'
                if self._tracing:
                    self._trace('session', action='resume_rejected', cause=message['reason'])
                self._lose_session('resume_rejected', context)
                return False
            if message['type'] != 'snapshot':
                if message['type'] == 'error' and message['code'] == 'not_joined':
                    terminal = 'echo_ticket_not_joined' if self._echo_ticket is not None and not resuming else None
                    self._interrupt_transport(context, 'not_joined', terminal=terminal)
                    return False
                raise ValueError('Expected snapshot')
            return await self._accept_snapshot(context, message, resuming)
        return False

    async def _accept_snapshot(self, context, message, resuming):
        expected_channel = ECHO_CHANNEL if self._echo_ticket is not None else self.config.channel.upper()
        if (message['channel'] != expected_channel or message['generation'] != context.membership_generation
                or (not resuming and message['floor'] and message['floor']['owned'])):
            raise InvalidSnapshot('Snapshot does not match the transport')
        policy = AudioPolicy(**message['audio_policy'])
        if resuming and (message['resume_token'] != self._resume_token
                         or message['channel_incarnation_id'] != self._incarnation
                         or policy != self._policy
                         or not self._snapshot or message['member_id'] != self._snapshot['member_id']
                         or message['last_request_seq'] < self._snapshot['last_request_seq']):
            self.record_diagnostic('transport', action='refuse', reason='invalid_snapshot',
                                   generation=context.membership_generation)
            if self._echo_ticket is not None:
                self._terminal_reason = 'session_changed'
            self._lose_session('session_changed', context)
            return False
        self._generation = context.membership_generation
        self._resume_token = message['resume_token']
        self._incarnation = message['channel_incarnation_id']
        self._snapshot = message
        self._policy = context.heartbeat_policy = policy
        context.revision = message['revision']
        floor = message['floor']
        self.diagnostic_voice_busy('floor', bool(floor and not floor['owned']))
        join_kind = ('resume' if resuming else 'join_echo_bot' if self._echo_ticket is not None
                     else 'join_echo' if expected_channel == ECHO_CHANNEL else 'join')
        self.record_diagnostic('transport', action='complete', kind=join_kind, generation=context.membership_generation)
        if self._tracing:
            self._trace_incarnation = self._debug_trace.alias('incarnation', self._incarnation)
            self._trace('policy_applied', **message['audio_policy'])
            self._trace('session', action='snapshot_applied', generation=self._generation,
                        resuming=resuming, revision=message['revision'],
                        eligible_from_index=message['eligible_from_index'],
                        next_burst_index=message['next_burst_index'])
        self._request_seq = max(self._request_seq, message['last_request_seq'])
        if not resuming:
            self._listen_cursor = (message['eligible_from_index'], 0)
            self._delivered_next_index = message['eligible_from_index']
            self._assembler.reset_cursor(*self._listen_cursor, max_frames=policy.max_frames)
        outgoing = self._outgoing
        if outgoing and outgoing.burst_id:
            if not (floor and floor['owned'] and floor['burst_id'] == outgoing.burst_id):
                self._stop_producer(outgoing, 'released')
            outgoing.sent_transport = -1
            outgoing.buffer.begin_transport(replay=True)
            if outgoing.sample:
                await self._write_json({'type': 'ptt_request', 'request_seq': outgoing.request_seq,
                                        'clock_sample': outgoing.sample}, context=context,
                                       require_ready=False)
            outgoing.changed.set()
        if not await self._write_json({'type': 'listen', 'burst_index': self._listen_cursor[0],
                                      'next_sequence': self._listen_cursor[1]},
                                     context=context, require_ready=False):
            return False
        self._ready.set()
        if self._tracing:
            self._trace('listen', action='register', burst_index=self._listen_cursor[0],
                        next_sequence=self._listen_cursor[1])
        context.changed.set()
        return True

    async def _ping_loop(self, context):
        try:
            await self._heartbeat_loop(context)
        except (ValueError, RuntimeError):
            if self._transport_current(context):
                if self._outgoing:
                    self._stop_producer(self._outgoing, 'clock_discontinuity')
                self._interrupt_transport(context, 'clock')

    async def _heartbeat_loop(self, context):
        heartbeat = context.heartbeat
        while self._transport_current(context):
            now = self._time()
            policy = context.heartbeat_policy
            if heartbeat.expired(now, policy):
                if self._tracing:
                    self._trace('heartbeat', action='timeout', ping_id=heartbeat.outstanding[0],
                                deadline_ms=heartbeat.outstanding[1] + policy.pong_timeout_ms)
                self._interrupt_transport(context, 'pong_timeout', now=now)
                return
            if heartbeat.due(now, policy):
                if self._ping_id >= 0x7fffffff:
                    self._lose_session('counter_exhausted', context)
                    return
                self._ping_id += 1
                heartbeat.sent(self._ping_id, now)
                if self._tracing:
                    self._trace('heartbeat', action='ping', ping_id=self._ping_id, c1=now,
                                deadline_ms=now + policy.pong_timeout_ms)
                if not await self._write_json({'type': 'ping', 'id': self._ping_id,
                                              'client_send_ms': now}, context=context,
                                             require_ready=False):
                    return
            context.changed.clear()
            await self._wait(context.changed, heartbeat.next_wake(context.heartbeat_policy))

    async def _receive_loop(self, context):
        async for raw in context.socket:
            if not self._transport_current(context):
                return
            if isinstance(raw, bytes):
                try:
                    envelope = decode_media(raw, expected_type=DOWNLINK,
                                            max_frames=self._policy.max_frames)
                except ValueError:
                    if self._tracing:
                        self._trace('validation', direction='in', category='media',
                                    size_bytes=len(raw), accepted=False, cause='invalid_media')
                    raise
                if self._tracing:
                    self._trace('validation', direction='in', category='media',
                                size_bytes=len(raw), accepted=True)
                if envelope.burst_id == self._stale_burst_id:
                    continue
                previous_errors = (len(self._assembler._burst.decode_errors)
                                   if self._assembler._burst else 0)
                refused = False
                try:
                    self._assembler.media(envelope.burst_id, envelope.first_sequence, envelope.frames)
                except PcmBudgetExceeded:
                    refused = True
                else:
                    self._listen_cursor = max(self._listen_cursor, self._assembler.cursor)
                    if self._tracing:
                        self._trace('listen', action='advance', burst_index=self._listen_cursor[0],
                                    next_sequence=self._listen_cursor[1])
                errors = self._assembler._burst.decode_errors[previous_errors:]
                if errors:
                    self.record_diagnostic('error', reason='playback', lostFrames=len(errors))
                    self._offer_event(ReceiveInterrupted(
                        envelope.burst_id, self._assembler.cursor[0], 'decode_failure',
                        self._logical_epoch, self._incarnation, errors[0], errors[-1]+1,
                        'custody_lost', tuple(LossRange(n,1) for n in errors)))
                if refused:
                    self._refused(envelope.burst_id, envelope.first_sequence,
                                  envelope.first_sequence + len(envelope.frames))
                    return
            else:
                await self._handle_control(self._parse_control(raw), context=context)

    def _parse_control(self, raw):
        try:
            message = parse_control(raw)
        except ValueError:
            if self._tracing:
                self._trace('validation', direction='in', category='control',
                            accepted=False, cause='invalid_message')
            raise
        if self._tracing:
            self._trace('validation', direction='in', category='control',
                        message_type=message['type'], accepted=True)
        return message

    async def _handle_control(self, message, *, context=None):
        if context is not None and not self._transport_current(context):
            if self._tracing:
                self._trace('session', action='stale_callback', transport=context.generation)
            return
        kind = message['type']
        if kind in {'burst_gaps', 'burst_sealed'}:
            if message['burst_index'] < self._delivered_next_index:
                return
            active = self._assembler._burst
            if active is not None and active.burst_index != message['burst_index']:
                raise ValueError('Burst index changed')
        if kind == 'pong':
            context = context or self._transport
            if context is None:
                return
            now = self._time()
            try:
                matched = context.heartbeat.pong(message, now, context.heartbeat_policy, context.generation)
            except LatePong:
                if self._tracing:
                    self._trace('heartbeat', action='timeout', ping_id=message['id'],
                                deadline_ms=message['client_send_ms'] + context.heartbeat_policy.pong_timeout_ms)
                self._interrupt_transport(context, 'pong_timeout', now=now, late=True)
                return
            if matched:
                if not context.heartbeat.samples or context.heartbeat.samples[-1].ping_id != message['id']:
                    self.record_diagnostic('clock', action='refuse', kind='pong', operation=message['id'],
                                           generation=context.membership_generation)
                context.changed.set()
                if self._outgoing:
                    self._outgoing.changed.set()
        elif kind == 'channel_state':
            if context is None or context.revision is None or message['revision'] < context.revision:
                return
            context.revision = message['revision']
            floor = message['floor']
            self.diagnostic_voice_busy('floor', bool(floor and not floor['owned']))
        elif kind == 'burst_started':
            if message['burst_index'] < self._delivered_next_index:
                active = self._assembler._burst
                if active is not None and active.burst_id == message['burst_id']:
                    raise ValueError('Burst index changed')
                self._stale_burst_id = message['burst_id']
                return
            try:
                self._assembler.start(message['burst_id'], message['burst_index'],
                                      incarnation=self._incarnation, policy=self._policy,
                                      epoch=self._logical_epoch)
            except PcmBudgetExceeded:
                self._refused(message['burst_id'], 0, 0)
                return
            self._stale_burst_id = None
            self.diagnostic_voice_busy('receive', True)
            self.record_diagnostic('playback_started')
            self._listen_cursor = max(self._listen_cursor, self._assembler.cursor)
        elif kind == 'burst_gaps':
            try:
                self._assembler.gaps(message['burst_id'], message['ranges'])
            except PcmBudgetExceeded:
                self._refused(message['burst_id'], message['ranges'][0]['first_sequence'],
                              message['ranges'][-1]['first_sequence'] + message['ranges'][-1]['count'])
                return
            self._listen_cursor = max(self._listen_cursor, self._assembler.cursor)
        elif kind == 'burst_sealed':
            event = self._assembler.seal(message['burst_id'], message['final_next_sequence'],
                                         message['result'], message['resolved_next_sequence'])
            if event is None:
                return
            self._delivered_next_index = event.burst_index + 1
            self._listen_cursor = (self._delivered_next_index, 0)
            self._offer_event(event)
            self.diagnostic_voice_busy('receive', False)
        elif kind == 'listen_reset':
            cursor = (message['burst_index'], message['next_sequence'])
            integer(cursor[1], 0, self._policy.max_frames)
            burst = self._assembler._burst
            if burst and cursor[0] > burst.burst_index:
                self._preserve_prefix('listen_reset', closes=True)
            elif burst and cursor[0] == burst.burst_index and cursor[1] > burst.next_sequence:
                self._preserve_prefix('listen_reset')
                burst.first_sequence = burst.next_sequence = cursor[1]
                burst.incomplete = True
            if self._assembler._burst is None:
                self._assembler.reset_cursor(*cursor, max_frames=self._policy.max_frames)
            self._listen_cursor = max(self._listen_cursor, cursor, self._assembler.cursor)
            if self._tracing:
                self._trace('listen', action='reset', burst_index=cursor[0], next_sequence=cursor[1],
                            cause=message['reason'])
            if context is None or self._transport_current(context):
                await self._send_json({'type': 'listen', 'burst_index': cursor[0],
                                       'next_sequence': cursor[1]})
        elif kind in {'ptt_granted', 'ptt_denied', 'ptt_ended'}:
            outgoing = self._outgoing
            if not outgoing or message['request_seq'] != outgoing.request_seq:
                if self._tracing:
                    self._trace('terminal', action='ignored', request_seq=message['request_seq'])
                return
            if not self._outgoing_current(outgoing):
                return
            if (outgoing.finalization_deadline is not None
                    and self._time() > outgoing.finalization_deadline):
                return
            if (outgoing.burst_id and message.get('burst_id', outgoing.burst_id) != outgoing.burst_id):
                raise ValueError('Operation burst identity changed')
            if (outgoing.phase == 'waiting_grant' and outgoing.deadline is not None
                    and self._time() > outgoing.deadline):
                return
            if kind == 'ptt_granted':
                self._accept_grant(outgoing, message)
            elif kind == 'ptt_ended':
                if outgoing.terminal and outgoing.terminal['state'] == 'sealed':
                    if outgoing.terminal != message:
                        raise ValueError('Changed terminal result')
                    return
                outgoing.burst_id = message['burst_id']
                outgoing.burst_index = message['burst_index']
                outgoing.terminal = message
                if self._tracing:
                    self._trace_outgoing(outgoing, 'terminal', action='received',
                        state=message['state'], result=message['result'],
                        final_next_sequence=message['final_next_sequence'],
                        resolved_next_sequence=message['resolved_next_sequence'])
                self._stop_producer(outgoing, message['release_reason'])
            elif self._tracing:
                self._trace_outgoing(outgoing, 'floor', action='denial', cause=message['reason'])
            outgoing.reply = message
            outgoing.changed.set()
        elif kind in {'uplink_ack', 'audio_rejected', 'burst_released'}:
            outgoing = self._outgoing
            if not outgoing or message['burst_id'] != outgoing.burst_id:
                return
            if kind == 'uplink_ack':
                outgoing.buffer.acknowledge(message['next_sequence'])
                outgoing.lease_expires_at_ms = message['lease_expires_at_ms']
                if outgoing.lease_expires_at_ms is None:
                    self._stop_producer(outgoing, 'released')
            elif kind == 'burst_released':
                self._stop_producer(outgoing, message['reason'])
            else:
                reason = message['reason']
                if reason in {'invalid_timestamp', 'expired'}:
                    outgoing.buffer.reject_range(message['first_sequence'], message['next_sequence'])
                elif reason == 'server_busy':
                    outgoing.buffer.retry(message['first_sequence'], message['next_sequence'])
                elif reason == 'unknown_burst':
                    outgoing.sent_transport = -1
                else:
                    self._stop_producer(outgoing, reason)
                    if reason == 'payload_mismatch':
                        self._terminal_reason = reason
                        self._lose_session(reason, context)
            outgoing.changed.set()
        elif kind == 'resume_rejected':
            raise ValueError('Unexpected resume rejection')
        elif kind == 'error':
            if context is not None:
                if message['code'] == 'not_joined':
                    self._interrupt_transport(context, 'not_joined')
                    return
                self.record_diagnostic('transport', action='refuse', generation=context.membership_generation,
                                       reason='protocol')
            self._lose_session('server_error_' + message['code'], context)

    def _lose_session(self, reason, context=None):
        if context is not None and not self._transport_current(context):
            return None
        old = self._transport
        if self._tracing:
            self._trace('session', action='lost', cause=reason)
        self._transport = None
        self._ready.clear()
        self.diagnostic_voice_busy('floor', False)
        self._offer_event(self._assembler.reset_session(reason))
        self.diagnostic_voice_busy('receive', False)
        self._logical_epoch += 1
        self._session_changed.set()
        self._resume_token = None
        self._generation = 0
        self._request_seq = 0
        self._ping_id = 0
        self._trace_incarnation = None
        self._incarnation = None
        self._snapshot = None
        self._listen_cursor = (0, 0)
        self._delivered_next_index = 0
        self._stale_burst_id = None
        if self._outgoing:
            self._outgoing.active = False
            self._outgoing.stop_reason = reason
            self._outgoing.changed.set()
        if old:
            old.changed.set()
            self._retire_transport(old)
        return None if old is None else old.socket

    def _new_request(self):
        if self._request_seq >= MAX_SAFE_INTEGER:
            self._lose_session('counter_exhausted')
        self._request_seq = integer(self._request_seq + 1, 1, MAX_SAFE_INTEGER)
        return self._request_seq

    def _outgoing_current(self, outgoing):
        return (self._outgoing is outgoing and outgoing.active
                and outgoing.epoch == self._logical_epoch and not self._stopping.is_set())

    def _stop_producer(self, outgoing, reason):
        if not outgoing.producer_done:
            outgoing.stop_reason = outgoing.stop_reason or reason
            outgoing.phase = 'finalizing'
            if self._tracing:
                self._trace_outgoing(outgoing, 'floor', action='producer_stop', cause=reason)
        outgoing.changed.set()

    def _accept_grant(self, outgoing, message):
        if outgoing.grant:
            immutable = ('burst_id', 'burst_index', 'granted_at_ms', 'burst_deadline_ms',
                         'clock_offset_ms', 'clock_error_ms')
            if any(outgoing.grant[k] != message[k] for k in immutable):
                raise ValueError('Grant identity changed')
        else:
            outgoing.grant = message
            outgoing.burst_id = message['burst_id']
            outgoing.burst_index = message['burst_index']
            outgoing.buffer = OutgoingBuffer(self._policy, message['clock_offset_ms'])
            outgoing.phase = 'transmitting'
            if self._tracing:
                self._bind_outgoing_trace(outgoing)
        outgoing.lease_expires_at_ms = message['lease_expires_at_ms']
        if self._tracing:
            self._trace_outgoing(outgoing, 'floor', action='grant', burst_index=outgoing.burst_index,
                grant_ms=message['granted_at_ms'], lease_ms=message['lease_expires_at_ms'],
                burst_deadline_ms=message['burst_deadline_ms'])
            self._trace_outgoing(outgoing, 'clock_sample', action='frozen',
                offset_ms=message['clock_offset_ms'], error_ms=message['clock_error_ms'])
        outgoing.changed.set()

    def _production_allowed(self, outgoing):
        if not self._outgoing_current(outgoing) or outgoing.phase != 'transmitting':
            return False
        server_now = self._time() + outgoing.buffer.offset_ms
        boundary = min(outgoing.grant['burst_deadline_ms'], outgoing.lease_expires_at_ms or 0)
        if server_now > boundary:
            self._stop_producer(outgoing, 'production_deadline')
            return False
        return True

    async def _produce_audio(self, audio, outgoing, encoder):
        next_release = None
        try:
            for frame in audio.iter_frames():
                if not self._production_allowed(outgoing):
                    break
                packet = encoder.encode(frame)
                while next_release is not None and self._time() < next_release:
                    await self._sleep_until(next_release)
                if not self._production_allowed(outgoing):
                    break
                released_at = self._time()
                outgoing.buffer.append(outgoing.buffer.next_sequence, packet, released_at)
                # Keep the frame clock through small oversleeps. After a stall, start a fresh slot.
                if next_release is None or released_at - next_release >= AUDIO_FRAME_DURATION_MS // 2:
                    next_release = released_at
                next_release += AUDIO_FRAME_DURATION_MS
                outgoing.buffer.prune(self._time())
                outgoing.changed.set()
                # Give the sender and lease reader a turn before preparing another frame.
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            outgoing.stop_reason = outgoing.stop_reason or 'producer_cancelled'
            raise
        except Exception:
            outgoing.stop_reason = 'encoding_or_clock_error'
        finally:
            outgoing.producer_done = True
            outgoing.buffer.freeze()
            outgoing.phase = 'finalizing'
            # Waiting is a local UX bound; it never turns expiry into server failure.
            outgoing.finalization_deadline = ((self._last_now or 0)
                + self._policy.audio_lifetime_ms + self._policy.resume_window_ms)
            outgoing.changed.set()

    async def send_audio(self, audio: PcmAudio, *, expected_session_epoch=None):
        result = None
        try:
            result = await self._send_audio_impl(audio, expected_session_epoch=expected_session_epoch)
            return result
        finally:
            status = result.status if result else 'interrupted'
            self.record_diagnostic('transmission_finished',
                                   frames=result.produced_frames if result else 0,
                                   result=('accepted' if status == 'sent' else
                                           'rejected' if status in {'denied', 'rejected'} else 'interrupted'))

    async def _send_audio_impl(self, audio: PcmAudio, *, expected_session_epoch=None):
        epoch = self._logical_epoch if expected_session_epoch is None else expected_session_epoch
        count = (audio.byte_length + FRAME_BYTES - 1) // FRAME_BYTES
        if self._outgoing is not None:
            return SendResult('rejected', 'send_pending', requested_frames=count)
        if self._request_seq >= MAX_SAFE_INTEGER:
            self._lose_session('counter_exhausted')
            if expected_session_epoch is None:
                epoch = self._logical_epoch
        if self._terminal_reason:
            return SendResult('rejected', self._terminal_reason, requested_frames=count)
        if epoch != self._logical_epoch or self._stopping.is_set():
            return SendResult('interrupted', 'session_lost', requested_frames=count)
        if not count or count > self._policy.max_frames:
            return SendResult('rejected', 'empty_audio' if not count else 'duration_limit', requested_frames=count)
        if not self._pcm_budget.admit(audio):
            return SendResult('rejected', 'pcm_budget_exceeded', requested_frames=count)
        outgoing = _Outgoing(self._new_request(), epoch, count, self._incarnation)
        self._operation_seq += 1
        outgoing.operation = self._operation_seq
        self._outgoing = outgoing
        producer = None
        encoder = None
        self.diagnostic_voice_busy('send', True)
        try:
            encoder = self._encoder_factory()
            reply = await self._request_floor(outgoing)
            if reply is None:
                if outgoing.request_started:
                    await self._send_json({'type': 'ptt_cancel', 'request_seq': outgoing.request_seq})
                return self._result(outgoing, 'unconfirmed', 'grant_timeout')
            if reply['type'] == 'ptt_denied':
                return self._result(outgoing, 'denied', reply['reason'])
            if reply['type'] == 'ptt_granted':
                self.record_diagnostic('transmission_started')
                producer = asyncio.create_task(self._produce_audio(audio, outgoing, encoder))
            else:
                outgoing.producer_done = True
                outgoing.buffer.freeze()
                outgoing.finalization_deadline = self._time() + self._policy.audio_lifetime_ms + self._policy.resume_window_ms
            return await self._finish_outgoing(outgoing)
        except asyncio.CancelledError:
            if producer:
                producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)
            if outgoing.request_started:
                await self._send_json({'type': 'ptt_cancel', 'request_seq': outgoing.request_seq})
            raise
        except Exception:
            self._stop_producer(outgoing, 'encoding_or_protocol_error')
            if producer:
                producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)
            if outgoing.request_started:
                with suppress(Exception):
                    await self._send_json({'type': 'ptt_cancel', 'request_seq': outgoing.request_seq})
            return self._result(outgoing, 'interrupted' if outgoing.request_started else 'rejected',
                                'encoding_or_protocol_error' if outgoing.request_started else 'encoding_error')
        finally:
            if producer and not producer.done():
                producer.cancel()
            if producer:
                await asyncio.gather(producer, return_exceptions=True)
            if encoder:
                encoder.close()
            outgoing.active = False
            outgoing.buffer.trace = None
            if self._outgoing is outgoing:
                self._outgoing = None
            self.diagnostic_voice_busy('send', False)

    async def _request_floor(self, outgoing):
        outgoing.deadline = self._time() + REQUEST_TIMEOUT_MS
        last_transport = -1
        while self._outgoing_current(outgoing) and self._time() <= outgoing.deadline:
            outgoing.changed.clear()
            context = self._transport
            if self._ready.is_set() and context and context.heartbeat.samples:
                if context.generation != last_transport:
                    sample = context.heartbeat.samples[-1]
                    outgoing.sample = {'id': sample.ping_id, 'client_receive_ms': sample.c4}
                    if self._tracing:
                        self._trace_outgoing(outgoing, 'floor', action='request')
                    if await self._send_json({'type': 'ptt_request', 'request_seq': outgoing.request_seq,
                                              'clock_sample': outgoing.sample}, deadline_ms=outgoing.deadline):
                        outgoing.request_started = True
                        last_transport = context.generation
            if outgoing.reply is not None:
                reply = outgoing.reply
                if reply['type'] == 'ptt_denied' and reply['reason'] in {'channel_busy', 'clock_sync_required'}:
                    retry_at = self._time() + int(self._busy_retry_seconds * 1000)
                    await self._sleep_until(min(retry_at, outgoing.deadline + 1))
                    if not self._outgoing_current(outgoing) or self._time() > outgoing.deadline:
                        return None
                    outgoing.request_seq = self._new_request()
                    outgoing.reply = None
                    outgoing.request_started = False
                    last_transport = -1
                    continue
                return reply
            await self._wait(outgoing.changed, min(outgoing.deadline + 1, self._time() + GRANT_POLL_INTERVAL_MS))
        return None

    async def _upload_retained(self, outgoing):
        context = self._transport
        outgoing.buffer.prune(self._time())
        if context is None or not self._ready.is_set():
            return
        if outgoing.sent_transport != context.generation:
            replay = outgoing.sent_transport >= 0 or bool(outgoing.buffer.sent_sequences)
            outgoing.buffer.begin_transport(replay=replay)
            outgoing.sent_transport = context.generation
            outgoing.skip_sent = 0
            if outgoing.sample and replay:
                await self._send_json({'type': 'ptt_request', 'request_seq': outgoing.request_seq,
                                       'clock_sample': outgoing.sample})
        if outgoing.buffer.pending_skip:
            skip = outgoing.buffer.pending_skip
            if not await self._send_json({'type': 'uplink_skip', 'burst_id': outgoing.burst_id,
                                         'next_sequence': skip}):
                return
            outgoing.skip_sent = skip
            if self._tracing:
                self._trace_outgoing(outgoing, 'recovery', action='skip', next_sequence=skip)
        for sequence in outgoing.buffer.sequences():
            outgoing.buffer.prune(self._time())
            batch = outgoing.buffer.batch_at(sequence, transmitting=not outgoing.producer_done)
            if batch is None:
                continue
            if batch.send_after is not None and self._time() < batch.send_after:
                if self._tracing:
                    self._trace_outgoing(outgoing, 'group', action='waiting',
                        first_sequence=sequence, next_sequence=sequence + len(batch.packets),
                        count=len(batch.packets), send_after_ms=batch.send_after, cause='waiting')
                continue
            envelope = MediaEnvelope(UPLINK, outgoing.burst_id, sequence,
                                     tuple(frame for _, frame in batch.packets))
            message = encode_media(envelope, max_frames=self._policy.max_frames)
            if self._tracing:
                self._trace_outgoing(outgoing, 'group', action='selected',
                    first_sequence=sequence, next_sequence=sequence + len(batch.packets),
                    count=len(batch.packets), bytes=len(message), send_after_ms=batch.send_after,
                    cause='wait_elapsed' if batch.reason == 'waiting' else batch.reason)
            if await self._write(context, message,
                                 audio=(outgoing, batch.packets)):
                outgoing.buffer.mark_sent(batch.packets)

    async def _finish_outgoing(self, outgoing):
        next_end = 0
        while self._outgoing_current(outgoing):
            outgoing.changed.clear()
            if outgoing.producer_done and outgoing.terminal and outgoing.terminal['state'] == 'sealed':
                terminal = outgoing.terminal
                complete = (terminal['result'] == 'complete' and not outgoing.stop_reason
                            and terminal['final_next_sequence'] == outgoing.buffer.next_sequence
                            == outgoing.requested_frames)
                return self._result(outgoing, 'sent' if complete else 'interrupted', terminal['result'])
            now = self._time()
            if outgoing.finalization_deadline is not None and now > outgoing.finalization_deadline:
                return self._result(outgoing, 'unconfirmed', 'result_timeout')
            if not outgoing.producer_done:
                self._production_allowed(outgoing)
            await self._upload_retained(outgoing)
            if (outgoing.producer_done and now >= next_end
                    and outgoing.buffer.pending_skip <= outgoing.skip_sent
                    and all(n in outgoing.buffer.sent_sequences for n in outgoing.buffer.retained)):
                await self._send_json({'type': 'burst_end', 'burst_id': outgoing.burst_id,
                                       'final_next_sequence': outgoing.buffer.final_next_sequence})
                next_end = now + END_RETRY_MS
            await self._wait(outgoing.changed, self._time() + SENDER_POLL_INTERVAL_MS)
        return self._result(outgoing, 'interrupted', outgoing.stop_reason or 'session_lost')

    def _result(self, outgoing, status, reason):
        terminal = outgoing.terminal or {}
        if self._tracing:
            self._trace_outgoing(outgoing, 'terminal', action='local_result', status=status,
                cause=reason, produced_frames=outgoing.buffer.next_sequence,
                requested_frames=outgoing.requested_frames,
                final_next_sequence=terminal.get('final_next_sequence'),
                result=terminal.get('result'), interrupted=status != 'sent')
        return SendResult(status, reason, outgoing.burst_id, outgoing.request_seq, outgoing.incarnation,
                          outgoing.requested_frames, outgoing.buffer.next_sequence,
                          terminal.get('final_next_sequence'), terminal.get('result'))

    async def _send_json(self, message, *, deadline_ms=None):
        context = self._transport
        if context is None:
            return False
        return await self._write_json(message, context=context, deadline_ms=deadline_ms)

    async def _write_json(self, message, *, context, require_ready=True, deadline_ms=None):
        if self._tracing and message['type'] in {'ptt_cancel', 'ptt_release'}:
            self._trace('floor', action='cancel' if message['type'] == 'ptt_cancel' else 'release',
                        **({'request_seq': message['request_seq']} if 'request_seq' in message else {}))
        return await self._write(context, encode_control(message, direction='client'),
                                 require_ready=require_ready, message_type=message['type'], deadline_ms=deadline_ms)

    async def _write(self, context, message, *, require_ready=True, audio=None, message_type=None,
                     deadline_ms=None):
        if not self._transport_current(context) or (require_ready and not self._ready.is_set()):
            if self._tracing:
                self._trace('send', action='suppressed', transport=context.generation, cause='not_ready')
            return False
        started = False

        async def locked():
            nonlocal started
            async with context.write_lock:
                if not self._transport_current(context) or (require_ready and not self._ready.is_set()):
                    return False
                if deadline_ms is not None and self._time() > deadline_ms:
                    return False
                if audio:
                    outgoing, packets = audio
                    outgoing.buffer.prune(self._time())
                    if not self._outgoing_current(outgoing) or not outgoing.buffer.sendable(packets):
                        return False
                    if outgoing.buffer.pending_skip > outgoing.skip_sent:
                        return False
                started = True
                facts = None
                if self._tracing:
                    self._send_call_id += 1
                    facts = dict(call_id=self._send_call_id, transport=context.generation,
                                 category='media' if audio else 'control', bytes=len(message))
                    if message_type is not None:
                        facts['message_type'] = message_type
                    if audio:
                        facts.update(first_sequence=packets[0][0], next_sequence=packets[-1][0] + 1,
                                     operation=outgoing.operation, request_seq=outgoing.request_seq)
                        if outgoing.trace_burst is not None:
                            facts['burst'] = outgoing.trace_burst
                    self._trace('send', action='call', **facts)
                try:
                    await context.socket.send(message)
                except BaseException:
                    if facts is not None:
                        self._trace('send', action='throw', cause='socket_error', **facts)
                    raise
                if facts is not None:
                    self._trace('send', action='return', **facts)
                return self._transport_current(context)

        write_deadline = self._time() + WRITE_TIMEOUT_MS
        deadline = min(deadline_ms, write_deadline) if deadline_ms is not None else write_deadline
        operation = asyncio.create_task(locked())
        timer = asyncio.create_task(self._sleep_until(deadline + 1))
        try:
            done, _ = await asyncio.wait((operation, timer), return_when=asyncio.FIRST_COMPLETED)
            if operation in done:
                return operation.result()
            if deadline < write_deadline and not started:
                return False
            self._interrupt_transport(context, 'send_failed')
            return False
        except asyncio.CancelledError:
            if started:
                self._detach_transport(context)
                self._retire_transport(context)
            raise
        except Exception:
            self._interrupt_transport(context, 'send_failed')
            return False
        finally:
            for task in (operation, timer):
                if not task.done():
                    task.cancel()
                task.add_done_callback(self._consume_task_result)

    @staticmethod
    def _consume_task_result(task):
        with suppress(asyncio.CancelledError, Exception):
            task.result()

    def _retire_transport(self, context, *, code=1001):
        context.retired.set()
        if context.close_task is not None:
            return
        async def close():
            entered = asyncio.Event()
            async def initiate():
                entered.set()
                await context.socket.close(code=code)
            first = asyncio.create_task(initiate())
            try:
                # close_timeout doesn't cover drain in the pinned library.
                # The event establishes entry into close before its first await.
                await entered.wait()
                if not first.done():
                    first.cancel()
                    with suppress(asyncio.CancelledError):
                        await first
                    # close is idempotent. Finish on the now-closing connection;
                    # close_timeout=0 bounds this handshake without private hooks.
                    await context.socket.close(code=code)
                else:
                    await first
            except Exception:
                self.record_diagnostic('error', reason='network')
            finally:
                if not first.done():
                    first.cancel()
                await asyncio.gather(first, return_exceptions=True)
                if context.connection_manager is not None:
                    with suppress(Exception):
                        await context.connection_manager.__aexit__(None, None, None)
        # Recovery is independent of this public lifecycle operation. The actual
        # connector uses close_timeout=0; no old handshake delays a new attempt.
        context.close_task = asyncio.create_task(close())
        self._close_tasks.add(context.close_task)
        context.close_task.add_done_callback(self._close_tasks.discard)
        context.close_task.add_done_callback(self._consume_task_result)
