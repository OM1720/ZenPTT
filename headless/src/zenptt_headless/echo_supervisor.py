"""Runs logically isolated Echo bots assigned by the ZenPTT server."""

# Maintains the private control connection and creates/revokes one independent bot per assignment.
# Uses ordinary HeadlessClient sessions for media and reports session failure to the server.

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import logging
import os
import uuid
import weakref

from websockets.asyncio.client import connect

from zenptt_headless import (
    MAX_MESSAGE_BYTES,
    BotConfig,
    ClientConfig,
    HeadlessClient,
    ShutdownWatchdog,
    run_bot_session,
)

from .echo_handler import make_echo_handler
from .diagnostics import Diagnostics
from .debug_trace import DebugTrace, DebugTraceConfig, clock_domain, report_trace_status
from .elapsed import elapsed_ms
from .protocol import ECHO_CHANNEL
from .signals import temporary_signal_handlers
from .bot import _discard_owned_client

logger = logging.getLogger("zenptt.echo")
CONTROL_SUBPROTOCOL = "zenptt.echo-control.v1"
MAX_CAPACITY = 16
SESSION_PCM_BYTES = 4 * 1024 * 1024


class EchoSupervisor:
    def __init__(self, server_url: str, control_url: str, capacity: int = MAX_CAPACITY,
                 diagnostics_enabled: bool = False,
                 debug_trace: DebugTraceConfig | None = None, *, now_ms=elapsed_ms) -> None:
        if not server_url.startswith(("ws://", "wss://")):
            raise ValueError("Server URL must use ws:// or wss://")
        if not control_url.startswith(("ws://", "wss://")):
            raise ValueError("Control URL must use ws:// or wss://")
        if type(capacity) is not int or not 1 <= capacity <= MAX_CAPACITY:
            raise ValueError("Echo capacity must be from 1 through 16")
        self.server_url = server_url
        self.control_url = control_url
        self.capacity = capacity
        self.stop_event = asyncio.Event()
        self.sessions: dict[str, asyncio.Task[None]] = {}
        self._retiring: set[asyncio.Task[None]] = set()
        self._on_shutdown = None
        self._cleanup_failed = False
        self.failures: asyncio.Queue[str] = asyncio.Queue()
        self.diagnostics = Diagnostics(server_url)
        self.diagnostics_enabled = diagnostics_enabled
        self.debug_trace_config = debug_trace
        self._debug_trace = None
        self._shutdown_deadline = None
        self._now_ms = now_ms
        self._trace_clients = None

    def _trace(self, action, **values):
        if self._debug_trace is not None and self._debug_trace.enabled:
            self._debug_trace.emit('supervisor', 1, self._now_ms(), action=action,
                                   active=len(self.sessions), retiring=len(self._retiring), **values)

    def request_stop(self) -> None:
        if self._debug_trace is not None and self._shutdown_deadline is None:
            self._shutdown_deadline = asyncio.get_running_loop().time() + 5.0
        if not self.stop_event.is_set() and self._on_shutdown is not None:
            self._on_shutdown()
        self.diagnostics.set_enabled(False)
        self.stop_event.set()
        self._trace('stopping')

    async def run(self) -> None:
        self.diagnostics.set_enabled(self.diagnostics_enabled)
        if self.debug_trace_config is not None:
            self._debug_trace = DebugTrace(self.debug_trace_config, at_ms=self._now_ms(),
                domain=clock_domain(self._now_ms), role='supervisor')
            self._trace_clients = {}
        try:
            await self._run()
        finally:
            self.diagnostics.set_enabled(False)
            if self._debug_trace is not None:
                self._trace('joined')
                await self._debug_trace.close(deadline=self._shutdown_deadline)
                report_trace_status(self._debug_trace.status())
                self._trace_clients = None
        if self._cleanup_failed:
            raise TimeoutError("Echo session cleanup exceeded its deadline")

    async def _run(self) -> None:
        delay = 0.0
        while not self.stop_event.is_set():
            if delay:
                try:
                    await asyncio.wait_for(self.stop_event.wait(), delay)
                    break
                except asyncio.TimeoutError:
                    pass
            try:
                async with connect(
                    self.control_url,
                    subprotocols=[CONTROL_SUBPROTOCOL],
                    max_size=MAX_MESSAGE_BYTES,
                    open_timeout=5,
                    ping_interval=20,
                    ping_timeout=60,
                ) as socket:
                    await socket.send(json.dumps({"type": "hello", "capacity": self.capacity}))
                    logger.info("controller_ready capacity=%d", self.capacity)
                    delay = 0.0
                    await self._serve(socket)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning("controller_lost error=%s", type(error).__name__)
                delay = min(5.0, 0.25 if not delay else delay * 2)
            finally:
                await self._stop_sessions()

    async def _serve(self, socket) -> None:
        while not self.stop_event.is_set():
            receive_task = asyncio.create_task(socket.recv())
            failure_task = asyncio.create_task(self.failures.get())
            stop_task = asyncio.create_task(self.stop_event.wait())
            tasks = {receive_task, failure_task, stop_task}
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            if stop_task in done:
                return
            if failure_task in done:
                assignment_id = failure_task.result()
                await socket.send(
                    json.dumps(
                        {"type": "assignment_failed", "assignment_id": assignment_id}
                    )
                )
            if receive_task in done:
                self._handle_message(receive_task.result())

    def _handle_message(self, raw: str | bytes) -> None:
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise ValueError("Invalid Echo control message")
        message = json.loads(raw)
        if not isinstance(message, dict) or not isinstance(message.get("type"), str):
            raise ValueError("Invalid Echo control message")
        kind = message["type"]
        if kind == "assign" and set(message) == {"type", "assignment_id", "ticket"}:
            assignment_id = self._uuid(message["assignment_id"])
            ticket = message["ticket"]
            if not isinstance(ticket, str) or not 1 <= len(ticket) <= 256:
                raise ValueError("Invalid Echo ticket")
            if (assignment_id in self.sessions
                    or len(self.sessions) + len(self._retiring) >= self.capacity):
                raise ValueError("Invalid Echo assignment")
            task = asyncio.create_task(self._run_session(ticket))
            self.sessions[assignment_id] = task
            self._trace('assignment_started')
            task.add_done_callback(
                lambda completed, key=assignment_id: self._session_finished(key, completed)
            )
            self.diagnostics.record("state_changed", state="connected", count=len(self.sessions))
            return
        if kind == "revoke" and set(message) == {"type", "assignment_id"}:
            assignment_id = self._uuid(message["assignment_id"])
            task = self.sessions.pop(assignment_id, None)
            if task is not None:
                facts = {}
                if self._trace_clients is not None and task in self._trace_clients:
                    client = self._trace_clients[task]()
                    if client is not None and client._trace_stream is not None:
                        facts['child_stream'] = client._trace_stream
                self._trace('revoked', **facts)
                self._retiring.add(task)
                task.add_done_callback(self._retired)
                task.cancel()
            self.diagnostics.record("state_changed", state="offline", count=len(self.sessions))
            return
        raise ValueError("Invalid Echo control message")

    async def _run_session(self, ticket: str) -> None:
        client_config = ClientConfig(server_url=self.server_url, channel=ECHO_CHANNEL)
        config = BotConfig(
            client=client_config,
            receive_queue_size=2,
            send_queue_size=2,
            send_queue_bytes=SESSION_PCM_BYTES,
        )
        options = {} if self._debug_trace is None else {'_debug_trace': self._debug_trace}
        client = HeadlessClient(client_config, echo_ticket=ticket, diagnostics=self.diagnostics,
                                **options)
        task = asyncio.current_task()
        if self._trace_clients is not None:
            self._trace_clients[task] = weakref.ref(client)
        try:
            await run_bot_session(config, make_echo_handler(), client)
        finally:
            _discard_owned_client(client, config)
            if self._debug_trace is not None:
                stream = client._trace_stream
                await client.close_debug_trace(deadline=self._shutdown_deadline)
                self._trace('joined', **({} if stream is None else {'child_stream': stream}))
                self._trace_clients.pop(task, None)

    def _retired(self, task):
        self._retiring.discard(task)
        try:
            task.result()
        except TimeoutError:
            # A task that ignored bounded cleanup cannot outlive supervision silently.
            self._cleanup_failed = True
            self.request_stop()
        except (asyncio.CancelledError, Exception):
            pass

    def _session_finished(self, assignment_id: str, task: asyncio.Task[None]) -> None:
        if self.sessions.get(assignment_id) is not task:
            return
        self.sessions.pop(assignment_id, None)
        if task.cancelled() or self.stop_event.is_set():
            return
        self._retired(task)
        self.failures.put_nowait(assignment_id)
        self._trace('failed')
        self.diagnostics.record("error", reason="handler", count=len(self.sessions))

    async def _stop_sessions(self) -> None:
        tasks = list({*self.sessions.values(), *self._retiring})
        self.sessions.clear()
        for task in tasks:
            if task not in self._retiring:
                task.cancel()
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            if any(isinstance(result, TimeoutError) for result in results):
                self._cleanup_failed = True
                self.request_stop()
        while not self.failures.empty():
            with suppress(asyncio.QueueEmpty):
                self.failures.get_nowait()

    @staticmethod
    def _uuid(value: object) -> str:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError("Invalid assignment ID")
        return value


async def _run_supervisor(supervisor: EchoSupervisor, watchdog: ShutdownWatchdog) -> None:
    loop = asyncio.get_running_loop()
    supervisor._on_shutdown = watchdog.start

    def receive_signal(_signum, _frame) -> None:
        watchdog.start()
        loop.call_soon_threadsafe(supervisor.request_stop)

    with temporary_signal_handlers(receive_signal):
        await supervisor.run()


def main() -> None:
    level = os.environ.get("ZENPTT_ECHO_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    supervisor = EchoSupervisor(
        server_url=os.environ["ZENPTT_SERVER_URL"],
        control_url=os.environ["ZENPTT_ECHO_CONTROL_URL"],
        capacity=int(os.environ.get("ZENPTT_ECHO_MAX_SESSIONS", str(MAX_CAPACITY))),
        diagnostics_enabled=os.environ.get("ZENPTT_DIAGNOSTICS_ENABLED", "false").lower() == "true",
        debug_trace=DebugTraceConfig.from_environment(),
    )
    watchdog = ShutdownWatchdog()
    try:
        asyncio.run(_run_supervisor(supervisor, watchdog))
    finally:
        watchdog.cancel()


if __name__ == "__main__":
    main()
