"""Immutable PCM chunks and explicit source/custody outcomes."""

# Keeps source receipt separate from locally complete audio in the application result types.

from __future__ import annotations

from dataclasses import dataclass, field

from .protocol import AUDIO_FRAME_DURATION_MS, DEFAULT_MAX_FRAMES

SAMPLE_RATE = 16_000
CHANNELS = 1
SAMPLE_WIDTH_BYTES = 2
FRAME_DURATION_MS = AUDIO_FRAME_DURATION_MS
FRAME_SAMPLES = SAMPLE_RATE * FRAME_DURATION_MS // 1000
FRAME_BYTES = FRAME_SAMPLES * CHANNELS * SAMPLE_WIDTH_BYTES
MAX_FRAMES = DEFAULT_MAX_FRAMES


@dataclass(frozen=True, init=False)
class PcmAudio:
    """Session-independent s16le mono PCM; handoffs share immutable chunks."""

    chunks: tuple[bytes, ...]
    sample_rate: int
    _materialized: object = field(default=None, compare=False, repr=False)

    def __init__(self, data: bytes = b"", sample_rate: int = SAMPLE_RATE,
                 *, chunks: tuple[bytes, ...] | None = None) -> None:
        if type(data) is not bytes or (chunks is not None and data):
            raise ValueError("Supply immutable data or chunks")
        blocks = (data,) if chunks is None else chunks
        if (type(blocks) is not tuple or sample_rate != SAMPLE_RATE
                or any(type(c) is not bytes or len(c) % 2 for c in blocks)):
            raise ValueError("PCM must contain immutable complete 16-bit mono samples at 16000 Hz")
        object.__setattr__(self, "chunks", tuple(c for c in blocks if c))
        object.__setattr__(self, "sample_rate", sample_rate)
        object.__setattr__(self, "_materialized", None)

    @property
    def byte_length(self) -> int:
        return sum(map(len, self.chunks))

    @property
    def data(self) -> bytes:
        if len(self.chunks) > 1:
            raise ValueError("Chunked PCM requires iter_chunks() or explicit to_bytes(budget)")
        return self.chunks[0] if self.chunks else b""

    def iter_chunks(self):
        return iter(self.chunks)

    def iter_frames(self):
        # At most one codec frame is copied; recordings aren't pre-encoded queues.
        tail = b""
        for chunk in self.chunks:
            offset = 0
            if tail:
                count = min(FRAME_BYTES - len(tail), len(chunk))
                tail += chunk[:count]
                offset = count
                if len(tail) == FRAME_BYTES:
                    yield tail
                    tail = b""
            while offset + FRAME_BYTES <= len(chunk):
                yield chunk[offset:offset + FRAME_BYTES]
                offset += FRAME_BYTES
            tail += chunk[offset:]
        if tail:
            yield tail + bytes(FRAME_BYTES - len(tail))

    def to_bytes(self, budget) -> bytes:
        """Explicit copy; retain this audio owner while using the returned view."""
        if len(self.chunks) <= 1:
            return self.data
        if self._materialized is None:
            budget.reserve(self.byte_length)
            try:
                copy = PcmAudio(b"".join(self.chunks))
                budget.admit(copy, prepaid=self.byte_length)
            except BaseException:
                budget.release(self.byte_length)
                raise
            object.__setattr__(self, "_materialized", copy)
        return self._materialized.data


@dataclass(frozen=True)
class LossRange:
    first_sequence: int
    count: int


@dataclass(frozen=True)
class ReceivedBurst:
    burst_id: str
    burst_index: int
    audio: PcmAudio
    losses: tuple[LossRange, ...]
    decode_errors: tuple[int, ...]
    reason: str
    first_sequence: int = 0
    session_epoch: int = 0
    channel_incarnation_id: str = ""
    next_sequence: int = 0
    final_next_sequence: int | None = None
    resolved_next_sequence: int = 0
    source_result: str | None = None
    closes_burst: bool = True
    incomplete: bool = False
    # Frozen policy context survives session replacement without another lookup.
    audio_policy: object = field(default=None, repr=False)

    @property
    def complete_local_audio(self) -> bool:
        """Source receipt alone cannot certify this consumer's copy."""
        total = self.final_next_sequence
        return (
            total is not None and self.closes_burst and not self.incomplete
            and self.source_result == "complete" and not self.losses
            and not self.decode_errors and self.first_sequence == 0
            and self.next_sequence == total and self.resolved_next_sequence == total
            and self.audio.byte_length == total * FRAME_BYTES
        )


@dataclass(frozen=True)
class NoResponse:
    reason: str


@dataclass(frozen=True)
class BotOutcome:
    """Local application decision; contains neither PCM nor credentials."""
    status: str
    reason: str | None
    source_burst_id: str | None
    session_epoch: int
    send_result: SendResult | None = None
    receive_result: ReceiveInterrupted | None = None


@dataclass(frozen=True)
class ReceiveInterrupted:
    burst_id: str | None
    burst_index: int | None
    reason: str
    session_epoch: int = 0
    channel_incarnation_id: str | None = None
    first_sequence: int | None = None
    next_sequence: int | None = None
    phase: str = "intake_refused"
    losses: tuple[LossRange, ...] = ()


@dataclass(frozen=True)
class SendResult:
    status: str
    reason: str | None = None
    burst_id: str | None = None
    request_seq: int | None = None
    channel_incarnation_id: str | None = None
    requested_frames: int = 0
    produced_frames: int = 0
    final_next_sequence: int | None = None
    source_result: str | None = None
