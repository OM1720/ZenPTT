"""Immutable enqueue identities and bounded fresh/retry selection."""

# Tracks packet expiry and cumulative acknowledgments, then selects batches for upload or replay.

from dataclasses import dataclass, field

from .protocol import (
    AudioFrame, AudioPolicy, FRAME_HEADER, MEDIA_HEADER, MAX_FRAMES_PER_MESSAGE,
    MAX_MESSAGE_BYTES, MAX_OPUS_PACKET_BYTES, MAX_SAFE_INTEGER, integer,
)



@dataclass(frozen=True)
class OutgoingBatch:
    packets: tuple[tuple[int, AudioFrame], ...]
    send_after: int | None = None
    reason: str = 'full'


@dataclass
class OutgoingBuffer:
    policy: AudioPolicy = field(default_factory=AudioPolicy)
    offset_ms: int = 0
    ack_next: int = 0
    next_sequence: int = 0
    final_next_sequence: int | None = None
    retained: dict[int, AudioFrame] = field(default_factory=dict)
    ready_at: dict[int, int] = field(default_factory=dict)
    sent_sequences: set[int] = field(default_factory=set)
    retry_sequences: set[int] = field(default_factory=set)
    pending_skip: int = 0
    last_ready_ms: int | None = None
    trace: object = field(default=None, repr=False, compare=False)

    def append(self, sequence: int, packet: bytes, ready_at: int) -> AudioFrame:
        integer(ready_at, 0, MAX_SAFE_INTEGER)
        if (sequence != self.next_sequence or self.final_next_sequence is not None
                or sequence >= self.policy.max_frames or type(packet) is not bytes
                or not 1 <= len(packet) <= MAX_OPUS_PACKET_BYTES):
            raise ValueError("Invalid produced frame")
        if self.last_ready_ms is not None and ready_at < self.last_ready_ms:
            raise ValueError("Discontinuous producer clock")
        label = integer(ready_at + self.offset_ms, 0, MAX_SAFE_INTEGER)
        frame = AudioFrame(label, packet)
        self.retained[sequence] = frame
        self.ready_at[sequence] = ready_at
        self.last_ready_ms = ready_at
        self.next_sequence += 1
        if self.trace:
            self.trace('producer', action='enqueued', sequence=sequence, ready_ms=ready_at,
                       source_timestamp_ms=label, payload_bytes=len(packet))
        return frame

    def freeze(self) -> bool:
        if self.final_next_sequence is not None:
            return False
        self.final_next_sequence = self.next_sequence
        if self.trace:
            self.trace('producer', action='closed', produced_frames=self.next_sequence,
                       final_next_sequence=self.final_next_sequence)
        return True

    def acknowledge(self, next_sequence: int) -> None:
        integer(next_sequence, 0, self.next_sequence)
        self.ack_next = max(self.ack_next, next_sequence)
        for sequence in tuple(self.retained):
            if sequence < self.ack_next:
                self._remove(sequence)
        if self.ack_next >= self.pending_skip:
            self.pending_skip = 0
        if self.trace:
            self.trace('recovery', action='ack', ack_next=self.ack_next,
                       pending_skip=self.pending_skip, produced_frames=self.next_sequence)

    def reject_range(self, first: int, next_sequence: int) -> None:
        integer(first, 0, self.next_sequence)
        integer(next_sequence, first, self.next_sequence)
        for sequence in tuple(self.retained):
            if first <= sequence < next_sequence:
                self._remove(sequence)
        if self.trace:
            self.trace('recovery', action='refused', first_sequence=first, next_sequence=next_sequence)

    def retry(self, first_sequence: int, next_sequence: int) -> None:
        for sequence in self.retained:
            if first_sequence <= sequence < next_sequence:
                self.sent_sequences.discard(sequence)
                self.retry_sequences.add(sequence)
        if self.trace:
            self.trace('recovery', action='retry', first_sequence=first_sequence, next_sequence=next_sequence)

    def begin_transport(self, *, replay: bool) -> None:
        if replay:
            self.retry_sequences.update(self.retained)
        self.sent_sequences.clear()
        if self.trace and replay:
            self.trace('recovery', action='transport_replay', produced_frames=self.next_sequence)

    def prune(self, now_ms: int) -> None:
        for sequence in tuple(self.retained):
            if now_ms - self.ready_at[sequence] > self.policy.audio_lifetime_ms:
                self.pending_skip = max(self.pending_skip, sequence + 1)
                self._remove(sequence)
                if self.trace:
                    self.trace('recovery', action='expired', first_sequence=sequence,
                               next_sequence=sequence + 1, pending_skip=self.pending_skip)

    def sequences(self) -> tuple[int, ...]:
        return tuple(self.retained)

    def batch_at(self, sequence: int, *, transmitting: bool) -> OutgoingBatch | None:
        frame = self.retained.get(sequence)
        if frame is None or not self.sendable(((sequence, frame),)):
            return None
        retry = sequence in self.retry_sequences
        packets = [(sequence, frame)]
        size = MEDIA_HEADER.size + FRAME_HEADER.size + len(frame.payload)
        limit = MAX_FRAMES_PER_MESSAGE if retry else self.policy.group_frames
        byte_full = False
        while len(packets) < limit:
            index = sequence + len(packets)
            following = self.retained.get(index)
            if (following is None or not self.sendable(((index, following),))
                    or retry != (index in self.retry_sequences)):
                break
            frame_size = FRAME_HEADER.size + len(following.payload)
            if size + frame_size > MAX_MESSAGE_BYTES:
                byte_full = True
                break
            packets.append((index, following))
            size += frame_size
        deadline = None
        if not retry and transmitting and len(packets) < limit and not byte_full:
            deadline = self.ready_at[sequence] + self.policy.group_wait_ms
        reason = ('replay' if retry else 'byte_limit' if byte_full else
                  'producer_stop' if not transmitting else 'waiting' if deadline is not None else 'full')
        return OutgoingBatch(tuple(packets), deadline, reason)

    def sendable(self, packets: tuple[tuple[int, AudioFrame], ...]) -> bool:
        return all(sequence >= self.ack_next and sequence not in self.sent_sequences
                   and self.retained.get(sequence) == frame for sequence, frame in packets)

    def mark_sent(self, packets: tuple[tuple[int, AudioFrame], ...]) -> None:
        for sequence, frame in packets:
            if self.retained.get(sequence) == frame:
                self.sent_sequences.add(sequence)

    def clear_packets(self) -> None:
        self.retained.clear()
        self.ready_at.clear()
        self.sent_sequences.clear()
        self.retry_sequences.clear()

    def _remove(self, sequence: int) -> None:
        self.retained.pop(sequence, None)
        self.ready_at.pop(sequence, None)
        self.sent_sequences.discard(sequence)
        self.retry_sequences.discard(sequence)
