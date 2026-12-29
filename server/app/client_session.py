"""Owns one WebSocket transport, ordered byte-bounded output, and traffic limits."""

# Serializes per-transport writes, coalesces cumulative ACKs, and accounts for queued/in-flight bytes.
# Applies traffic limits and backpressure without owning logical membership or floor arbitration.

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
import json
import logging
import time
from typing import Any
import uuid

from fastapi import WebSocket, WebSocketDisconnect

from .domain import Channel, ClockSample, LogicalMember
from .elapsed import elapsed_ms
from .ordered_output import PendingControl, PendingMedia
from .protocol import SERVER_FIELDS, encode_control
from .media_timing import ServerMediaTimingDiagnostics
from .security_constants import (
    MAX_AUDIO_MESSAGES_PER_SECOND,
    MAX_CONTROL_MESSAGES_PER_SECOND,
)

logger = logging.getLogger("zenptt.server")

OutboundMessage = tuple[dict[str, Any] | PendingControl | PendingMedia, int]
MAX_LISTENER_OUTBOUND_BYTES = 16 * 1024
OUTBOUND_SEND_TIMEOUT_SECONDS = 10


@dataclass
class MessageRateLimiter:
    control_limit: int = MAX_CONTROL_MESSAGES_PER_SECOND
    audio_message_limit: int = MAX_AUDIO_MESSAGES_PER_SECOND
    now: Callable[[], float] = time.monotonic
    window_started: float = field(init=False)
    control_count: int = 0
    audio_message_count: int = 0

    def __post_init__(self) -> None:
        self.window_started = self.now()

    def allow_control(self) -> bool:
        return self._allow("control")

    def allow_audio(self) -> bool:
        return self._allow("audio_message")

    def _allow(self, kind: str) -> bool:
        self._reset_window()
        attribute = f"{kind}_count"
        value = getattr(self, attribute) + 1
        setattr(self, attribute, value)
        return value <= getattr(self, f"{kind}_limit")

    def _reset_window(self) -> None:
        current = self.now()
        if current - self.window_started >= 1:
            self.window_started = current
            self.control_count = 0
            self.audio_message_count = 0


@dataclass
class PingObservation:
    ping_id: int
    client_send_ms: int
    received_ms: int
    pong_send_ms: int | None = None
    pong_send_completed: bool = False


