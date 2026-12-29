"""Reusable lifecycle, backpressure, and delivery loop for ZenPTT bots."""

# Separates receive collection, response policy, and sending with bounded queues and cancellation.
# run_bot owns signal handling; run_bot_session supports independently hosted bot sessions.

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
import math
import logging

from .client import ClientConfig, HeadlessClient
from .debug_trace import report_trace_status
from .memory import MAX_PCM_BYTES, PcmBudget
from .signals import temporary_signal_handlers
from .types import BotOutcome, NoResponse, PcmAudio, ReceiveInterrupted, ReceivedBurst

BurstHandler = Callable[[ReceivedBurst], Awaitable[PcmAudio | NoResponse | None]]
logger = logging.getLogger("zenptt.bot")
HANDLER_CANCEL_TIMEOUT_SECONDS = 0.5
MAX_HANDLER_QUEUE_SIZE = 4
MAX_RESPONSE_QUEUE_SIZE = 32
MAX_SHUTDOWN_SECONDS = 5.0
MIN_BUSY_RETRY_SECONDS = 1.0


@dataclass(frozen=True)
class BotConfig:
    client: ClientConfig
    receive_queue_size: int = MAX_HANDLER_QUEUE_SIZE
    send_queue_size: int = MAX_RESPONSE_QUEUE_SIZE
    send_queue_bytes: int = MAX_PCM_BYTES
    busy_retry_seconds: float = MIN_BUSY_RETRY_SECONDS
    shutdown_seconds: float = MAX_SHUTDOWN_SECONDS
    on_outcome: Callable[[BotOutcome], None] | None = None

    def __post_init__(self) -> None:
        for size, maximum in (
            (self.receive_queue_size, MAX_HANDLER_QUEUE_SIZE),
            (self.send_queue_size, MAX_RESPONSE_QUEUE_SIZE),
        ):
            if type(size) is not int or not 0 < size <= maximum:
                raise ValueError(f"Bot queue size must be an integer from 1 through {maximum}")
        if not 0 < self.send_queue_bytes <= MAX_PCM_BYTES:
            raise ValueError("Bot PCM limit must be positive and at most 64 MiB")
        if not math.isfinite(self.busy_retry_seconds) or self.busy_retry_seconds < MIN_BUSY_RETRY_SECONDS:
            raise ValueError("Busy retries must be at least one second apart")
        if not math.isfinite(self.shutdown_seconds) or not 0 < self.shutdown_seconds <= MAX_SHUTDOWN_SECONDS:
            raise ValueError("Shutdown timeout must be positive and at most five seconds")


