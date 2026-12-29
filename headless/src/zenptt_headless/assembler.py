"""Ordered custody, replay validation and zero-copy partial application transfers."""

# Advances the listener cursor as Opus frames or explicit gaps are accepted,
# then hands PCM to the application.

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field
import hashlib
import weakref

from .codec import OpusDecoder
from .memory import PcmBudget, PcmBudgetExceeded
from .protocol import (
    AudioFrame, AudioPolicy, DEFAULT_MAX_FRAMES, MAX_FRAMES_PER_MESSAGE, MAX_OPUS_PACKET_BYTES,
    MAX_SAFE_INTEGER, integer,
)
from .types import FRAME_BYTES, LossRange, PcmAudio, ReceivedBurst

IDENTITY_BYTES = 128
TRANSFER_BYTES = 512
MAX_INTAKE_BYTES = MAX_OPUS_PACKET_BYTES + FRAME_BYTES + IDENTITY_BYTES + 2 * TRANSFER_BYTES


@dataclass
class _Burst:
    burst_id: str
    burst_index: int
    decoder: object
    incarnation: str
    policy: AudioPolicy
    epoch: int
    first_sequence: int = 0
    next_sequence: int = 0
    audio: list[PcmAudio] = field(default_factory=list)
    identities: list[tuple[int, int, int, bytes]] = field(default_factory=list)
    losses: list[LossRange] = field(default_factory=list)
    decode_errors: list[int] = field(default_factory=list)
    incomplete: bool = False
    metadata_bytes: int = 0
    slot: bool = True
    trace_burst: str | None = None


