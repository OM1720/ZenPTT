"""Opt-in bounded diagnostics, independent of the media transport and its locks."""

# Uploads v2 batches while voice is idle and verifies each HTTP receipt.

from __future__ import annotations

import asyncio
from collections import deque
from email.utils import parsedate_to_datetime
import json
import random
import re
import time
from urllib.parse import urlsplit, urlunsplit
import uuid

BUFFER_BYTES = 256 * 1024
BATCH_BYTES = 16 * 1024
IDLE_SECONDS = 3.0
EVENTS = frozenset((
    "session_started", "user_action", "state_changed", "transmission_started",
    "transmission_finished", "playback_started", "playback_finished", "recovery_started",
    "recovery_finished", "error", "device_changed", "permission_result",
))
CODES = frozenset((
    "connect", "disconnect", "ptt_press", "ptt_release", "microphone", "playback", "offline",
    "connecting", "connected", "reconnecting", "error", "idle", "requesting", "transmitting",
    "ending", "off", "preparing", "ready", "accepted", "rejected", "interrupted", "failed",
    "blocked", "granted", "denied", "phone", "headset", "bluetooth", "unknown", "network",
    "timeout", "queue_full", "handler", "encoder", "protocol", "recovery", "settings", "power",
))
NUMERIC = frozenset((
    "stream", "count", "rttMs", "grantMs", "lostFrames", "queueFrames", "queueBytes",
    "durationMs", "frames", "retries", "participants", "retainedPackets",
))
CONNECTION_EVENTS = frozenset(("transport", "send", "clock"))
CONNECTION_CODES = {
    "action": frozenset(("retry", "close", "throw", "refuse", "receive", "complete", "select", "invalid")),
    "kind": frozenset(("resume", "resume_rejected", "join", "join_echo", "join_echo_bot", "late_pong",
                       "pong", "clock_value", "clock_backward")),
    "reason": frozenset(("pong_timeout", "websocket_error", "websocket_close", "open_timeout",
                         "snapshot_timeout", "send_failed", "queue_full", "clock", "protocol",
                         "invalid_snapshot", "invalid_token", "expired", "stale_generation", "not_joined")),
}
CONNECTION_NUMERIC = frozenset(("generation", "operation", "pingSent", "waitMs", "timestamp", "rtt", "code", "stream"))


