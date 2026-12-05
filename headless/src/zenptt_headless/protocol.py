"""Strict v5 control validation and timestamped binary envelopes."""

# Defines the headless client's v5 wire types, media limits, and direction-specific JSON validation.


from __future__ import annotations

import json
import re
import struct
import uuid
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any

PROTOCOL_VERSION = 5
WEBSOCKET_SUBPROTOCOL = "zenptt.v5"
ECHO_CHANNEL = "ECHO"
UPLINK_MEDIA_TYPE = 1
DOWNLINK_MEDIA_TYPE = 2
MEDIA_HEADER = struct.Struct("!BB16sIH")
FRAME_HEADER = struct.Struct("!QH")
MAX_MESSAGE_BYTES = 4096
MAX_OPUS_PACKET_BYTES = 1275
MAX_FRAMES_PER_MESSAGE = 50
AUDIO_FRAME_DURATION_MS = 20
DEFAULT_AUDIO_LIFETIME_MS = 5_000
DEFAULT_GROUP_FRAMES = 3
DEFAULT_LEASE_AND_RESUME_MS = 3_000
DEFAULT_MAX_BURST_MS = 60_000
DEFAULT_MAX_FRAMES = DEFAULT_MAX_BURST_MS // AUDIO_FRAME_DURATION_MS
HEARTBEAT_INTERVAL_DIVISOR = 6
PONG_TIMEOUT_DIVISOR = 3
MAX_SAFE_INTEGER = (1 << 53) - 1
MAX_SEQUENCE = (1 << 32) - 1
MAX_INDEX = (1 << 31) - 1


def string(value: Any, max_length: int) -> str:
    if not isinstance(value, str) or not value or len(value) > max_length:
        raise ValueError("Invalid string")
    return value