class BurstAssembler:
    def __init__(self, decoder_factory=OpusDecoder, *, pcm_budget=None) -> None:
        self._decoder_factory = decoder_factory
        self._pcm_budget = pcm_budget or PcmBudget()
        self._burst = None
        self._next_start = None
        self._last_sealed = None
        self.intake_credit = 0
        self.capacity_required = MAX_INTAKE_BYTES
        self.trace = None
        self.trace_alias = None

    def _trace(self, event, **values):
        if self.trace is not None and self._burst is not None:
            burst = self._burst
            if burst.trace_burst is not None:
                values['burst'] = burst.trace_burst
            self.trace(event, burst_index=burst.burst_index, **values)

    @property
    def cursor(self):
        return (0, 0) if self._burst is None else (
            self._burst.burst_index, self._burst.next_sequence)

    def reserve_intake(self):
        if not self.intake_credit:
            self._pcm_budget.reserve(self.capacity_required)
            self.intake_credit = self.capacity_required

    def _reserve(self, size):
        credit = min(size, self.intake_credit)
        try:
            self._pcm_budget.reserve(size - credit)
        except PcmBudgetExceeded:
            self.capacity_required = size
            raise
        self.intake_credit -= credit

    def start(self, burst_id, burst_index, *, incarnation="", policy=None, epoch=0):
        identity = (incarnation, burst_id)
        if self._last_sealed == identity:
            return
        if self._burst:
            if (self._burst.incarnation, self._burst.burst_id) != identity:
                raise ValueError("A second burst started before the active burst closed")
            if self._burst.burst_index != burst_index:
                raise ValueError("Burst index changed")
            return
        self._reserve(2 * TRANSFER_BYTES)
        try:
            decoder = self._decoder_factory()
        except BaseException:
            self._pcm_budget.release(2 * TRANSFER_BYTES)
            raise
        first = self._next_start[1] if self._next_start and self._next_start[0] == burst_index else 0
        self._next_start = None
        self._burst = _Burst(burst_id, burst_index, decoder, incarnation,
                             policy or AudioPolicy(), epoch, first, first,
                             incomplete=first != 0)
        if self.trace is not None and self.trace_alias is not None:
            self._burst.trace_burst = self.trace_alias('burst', burst_id)

    @staticmethod
    def _identity(sequence, frame):
        return (sequence, frame.source_timestamp_ms, len(frame.payload), hashlib.sha256(frame.payload).digest())

    def media(self, burst_id, first_sequence, frames: tuple[AudioFrame, ...]):
        burst = self._require(burst_id)
        # Structural, neighbor and replay validation is a separate atomic pass.
        integer(first_sequence, 0, burst.policy.max_frames)
        integer(first_sequence + len(frames), 1, burst.policy.max_frames)
        if not 1 <= len(frames) <= MAX_FRAMES_PER_MESSAGE or first_sequence > burst.next_sequence:
            raise ValueError("Non-contiguous downlink media")
        previous = -1
        identities = []
        for offset, frame in enumerate(frames):
            sequence = first_sequence + offset
            integer(frame.source_timestamp_ms, 0, MAX_SAFE_INTEGER)
            if (type(frame.payload) is not bytes or not 1 <= len(frame.payload) <= MAX_OPUS_PACKET_BYTES
                    or frame.source_timestamp_ms < previous):
                raise ValueError("Invalid downlink frame")
            previous = frame.source_timestamp_ms
            identity = self._identity(sequence, frame)
            # Only new contiguous custody appends entries. Gaps leave no timestamp.
            ledger = burst.identities
            pos = bisect_left(ledger, (sequence,))
            if pos < len(ledger) and ledger[pos][0] == sequence:
                if ledger[pos] != identity:
                    raise ValueError("Conflicting downlink replay")
            elif ((pos > 0 and ledger[pos - 1][1] > frame.source_timestamp_ms)
                  or (pos < len(ledger) and ledger[pos][1] < frame.source_timestamp_ms)):
                raise ValueError("Downlink timestamp order")
            identities.append(identity)
        for offset, frame in enumerate(frames):
            sequence = first_sequence + offset
            if sequence < burst.next_sequence:
                if self.trace is not None:
                    self._trace('custody', action='replay', first_sequence=sequence,
                                next_sequence=sequence + 1, resolved_next_sequence=burst.next_sequence)
                continue
            extra_slot = 0 if burst.slot else TRANSFER_BYTES
            try:
                self._reserve(len(frame.payload) + FRAME_BYTES + IDENTITY_BYTES + extra_slot)
            except PcmBudgetExceeded:
                if self.trace is not None:
                    self._trace('custody', action='refused', first_sequence=sequence,
                                next_sequence=sequence + 1, pcm_bytes=FRAME_BYTES, cause='capacity')
                raise
            if self.trace is not None:
                self._trace('custody', action='reserve', first_sequence=sequence,
                            next_sequence=sequence + 1, pcm_bytes=FRAME_BYTES)
            burst.slot = True
            # Encoded custody begins here. Decode failure cannot undo this cursor.
            burst.identities.append(identities[offset])
            burst.metadata_bytes += IDENTITY_BYTES
            if self.trace is not None:
                self._trace('custody', action='stored', first_sequence=sequence,
                            next_sequence=sequence + 1, resolved_next_sequence=burst.next_sequence,
                            pcm_bytes=0)
            burst.next_sequence += 1
            if self.trace is not None:
                self._trace('decode', action='start', sequence=sequence)
            decoded = True
            try:
                pcm = burst.decoder.decode(frame.payload)
                if type(pcm) is not bytes or len(pcm) != FRAME_BYTES:
                    raise ValueError("Invalid decoded frame")
            except Exception:
                decoded = False
                burst.decode_errors.append(sequence)
                burst.incomplete = True
                pcm = bytes(FRAME_BYTES)
            audio = PcmAudio(pcm)
            self._pcm_budget.admit(audio, prepaid=FRAME_BYTES)
            burst.audio.append(audio)
            if self.trace is not None:
                self._trace('decode', action='complete' if decoded else 'loss', sequence=sequence,
                            pcm_bytes=FRAME_BYTES, **({} if decoded else {'cause': 'decode_failure'}))
            self._pcm_budget.release(len(frame.payload))

    def gaps(self, burst_id, ranges):
        burst = self._require(burst_id)
        cursor = burst.next_sequence
        previous = -1
        for item in ranges:
            first, count = item['first_sequence'], item['count']
            integer(first, 0, burst.policy.max_frames)
            integer(count, 1, burst.policy.max_frames)
            if first < previous or first > cursor or first + count > burst.policy.max_frames:
                raise ValueError("Invalid authoritative gap")
            previous = first + count
            cursor = max(cursor, previous)
        for item in ranges:
            end = item['first_sequence'] + item['count']
            if end <= burst.next_sequence:
                continue
            count = end - burst.next_sequence
            extra_slot = 0 if burst.slot else TRANSFER_BYTES
            self._reserve(FRAME_BYTES * count + IDENTITY_BYTES + extra_slot)
            if self.trace is not None:
                self._trace('custody', action='reserve', first_sequence=burst.next_sequence,
                            next_sequence=end, pcm_bytes=FRAME_BYTES * count)
            burst.slot = True
            audio = PcmAudio(bytes(FRAME_BYTES * count))
            self._pcm_budget.admit(audio, prepaid=FRAME_BYTES * count)
            burst.audio.append(audio)
            burst.losses.append(LossRange(burst.next_sequence, count))
            burst.metadata_bytes += IDENTITY_BYTES
            burst.next_sequence = end
            burst.incomplete = True
            if self.trace is not None:
                self._trace('custody', action='gap', first_sequence=end - count, next_sequence=end,
                            resolved_next_sequence=end, pcm_bytes=FRAME_BYTES * count, cause='burst_gaps')

    def transfer(self, reason, *, closes_burst=False, final=None, result=None):
        burst = self._burst
        if burst is None:
            return None
        if not burst.slot and not closes_burst:
            self._reserve(TRANSFER_BYTES)
            burst.slot = True
        audio = PcmAudio(chunks=tuple(c for a in burst.audio for c in a.chunks))
        if not self._pcm_budget.admit(audio):
            raise AssertionError("Shared custody cannot require a second PCM reservation")
        incomplete = burst.incomplete or not closes_burst or result != 'complete'
        event = ReceivedBurst(
            burst.burst_id, burst.burst_index, audio, tuple(burst.losses),
            tuple(burst.decode_errors), reason, burst.first_sequence, burst.epoch,
            burst.incarnation, burst.next_sequence, final, burst.next_sequence,
            result, closes_burst, incomplete, burst.policy,
        )
        weakref.finalize(event, self._pcm_budget.release, TRANSFER_BYTES)
        if self.trace is not None:
            self._trace('custody', action='transfer', first_sequence=event.first_sequence,
                        next_sequence=event.next_sequence, resolved_next_sequence=event.resolved_next_sequence,
                        final_next_sequence=final, pcm_bytes=audio.byte_length,
                        incomplete=incomplete, closes_burst=closes_burst, cause=reason)
        if closes_burst and burst.slot:
            self._pcm_budget.release(TRANSFER_BYTES)
        burst.slot = False
        burst.audio.clear()
        burst.losses.clear()
        burst.decode_errors.clear()
        burst.first_sequence = burst.next_sequence
        burst.incomplete = incomplete
        if closes_burst:
            burst.decoder.close()
            if self.trace is not None:
                self._trace('decode', action='closed')
            self._pcm_budget.release(burst.metadata_bytes)
            self._last_sealed = (burst.incarnation, burst.burst_id)
            self._burst = None
        return event

    def seal(self, burst_id, final_next_sequence, result, resolved_next_sequence=None):
        if self._burst is None and self._last_sealed and self._last_sealed[1] == burst_id:
            return None
        burst = self._require(burst_id)
        resolved = final_next_sequence if resolved_next_sequence is None else resolved_next_sequence
        if (resolved != burst.next_sequence
                or (final_next_sequence is not None and final_next_sequence != resolved)):
            raise ValueError("Seal does not match receiver custody")
        return self.transfer(result, closes_burst=True, final=final_next_sequence, result=result)

    def interrupt(self, reason):
        return self.transfer(reason, closes_burst=True)

    def reset_cursor(self, burst_index, next_sequence, *, max_frames=DEFAULT_MAX_FRAMES):
        limit = self._burst.policy.max_frames if self._burst else max_frames
        integer(next_sequence, 0, limit)
        self._next_start = (burst_index, next_sequence)

    def reset_session(self, reason):
        event = self.interrupt(reason)
        self._next_start = None
        self._last_sealed = None
        return event

    def _require(self, burst_id):
        if self._burst is None or self._burst.burst_id != burst_id:
            raise ValueError("Media does not belong to the active burst")
        return self._burst