def _json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class Diagnostics:
    def __init__(self, server_url: str, version: str = "0.1.1", *, now=time.monotonic,
                 wall=time.time, jitter=random.random, post=None) -> None:
        address = urlsplit(server_url)
        if address.username or address.password or address.scheme not in {"ws", "wss"}:
            raise ValueError("Invalid diagnostics server URL")
        self.url = urlunsplit(("https" if address.scheme == "wss" else "http",
                              address.netloc, "/diagnostics", "", ""))
        self.version = version if re.fullmatch(r"[A-Za-z0-9.+_-]{1,40}", version) else "unknown"
        self.now, self.wall, self.jitter = now, wall, jitter
        self.post = post or self._post
        self.enabled = False
        self._queue: deque[tuple[int, bytes]] = deque()
        self._priority: deque[tuple[int, bytes]] = deque()
        self._queue_bytes = 0
        self._packet: tuple[str, bytes] | None = None
        self._active_packet: tuple[str, bytes] | None = None
        self._generation = 0
        self._busy: set[object] = set()
        self._task: asyncio.Task | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._session = ""
        self._origin = self._created_at = self._seq = self._dropped = 0
        self._offset = 0
        self._idle_since = self._retry_at = self._failures = 0
        self._suspended = False
        self._last_error: tuple | None = None
        self._next_stream = 0

    @property
    def pending(self) -> bool:
        return bool(self._packet or self._queue or self._priority)

    @property
    def size_bytes(self) -> int:
        return (self._queue_bytes + (len(self._packet[1]) if self._packet else 0)
                + (len(self._active_packet[1])
                   if self._active_packet is not None and self._active_packet is not self._packet else 0))

    def stream(self) -> int:
        self._next_stream += 1
        return self._next_stream

    def set_enabled(self, enabled: bool) -> None:
        if enabled == self.enabled:
            return
        self._generation += 1
        self._cancel()
        self._queue.clear()
        self._priority.clear()
        self._queue_bytes = 0
        self._packet = None
        self.enabled = enabled
        self._suspended = False
        self._retry_at = self._failures = self._seq = self._dropped = self._offset = 0
        self._last_error = None
        if enabled:
            self._session = str(uuid.uuid4())
            self._origin = self._idle_since = self.now()
            self._created_at = int(self.wall() * 1000)
            self.record("session_started")

    def voice_busy(self, source: object, busy: bool) -> None:
        previously_busy = bool(self._busy)
        if busy:
            if source in self._busy:
                return
            self._busy.add(source)
            self._cancel()
        else:
            self._busy.discard(source)
            if previously_busy and not self._busy:
                self._idle_since = self.now()
                self._schedule()

    def record(self, event: str, **values) -> None:
        priority = event in CONNECTION_EVENTS
        if not self.enabled or (not priority and event not in EVENTS) or len(values) > 16:
            return
        for key, value in values.items():
            if priority:
                if key in CONNECTION_CODES:
                    valid = isinstance(value, str) and value in CONNECTION_CODES[key]
                else:
                    valid = key in CONNECTION_NUMERIC and type(value) is int and 0 <= value <= 9_007_199_254_740_991
            elif key in {"action", "state", "result", "reason", "route"}:
                valid = isinstance(value, str) and value in CODES
            elif key in NUMERIC:
                valid = type(value) is int and 0 <= value <= 9_007_199_254_740_991
            else:
                valid = key in {"receiving", "playbackBlocked", "available"} and type(value) is bool
            if not valid:
                return
        offset = max(self._offset, int((self.now() - self._origin) * 1000))
        if event == "error":
            key = tuple(sorted(values.items()))
            if self._last_error and key == self._last_error[0] and offset - self._last_error[1] < 1000:
                self._dropped += 1
                return
            self._last_error = key, offset
        encoded = _json({"seq": self._seq, "offsetMs": offset, "event": event, "values": values})
        (self._priority if priority else self._queue).append((self._seq, encoded))
        self._offset = offset
        self._seq += 1
        self._queue_bytes += len(encoded)
        self._trim()
        self._schedule()

    def snapshot(self) -> dict:
        return {"enabled": self.enabled, "pending": self.pending, "droppedEvents": self._dropped,
                "sessionId": self._session if self.enabled else None,
                "createdAtMs": self._created_at if self.enabled else None,
                "inFlight": json.loads(self._packet[1]) if self._packet else None,
                "events": [json.loads(entry) for _, entry in sorted((*self._queue, *self._priority))]}

    def _trim(self) -> None:
        while self.size_bytes > BUFFER_BYTES and (self._queue or self._priority):
            _, entry = (self._queue or self._priority).popleft()
            self._queue_bytes -= len(entry)
            self._dropped += 1

    def _prepare(self) -> tuple[str, bytes] | None:
        if self._packet:
            return self._packet
        if not self._queue and not self._priority:
            return None
        batch_id = str(uuid.uuid4())
        header = _json({"schemaVersion": 2, "sessionId": self._session, "batchId": batch_id,
                        "platform": "headless", "appVersion": self.version,
                        "createdAtMs": self._created_at, "droppedEvents": self._dropped})[:-1]
        header += b',"events":['
        size = len(header) + 2
        selected = []
        for queue in (self._priority, self._queue):
            while queue and len(selected) < 256:
                extra = len(queue[0][1]) + bool(selected)
                if size + extra > BATCH_BYTES:
                    break
                entry = queue.popleft()
                self._queue_bytes -= len(entry[1])
                selected.append(entry)
                size += extra
        self._packet = batch_id, header + b",".join(body for _, body in sorted(selected)) + b"]}"
        self._trim()
        return self._packet

    def _cancel(self) -> None:
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self._task and not self._task.done():
            self._task.cancel()

    def _schedule(self) -> None:
        if self._timer:
            self._timer.cancel()
        if (not self.enabled or self._busy or self._suspended or not self.pending
                or self._task is not None):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = max(0, self._idle_since + IDLE_SECONDS - self.now(), self._retry_at - self.now())
        self._timer = loop.call_later(delay, self._start_upload)

    def _start_upload(self) -> None:
        self._timer = None
        if not self._task:
            self._task = asyncio.create_task(self._upload())
            self._task.add_done_callback(self._completed)

    def _completed(self, task: asyncio.Task) -> None:
        # Even cancellation before the coroutine's first instruction must release ownership.
        if not task.cancelled():
            task.exception()
        self._task = None
        self._schedule()

    async def _upload(self) -> None:
        if (not self.enabled or self._busy or self._suspended
                or self.now() < max(self._idle_since + IDLE_SECONDS, self._retry_at)):
            return
        packet = self._prepare()
        if packet is None:
            return
        generation = self._generation
        self._active_packet = packet
        try:
            status, receipt, retry_after = await asyncio.wait_for(self.post(packet[1]), 10)
            if generation != self._generation or self._busy:
                return
            if 200 <= status < 300:
                if receipt == packet[0]:
                    self._packet = None
                    self._failures = self._retry_at = 0
                else:
                    self._suspended = True
            elif status == 429 or status >= 500:
                self._retry(self._retry_seconds(retry_after))
            else:
                self._suspended = True
        except asyncio.CancelledError:
            raise
        except Exception:
            if generation == self._generation:
                self._retry(0)
        finally:
            if self._active_packet is packet:
                self._active_packet = None

    def _retry_seconds(self, value: str | None) -> float:
        if not value:
            return 0
        try:
            return max(0, int(value))
        except ValueError:
            try:
                return max(0, parsedate_to_datetime(value).timestamp() - self.wall())
            except (ValueError, TypeError, OverflowError):
                return 0

    def _retry(self, minimum: float) -> None:
        self._retry_at = self.now() + max(minimum, min(60, 2 ** min(self._failures, 6)) + self.jitter() / 4)
        self._failures += 1

    async def _post(self, body: bytes) -> tuple[int, str | None, str | None]:
        import httpx

        # A separate connection pool avoids coupling diagnostics to media resources.
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            async with client.stream("POST", self.url, content=body,
                                     headers={"Content-Type": "application/json"}) as response:
                receipt = None
                if response.is_success:
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > 1024:
                            return response.status_code, None, None
                        data.extend(chunk)
                    try:
                        payload = json.loads(data)
                    except (ValueError, UnicodeError, RecursionError):
                        return response.status_code, None, None
                    receipt = payload.get("report_id") if isinstance(payload, dict) else None
                return response.status_code, receipt, response.headers.get("Retry-After")
