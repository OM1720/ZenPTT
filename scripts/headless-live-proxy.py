"""Protocol-triggered one-shot WebSocket fault proxy for headless integration tests."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import signal
import ssl
import struct
import time
import uuid

from websockets.asyncio.client import connect
from websockets.asyncio.server import ServerConnection, serve

LISTEN_PORT = 8080
UPSTREAM_URL = "wss://headless.test/ws"
SUBPROTOCOL = "zenptt.v5"
HEADER = struct.Struct("!BB16sIH")
FAULT = os.environ.get("ZENPTT_TEST_FAULT", "uplink:20")
capture = None
capture_failed = False


def record_proxy(peer, direction, message):
    global capture_failed
    if capture is not None:
        try:
            capture.record(peer, direction, message)
        except Exception:
            capture_failed = True
            raise


def media_range(message: bytes, direction: int) -> range | None:
    if len(message) < HEADER.size:
        return None
    version, actual_direction, _, first, count = HEADER.unpack_from(message)
    if version != 5 or actual_direction != direction:
        return None
    return range(first, first + count)


class Fault:
    def __init__(self, spec: str, membership_fault: str) -> None:
        if membership_fault not in {"leave", "expiry"}:
            raise ValueError("Unknown membership fault")
        self.timed_expiry = membership_fault == "expiry"
        name, _, value = spec.partition(":")
        self.name = name
        self.sequence = int(value) if value else None
        self.triggered = False
        self.block_until = 0.0
        self.resume_window_ms: int | None = None
        self.terminal_burst_id: str | None = None
        self.echo_bot_selected = False
        self.echo_resume_token: str | None = None
        self.lock = asyncio.Lock()

    async def matches(self, direction: str, message: str | bytes) -> bool:
        async with self.lock:
            if self.triggered:
                return False
            matched = False
            if isinstance(message, str):
                control = json.loads(message)
                kind = control.get("type")
                if direction == "down" and kind == "snapshot":
                    self.resume_window_ms = control["audio_policy"]["resume_window_ms"]
                if (
                    self.name == "terminal"
                    and direction == "up"
                    and kind == "burst_end"
                ):
                    self.terminal_burst_id = control.get("burst_id")
                    print(
                        f"fault_proxy_upstream_end_forwarded scenario={FAULT}",
                        flush=True,
                    )
                matched = (
                    self.name == "before_grant"
                    and direction == "down"
                    and kind == "ptt_granted"
                ) or (
                    self.name == "burst_end"
                    and direction == "up"
                    and kind == "burst_end"
                ) or (
                    self.name == "terminal"
                    and direction == "down"
                    and kind == "ptt_ended"
                    and control.get("state") == "sealed"
                    and control.get("burst_id") == self.terminal_burst_id
                )
            elif self.name in {"uplink", "downlink"} and self.sequence is not None:
                expected_direction = 1 if self.name == "uplink" else 2
                expected_flow = "up" if expected_direction == 1 else "down"
                if direction == expected_flow:
                    sequences = media_range(message, expected_direction)
                    matched = sequences is not None and self.sequence in sequences
            if matched:
                self.triggered = True
                if self.name == "downlink" and self.timed_expiry:
                    if self.resume_window_ms is None:
                        raise ValueError("Downlink fault requires the original session policy")
                    self.block_until = time.monotonic() + (self.resume_window_ms + 1) / 1000
                print(f"fault_proxy_triggered scenario={FAULT}", flush=True)
            return matched

    def blocks_reconnect(self) -> bool:
        return self.timed_expiry and self.name == "downlink" and time.monotonic() < self.block_until

    async def select_echo_bot(self, message: str | bytes) -> bool:
        if self.name != "echo_bot" or not isinstance(message, str):
            return False
        control = json.loads(message)
        async with self.lock:
            if control.get("type") == "join_echo_bot" and not self.echo_bot_selected:
                self.echo_bot_selected = True
                return True
            return False

    async def blocks_echo_resume(self, message: str | bytes) -> bool:
        if not self.timed_expiry or self.name != "echo_bot" or not isinstance(message, str):
            return False
        control = json.loads(message)
        async with self.lock:
            return bool(
                control.get("type") == "resume"
                and control.get("resume_token") == self.echo_resume_token
                and time.monotonic() < self.block_until
            )

    async def capture_echo_snapshot(self, message: str | bytes) -> bool:
        if self.name != "echo_bot" or not isinstance(message, str):
            return False
        control = json.loads(message)
        async with self.lock:
            if control.get("type") != "snapshot" or self.echo_resume_token is not None:
                return False
            self.echo_resume_token = control.get("resume_token")
            if self.timed_expiry:
                self.block_until = time.monotonic() + (control["audio_policy"]["resume_window_ms"] + 1) / 1000
            self.triggered = True
            print(f"fault_proxy_triggered scenario={FAULT}", flush=True)
            return True


fault = Fault(FAULT, os.environ.get("ZENPTT_TEST_MEMBERSHIP_FAULT", "leave"))


def abort(connection) -> None:
    transport = getattr(connection, "transport", None)
    if transport is not None:
        transport.abort()


async def handler(client: ServerConnection) -> None:
    peer = capture.peer() if capture is not None else None
    async with connect(UPSTREAM_URL, subprotocols=[SUBPROTOCOL], max_size=4096,
                       compression=None, ping_interval=None) as upstream:
        if upstream.subprotocol != SUBPROTOCOL or upstream.protocol.extensions:
            raise ValueError('Proxy requires zenptt.v5 without extensions')
        secure = upstream.transport.get_extra_info('ssl_object')
        if secure is None or secure.context.verify_mode != ssl.CERT_REQUIRED or not secure.context.check_hostname:
            raise ValueError('Proxy requires verified WSS and hostname')
        if fault.blocks_reconnect():
            abort(client)
            abort(upstream)
            return
        target_echo_bot = False

        async def break_transport() -> None:
            if not fault.timed_expiry and fault.name in {"downlink", "echo_bot"}:
                # Remove this membership at the real server before the client's reconnect.
                await upstream.send('{"type":"disconnect"}')
                await upstream.wait_closed()
                if upstream.close_code != 1000:
                    raise RuntimeError(f"Unexpected disconnect close code: {upstream.close_code}")
                print(f"fault_proxy_membership_left scenario={FAULT}", flush=True)
            abort(client)
            abort(upstream)

        async def forward(source, target, direction: str) -> None:
            nonlocal target_echo_bot
            async for message in source:
                if capture is not None:
                    record_proxy(peer, 'receive-' + direction, message)
                if direction == "up":
                    target_echo_bot = target_echo_bot or await fault.select_echo_bot(message)
                    if await fault.blocks_echo_resume(message):
                        abort(client)
                        abort(upstream)
                        return
                if direction == "down" and target_echo_bot:
                    await target.send(message)
                    if capture is not None:
                        record_proxy(peer, 'forward-' + direction, message)
                    if await fault.capture_echo_snapshot(message):
                        await break_transport()
                        return
                    continue
                if await fault.matches(direction, message):
                    await break_transport()
                    return
                await target.send(message)
                if capture is not None:
                    record_proxy(peer, 'forward-' + direction, message)

        tasks = {
            asyncio.create_task(forward(client, upstream, "up")),
            asyncio.create_task(forward(upstream, client, "down")),
        }
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*done, *pending, return_exceptions=True)


async def main() -> None:
    global capture
    directory = os.environ.get('ZENPTT_DEBUG_WIRE_DIRECTORY')
    if directory:
        from test import WireCapture
        path = Path(directory) / ('proxy-' + uuid.uuid4().hex)
        path.mkdir()
        identity = dict(json.loads(os.environ['ZENPTT_V5_NATIVE_IDENTITY']), kind='proxy',
                        case=os.environ['ZENPTT_V5_CAPTURE_CASE'], media_protocol='zenptt.v5')
        (path / 'identity.json').write_text(json.dumps(identity))
        capture = WireCapture(path / 'wire.jsonl', identity)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    handlers = []
    complete = False
    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, stop.set)
            handlers.append(signum)
        async with serve(handler, '0.0.0.0', LISTEN_PORT, subprotocols=[SUBPROTOCOL],
                         max_size=4096, close_timeout=5, compression=None, ping_interval=None):
            await stop.wait()
        complete = True
    finally:
        for signum in handlers:
            loop.remove_signal_handler(signum)
        if capture is not None:
            capture.close(complete and not capture_failed)


if __name__ == "__main__":
    asyncio.run(main())
