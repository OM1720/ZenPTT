"""Verify production standalone and library shutdown paths in the pinned Linux image."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import selectors
import signal
import subprocess
import sys
import time
import traceback
import base64
from pathlib import Path
from collections.abc import Callable
from dataclasses import dataclass, field

import zenptt_headless.bot as bot_module
import zenptt_headless.echo_supervisor as echo_module
from zenptt_headless import BotConfig, ClientConfig, PcmAudio, ReceiveInterrupted, ReceivedBurst
import qrz_bot as qrz_module
import zenptt_headless.standalone as standalone_module

CHILD_STARTUP_SECONDS = 5.0
WATCHDOG_SECONDS = 5  # Public standalone and Echo process deadline.
WATCHDOG_NS = WATCHDOG_SECONDS * 1_000_000_000
_capture_count = 0
_capture_error = None


class ControlledTimerLoop(asyncio.SelectorEventLoop):
    """Run ready callbacks before advancing to the next scheduled deadline."""

    def __init__(self):
        super().__init__()
        self.now = 0.0

    def time(self):
        return self.now

    def _run_once(self):
        deadlines = [handle.when() for handle in self._scheduled if not handle.cancelled()]
        if not self._ready and deadlines:
            self.now = max(self.now, min(deadlines))
        super()._run_once()


def retain_signal(event, **values):
    """Keep original child boundaries inside the existing native collector."""
    global _capture_count, _capture_error
    directory = os.environ.get('ZENPTT_V5_NATIVE_DIRECTORY')
    if not directory or _capture_error is not None:
        return
    try:
        path = Path(directory) / 'shutdown.jsonl'
        if _capture_count >= 4096 or (path.exists() and path.stat().st_size > 16 * 1024 * 1024):
            raise ValueError('Shutdown original capacity exceeded')
        mode = 'x' if _capture_count == 0 else 'a'
        with path.open(mode, encoding='utf-8') as stream:
            stream.write(json.dumps(dict(ordinal=_capture_count + 1, event=event,
                monotonic=time.monotonic(), **values)) + '\n')
            stream.flush()
        _capture_count += 1
    except Exception as error:
        # Owned child cleanup must still run after a failed evidence write.
        _capture_error = type(error).__name__ + ': ' + str(error)

class FakeClient:
    emit_burst = False
    emit_session_loss = False
    handler_ready: asyncio.Event | None = None

    def record_diagnostic(self, event, **values):
        pass

    def diagnostic_voice_busy(self, source, busy):
        pass

    def __init__(self, _config=None) -> None:
        self.config = _config
        self.session_epoch = 0
        self.events = asyncio.Queue()
        self._retained_bursts = []
        self._stopping = asyncio.Event()
        self._session_changed = asyncio.Event()
        self.handled = []
        self.loss_sent = False

    def _retain_received(self, event):
        if event not in self._retained_bursts:
            self._retained_bursts.append(event)

    def consumed(self, event):
        self.handled.append(event)

    def report_loss(self, event, cause):
        self.record_diagnostic("error", reason="handler")

    def take_pending_events(self):
        events, self._retained_bursts = self._retained_bursts, []
        while not self.events.empty():
            events.append(self.events.get_nowait())
        return tuple(events)

    async def start(self) -> None:
        if self.emit_burst:
            await self.events.put(
                ReceivedBurst("source", 0, PcmAudio(b""), (), (), "complete")
            )
        else:
            print("RUNNER_READY", flush=True)

    async def receive(self):
        if self.emit_session_loss and self.events.empty() and not self.loss_sent:
            assert self.handler_ready is not None
            await self.handler_ready.wait()
            self.session_epoch = 1
            self.loss_sent = True
            print("SESSION_LOST", flush=True)
            return ReceiveInterrupted(None, None, "resume_rejected", 1)
        return await self.events.get()

    async def stop(self) -> None:
        self._stopping.set()


class FailingClient(FakeClient):
    async def start(self) -> None:
        raise RuntimeError("standalone start failure for diagnostics")


async def stuck_handler(_burst) -> None:
    if FakeClient.handler_ready is not None:
        FakeClient.handler_ready.set()
    print("HANDLER_READY", flush=True)
    while True:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            continue


async def blocking_handler(_burst) -> None:
    print("HANDLER_BLOCKED", flush=True)
    while True:
        time.sleep(0.05)


def configure_standalone(
    stuck: bool,
    disable_watchdog: bool,
    *,
    fail_start: bool = False,
    session_loss: bool = False,
) -> None:
    FakeClient.emit_burst = stuck
    FakeClient.emit_session_loss = session_loss
    FakeClient.handler_ready = asyncio.Event() if session_loss else None
    bot_module.HeadlessClient = FailingClient if fail_start else FakeClient
    qrz_module.load_pcm = lambda _path: PcmAudio(bytes(640))
    qrz_module.make_qrz_handler = lambda _audio: stuck_handler
    if disable_watchdog:
        standalone_module.ShutdownWatchdog.start = lambda _self: None
    os.environ["ZENPTT_SERVER_URL"] = "ws://test"


def run_standalone_child(
    stuck: bool,
    disable_watchdog: bool = False,
    *,
    fail_start: bool = False,
    session_loss: bool = False,
) -> None:
    configure_standalone(
        stuck,
        disable_watchdog,
        fail_start=fail_start,
        session_loss=session_loss,
    )
    try:
        qrz_module.main()
    except BaseException:
        traceback.print_exc()
        raise SystemExit(71) from None
    if stuck:
        raise SystemExit(70)


def run_echo_child(mode: str) -> None:
    """Exercise the real Echo entry point and sessions with a controlled transport."""
    ready = asyncio.Event()
    started = []

    class EchoClient(FakeClient):
        def __init__(self, config, *, echo_ticket, diagnostics):
            super().__init__(config)
            self.index = int(echo_ticket)

        async def start(self):
            started.append(self.index)
            if len(started) == 2:
                ready.set()
                print("ECHO_READY", flush=True)
            await ready.wait()
            if self.index == 1 and mode != "echo-clean":
                await self.events.put(
                    ReceivedBurst("source", 0, PcmAudio(bytes(640)), (), (), "complete")
                )

        async def stop(self):
            await super().stop()
            print(f"ECHO_STOPPED_{self.index}", flush=True)

    class ControlSocket:
        def __init__(self):
            self.assignments = iter((1, 2))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def send(self, raw):
            assert json.loads(raw) == {"type": "hello", "capacity": 2}

        async def recv(self):
            index = next(self.assignments, None)
            if index is None:
                await asyncio.Event().wait()
            return json.dumps({
                "type": "assign",
                "assignment_id": f"00000000-0000-4000-8000-{index:012d}",
                "ticket": str(index),
            })

    echo_module.connect = lambda *_args, **_kwargs: ControlSocket()
    echo_module.HeadlessClient = EchoClient
    if mode == "echo-blocked":
        echo_module.make_echo_handler = lambda: blocking_handler
    elif mode == "echo-stuck":
        echo_module.make_echo_handler = lambda: stuck_handler
    os.environ["ZENPTT_SERVER_URL"] = "ws://test"
    os.environ["ZENPTT_ECHO_CONTROL_URL"] = "ws://test/internal/echo/control"
    os.environ["ZENPTT_ECHO_MAX_SESSIONS"] = "2"
    echo_module.main()


async def run_library_child() -> None:
    FakeClient.emit_burst = True
    bot_module.HeadlessClient = FakeClient
    released = asyncio.Event()

    async def handler(_burst) -> None:
        print("HANDLER_READY", flush=True)
        while not released.is_set():
            try:
                await released.wait()
            except asyncio.CancelledError:
                continue

    config = BotConfig(ClientConfig("ws://test"))
    try:
        await bot_module.run_bot(config, handler)
    except TimeoutError:
        print("LIBRARY_TIMEOUT", flush=True)
        released.set()
        await asyncio.sleep(0)
        return
    raise AssertionError("Public run_bot did not report its shutdown timeout")


async def run_library_signal_restore_child() -> None:
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    original_signals = {signum: signal.getsignal(signum) for signum in signals}
    original_client = bot_module.HeadlessClient
    calls = []
    signals_drained = asyncio.Event()
    fence = signal.SIGUSR1
    original_fence = signal.getsignal(fence)

    def previous_handler(signum, _frame):
        calls.append(signum)

    async def handler(_burst):
        return None

    try:
        # The fence is delivered through the same Linux signal pipe as the loop callbacks.
        loop.add_signal_handler(fence, signals_drained.set)
        for disposition in ("custom", "default", "ignored", "asyncio", "loop"):
            for outcome in ("normal", "start_error", "cancel", "timeout"):
                ready, release_cleanup, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

                class Client(FakeClient):
                    async def start(self):
                        if outcome == "start_error":
                            raise RuntimeError("controlled startup failure")
                        ready.set()

                    async def stop(self):
                        if outcome == "timeout":
                            while not release_cleanup.is_set():
                                try:
                                    await release_cleanup.wait()
                                except asyncio.CancelledError:
                                    continue
                        stopped.set()

                bot_module.HeadlessClient = Client
                for signum in signals:
                    previous = {
                        "custom": previous_handler, "default": signal.SIG_DFL,
                        "ignored": signal.SIG_IGN, "asyncio": original_signals[signum],
                        "loop": previous_handler,
                    }[disposition]
                    signal.signal(signum, previous)
                    if disposition == "loop":
                        loop.add_signal_handler(signum, calls.append, signum)
                installed = {signum: signal.getsignal(signum) for signum in signals}
                task = asyncio.create_task(bot_module.run_bot(
                    BotConfig(ClientConfig("ws://test")), handler,
                ))
                try:
                    if outcome != "start_error":
                        await ready.wait()
                        if outcome == "cancel":
                            task.cancel()
                        else:
                            os.kill(os.getpid(), signal.SIGTERM)
                    try:
                        await task
                    except TimeoutError:
                        assert outcome == "timeout"
                        observed = "timeout"
                    except asyncio.CancelledError:
                        assert outcome == "cancel"
                        observed = "cancel"
                    except RuntimeError as error:
                        assert outcome == "start_error" and str(error) == "controlled startup failure"
                        observed = "start_error"
                    else:
                        assert outcome == "normal"
                        observed = "normal"
                    for signum in signals:
                        assert signal.getsignal(signum) == installed[signum], (
                            f"Signal handler lost: {disposition}/{outcome}/{signum.name}"
                        )
                    calls.clear()
                    if disposition in {"custom", "ignored", "loop"}:
                        signals_drained.clear()
                        for signum in signals:
                            os.kill(os.getpid(), signum)
                        os.kill(os.getpid(), fence)
                        await signals_drained.wait()
                        assert calls == ([] if disposition == "ignored" else list(signals))
                    print("RESTORED " + json.dumps([disposition, observed, calls]), flush=True)
                finally:
                    release_cleanup.set()
                    await stopped.wait()
                    if disposition == "loop":
                        for signum in signals:
                            loop.remove_signal_handler(signum)
        print("LIBRARY_SIGNALS_RESTORED", flush=True)
    finally:
        bot_module.HeadlessClient = original_client
        loop.remove_signal_handler(fence)
        signal.signal(fence, original_fence)
        for signum, previous in original_signals.items():
            signal.signal(signum, previous)


async def run_library_session_child() -> None:
    FakeClient.emit_burst = True
    FakeClient.emit_session_loss = True
    FakeClient.handler_ready = asyncio.Event()
    bot_module.HeadlessClient = FakeClient
    assert bot_module.HANDLER_CANCEL_TIMEOUT_SECONDS == 0.5  # Headless shutdown contract.
    released = asyncio.Event()

    async def handler(_burst) -> None:
        assert FakeClient.handler_ready is not None
        FakeClient.handler_ready.set()
        print("HANDLER_READY", flush=True)
        while not released.is_set():
            try:
                await released.wait()
            except asyncio.CancelledError:
                continue

    config = BotConfig(ClientConfig("ws://test"))
    try:
        await bot_module.run_bot(config, handler)
    except TimeoutError:
        print("LIBRARY_SESSION_TIMEOUT", flush=True)
        released.set()
        await asyncio.sleep(0)
        return
    raise AssertionError("Session-loss handler timeout did not fail public run_bot")


@dataclass
class Child:
    process: subprocess.Popen
    selector: selectors.BaseSelector
    output: dict[str, bytearray] = field(
        default_factory=lambda: {"stdout": bytearray(), "stderr": bytearray()}
    )
    eof: set[str] = field(default_factory=set)

    last_alive_ns: int | None = None
    first_exit_ns: int | None = None

    first_signal_ns: tuple[int, int] | None = None

    def send_signal(self, signum):
        retain_signal('signal', pid=self.process.pid, signum=int(signum))
        before = time.monotonic_ns()
        self.process.send_signal(signum)
        after = time.monotonic_ns()
        if self.first_signal_ns is None:
            self.first_signal_ns = before, after
        retain_signal('signal_return', pid=self.process.pid, signum=int(signum), before_ns=before, after_ns=after)

    def kill(self):
        retain_signal('cleanup_kill', pid=self.process.pid)
        self.process.kill()

    def read_ready(self, timeout: float) -> None:
        for key, _ in self.selector.select(max(0.0, timeout)):
            stream_name = key.data
            try:
                chunk = os.read(key.fd, 65_536)
            except BlockingIOError:
                continue
            if not chunk:
                self.eof.add(stream_name)
                try:
                    self.selector.unregister(key.fileobj)
                except KeyError:
                    pass
                continue
            self.output[stream_name].extend(chunk)
            retain_signal('stream', pid=self.process.pid, stream=stream_name,
                base64=base64.b64encode(chunk).decode())

    def completed_stdout(self) -> bytes:
        output = bytes(self.output["stdout"])
        if "stdout" in self.eof or self.process.poll() is not None:
            return output
        newline = output.rfind(b"\n")
        return output[: newline + 1] if newline >= 0 else b""

    def decoded(self, stream_name: str) -> str:
        return bytes(self.output[stream_name]).decode("utf-8", errors="replace")

    def close(self) -> None:
        self.selector.close()
        for pipe in (self.process.stdout, self.process.stderr):
            if pipe is not None:
                pipe.close()


def start_child(mode: str, startup_delay: float = 0) -> Child:
    process = subprocess.Popen(
        [sys.executable, __file__, "--child", mode, "--startup-delay", str(startup_delay)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    retain_signal('child_started', pid=process.pid, mode=mode, startup_delay=startup_delay,
        argv=process.args, interpreter=sys.executable)
    selector = selectors.DefaultSelector()
    assert process.stdout is not None and process.stderr is not None
    for stream_name, pipe in (("stdout", process.stdout), ("stderr", process.stderr)):
        os.set_blocking(pipe.fileno(), False)
        selector.register(pipe, selectors.EVENT_READ, stream_name)
    return Child(process, selector)


def wait_for_marker(child: Child, marker: str, timeout: float = 5) -> None:
    started = time.monotonic()
    deadline = started + timeout
    retain_signal('marker_wait_started', pid=child.process.pid, marker=marker,
        timeout=timeout, started=started, deadline=deadline)
    encoded_marker = marker.encode()
    while True:
        if any(encoded_marker in line for line in child.completed_stdout().splitlines()):
            retain_signal('marker', pid=child.process.pid, marker=marker)
            return
        if child.process.poll() is not None and len(child.eof) == 2:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            retain_signal('wait_timeout', pid=child.process.pid, wait_kind='marker', marker=marker,
                timeout=timeout, started=started, deadline=deadline, exit_code=child.process.poll())
            break
        child.read_ready(min(remaining, 0.05))
    raise AssertionError(f"Child did not publish {marker}; exit={child.process.poll()}")


def wait_for_exit(child: Child, timeout: float) -> int:
    deadline = time.monotonic() + timeout
    while True:
        before_poll = time.monotonic_ns()
        returncode = child.process.poll()
        if returncode is None:
            child.last_alive_ns = before_poll
        elif child.first_exit_ns is None:
            child.first_exit_ns = time.monotonic_ns()
        if returncode is not None and len(child.eof) == 2:
            retain_signal('exit', pid=child.process.pid, exit_code=returncode,
                          last_alive_ns=child.last_alive_ns, first_exit_ns=child.first_exit_ns)
            return returncode
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            retain_signal('wait_timeout', pid=child.process.pid, timeout=timeout, exit_code=child.process.poll())
            raise subprocess.TimeoutExpired(child.process.args, timeout)
        child.read_ready(min(remaining, 0.05))


def terminate_child(child: Child) -> tuple[str, str, str]:
    cleanup_error = ""
    try:
        if child.process.poll() is None:
            child.kill()
        wait_for_exit(child, 1)
    except BaseException as error:
        cleanup_error = f"{type(error).__name__}: {error}"
        try:
            if child.process.poll() is None:
                child.kill()
            wait_for_exit(child, 1)
        except BaseException as final_error:
            cleanup_error += f"; final cleanup: {type(final_error).__name__}: {final_error}"
    stdout = child.decoded("stdout")
    stderr = child.decoded("stderr")
    child.close()
    return stdout, stderr, cleanup_error


def check_child(
    mode: str,
    expected: str,
    action: Callable[[Child], None],
    startup_delay: float = 0,
) -> tuple[str, str]:
    if _capture_error is not None:
        raise ValueError('Shutdown capture failed: ' + _capture_error)
    child = start_child(mode, startup_delay)
    started = time.monotonic()
    try:
        wait_for_marker(child, "CHILD_READY", timeout=CHILD_STARTUP_SECONDS)
        action(child)
    except BaseException as error:
        observed_exit = child.process.poll()
        stdout, stderr, cleanup_error = terminate_child(child)
        retain_signal('case_closed', pid=child.process.pid, mode=mode, expected=expected,
            exit_code=child.process.poll(), cleanup_error=cleanup_error, primary_failure=type(error).__name__)
        elapsed = time.monotonic() - started
        raise AssertionError(
            f"mode={mode} expected={expected} actual_exit={observed_exit} "
            f"cleanup_exit={child.process.poll()} elapsed={elapsed:.3f}s "
            f"error={type(error).__name__}: {error}\n"
            f"stdout:\n{stdout}\nstderr:\n{stderr}\ncleanup_error={cleanup_error or 'none'}"
        ) from error

    stdout, stderr, cleanup_error = terminate_child(child)
    retain_signal('case_closed', pid=child.process.pid, mode=mode, expected=expected,
        exit_code=child.process.poll(), cleanup_error=cleanup_error, primary_failure=None)
    if _capture_error is not None:
        raise ValueError('Shutdown capture failed: ' + _capture_error)
    if cleanup_error:
        elapsed = time.monotonic() - started
        raise AssertionError(
            f"mode={mode} expected={expected} actual_exit={child.process.poll()} "
            f"elapsed={elapsed:.3f}s cleanup_error={cleanup_error}\n"
            f"stdout:\n{stdout}\nstderr:\n{stderr}"
        )
    return stdout, stderr


def verify_echo_session_cleanup() -> None:
    for mode in ("echo-clean", "echo-stuck"):
        def action(child: Child) -> None:
            wait_for_marker(child, "ECHO_READY")
            if mode == "echo-stuck":
                wait_for_marker(child, "HANDLER_READY")
            child.send_signal(signal.SIGTERM)
            for index in (1, 2):
                wait_for_marker(child, f"ECHO_STOPPED_{index}")

        check_child(mode, "both assigned ECHO sessions stop after SIGTERM", action)


def verify_library_timeout() -> None:
    def action(child: Child) -> None:
        wait_for_marker(child, "HANDLER_READY")
        child.send_signal(signal.SIGTERM)
        wait_for_marker(child, "LIBRARY_TIMEOUT")
        returncode = wait_for_exit(child, CHILD_STARTUP_SECONDS)
        if returncode != 0:
            raise AssertionError(f"Library timeout check exited with {returncode}")

    check_child("library", "public run_bot TimeoutError and exit=0", action)


def verify_library_signal_restoration() -> None:
    def action(child: Child) -> None:
        wait_for_marker(child, "LIBRARY_SIGNALS_RESTORED", timeout=5)
        if wait_for_exit(child, CHILD_STARTUP_SECONDS) != 0:
            raise AssertionError("Library signal restoration failed")

    check_child("library-signals", "previous signal handlers survive repeated library runs", action)


def verify_library_session_timeout() -> None:
    def action(child: Child) -> None:
        wait_for_marker(child, "HANDLER_READY")
        wait_for_marker(child, "LIBRARY_SESSION_TIMEOUT")
        returncode = wait_for_exit(child, CHILD_STARTUP_SECONDS)
        if returncode != 0:
            raise AssertionError(f"Library session timeout exited with {returncode}")

    check_child(
        "library-session",
        "internal handler timeout raises TimeoutError without process exit",
        action,
    )


def read_marker_stream(child: Child) -> None:
    for marker in ("FRAGMENTED_MARKER", "SECOND_MARKER", "EOF_MARKER"):
        wait_for_marker(child, marker)
    if wait_for_exit(child, 1) != 0:
        raise AssertionError("Marker child did not exit successfully")


def assert_report(mode: str, expected: str, action) -> str:
    try:
        check_child(mode, expected, action)
    except AssertionError as error:
        report = str(error)
        required = (
            f"mode={mode}",
            f"expected={expected}",
            "actual_exit=",
            "cleanup_exit=",
            "stdout:",
            "stderr:",
        )
        if any(value not in report for value in required):
            raise AssertionError(f"Incomplete child diagnostic:\n{report}") from error
        return report
    raise AssertionError(f"Synthetic {mode} scenario unexpectedly passed")


def check_failed_start_report() -> None:
    def unexpected_action(child: Child) -> None:
        returncode = wait_for_exit(child, 2)
        if returncode != 0:
            raise AssertionError(f"Unexpected child exit was {returncode}, expected 0")

    unexpected_report = assert_report(
        "unexpected", "standalone exit=0", unexpected_action
    )
    for value in (
        "actual_exit=71",
        "Traceback",
        "RuntimeError: standalone start failure for diagnostics",
    ):
        if value not in unexpected_report:
            raise AssertionError(
                f"Unexpected-child diagnostic omitted {value}:\n{unexpected_report}"
            )


def verify_harness_diagnostics() -> None:
    check_failed_start_report()

    def wait_for_missing_marker(child: Child) -> None:
        wait_for_marker(child, "OUTPUT_READY")
        wait_for_marker(child, "NEVER", timeout=0)

    silent_report = assert_report(
        "silent",
        "marker=NEVER",
        wait_for_missing_marker,
    )
    for value in ("Child did not publish NEVER", "partial output", "cleanup_exit=-9"):
        if value not in silent_report:
            raise AssertionError(f"Silent child diagnostic omitted {value}:\n{silent_report}")



def local_pipe_controls() -> None:
    check_child("marker-stream", "three stdout markers and exit=0", read_marker_stream)

    def wrong_code(child: Child) -> None:
        returncode = wait_for_exit(child, 2)
        if returncode != 1:
            raise AssertionError(f"Synthetic exit was {returncode}, expected 1")

    wrong_report = assert_report("wrong-code", "exit=1", wrong_code)
    for value in ("actual_exit=72", "WRONG_CODE_OUTPUT", "expected 1"):
        if value not in wrong_report:
            raise AssertionError(f"Wrong-code diagnostic omitted {value}:\n{wrong_report}")


def run_parent() -> None:
    verify_echo_session_cleanup()
    verify_library_signal_restoration()
    verify_library_timeout()
    verify_library_session_timeout()
    verify_harness_diagnostics()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--startup-delay", type=float, default=0)
    parser.add_argument(
        "--child",
        choices=(
            "echo-clean",
            "echo-blocked",
            "echo-stuck",
            "blocked",
            "stuck",
            "stuck-no-watchdog",
            "session-stuck",
            "clean",
            "protocol-conflict",
            "library",
            "library-signals",
            "library-session",
            "unexpected",
            "silent",
            "marker-stream",
            "wrong-code",
        ),
    )
    parser.add_argument("--local-pipe-controls", action="store_true")
    args = parser.parse_args()
    if args.local_pipe_controls:
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            os.environ["ZENPTT_V5_NATIVE_DIRECTORY"] = directory
            local_pipe_controls()
            sys.stdout.buffer.write((Path(directory) / "shutdown.jsonl").read_bytes())
        return
    if args.child:
        time.sleep(args.startup_delay)
        print("CHILD_READY", flush=True)
    if args.child in {"echo-clean", "echo-blocked", "echo-stuck"}:
        run_echo_child(args.child)
    elif args.child == "blocked":
        configure_standalone(True, False)
        qrz_module.make_qrz_handler = lambda _audio: blocking_handler
        qrz_module.main()
    elif args.child == "stuck":
        run_standalone_child(True)
    elif args.child == "stuck-no-watchdog":
        run_standalone_child(True, disable_watchdog=True)
    elif args.child == "session-stuck":
        run_standalone_child(True, session_loss=True)
    elif args.child == "clean":
        run_standalone_child(False)
    elif args.child == "protocol-conflict":
        configure_standalone(False, False)

        class ConflictClient(FakeClient):
            async def start(self):
                self.session_epoch = 1
                await self.events.put(ReceiveInterrupted(None, None, "payload_mismatch", 1))
                print("CONFLICT_READY", flush=True)

        bot_module.HeadlessClient = ConflictClient
        qrz_module.main()
    elif args.child in {"library", "library-signals", "library-session"}:
        checks = {"library": run_library_child, "library-signals": run_library_signal_restore_child,
                  "library-session": run_library_session_child}
        with asyncio.Runner(loop_factory=ControlledTimerLoop) as runner:
            runner.run(checks[args.child]())
    elif args.child == "unexpected":
        run_standalone_child(False, fail_start=True)
    elif args.child == "silent":
        os.write(sys.stdout.fileno(), b"OUTPUT_READY\npartial output")
        time.sleep(30)
    elif args.child == "marker-stream":
        os.write(sys.stdout.fileno(), b"FRAG")
        time.sleep(0.02)
        os.write(sys.stdout.fileno(), b"MENTED_MARKER\n")
        os.write(sys.stdout.fileno(), b"FIRST_MARKER\nSECOND_MARKER\n")
        os.write(sys.stdout.fileno(), b"EOF_MARKER")
        os.close(sys.stdout.fileno())
    elif args.child == "wrong-code":
        print("WRONG_CODE_OUTPUT", flush=True)
        raise SystemExit(72)
    else:
        run_parent()


if __name__ == "__main__":
    main()