class _BotRunner:
    def __init__(
        self,
        config: BotConfig,
        handler: BurstHandler,
        client: HeadlessClient,
        on_shutdown: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self.handler = handler
        self.client = client
        self.client._busy_retry_seconds = config.busy_retry_seconds
        self._pcm_budget = getattr(client, "_pcm_budget", None) or PcmBudget()
        self._pcm_budget.set_limit(config.send_queue_bytes)
        self.receive_queue: asyncio.Queue[ReceivedBurst] = asyncio.Queue(config.receive_queue_size)
        self.send_queue: asyncio.Queue[tuple[str, PcmAudio, int]] = asyncio.Queue(
            config.send_queue_size
        )
        self.stop_event = asyncio.Event()
        self.current_handler: asyncio.Task[PcmAudio | NoResponse | None] | None = None
        self.current_send: asyncio.Task | None = None
        self._handler_epoch = None
        self._send_epoch = None
        self._session_cancelled_handler: asyncio.Task | None = None
        self._session_cancelled_send: asyncio.Task | None = None
        self._shutdown_deadline: float | None = None
        self._shutdown_children: set[asyncio.Task] = set()
        self._shutdown_send: asyncio.Task | None = None
        self._on_shutdown = on_shutdown
        self._fatal_error: BaseException | None = None
        self._handler_cancel_timer: asyncio.TimerHandle | None = None

    def request_stop(self, error: BaseException | None = None) -> None:
        if error is not None and self._fatal_error is None:
            self._fatal_error = error
        if self._shutdown_deadline is not None:
            self.stop_event.set()
            return
        self._shutdown_deadline = (
            asyncio.get_running_loop().time() + self.config.shutdown_seconds
        )
        if getattr(self.client, '_tracing', False):
            self.client._trace('shutdown', action='requested')
        if self._on_shutdown is not None:
            with suppress(Exception):
                self._on_shutdown()
        self.stop_event.set()
        self._clear_queues()
        for task in (self.current_handler, self.current_send):
            if task is not None:
                self._shutdown_children.add(task)
                if task is self.current_send:
                    self._shutdown_send = task
                if task not in (self._session_cancelled_handler, self._session_cancelled_send):
                    task.cancel()

    async def run(self) -> None:
        workers: list[asyncio.Task] = []
        start_task = asyncio.create_task(self.client.start())
        stop_waiter = asyncio.create_task(self.stop_event.wait())
        try:
            ready, _ = await asyncio.wait(
                (start_task, stop_waiter), return_when=asyncio.FIRST_COMPLETED
            )
            if stop_waiter in ready:
                self.request_stop()
                if self._fatal_error is not None:
                    raise self._fatal_error
                return
            await start_task
            if self.stop_event.is_set():
                self.request_stop()
                return
            workers = [
                asyncio.create_task(self._collect()),
                asyncio.create_task(self._handle()),
                asyncio.create_task(self._send()),
                asyncio.create_task(self._watch_session()),
            ]
            done, _ = await asyncio.wait(
                [*workers, stop_waiter], return_when=asyncio.FIRST_COMPLETED
            )
            if stop_waiter in done or self.stop_event.is_set():
                self.request_stop()
                if self._fatal_error is not None:
                    raise self._fatal_error
                return
            failed = next(task for task in workers if task in done)
            if failed.cancelled():
                raise RuntimeError("Bot worker stopped unexpectedly")
            error = failed.exception()
            if error is not None:
                raise error
            raise RuntimeError("Bot worker stopped unexpectedly")
        finally:
            self.request_stop()
            shutdown_deadline = self._shutdown_deadline
            assert shutdown_deadline is not None
            self._session_cancelled_handler = None
            self._session_cancelled_send = None
            stop_waiter.cancel()
            start_task.cancel()
            send_task = self._shutdown_send
            children = set(self._shutdown_children)
            children.update(
                task
                for task in (self.current_handler, self.current_send)
                if task is not None
            )
            for task in workers:
                task.cancel()
            client_stop = asyncio.create_task(
                self._stop_client_after_send(send_task, shutdown_deadline)
            )
            cleanup = {start_task, stop_waiter, *workers, *children, client_stop}
            remaining = max(0, shutdown_deadline - asyncio.get_running_loop().time())
            done, pending = await asyncio.wait(cleanup, timeout=remaining)
            if done:
                await asyncio.gather(*done, return_exceptions=True)
            self._clear_queues()
            self._shutdown_children.intersection_update(pending)
            self._shutdown_send = None
            for task in pending:
                task.cancel()
                task.add_done_callback(self._consume_task_result)
                task.add_done_callback(self._shutdown_children.discard)
            if pending:
                raise TimeoutError("Bot shutdown exceeded its deadline")

    async def _collect(self) -> None:
        while True:
            event = await self.client.receive()
            try:
                if isinstance(event, ReceivedBurst) and not self.stop_event.is_set():
                    try:
                        await self.receive_queue.put(event)
                        if getattr(self.client, '_tracing', False):
                            self.client._trace_received(event, 'application', 'queued')
                        self._update_diagnostic_voice()
                    except asyncio.CancelledError:
                        self._retain(event, "collector_cancelled")
                        raise
                else:
                    self._collect_event(event)
            finally:
                del event
            if self.stop_event.is_set():
                return

    async def _watch_session(self) -> None:
        # Session loss must reach a blocked handler even when receive is backpressured.
        while True:
            await self.client._session_changed.wait()
            self.client._session_changed.clear()
            epoch = self.client.session_epoch
            if self.current_handler is not None and self._handler_epoch != epoch:
                self._cancel_handler_for_session_loss(self.current_handler)
            if self.current_send is not None and self._send_epoch != epoch:
                self._cancel_send_for_session_loss()
            reason = getattr(self.client, '_terminal_reason', None)
            if reason in {'resume_rejected', 'session_changed', 'echo_ticket_not_joined', 'subprotocol_mismatch'} or (
                    reason and reason.startswith('websocket_close_')):
                raise RuntimeError(reason)

    def _collect_event(self, event: ReceivedBurst | ReceiveInterrupted) -> None:
        if self.stop_event.is_set():
            if isinstance(event, ReceivedBurst):
                self._retain(event, "shutdown")
            return
        if isinstance(event, ReceiveInterrupted):
            self.client.record_diagnostic("error", reason="protocol")
            self._outcome(event.phase, event.reason, event.burst_id, event.session_epoch,
                          receive_result=event)
            if event.session_epoch != self.client.session_epoch:
                return
            if event.reason.startswith("server_error_") or event.reason in {
                "grant_timeout", "resume_rejected", "server_incarnation_changed",
                "recovery_timeout", "payload_mismatch", "ptt_cancelled",
                "send_finalization_failed",
            }:
                if self.current_handler is not None:
                    self._cancel_handler_for_session_loss(self.current_handler)
                if self.current_send is not None:
                    self._cancel_send_for_session_loss()
                self._clear_queues()
            return

    async def _handle(self) -> None:
        while True:
            burst = await self.receive_queue.get()
            try:
                await self._handle_burst(burst)
            finally:
                del burst
            if self.stop_event.is_set():
                return

    async def _handle_burst(self, burst: ReceivedBurst) -> None:
        epoch = burst.session_epoch
        if self.stop_event.is_set() or epoch != self.client.session_epoch:
            self._retain(burst, "session_lost" if epoch != self.client.session_epoch else "shutdown")
            return
        if not self._pcm_budget.admit(burst.audio):
            self._retain(burst, "capacity")
            return
        handler_task = None
        handler_cancelled = False
        try:
            if getattr(self.client, '_tracing', False):
                self.client._trace_received(burst, 'application', 'handler_enter')
            handler_task = asyncio.create_task(self.handler(burst))
            self.current_handler = handler_task
            self._handler_epoch = epoch
            self._update_diagnostic_voice()
            response = await asyncio.shield(handler_task)
            if getattr(self.client, '_tracing', False):
                self.client._trace_received(burst, 'application', 'handler_return')
        except asyncio.CancelledError:
            self._retain(burst, "handler_cancelled")
            if self.stop_event.is_set() or self._session_cancelled_handler is not handler_task:
                raise
            return
        except Exception:
            if getattr(self.client, '_tracing', False):
                self.client._trace_received(burst, 'application', 'handler_return',
                                            status='failed', cause='handler_failure')
            self.client.record_diagnostic("error", reason="handler")
            self._retain(burst, "handler_failure")
            return
        finally:
            handler_cancelled = self._session_cancelled_handler is handler_task
            if self._session_cancelled_handler is handler_task:
                self._session_cancelled_handler = None
                if self._handler_cancel_timer is not None:
                    self._handler_cancel_timer.cancel()
                    self._handler_cancel_timer = None
            if self.current_handler is handler_task:
                self.current_handler = None
            self._update_diagnostic_voice()
        if handler_cancelled or self.stop_event.is_set() or epoch != self.client.session_epoch:
            self._retain(burst, "handler_cancelled")
            return
        self.client.consumed(burst)
        if response is None or isinstance(response, NoResponse):
            reason = response.reason if isinstance(response, NoResponse) else "handler_declined"
            self._outcome("no_response", reason, burst.burst_id, epoch)
            return
        if not isinstance(response, PcmAudio):
            self.client.record_diagnostic("error", reason="handler")
            self._outcome("no_response", "invalid_response", burst.burst_id, epoch)
            return
        if not self._pcm_budget.admit(response):
            self.client.record_diagnostic("error", reason="queue_full")
            self._outcome("no_response", "response_capacity", burst.burst_id, epoch)
            return
        try:
            self.send_queue.put_nowait((burst.burst_id, response, epoch))
            if getattr(self.client, '_tracing', False):
                self.client._trace_received(burst, 'application', 'response_queued')
            self._update_diagnostic_voice()
        except asyncio.QueueFull:
            self.client.record_diagnostic("error", reason="queue_full")
            self._outcome("no_response", "response_capacity", burst.burst_id, epoch)

    async def _send(self) -> None:
        while True:
            source_id, audio, epoch = await self.send_queue.get()
            try:
                await self._send_response(source_id, audio, epoch)
            finally:
                del audio
            if self.stop_event.is_set():
                return

    async def _send_response(self, source_id: str, audio: PcmAudio, epoch: int) -> None:
        if self.stop_event.is_set() or epoch != self.client.session_epoch:
            self._outcome("no_response", "session_lost", source_id, epoch)
            return
        if not self._pcm_budget.admit(audio):
            self.client.record_diagnostic("error", reason="queue_full")
            self._outcome("no_response", "response_capacity", source_id, epoch)
            return
        self.current_send = asyncio.create_task(
            self.client.send_audio(audio, expected_session_epoch=epoch)
        )
        if getattr(self.client, '_tracing', False):
            alias = self.client._debug_trace.alias('burst', source_id)
            if alias is not None:
                self.client._trace('application', action='response_send', source_burst=alias,
                                   epoch=epoch, pcm_bytes=audio.byte_length)
        self._send_epoch = epoch
        self._update_diagnostic_voice()
        try:
            result = await asyncio.shield(self.current_send)
            self._outcome(result.status, result.reason, source_id, epoch, result)
        except asyncio.CancelledError:
            self._outcome("interrupted", "send_cancelled", source_id, epoch)
            if self.stop_event.is_set() or self._session_cancelled_send is not self.current_send:
                raise
            self._session_cancelled_send = None
            return
        finally:
            if self._session_cancelled_send is self.current_send:
                self._session_cancelled_send = None
            self.current_send = None
            self._update_diagnostic_voice()

    def _outcome(self, status, reason, source_id, epoch, result=None, receive_result=None):
        outcome = BotOutcome(status, reason, source_id, epoch, result, receive_result)
        if getattr(self.client, '_tracing', False):
            facts = dict(action='outcome', status=status, cause=reason, epoch=epoch)
            if source_id is not None:
                alias = self.client._debug_trace.alias('burst', source_id)
                if alias is not None:
                    facts['source_burst'] = alias
            if result is not None and result.request_seq is not None:
                facts.update(request_seq=result.request_seq,
                             response_operation=self.client._operation_seq)
            self.client._trace('application', **facts)
        # Never log user handler text, identities, PCM, tickets or exception text.
        with suppress(Exception):
            logger.info("application_outcome status=%s", status)
        if self.config.on_outcome is not None:
            try:
                self.config.on_outcome(outcome)
            except Exception:
                self.client.record_diagnostic("error", reason="handler")

    def _retain(self, burst, reason):
        self.client._retain_received(burst)
        self._outcome("retained", reason, burst.burst_id, burst.session_epoch)

    def _cancel_handler_for_session_loss(
        self, task: asyncio.Task[PcmAudio | NoResponse | None]
    ) -> None:
        if self._session_cancelled_handler is task:
            return
        self._session_cancelled_handler = task
        task.cancel()
        loop = asyncio.get_running_loop()

        def cancel_timed_out() -> None:
            if self._session_cancelled_handler is task and not task.done():
                self.client.record_diagnostic("error", reason="handler")
                self.request_stop(RuntimeError("handler_cancel_timeout"))

        self._handler_cancel_timer = loop.call_later(
            HANDLER_CANCEL_TIMEOUT_SECONDS, cancel_timed_out
        )

    def _cancel_send_for_session_loss(self) -> None:
        if self.current_send is not None and self._session_cancelled_send is not self.current_send:
            self._session_cancelled_send = self.current_send
            self.current_send.cancel()

    def _clear_queues(self) -> None:
        while not self.receive_queue.empty():
            with suppress(asyncio.QueueEmpty):
                self._retain(self.receive_queue.get_nowait(), "session_cleanup")
        while not self.send_queue.empty():
            with suppress(asyncio.QueueEmpty):
                source_id, _, epoch = self.send_queue.get_nowait()
                self._outcome("no_response", "session_cleanup", source_id, epoch)
        self._update_diagnostic_voice()

    def _update_diagnostic_voice(self) -> None:
        self.client.diagnostic_voice_busy("handler", bool(
            self.current_handler or self.current_send
            or not self.receive_queue.empty() or not self.send_queue.empty()
        ))

    @staticmethod
    def _consume_task_result(task: asyncio.Task) -> None:
        with suppress(asyncio.CancelledError, Exception):
            task.result()

    async def _stop_client_after_send(
        self, send_task: asyncio.Task | None, deadline: float
    ) -> None:
        if send_task is not None and not send_task.done():
            remaining = max(0, deadline - asyncio.get_running_loop().time())
            await asyncio.wait({send_task}, timeout=min(0.5, remaining))
        await self.client.stop()


async def run_bot(config: BotConfig, on_burst: BurstHandler) -> None:
    """Run a handler with the common ZenPTT bot lifecycle until SIGINT/SIGTERM."""
    await _run_bot(config, on_burst)


async def run_bot_session(
    config: BotConfig, on_burst: BurstHandler, client: HeadlessClient
) -> None:
    """Own a fresh, exclusive client until cancellation or failure, without signals.

    The caller must not start or share the client. Cancellation stops it within
    the configured shutdown budget, then propagates CancelledError. Cleanup
    exceeding that budget raises TimeoutError instead; this never exits the process.
    """

    if client.config != config.client:
        raise ValueError("Bot and client configurations must match")
    await _BotRunner(config, on_burst, client).run()


async def _run_bot(
    config: BotConfig,
    on_burst: BurstHandler,
    *,
    on_shutdown: Callable[[], None] | None = None,
    on_signal: Callable[[], None] | None = None,
) -> None:
    client = HeadlessClient(config.client)
    runner = _BotRunner(config, on_burst, client, on_shutdown)
    loop = asyncio.get_running_loop()

    def request_shutdown() -> None:
        runner.request_stop()

    def receive_signal(_signum, _frame) -> None:
        # Standalone emergency shutdown must not wait for a blocked event loop.
        if on_signal is not None:
            on_signal()
        loop.call_soon_threadsafe(request_shutdown)

    try:
        with temporary_signal_handlers(receive_signal):
            await runner.run()
    finally:
        _discard_owned_client(client, config)
        if config.client.debug_trace is not None:
            client._trace('shutdown', action='complete')
            await client.close_debug_trace(deadline=runner._shutdown_deadline)
            report_trace_status(client.debug_trace_status())


def _discard_owned_client(client: HeadlessClient, config: BotConfig) -> None:
    """A process-owned session has no caller to receive its retained custody."""
    if not client._stopping.is_set():
        return
    for event in client.take_pending_events():
        if isinstance(event, ReceivedBurst):
            failure = client.report_loss(event, "explicit_discard")
            with suppress(Exception):
                logger.warning("application_outcome status=custody_lost frames=%d",
                               event.next_sequence - event.first_sequence)
            if config.on_outcome is not None:
                with suppress(Exception):
                    config.on_outcome(BotOutcome("custody_lost", "explicit_discard",
                                               event.burst_id, event.session_epoch,
                                               receive_result=failure))
            # Report one range at a time without overflowing the bounded error queue.
            client.take_pending_events()