@dataclass
class ClientSession:
    websocket: WebSocket
    max_outbound_bytes: int = MAX_LISTENER_OUTBOUND_BYTES
    client_key: str = "unknown"
    rate_limiter: MessageRateLimiter = field(default_factory=MessageRateLimiter)
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    now_ms: Callable[[], int] = field(default=elapsed_ms)
    channel: Channel | None = None
    member: LogicalMember | None = None
    resume_token: str | None = None
    generation: int = 1
    join_attempt_failed: bool = False
    clock_pongs: deque[ClockSample] = field(default_factory=lambda: deque(maxlen=2))
    last_ping: PingObservation | None = None
    last_channel_state: dict | None = None
    outbound_task: asyncio.Task[None] | None = None
    audio_frames_received: int = 0
    closing: bool = False
    intentional_close: bool = False
    authoritative: bool = True

    listen_burst_index: int | None = None
    listen_next_sequence: int = 0
    listen_registration: tuple[int, int] | None = None
    subscription_revision: int = 0
    dispatched_cursor: tuple[int, int] | None = None
    ordered_inflight: PendingControl | PendingMedia | None = None
    resume_window_ms: int | None = None
    announced_bursts: set[str] = field(default_factory=set)
    released_bursts: set[str] = field(default_factory=set)

    outbound_queue: deque[OutboundMessage] = field(init=False, default_factory=deque)
    pending_uplink_acks: dict[str, tuple[int, int, int | None]] = field(init=False, default_factory=dict)
    queued_bytes: int = 0
    uplink_acks_offered: int = 0
    uplink_acks_queued: int = 0
    uplink_acks_sent: int = 0
    terminal_queued_at_ms: dict[str, deque[int]] = field(init=False, default_factory=dict)
    backpressure_started_ms: int | None = None
    backpressure_offers: int = 0
    backpressure_peak_bytes: int = 0
    outbound_ready: asyncio.Event = field(init=False, default_factory=asyncio.Event)
    close_task: asyncio.Task[None] | None = None
    outbound_capacity_callback: Callable[[], None] | None = None
    downlink_task: asyncio.Task[None] | None = None
    media_timing: ServerMediaTimingDiagnostics = field(init=False)

    def __post_init__(self) -> None:
        self.media_timing = ServerMediaTimingDiagnostics(self.session_id)

    def bind_member(self, channel: Channel, member: LogicalMember, token: str,
                    generation: int) -> None:
        self.channel = channel
        self.member = member
        self.resume_token = token
        self.generation = generation
        member.pongs.extend(self.clock_pongs)

    def offer_json(self, message: dict[str, Any]) -> bool:
        raw = (encode_control(message) if message.get("type") in SERVER_FIELDS
               else json.dumps(message, separators=(",", ":")))
        encoded_size = len(raw.encode("utf-8"))
        return self._offer(message, encoded_size)

    def queue_uplink_ack(self, burst_id: str, next_sequence: int,
                         lease_expires_at_ms: int | None = None) -> bool:
        if self.closing or not self.authoritative:
            return False
        self.uplink_acks_offered += 1
        previous = self.pending_uplink_acks.get(burst_id)
        if previous is not None:
            next_sequence = max(next_sequence, previous[0])
        message = {"type": "uplink_ack", "burst_id": burst_id,
                   "next_sequence": next_sequence, "lease_expires_at_ms": lease_expires_at_ms}
        size = len(json.dumps(message, separators=(",", ":")).encode("utf-8"))
        previous_size = previous[1] if previous is not None else 0
        if self.queued_bytes + size - previous_size > self.max_outbound_bytes:
            logger.warning("outbound_backlog_limit session=%s queued_bytes=%d offered_bytes=%d",
                           self.session_id, self.queued_bytes, size)
            self._schedule_close(1008)
            return False
        self.pending_uplink_acks[burst_id] = (next_sequence, size, lease_expires_at_ms)
        self.queued_bytes += size - previous_size
        return True

    def flush_uplink_acks(self, burst_id: str | None = None) -> None:
        burst_ids = list(self.pending_uplink_acks) if burst_id is None else [burst_id]
        for current in burst_ids:
            pending = self.pending_uplink_acks.pop(current, None)
            if pending is None:
                continue
            next_sequence, size, lease_expires_at_ms = pending
            self.queued_bytes -= size
            if self.closing or not self.authoritative:
                continue
            if self.offer_json({"type": "uplink_ack", "burst_id": current,
                                "next_sequence": next_sequence, "lease_expires_at_ms": lease_expires_at_ms}):
                self.uplink_acks_queued += 1

    def offer_resumable_json(self, message: dict[str, Any]) -> bool:
        encoded_size = len(json.dumps(message, separators=(",", ":")).encode("utf-8"))
        return self._offer(message, encoded_size, close_on_limit=False)

    def replace_subscription(self) -> None:
        self.subscription_revision += 1
        # In-flight structured work rechecks the revision after every await.
        retained = deque()
        for message, size in self.outbound_queue:
            if isinstance(message, dict):
                retained.append((message, size))
            else:
                self.queued_bytes -= size
        self.outbound_queue = retained
        self.announced_bursts.clear()
        self.dispatched_cursor = None

    def offer_ordered(self, item: PendingControl | PendingMedia) -> bool:
        return self._offer(item, item.reserved_bytes, close_on_limit=False)

    async def send_ordered(self, item: PendingControl | PendingMedia) -> None:
        def current() -> bool:
            return (self.authoritative and not self.closing
                    and item.subscription_revision == self.subscription_revision
                    and self.member is not None
                    and self.member.transport_id == self.session_id
                    and self.member.generation == self.generation
                    and self.resume_window_ms is not None
                    and self.now_ms() <= self.member.last_valid_inbound_ms
                    + self.resume_window_ms)

        self.ordered_inflight = item
        try:
            offset = 0
            while current():
                invoked_at_ms = self.now_ms()
                if isinstance(item, PendingMedia):
                    if self.channel is None or self.channel.incarnation_id != item.incarnation_id:
                        self._schedule_close(1001)
                        return
                    message, end, expired = item.next_message(invoked_at_ms, offset)
                else:
                    message = item.raw
                invoked_queue_bytes = self.queued_bytes
                # Neither application waits nor synchronous logging may separate
                # freshness reconciliation from the public invocation.
                try:
                    if isinstance(message, bytes):
                        await self.websocket.send_bytes(message)
                    else:
                        await self.websocket.send_text(message)
                finally:
                    completed_at_ms = self.now_ms()
                    if isinstance(item, PendingMedia):
                        self.media_timing.downlink_public_send(
                            item, offset, end, expired, "invoked", invoked_at_ms, invoked_queue_bytes)
                if not current():
                    return
                if isinstance(item, PendingMedia):
                    self.dispatched_cursor = (item.burst_index, item.frames[end - 1].sequence + 1)
                    self.media_timing.downlink_public_send(
                        item, offset, end, expired, "completed", completed_at_ms, self.queued_bytes)
                    offset = end
                    if offset == len(item.frames):
                        return
                else:
                    if item.cursor is not None:
                        self.dispatched_cursor = item.cursor
                    return
        except BaseException:
            # Completion may be uncertain; subsequent work belongs on a new transport.
            self._schedule_close(1001)
            raise
        finally:
            self.ordered_inflight = None

    def _offer(
        self,
        message: dict[str, Any] | PendingControl | PendingMedia,
        size: int,
        *,
        close_on_limit: bool = True,
    ) -> bool:
        if self.closing:
            return False
        if size > self.max_outbound_bytes and not close_on_limit:
            self._schedule_close(1001)
            return False
        if size > self.max_outbound_bytes or self.queued_bytes + size > self.max_outbound_bytes:
            if close_on_limit:
                logger.warning(
                    "outbound_backlog_limit session=%s queued_bytes=%d offered_bytes=%d",
                    self.session_id,
                    self.queued_bytes,
                    size,
                )
                self._schedule_close(1008)
            else:
                if self.backpressure_started_ms is None:
                    self.backpressure_started_ms = self.now_ms()
                self.backpressure_offers += 1
                self.backpressure_peak_bytes = max(self.backpressure_peak_bytes, self.queued_bytes)
            return False
        if not close_on_limit:
            self._finish_backpressure(recovered=True)
        self.outbound_queue.append((message, size))
        self.queued_bytes += size
        self.outbound_ready.set()
        return True

    def _finish_backpressure(self, *, recovered: bool) -> None:
        started = self.backpressure_started_ms
        if started is None:
            return
        logger.info(
            "outbound_backpressure session=%s duration_ms=%d blocked_offers=%d "
            "peak_queued_bytes=%d recovered=%s",
            self.session_id,
            max(0, self.now_ms() - started),
            self.backpressure_offers,
            self.backpressure_peak_bytes,
            str(recovered).lower(),
        )
        self.backpressure_started_ms = None
        self.backpressure_offers = 0
        self.backpressure_peak_bytes = 0

    def start_outbound(self) -> None:
        self.outbound_task = asyncio.create_task(self.run_outbound())

    async def close(self, code: int) -> None:
        self.closing = True
        with suppress(Exception):
            await self.websocket.close(code=code)

    async def stop_outbound(self) -> None:
        self._finish_backpressure(recovered=False)
        self.outbound_capacity_callback = None
        downlink_task = self.downlink_task
        self.downlink_task = None
        if downlink_task is not None and downlink_task is not asyncio.current_task():
            downlink_task.cancel()
            with suppress(asyncio.CancelledError):
                await downlink_task
        task = self.outbound_task
        self.outbound_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self.outbound_queue.clear()
        self.pending_uplink_acks.clear()
        self.terminal_queued_at_ms.clear()
        self.queued_bytes = 0
        self.outbound_ready.clear()
        if self.close_task is not None and self.close_task is not asyncio.current_task():
            self.close_task.cancel()
        self.close_task = None

    async def run_outbound(self) -> None:
        try:
            while True:
                await self.outbound_ready.wait()
                while self.outbound_queue:
                    if not self.authoritative or self.closing:
                        return
                    message, size = self.outbound_queue.popleft()
                    send = (self.send_control(message) if isinstance(message, dict)
                            else self.send_ordered(message))
                    send_started_at_ms = self.now_ms()
                    send_task = asyncio.create_task(send)
                    try:
                        done, _ = await asyncio.wait(
                            {send_task}, timeout=OUTBOUND_SEND_TIMEOUT_SECONDS,
                        )
                        if not done:
                            raise TimeoutError
                        await send_task
                    finally:
                        if not send_task.done():
                            send_task.cancel()
                            with suppress(asyncio.CancelledError, Exception):
                                await send_task
                        self.queued_bytes -= size
                    if isinstance(message, dict):
                        if message.get("type") == "uplink_ack":
                            self.uplink_acks_sent += 1
                        elif message.get("type") == "ptt_ended":
                            queued_times = self.terminal_queued_at_ms.get(message["burst_id"])
                            queued_at_ms = (queued_times.popleft() if queued_times
                                            else send_started_at_ms)
                            if queued_times is not None and not queued_times:
                                self.terminal_queued_at_ms.pop(message["burst_id"], None)
                            logger.info(
                                "sender_terminal_sent session=%s burst=%s state=%s "
                                "queue_wait_ms=%d ack_offered=%d ack_sent=%d queued_bytes=%d",
                                self.session_id, message["burst_id"], message["state"],
                                max(0, send_started_at_ms - queued_at_ms),
                                self.uplink_acks_offered, self.uplink_acks_sent,
                                self.queued_bytes,
                            )
                    callback = self.outbound_capacity_callback
                    if callback is not None:
                        callback()
                self.outbound_ready.clear()
                if self.outbound_queue:
                    self.outbound_ready.set()
        except asyncio.CancelledError:
            self._schedule_close(1001)
            raise
        except WebSocketDisconnect:
            logger.info("outbound_disconnected session=%s", self.session_id)
            self._schedule_close(1001)
        except TimeoutError:
            logger.warning("outbound_send_timeout session=%s", self.session_id)
            self._schedule_close(1001)
        except Exception:
            if self.closing:
                logger.info("outbound_closed session=%s", self.session_id)
            else:
                logger.exception("outbound_error session=%s", self.session_id)
                self._schedule_close(1001)

    async def send_control(self, message: dict[str, Any]) -> None:
        if self.closing or not self.authoritative or (
            self.member is not None and (
                self.member.transport_id != self.session_id
                or self.member.generation != self.generation
            )
        ):
            return
        matching_ping = None
        if message.get("type") == "pong":
            # S3 belongs to this send, not to the earlier queue insertion.
            # Records are replaced synchronously before yielding to the socket.
            message["server_send_ms"] = self.now_ms()
            ping = self.last_ping
            if ping is not None and (ping.ping_id, ping.client_send_ms, ping.received_ms) == (
                message["id"], message["client_send_ms"], message["server_receive_ms"],
            ):
                matching_ping = ping
                ping.pong_send_ms = message["server_send_ms"]
            records = [self.clock_pongs]
            if (self.member is not None and self.member.transport_id == self.session_id
                    and self.member.generation == self.generation):
                records.append(self.member.pongs)
            for samples in records:
                for index, sample in enumerate(samples):
                    if sample.ping_id == message["id"] and sample.transport_id == self.session_id:
                        samples[index] = replace(sample, s3=message["server_send_ms"])
        await self.websocket.send_json(message)
        if matching_ping is not None:
            matching_ping.pong_send_completed = True

    def _schedule_close(self, code: int) -> None:
        if self.close_task is not None or self.closing:
            return
        self.closing = True
        self.close_task = asyncio.create_task(self.close(code))
