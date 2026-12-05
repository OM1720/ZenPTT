"""Immutable, reserved listener work; reconciled before each public send."""

# Keeps queued WebSocket work immutable and turns expired audio into gaps at send time.

from dataclasses import dataclass

from .domain import StoredFrame
from .protocol import (
    AudioFrame, DEFAULT_MAX_FRAMES, DOWNLINK_MEDIA_TYPE, FRAME_HEADER, MEDIA_HEADER, MediaEnvelope,
    encode_control, encode_media,
)

MEDIA_ITEM_REFERENCE_BYTES = 64
MAX_SINGLETON_GAP_BYTES = 256


@dataclass(frozen=True, slots=True)
class PendingControl:
    subscription_revision: int
    raw: str
    cursor: tuple[int, int] | None = None

    @property
    def reserved_bytes(self) -> int:
        return len(self.raw.encode("utf-8"))


@dataclass(frozen=True, slots=True)
class PendingMedia:
    subscription_revision: int
    incarnation_id: str
    burst_id: str
    burst_index: int
    frames: tuple[StoredFrame, ...]
    audio_lifetime_ms: int
    max_frames: int = DEFAULT_MAX_FRAMES

    @property
    def reserved_bytes(self) -> int:
        # Every position may become a separate gap or media run. This also
        # bounds references/metadata; the authoritative payload isn't copied.
        return sum(max(MEDIA_HEADER.size + FRAME_HEADER.size + len(f.payload),
                       len(self.gap(f.sequence, 1).encode("utf-8"))) + MEDIA_ITEM_REFERENCE_BYTES
                   for f in self.frames)

    def gap(self, first: int, count: int) -> str:
        return encode_control({"type": "burst_gaps", "burst_id": self.burst_id,
                               "burst_index": self.burst_index, "reason": "expired",
                               "ranges": [{"first_sequence": first, "count": count}]})

    def next_message(self, now_ms: int, offset: int = 0) -> tuple[bytes | str, int, bool]:
        first = self.frames[offset]
        expired = now_ms - first.source_timestamp_ms > self.audio_lifetime_ms
        end = offset + 1
        while end < len(self.frames) and (
            now_ms - self.frames[end].source_timestamp_ms > self.audio_lifetime_ms
        ) == expired:
            end += 1
        if expired:
            message = self.gap(first.sequence, end - offset)
        else:
            message = encode_media(MediaEnvelope(
                DOWNLINK_MEDIA_TYPE, self.burst_id, first.sequence,
                tuple(AudioFrame(f.source_timestamp_ms, f.payload)
                      for f in self.frames[offset:end]),
            ), max_frames=self.max_frames)
        return message, end, expired


def pending_control(revision: int, message: dict,
                    cursor: tuple[int, int] | None = None) -> PendingControl:
    return PendingControl(revision, encode_control(message), cursor)