def integer(value: Any, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("Invalid integer")
    return value


def identifier(value: Any) -> str:
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError("Invalid identifier")
    return value


def safe_add(left: int, right: int) -> int:
    return integer(left + right, 0, MAX_SAFE_INTEGER)


@dataclass(frozen=True)
class AudioPolicy:
    audio_lifetime_ms: int = DEFAULT_AUDIO_LIFETIME_MS
    group_frames: int = DEFAULT_GROUP_FRAMES
    initial_lease_ms: int = DEFAULT_LEASE_AND_RESUME_MS
    active_lease_ms: int = DEFAULT_LEASE_AND_RESUME_MS
    max_burst_ms: int = DEFAULT_MAX_BURST_MS
    resume_window_ms: int = DEFAULT_LEASE_AND_RESUME_MS

    def __post_init__(self) -> None:
        for value in asdict(self).values():
            integer(value, 1, MAX_SAFE_INTEGER)
        integer(self.group_frames, 1, MAX_FRAMES_PER_MESSAGE)
        if (
            self.max_burst_ms % AUDIO_FRAME_DURATION_MS
            or not 1 <= self.max_frames <= MAX_SEQUENCE
            or self.group_wait_ms >= self.audio_lifetime_ms
            or min(self.initial_lease_ms, self.active_lease_ms)
            <= self.group_frames * AUDIO_FRAME_DURATION_MS
        ):
            raise ValueError("Invalid audio policy")

    @property
    def max_frames(self) -> int:
        return self.max_burst_ms // AUDIO_FRAME_DURATION_MS

    @property
    def group_wait_ms(self) -> int:
        return (self.group_frames - 1) * AUDIO_FRAME_DURATION_MS

    @property
    def heartbeat_interval_ms(self) -> int:
        return (self.resume_window_ms + HEARTBEAT_INTERVAL_DIVISOR - 1) // HEARTBEAT_INTERVAL_DIVISOR

    @property
    def pong_timeout_ms(self) -> int:
        return (self.resume_window_ms + PONG_TIMEOUT_DIVISOR - 1) // PONG_TIMEOUT_DIVISOR


@dataclass(frozen=True)
class AudioFrame:
    source_timestamp_ms: int
    payload: bytes


@dataclass(frozen=True)
class MediaEnvelope:
    media_type: int
    burst_id: str
    first_sequence: int
    frames: tuple[AudioFrame, ...]


def encode_media(envelope: MediaEnvelope, *, max_frames: int = DEFAULT_MAX_FRAMES) -> bytes:
    identifier(envelope.burst_id)
    integer(envelope.first_sequence, 0, MAX_SEQUENCE)
    if type(envelope.frames) is not tuple:
        raise ValueError("Immutable frames required")
    integer(len(envelope.frames), 1, MAX_FRAMES_PER_MESSAGE)
    integer(envelope.media_type, UPLINK_MEDIA_TYPE, DOWNLINK_MEDIA_TYPE)
    integer(envelope.first_sequence + len(envelope.frames), 1, min(max_frames, MAX_SEQUENCE))
    encoded = bytearray(
        MEDIA_HEADER.pack(
            PROTOCOL_VERSION,
            envelope.media_type,
            uuid.UUID(envelope.burst_id).bytes,
            envelope.first_sequence,
            len(envelope.frames),
        )
    )
    previous = -1
    for frame in envelope.frames:
        if type(frame.payload) is not bytes:
            raise ValueError("Immutable payload required")
        integer(frame.source_timestamp_ms, 0, MAX_SAFE_INTEGER)
        if frame.source_timestamp_ms < previous:
            raise ValueError("Timestamp order")
        previous = frame.source_timestamp_ms
        integer(len(frame.payload), 1, MAX_OPUS_PACKET_BYTES)
        encoded.extend(FRAME_HEADER.pack(frame.source_timestamp_ms, len(frame.payload)))
        encoded.extend(frame.payload)
    if len(encoded) > MAX_MESSAGE_BYTES:
        raise ValueError("Message too large")
    return bytes(encoded)


def decode_media(
    message: bytes, *, expected_type: int | None = None, max_frames: int = DEFAULT_MAX_FRAMES
) -> MediaEnvelope:
    if not MEDIA_HEADER.size < len(message) <= MAX_MESSAGE_BYTES:
        raise ValueError("Invalid message size")
    version, direction, burst, first, count = MEDIA_HEADER.unpack_from(message)
    if version != PROTOCOL_VERSION or direction not in {1, 2}:
        raise ValueError("Unsupported media")
    if expected_type is not None and direction != expected_type:
        raise ValueError("Unexpected direction")
    integer(count, 1, MAX_FRAMES_PER_MESSAGE)
    integer(first + count, 1, min(max_frames, MAX_SEQUENCE))
    offset, previous = MEDIA_HEADER.size, -1
    frames = []
    for _ in range(count):
        if offset + FRAME_HEADER.size > len(message):
            raise ValueError("Truncated frame")
        timestamp, size = FRAME_HEADER.unpack_from(message, offset)
        offset += FRAME_HEADER.size
        integer(timestamp, 0, MAX_SAFE_INTEGER)
        integer(size, 1, MAX_OPUS_PACKET_BYTES)
        if timestamp < previous or offset + size > len(message):
            raise ValueError("Invalid frame")
        frames.append(AudioFrame(timestamp, message[offset : offset + size]))
        offset += size
        previous = timestamp
    if offset != len(message):
        raise ValueError("Trailing media bytes")
    return MediaEnvelope(direction, str(uuid.UUID(bytes=burst)), first, tuple(frames))


CLIENT_FIELDS = {
    "join": {"channel"},
    "join_echo": set(),
    "join_echo_bot": {"ticket"},
    "resume": {"resume_token", "generation"},
    "listen": {"burst_index", "next_sequence"},
    "ping": {"id", "client_send_ms"},
    "ptt_request": {"request_seq", "clock_sample"},
    "ptt_cancel": {"request_seq"},
    "uplink_skip": {"burst_id", "next_sequence"},
    "burst_end": {"burst_id", "final_next_sequence"},
    "disconnect": set(),
}

SERVER_FIELDS = {
    "snapshot": {
        "channel",
        "member_id",
        "resume_token",
        "generation",
        "channel_incarnation_id",
        "revision",
        "participant_count",
        "eligible_from_index",
        "next_burst_index",
        "audio_policy",
        "last_request_seq",
        "floor",
    },
    "channel_state": {"revision", "participant_count", "next_burst_index", "floor"},
    "resume_rejected": {"reason"},
    "pong": {"id", "client_send_ms", "server_receive_ms", "server_send_ms"},
    "ptt_granted": {
        "request_seq",
        "burst_id",
        "burst_index",
        "granted_at_ms",
        "lease_expires_at_ms",
        "burst_deadline_ms",
        "clock_offset_ms",
        "clock_error_ms",
    },
    "ptt_denied": {"request_seq", "reason"},
    "uplink_ack": {"burst_id", "next_sequence", "lease_expires_at_ms"},
    "audio_rejected": {"burst_id", "first_sequence", "next_sequence", "reason"},
    "burst_started": {"burst_id", "burst_index"},
    "burst_released": {"burst_id", "burst_index", "reason", "released_at_ms", "drain_until_ms"},
    "burst_gaps": {"burst_id", "burst_index", "reason", "ranges"},
    "burst_sealed": {
        "burst_id",
        "burst_index",
        "result",
        "final_next_sequence",
        "resolved_next_sequence",
    },
    "listen_reset": {"burst_index", "next_sequence", "reason"},
    "ptt_ended": {
        "request_seq",
        "burst_id",
        "burst_index",
        "state",
        "release_reason",
        "result",
        "final_next_sequence",
        "resolved_next_sequence",
        "released_at_ms",
        "drain_until_ms",
        "sealed_at_ms",
        "result_expires_at_ms",
    },
    "error": {"code", "message"},
}
RELEASE_REASONS = {"released", "canceled", "lease_expired", "duration_limit", "member_left"}
RESULTS = {"complete", "partial", "end_missing", "canceled", "session_lost"}
REASONS = {
    "resume_rejected": {"invalid_token", "expired", "stale_generation"},
    "ptt_denied": {
        "channel_busy",
        "invalid_state",
        "server_busy",
        "clock_sync_required",
        "result_unavailable",
    },
    "audio_rejected": {
        "unknown_burst",
        "expired",
        "invalid_range",
        "payload_mismatch",
        "invalid_timestamp",
        "server_busy",
    },
    "burst_released": RELEASE_REASONS,
    "burst_gaps": {"not_received", "expired"},
    "listen_reset": {"expired", "not_eligible", "invalid_cursor"},
}
PUBLIC_MESSAGES = {
    "invalid_message": "Invalid message",
    "invalid_channel": "Invalid channel",
    "channel_full": "Channel is full",
    "not_joined": "Join a channel first",
    "invalid_state": "Action is not available",
    "server_busy": "Server is busy",
    "internal_error": "Server error",
}


def encode_control(message: dict[str, Any], *, direction: str = "server") -> str:
    validate_control(message, direction=direction)
    raw = json.dumps(message, separators=(",", ":"), ensure_ascii=True)
    if len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ValueError("Message too large")
    return raw


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key")
        result[key] = value
    return result


def decode_control(raw: str, *, direction: str = "client") -> dict[str, Any]:
    if len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ValueError("Message too large")
    try:
        value = json.loads(
            raw,
            object_pairs_hook=_unique_object,
            parse_float=_json_integer,
            parse_constant=_json_integer,
        )
    except (RecursionError, UnicodeError) as error:
        raise ValueError("Invalid message") from error
    validate_control(value, direction=direction)
    return value


def _json_integer(raw: str) -> int:
    value = Decimal(raw)
    if not value.is_finite() or abs(value) > MAX_SAFE_INTEGER or value != value.to_integral_value():
        raise ValueError("Invalid JSON integer")
    return int(value)


def validate_control(value: Any, *, direction: str = "client") -> None:
    if not isinstance(value, dict) or not isinstance(value.get("type"), str):
        raise ValueError("Invalid control")
    kind = value["type"]
    catalog = (
        CLIENT_FIELDS if direction == "client" else SERVER_FIELDS if direction == "server" else {}
    )
    if kind not in catalog or set(value) != catalog[kind] | {"type"}:
        raise ValueError("Invalid fields")
    if direction == "server":
        _validate_event(value)
        return
    for name, item in value.items():
        if name in {"channel", "ticket", "resume_token"}:
            string(item, 256)
        elif name == "burst_id":
            identifier(item)
        elif name == "generation":
            integer(item, 2, MAX_INDEX)
        elif name in {"burst_index", "id"}:
            integer(item, 0, MAX_INDEX)
        elif name in {"next_sequence", "final_next_sequence"}:
            integer(item, 0, MAX_SEQUENCE)
        elif name == "request_seq":
            integer(item, 1, MAX_SAFE_INTEGER)
        elif name == "client_send_ms":
            integer(item, 0, MAX_SAFE_INTEGER)
        elif name == "clock_sample":
            if not isinstance(item, dict) or set(item) != {"id", "client_receive_ms"}:
                raise ValueError("Invalid sample")
            integer(item["id"], 0, MAX_INDEX)
            integer(item["client_receive_ms"], 0, MAX_SAFE_INTEGER)


def _validate_event(value: dict[str, Any]) -> None:
    kind = value["type"]
    for name, item in value.items():
        nullable = (
            name in {"floor", "final_next_sequence"}
            or (kind == "uplink_ack" and name == "lease_expires_at_ms")
            or (kind == "ptt_ended" and name in {"result", "sealed_at_ms", "result_expires_at_ms"})
        )
        if item is None and nullable:
            continue
        if name == "channel":
            if not re.fullmatch(r"[A-Z0-9]+(?:\.[A-Z0-9]+)*", string(item, 256)):
                raise ValueError("Invalid snapshot channel")
        elif name == "resume_token":
            string(item, 256)
        elif name in {"burst_id", "member_id", "channel_incarnation_id"}:
            identifier(item)
        elif name == "generation":
            integer(item, 1, MAX_INDEX)
        elif name in {"burst_index", "eligible_from_index", "next_burst_index", "id"}:
            integer(item, 0, MAX_INDEX)
        elif name in {
            "first_sequence",
            "next_sequence",
            "final_next_sequence",
            "resolved_next_sequence",
        }:
            integer(item, 0, MAX_SEQUENCE)
        elif name in {"request_seq", "participant_count"}:
            integer(item, 1, MAX_SAFE_INTEGER)
        elif name == "clock_offset_ms":
            integer(item, -MAX_SAFE_INTEGER, MAX_SAFE_INTEGER)
        elif name.endswith("_ms") or name in {"revision", "last_request_seq"}:
            integer(item, 0, MAX_SAFE_INTEGER)
        elif name == "reason":
            _enum(item, REASONS[kind])
        elif name == "release_reason":
            _enum(item, RELEASE_REASONS)
        elif name == "result":
            _enum(item, RESULTS)
        elif name == "state":
            _enum(item, {"draining", "sealed"})
        elif name == "audio_policy":
            if not isinstance(item, dict) or set(item) != set(AudioPolicy.__dataclass_fields__):
                raise ValueError("Invalid policy fields")
            AudioPolicy(**item)
        elif name == "floor":
            keys = {
                "burst_id",
                "burst_index",
                "owned",
                "granted_at_ms",
                "lease_expires_at_ms",
                "burst_deadline_ms",
            }
            if not isinstance(item, dict) or set(item) != keys or type(item["owned"]) is not bool:
                raise ValueError("Invalid floor")
            identifier(item["burst_id"])
            integer(item["burst_index"], 0, MAX_INDEX)
            for field_name in ("granted_at_ms", "lease_expires_at_ms", "burst_deadline_ms"):
                integer(item[field_name], 0, MAX_SAFE_INTEGER)
            if (
                not item["granted_at_ms"]
                <= item["lease_expires_at_ms"]
                <= item["burst_deadline_ms"]
            ):
                raise ValueError("Invalid floor deadlines")
        elif name == "ranges":
            if not isinstance(item, list):
                raise ValueError("Invalid ranges")
            previous = 0
            for entry in item:
                if not isinstance(entry, dict) or set(entry) != {"first_sequence", "count"}:
                    raise ValueError("Invalid range")
                first = integer(entry["first_sequence"], 0, MAX_SEQUENCE)
                count = integer(entry["count"], 1, MAX_SEQUENCE)
                if first < previous or first + count > MAX_SEQUENCE:
                    raise ValueError("Invalid range endpoint")
                previous = first + count
    if kind == "error" and (
        not isinstance(value["code"], str)
        or value["code"] not in PUBLIC_MESSAGES
        or value["message"] != PUBLIC_MESSAGES[value["code"]]
    ):
        raise ValueError("Invalid public error")
    if kind == "audio_rejected" and value["first_sequence"] > value["next_sequence"]:
        raise ValueError("Invalid rejection range")
    if kind == "ptt_ended":
        terminal = (value["result"], value["sealed_at_ms"], value["result_expires_at_ms"])
        if (value["state"] == "draining" and any(x is not None for x in terminal)) or (
            value["state"] == "sealed" and any(x is None for x in terminal)
        ):
            raise ValueError("Invalid terminal state")
    if kind in {"ptt_ended", "burst_sealed"}:
        final = value["final_next_sequence"]
        resolved = value["resolved_next_sequence"]
        sealed = kind == "burst_sealed" or value.get("state") == "sealed"
        if final is not None and (resolved > final or (sealed and resolved != final)):
            raise ValueError("Invalid final endpoint")


def _enum(value: Any, choices: set[str]) -> None:
    if not isinstance(value, str) or value not in choices:
        raise ValueError("Invalid enumeration")

# Public headless spellings; the standalone package has no server dependency.
VERSION = PROTOCOL_VERSION
SUBPROTOCOL = WEBSOCKET_SUBPROTOCOL
UPLINK = UPLINK_MEDIA_TYPE
DOWNLINK = DOWNLINK_MEDIA_TYPE
MAX_PACKET_BYTES = MAX_OPUS_PACKET_BYTES
MAX_PACKETS = MAX_FRAMES_PER_MESSAGE
MAX_TIMESTAMP = MAX_SAFE_INTEGER
MAX_PING_ID = MAX_INDEX
MAX_BURST_INDEX = MAX_INDEX

def parse_control(raw: str) -> dict:
    return decode_control(raw, direction="server")
