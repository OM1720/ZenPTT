"""Validates, rate-limits, redacts, and persistently retains client diagnostic reports."""

# Validates client reports and keeps a bounded on-disk history with idempotent v2 retries.

import asyncio
import json
import heapq
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from .protocol import MAX_SAFE_INTEGER

SAFE_CHANNEL = re.compile(r"(?m)^channel=(?:none|ECHO|normal \(redacted\))$")
ANY_CHANNEL = re.compile(r"(?m)^channel=.+$")
REPORT_CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
REPORT_CODE_ATTEMPTS = 32
BATCH_MAX_BYTES = 16 * 1024
WEB_TRACE_RECORD_BYTES = 512
EVENT_NAMES = frozenset((
    "session_started", "user_action", "state_changed", "transmission_started",
    "transmission_finished", "playback_started", "playback_finished",
    "recovery_started", "recovery_finished", "error", "device_changed", "permission_result",
))
VALUE_CODES = frozenset((
    "connect", "disconnect", "ptt_press", "ptt_release", "microphone", "playback",
    "offline", "connecting", "connected", "reconnecting", "error", "idle",
    "requesting", "transmitting", "ending", "off", "preparing", "ready",
    "accepted", "rejected", "interrupted", "failed", "blocked", "granted", "denied",
    "phone", "headset", "bluetooth", "unknown", "network", "timeout", "queue_full",
    "handler", "encoder", "protocol", "recovery", "settings", "power",
))
NUMERIC_VALUES = frozenset((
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
WEB_TRACE_EVENTS = frozenset((
    "trace_start", "trace_end", "transport", "clock", "ptt", "policy", "producer",
    "group", "send", "ack", "terminal", "listen", "custody", "audio", "shutdown",
))
WEB_TRACE_NUMERIC = frozenset((
    "generation", "operation", "request", "burst", "first", "next", "count", "bytes",
    "ready", "timestamp", "renderFrame", "queued", "used", "limit", "final", "resolved",
    "offset", "error", "rtt", "epoch", "ordinal", "stream", "H", "N", "L0", "L", "B", "R",
    "decoded", "decoder", "code", "pingSent", "waitMs",
))
WEB_TRACE_CODES = frozenset((
    "open", "close", "start", "stop", "request", "grant", "cancel", "release",
    "ready", "enqueue", "select", "wait", "call", "return", "throw", "suppress", "expire",
    "skip", "retry", "receive", "register", "reset", "reserve", "store", "refuse",
    "transfer", "consume", "lose", "complete", "incomplete", "invalid", "timeout",
    "capacity", "clock", "control", "media", "packet", "captured", "encoding", "capture",
    "stopped", "capture_started", "capture_failed", "capture_expired", "quality",
    "transferred", "played", "lost", "playback", "error", "enabled", "disabled",
    "ping", "pong", "join", "join_echo", "resume", "resume_rejected", "snapshot",
    "channel_state", "ptt_request", "ptt_granted", "ptt_denied", "ptt_cancel", "ptt_ended",
    "uplink_ack", "uplink_skip", "burst_end", "burst_started", "burst_released", "burst_gaps",
    "burst_sealed", "listen", "listen_reset", "audio_rejected", "disconnect", "unconfirmed",
    "interrupted", "unknown_burst", "expired", "invalid_range", "payload_mismatch",
    "invalid_timestamp", "server_busy", "draining", "sealed", "partial", "end_missing",
    "canceled", "session_lost", "invalid_token", "stale_generation", "lifecycle", "freeze",
    "visibilitychange", "pagehide", "pageshow", "audio_discontinuity", "capture_clock",
    "queue_full", "open_timeout", "snapshot_timeout", "pong_timeout", "websocket_error",
    "websocket_close", "send_failed", "not_joined",
    "clock_value", "clock_backward", "clock_unstable", "clock_diverged", "late_pong",
))


class DiagnosticPosition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    seq: int = Field(ge=0, le=MAX_SAFE_INTEGER)
    offsetMs: int = Field(ge=0, le=MAX_SAFE_INTEGER)


class DiagnosticEvent(DiagnosticPosition):
    event: str
    values: dict[str, int | str | bool] = Field(default_factory=dict, max_length=16)

    @field_validator("event")
    @classmethod
    def known_event(cls, value: str) -> str:
        if value not in EVENT_NAMES and value not in CONNECTION_EVENTS:
            raise ValueError("unknown diagnostic event")
        return value

    @field_validator("values")
    @classmethod
    def safe_values(cls, values: dict, info: ValidationInfo) -> dict:
        if info.data.get("event") in CONNECTION_EVENTS:
            for key, value in values.items():
                if key in CONNECTION_CODES:
                    valid = isinstance(value, str) and value in CONNECTION_CODES[key]
                else:
                    valid = key in CONNECTION_NUMERIC and type(value) is int and 0 <= value <= MAX_SAFE_INTEGER
                if not valid:
                    raise ValueError("unknown or invalid connection diagnostic value")
            return values
        for key, value in values.items():
            if key in ("action", "state", "result", "reason", "route"):
                valid = isinstance(value, str) and value in VALUE_CODES
            elif key in NUMERIC_VALUES:
                valid = type(value) is int and 0 <= value <= MAX_SAFE_INTEGER
            elif key in ("receiving", "playbackBlocked", "available"):
                valid = type(value) is bool
            else:
                valid = False
            if not valid:
                raise ValueError("unknown or invalid diagnostic value")
        return values


class WebTraceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: int = Field(alias="schema", ge=1, le=1)
    ordinal: int = Field(ge=1, le=MAX_SAFE_INTEGER)
    event: str
    at: int = Field(ge=0, le=MAX_SAFE_INTEGER)
    values: dict[str, int | str | bool | None] = Field(max_length=16)

    @field_validator("event")
    @classmethod
    def known_event(cls, value: str) -> str:
        if value not in WEB_TRACE_EVENTS:
            raise ValueError("unknown web trace event")
        return value

    @field_validator("values")
    @classmethod
    def safe_values(cls, values: dict) -> dict:
        for key, value in values.items():
            if key in ("action", "reason", "kind"):
                valid = isinstance(value, str) and value in WEB_TRACE_CODES
            elif key == "success":
                valid = type(value) is bool
            elif key in ("final", "timestamp") and value is None:
                valid = True
            elif key in WEB_TRACE_NUMERIC:
                lower = -MAX_SAFE_INTEGER if key == "offset" else 0
                valid = type(value) is int and lower <= value <= MAX_SAFE_INTEGER
            else:
                valid = False
            if not valid:
                raise ValueError("unknown or invalid web trace value")
        return values

    @model_validator(mode="after")
    def bounded_record(self) -> "WebTraceRecord":
        if len(self.model_dump_json(by_alias=True)) + 1 > WEB_TRACE_RECORD_BYTES:
            raise ValueError("web trace record exceeds byte limit")
        return self


class WebTraceEvent(DiagnosticPosition):
    event: Literal["web_trace"]
    trace: WebTraceRecord
    rejected: int = Field(ge=0, le=MAX_SAFE_INTEGER)


class DiagnosticBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schemaVersion: Literal[2]
    sessionId: str
    batchId: str
    platform: Literal["android", "web", "headless"]
    appVersion: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9.+_-]+$")
    createdAtMs: int = Field(ge=0)
    droppedEvents: int = Field(ge=0)
    events: list[DiagnosticEvent | WebTraceEvent] = Field(min_length=1, max_length=256)

    @field_validator("sessionId", "batchId")
    @classmethod
    def random_identifier(cls, value: str) -> str:
        identifier = UUID(value)
        if identifier.version != 4 or str(identifier) != value:
            raise ValueError("expected canonical random UUID")
        return value

    @model_validator(mode="after")
    def ordered_events(self) -> "DiagnosticBatch":
        if self.platform != "web" and any(isinstance(event, WebTraceEvent) for event in self.events):
            raise ValueError("web trace requires the web platform")
        for previous, current in zip(self.events, self.events[1:]):
            if current.seq <= previous.seq or current.offsetMs < previous.offsetMs:
                raise ValueError("events must be ordered")
        return self


class DiagnosticConflict(Exception):
    pass


class DiagnosticCapacity(Exception):
    pass


class DiagnosticUploadLimiter:
    def __init__(
        self,
        limit: int,
        client_limit: int,
        window_seconds: int,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.client_limit = client_limit
        self.window_seconds = window_seconds
        self.now = now
        self.window_started = now()
        self.count = 0
        self.client_counts: dict[str, int] = {}
        self.lock = asyncio.Lock()

    async def allow(self, client_key: str) -> bool:
        async with self.lock:
            current = self.now()
            if current - self.window_started >= self.window_seconds:
                self.window_started = current
                self.count = 0
                self.client_counts.clear()
            client_count = self.client_counts.get(client_key, 0)
            if self.count >= self.limit or client_count >= self.client_limit:
                return False
            self.count += 1
            self.client_counts[client_key] = client_count + 1
            return True


def random_report_suffix() -> str:
    return "".join(secrets.choice(REPORT_CODE_ALPHABET) for _ in range(4))


class DiagnosticReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schemaVersion: int = Field(ge=1, le=1)
    createdAtMs: int = Field(ge=0)
    appVersion: str = Field(min_length=1, max_length=40)
    androidVersion: str = Field(min_length=1, max_length=80)
    networkStatus: str = Field(min_length=1, max_length=40)
    headsetStatus: str = Field(min_length=1, max_length=80)
    audioRoute: str = Field(min_length=1, max_length=40)
    details: str = Field(max_length=48_000)

    @field_validator("details")
    @classmethod
    def reject_sensitive_details(cls, value: str) -> str:
        channel_lines = ANY_CHANNEL.findall(value)
        if any(SAFE_CHANNEL.fullmatch(line) is None for line in channel_lines):
            raise ValueError("channel must be redacted")
        if "audio_payload=" in value.lower():
            raise ValueError("audio payloads are not accepted")
        return value


class DiagnosticReceipt(BaseModel):
    report_id: str


class DiagnosticStore:
    def __init__(
        self,
        directory: Path,
        max_storage_bytes: int,
        now: Callable[[], float] = time.time,
        suffix: Callable[[], str] = random_report_suffix,
    ) -> None:
        self.directory = directory
        self.max_storage_bytes = max_storage_bytes
        self.now = now
        self.suffix = suffix
        self.lock = threading.Lock()
        self._files: list[tuple[float, str, int]] = []
        self._size = 0
        self._initialized = False

    def initialize(self) -> None:
        with self.lock:
            self._initialize()

    def _initialize(self) -> None:
        if self._initialized:
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        self._files.clear()
        self._size = 0
        # Interrupted writes are never acknowledged reports. This process is the
        # sole owner of the diagnostics directory (the server runs one worker).
        for path in self.directory.glob("*.tmp"):
            path.unlink()
        for path in self.directory.glob("*.json"):
            stat = path.stat()
            heapq.heappush(self._files, (stat.st_mtime, path.name, stat.st_size))
            self._size += stat.st_size
        self._make_room(0)
        self._initialized = True

    def save(self, report: DiagnosticReport | DiagnosticBatch) -> str:
        with self.lock:
            self._initialize()
            now = self.now()
            contents = report.model_dump(by_alias=True)
            if isinstance(report, DiagnosticBatch):
                report_id = report.batchId
                target = self.directory / f"{report_id}.json"
                if target.exists():
                    try:
                        existing = json.loads(target.read_bytes())["report"]
                    except (ValueError, KeyError, TypeError) as error:
                        raise OSError("Invalid stored diagnostic report") from error
                    if existing != contents:
                        raise DiagnosticConflict()
                    return report_id
            else:
                report_id = self._unique_code(now)
                target = self.directory / f"{report_id}.json"
            payload = json.dumps({
                "report_id": report_id,
                "received_at_ms": int(now * 1000),
                "report": contents,
            }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._make_room(len(payload))
            temporary = target.with_suffix(".tmp")
            try:
                with temporary.open("xb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.utime(temporary, (now, now))
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
            heapq.heappush(self._files, (now, target.name, len(payload)))
            self._size += len(payload)
            return report_id

    def _unique_code(self, now: float) -> str:
        date = datetime.fromtimestamp(now, timezone.utc).strftime("%y%m%d")
        for _ in range(REPORT_CODE_ATTEMPTS):
            report_id = f"{date}-{self.suffix()}"
            target = self.directory / f"{report_id}.json"
            if target.exists():
                continue
            return report_id
        raise OSError("Unable to allocate diagnostic report code")

    def _make_room(self, size: int) -> None:
        if size > self.max_storage_bytes:
            raise DiagnosticCapacity()
        while self._size + size > self.max_storage_bytes:
            _, name, removed_size = self._files[0]
            (self.directory / name).unlink(missing_ok=True)
            heapq.heappop(self._files)
            self._size -= removed_size
