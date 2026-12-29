"""Atomic v5 membership, request outcomes and source receipt lifecycle."""

# ChannelRegistry serializes membership, floor grants, and audio admission under one lock.

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from .elapsed import elapsed_ms
from .protocol import (
    AUDIO_FRAME_DURATION_MS,
    MAX_FRAMES_PER_MESSAGE,
    MAX_INDEX,
    MAX_SAFE_INTEGER,
    AudioFrame,
    AudioPolicy,
    MediaEnvelope,
    UPLINK_MEDIA_TYPE,
    encode_media,
    integer,
    safe_add,
)
from .security_constants import MAX_CHANNEL_CODE_LENGTH, MAX_CHANNEL_PARTICIPANTS

ECHO_CHANNEL = "ECHO"
CHANNEL_CODE_PATTERN = re.compile(r"^[A-Z0-9]+(?:\.[A-Z0-9]+)*$")
MAX_CHANNEL_AUDIO_BYTES = 8 * 1024 * 1024
MAX_GLOBAL_AUDIO_BYTES = 160 * 1024 * 1024
IDENTITY_BYTES = 512
RANGE_BYTES = 128
OUTCOME_BYTES = 2048
BURST_BYTES = 4096
FRAME_ACCOUNTING_BYTES = 64


class DomainError(Exception):
    code = "invalid_state"


class InvalidChannel(DomainError):
    code = "invalid_channel"


class ChannelFull(DomainError):
    code = "channel_full"


class NotJoined(DomainError):
    code = "not_joined"


class ServerBusy(DomainError):
    code = "server_busy"


class AudioRejected(DomainError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def normalize_channel_code(value: str, max_length: int = MAX_CHANNEL_CODE_LENGTH) -> str:
    normalized = value.upper()
    if (
        not normalized
        or len(normalized) > max_length
        or not CHANNEL_CODE_PATTERN.fullmatch(normalized)
    ):
        raise InvalidChannel
    return normalized


@dataclass(frozen=True)
class ClockMapping:
    offset_ms: int
    error_ms: int


@dataclass(frozen=True)
class ClockSample:
    transport_id: str
    ping_id: int
    c1: int
    s2: int
    s3: int
    c4: int

    def mapping(self, policy: AudioPolicy) -> ClockMapping:
        for value in (self.c1, self.s2, self.s3, self.c4):
            integer(value, 0, MAX_SAFE_INTEGER)
        duration = self.c4 - self.c1
        rtt = duration - (self.s3 - self.s2)
        if (
            self.s3 < self.s2
            or duration < 0
            or rtt < 0
            or duration
            >= min(policy.audio_lifetime_ms, policy.initial_lease_ms, policy.active_lease_ms)
        ):
            raise ValueError("Invalid clock sample")
        numerator = (self.s2 - self.c1) + (self.s3 - self.c4)
        integer(numerator, -MAX_SAFE_INTEGER, MAX_SAFE_INTEGER)
        return ClockMapping(numerator // 2, (rtt + 1) // 2 + 1)


@dataclass(frozen=True)
class Ranges:
    """Compact disjoint half-open intervals; no allocation per skipped position."""

    items: tuple[tuple[int, int], ...] = ()

    def __contains__(self, position: int) -> bool:
        return any(first <= position < end for first, end in self.items)

    def add(self, first: int, end: int) -> Ranges:
        if first >= end:
            return self
        merged = []
        for start, stop in sorted((*self.items, (first, end))):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(stop, merged[-1][1]))
            else:
                merged.append((start, stop))
        return Ranges(tuple(merged))

    def excluding(self, other: Ranges) -> Ranges:
        result = []
        for start, stop in self.items:
            cursor = start
            for left, right in other.items:
                if right <= cursor or left >= stop:
                    continue
                if cursor < left:
                    result.append((cursor, left))
                cursor = max(cursor, right)
            if cursor < stop:
                result.append((cursor, stop))
        return Ranges(tuple(result))

    def endpoint(self) -> int:
        return self.items[0][1] if self.items and self.items[0][0] == 0 else 0

    def union(self, other: Ranges) -> Ranges:
        result = self
        for first, end in other.items:
            result = result.add(first, end)
        return result


@dataclass(frozen=True, slots=True)
class FrameIdentity:
    timestamp: int
    size: int
    digest: bytes
    time_valid: bool

    def matches(self, frame: AudioFrame) -> bool:
        return (
            self.timestamp == frame.source_timestamp_ms
            and self.size == len(frame.payload)
            and self.digest == hashlib.sha256(frame.payload).digest()
        )


@dataclass(frozen=True, slots=True)
class StoredFrame:
    sequence: int
    payload: bytes
    source_timestamp_ms: int
    received_at_ms: int

    @property
    def accounted_bytes(self) -> int:
        return len(self.payload) + FRAME_ACCOUNTING_BYTES


@dataclass
class TalkBurst:
    burst_id: str
    index: int
    owner_member_id: str
    request_seq: int
    grant_time_ms: int
    lease_expires_at_ms: int
    eligible_member_ids: frozenset[str]
    mapping: ClockMapping
    sample: ClockSample
    policy: AudioPolicy
    state: str = "open"
    frames: dict[int, StoredFrame] = field(default_factory=dict)
    identities: dict[int, FrameIdentity] = field(default_factory=dict)
    accepted: Ranges = field(default_factory=Ranges)
    missing: Ranges = field(default_factory=Ranges)
    announced_next_sequence: int = 0
    resolved_next_sequence: int = 0
    final_next_sequence: int | None = None
    release_reason: str | None = None
    released_at_ms: int | None = None
    drain_until_ms: int | None = None
    result: str | None = None
    sealed_at_ms: int | None = None
    result_expires_at_ms: int | None = None

    @property
    def burst_deadline_ms(self) -> int:
        return self.grant_time_ms + self.policy.max_burst_ms

    @property
    def released(self) -> bool:
        return self.state != "open"

    @property
    def sealed(self) -> bool:
        return self.state == "sealed"

    @property
    def retained_bytes(self) -> int:
        # Each observed identity reserves two future interval nodes. Together
        # with the burst's spare node this covers skip/expiry/abort without a
        # fallible timer-time allocation. Payload and outcomes are separate.
        return (
            BURST_BYTES
            + RANGE_BYTES
            + len(self.identities) * (IDENTITY_BYTES + 2 * RANGE_BYTES)
            + sum(frame.accounted_bytes for frame in self.frames.values())
        )

    def resolve(self) -> None:
        self.resolved_next_sequence = self.accepted.union(self.missing).endpoint()

    def settle_to(self, end: int) -> None:
        self.missing = self.missing.union(Ranges(((0, end),)).excluding(self.accepted))
        self.resolve()

    def release(self, reason: str, logical_ms: int) -> bool:
        if self.released:
            return False
        self.state = "draining"
        self.release_reason = reason
        self.released_at_ms = logical_ms
        self.drain_until_ms = safe_add(logical_ms, self.policy.audio_lifetime_ms)
        return True

    def seal(self, now_ms: int, cause: str | None = None) -> None:
        if self.sealed:
            return
        self.settle_to(self.announced_next_sequence)
        self.state = "sealed"
        self.sealed_at_ms = now_ms
        self.result = cause or (
            "end_missing"
            if self.final_next_sequence is None
            else "complete"
            if self.accepted.endpoint() == self.final_next_sequence
            else "partial"
        )
        self.result_expires_at_ms = max(
            safe_add(now_ms, self.policy.resume_window_ms),
            max(
                (
                    frame.source_timestamp_ms + self.policy.audio_lifetime_ms
                    for frame in self.frames.values()
                ),
                default=0,
            ),
        )

    def maybe_seal(self, now_ms: int) -> bool:
        if (
            self.state == "draining"
            and self.final_next_sequence is not None
            and self.resolved_next_sequence == self.final_next_sequence
        ):
            self.seal(now_ms)
            return True
        return False


@dataclass
class LogicalMember:
    member_id: str
    channel_key: str
    token_digest: bytes
    eligible_from_index: int
    generation: int
    transport_id: str | None
    last_valid_inbound_ms: int
    role: str = "client"
    last_request_seq: int = 0
    pongs: deque[ClockSample] = field(default_factory=lambda: deque(maxlen=2))
    audio_budget_until_ms: int = 0


@dataclass(frozen=True, slots=True)
class RequestOutcome:
    burst_id: str | None = None
    denial_reason: str | None = None
    expires_at_ms: int | None = None


@dataclass
class Channel:
    code: str
    max_participants: int
    incarnation_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    revision: int = 0
    members: dict[str, LogicalMember] = field(default_factory=dict)
    bursts: dict[str, TalkBurst] = field(default_factory=dict)
    burst_ids_by_index: dict[int, str] = field(default_factory=dict)
    outcomes: dict[tuple[str, int], RequestOutcome] = field(default_factory=dict)
    next_burst_index: int = 0
    floor_burst_id: str | None = None
    retained_byte_count: int = 0

    @property
    def current_burst(self) -> TalkBurst | None:
        return self.bursts.get(self.floor_burst_id) if self.floor_burst_id else None

    @property
    def retained_bytes(self) -> int:
        return self.retained_byte_count

    def burst_at(self, index: int) -> TalkBurst | None:
        return self.bursts.get(self.burst_ids_by_index.get(index, ""))

    def eligible(self, member: LogicalMember, burst: TalkBurst) -> bool:
        return member.member_id in burst.eligible_member_ids

    def touch(self) -> None:
        self.revision = safe_add(self.revision, 1)


@dataclass(frozen=True)
class ResumeResult:
    accepted: bool
    member: LogicalMember | None = None
    channel: Channel | None = None
    fenced_transport_id: str | None = None
    reason: str = "invalid_token"


@dataclass(frozen=True)
class FloorResult:
    burst: TalkBurst | None
    created: bool = False
    denial_reason: str | None = None


@dataclass(frozen=True)
class AdmissionResult:
    channel: Channel
    burst: TalkBurst
    added: tuple[StoredFrame, ...] = ()
    rejections: tuple[tuple[int, int, str], ...] = ()


@dataclass(frozen=True)
class ListenResult:
    status: str
    burst_index: int
    next_sequence: int
    reason: str | None = None


class ChannelRegistry:
    """One lock covers deadlines, authority, reservation and commit; no I/O in it."""

    def __init__(
        self,
        max_participants: int = MAX_CHANNEL_PARTICIPANTS,
        max_code_length: int = MAX_CHANNEL_CODE_LENGTH,
        channel_audio_bytes: int = MAX_CHANNEL_AUDIO_BYTES,
        global_audio_bytes: int = MAX_GLOBAL_AUDIO_BYTES,
        audio_policy: AudioPolicy = AudioPolicy(),
        now_ms: Callable[[], int] = elapsed_ms,
    ) -> None:
        self.max_participants = max_participants
        self.max_code_length = max_code_length
        self.channel_audio_limit = channel_audio_bytes
        self.global_audio_limit = global_audio_bytes
        self.audio_policy = audio_policy
        self.now_ms = now_ms
        self.channels: dict[str, Channel] = {}
        self.members_by_token: dict[bytes, LogicalMember] = {}
        self._global_retained_bytes = 0
        self.lock = asyncio.Lock()
        self.changed_bursts: dict[str, tuple[Channel, TalkBurst]] = {}
        self.closed_transports: set[str] = set()

    @property
    def global_retained_bytes(self) -> int:
        return self._global_retained_bytes

    def _account(self, channel: Channel, delta: int) -> None:
        channel.retained_byte_count += delta
        self._global_retained_bytes += delta

    def _reserve(self, channel: Channel, amount: int) -> None:
        if (
            channel.retained_bytes + amount > self.channel_audio_limit
            or self.global_retained_bytes + amount > self.global_audio_limit
        ):
            raise ServerBusy

    def _authority(self, member: LogicalMember, generation: int) -> Channel:
        channel = self.channels.get(member.channel_key)
        if (
            channel is None
            or channel.members.get(member.member_id) is not member
            or member.transport_id is None
            or member.generation != generation
        ):
            raise NotJoined
        safe_add(channel.revision, 1)
        return channel

    def _activity(self, member: LogicalMember, now_ms: int) -> None:
        safe_add(now_ms, self.audio_policy.resume_window_ms)
        member.last_valid_inbound_ms = now_ms

    def _changed(self, channel: Channel, burst: TalkBurst) -> None:
        self.changed_bursts[burst.burst_id] = (channel, burst)

    def _release(self, channel: Channel, burst: TalkBurst, reason: str, logical_ms: int) -> None:
        if burst.release(reason, logical_ms):
            if channel.floor_burst_id == burst.burst_id:
                channel.floor_burst_id = None
            channel.touch()
            self._changed(channel, burst)

    def _remove_member(self, member: LogicalMember, logical_ms: int, now_ms: int) -> None:
        channel = self.channels.get(member.channel_key)
        if channel is None or channel.members.pop(member.member_id, None) is None:
            return
        self.members_by_token.pop(member.token_digest, None)
        if member.transport_id is not None:
            self.closed_transports.add(member.transport_id)
        for burst in channel.bursts.values():
            if burst.owner_member_id == member.member_id and not burst.sealed:
                self._release(channel, burst, "member_left", logical_ms)
                burst.seal(now_ms, "session_lost")
                self._changed(channel, burst)
        channel.touch()

    def _advance(self, now_ms: int) -> None:
        integer(now_ms, 0, MAX_SAFE_INTEGER)
        safe_add(
            now_ms,
            max(
                self.audio_policy.resume_window_ms,
                self.audio_policy.audio_lifetime_ms,
                self.audio_policy.max_burst_ms,
            ),
        )
        # Select a single earliest event repeatedly: a delayed wake must not
        # let today's activity mask yesterday's membership/lease ordering.
        while True:
            events = []
            for key, channel in self.channels.items():
                for member in channel.members.values():
                    events.append(
                        (
                            member.last_valid_inbound_ms + self.audio_policy.resume_window_ms,
                            0,
                            key,
                            member.member_id,
                            "member",
                            member,
                        )
                    )
                for burst in channel.bursts.values():
                    if burst.state == "open":
                        events.extend(
                            (
                                (
                                    burst.burst_deadline_ms,
                                    1,
                                    key,
                                    burst.burst_id,
                                    "duration",
                                    burst,
                                ),
                                (burst.lease_expires_at_ms, 2, key, burst.burst_id, "lease", burst),
                            )
                        )
                    elif burst.state == "draining":
                        events.append((burst.drain_until_ms, 4, key, burst.burst_id, "tail", burst))
                    if burst.result_expires_at_ms is not None:
                        events.append(
                            (burst.result_expires_at_ms, 5, key, burst.burst_id, "result", burst)
                        )
                    # Expired-on-arrival frames settle their prefix at admission.
                    # Only retained payload has an outstanding expiry.
                    if burst.frames:
                        oldest = min(frame.source_timestamp_ms for frame in burst.frames.values())
                        expiry = oldest + burst.policy.audio_lifetime_ms
                        events.append((expiry, 3, key, burst.burst_id, "payload", burst))
                for outcome_key, outcome in channel.outcomes.items():
                    if outcome.expires_at_ms is not None:
                        events.append(
                            (outcome.expires_at_ms, 6, key, str(outcome_key), "denial", outcome_key)
                        )
            due = [event for event in events if event[0] < now_ms]
            if not due:
                break
            deadline, _, key, _, kind, value = min(due, key=lambda event: event[:5])
            channel = self.channels[key]
            if kind == "member":
                self._remove_member(value, deadline, now_ms)
            elif kind == "denial":
                channel.outcomes.pop(value)
                self._account(channel, -OUTCOME_BYTES)
            elif kind == "result":
                channel.bursts.pop(value.burst_id)
                channel.burst_ids_by_index.pop(value.index)
                channel.outcomes.pop((value.owner_member_id, value.request_seq))
                self._account(channel, -value.retained_bytes - OUTCOME_BYTES)
            elif kind in {"duration", "lease"}:
                self._release(
                    channel,
                    value,
                    "duration_limit" if kind == "duration" else "lease_expired",
                    deadline,
                )
                value.maybe_seal(now_ms)
            elif kind == "tail":
                value.seal(now_ms)
                self._changed(channel, value)
            else:
                previous = value.resolved_next_sequence
                expired = [
                    frame for frame in value.frames.values()
                    if frame.source_timestamp_ms + value.policy.audio_lifetime_ms <= deadline
                ]
                for frame in expired:
                    del value.frames[frame.sequence]
                self._account(channel, -sum(frame.accounted_bytes for frame in expired))
                end = max(frame.sequence for frame in expired) + 1
                if not value.sealed and end > previous:
                    value.settle_to(end)
                if value.maybe_seal(now_ms) or previous != value.resolved_next_sequence:
                    self._changed(channel, value)
        for key, channel in list(self.channels.items()):
            if not channel.members and not channel.bursts and not channel.outcomes:
                self.channels.pop(key)

    async def advance_deadlines(self, now_ms: int) -> tuple[tuple[Channel, TalkBurst], ...]:
        async with self.lock:
            self._advance(now_ms)
            return self.take_effects()

    def take_effects(self) -> tuple[tuple[Channel, TalkBurst], ...]:
        effects = tuple(self.changed_bursts.values())
        self.changed_bursts.clear()
        return effects

    def next_wake_ms(self, now_ms: int) -> int:
        deadlines = [now_ms + 100]  # Also services the independent ECHO ticket coordinator.
        for channel in self.channels.values():
            deadlines.extend(
                m.last_valid_inbound_ms + self.audio_policy.resume_window_ms + 1
                for m in channel.members.values()
            )
            for burst in channel.bursts.values():
                if burst.state == "open":
                    deadlines.append(min(burst.lease_expires_at_ms, burst.burst_deadline_ms) + 1)
                elif burst.state == "draining":
                    deadlines.append(burst.drain_until_ms + 1)
                if burst.result_expires_at_ms is not None:
                    deadlines.append(burst.result_expires_at_ms + 1)
                deadlines.extend(
                    frame.source_timestamp_ms + burst.policy.audio_lifetime_ms + 1
                    for frame in burst.frames.values()
                )
        return max(now_ms, min(deadlines))

    def _register_member(
        self, channel: Channel, key: str, transport_id: str, now_ms: int, role: str = "client"
    ) -> tuple[Channel, LogicalMember, str]:
        safe_add(now_ms, self.audio_policy.resume_window_ms)
        safe_add(channel.revision, 1)
        token = secrets.token_urlsafe(32)
        member = LogicalMember(
            str(uuid.uuid4()),
            key,
            self._token_digest(token),
            channel.next_burst_index,
            1,
            transport_id,
            now_ms,
            role,
        )
        channel.members[member.member_id] = member
        self.members_by_token[member.token_digest] = member
        channel.touch()
        return channel, member, token

    async def fresh_join(
        self, code: str, transport_id: str, now_ms: int | None = None
    ) -> tuple[Channel, LogicalMember, str]:
        normalized = normalize_channel_code(code, self.max_code_length)
        now_ms = self.now_ms() if now_ms is None else now_ms
        async with self.lock:
            self._advance(now_ms)
            key = f"{normalized}:{uuid.uuid4()}" if normalized == ECHO_CHANNEL else normalized
            channel = self.channels.get(key)
            if channel is None:
                channel = Channel(normalized, self.max_participants)
                self.channels[key] = channel
            if len(channel.members) >= channel.max_participants:
                raise ChannelFull
            return self._register_member(channel, key, transport_id, now_ms)

    async def join_existing_echo(
        self, channel_key: str, transport_id: str
    ) -> tuple[Channel, LogicalMember, str]:
        async with self.lock:
            now_ms = self.now_ms()
            self._advance(now_ms)
            channel = self.channels.get(channel_key)
            if channel is None or channel.code != ECHO_CHANNEL:
                raise NotJoined
            if len(channel.members) >= 2 or any(
                m.role == "echo_bot" for m in channel.members.values()
            ):
                raise ChannelFull
            return self._register_member(channel, channel_key, transport_id, now_ms, "echo_bot")

    async def resume(
        self, *, token: str, generation: int, transport_id: str, now_ms: int
    ) -> ResumeResult:
        integer(generation, 2, MAX_INDEX)
        digest = self._token_digest(token)
        async with self.lock:
            previous = self.members_by_token.get(digest)
            self._advance(now_ms)
            member = self.members_by_token.get(digest)
            if member is None or not hmac.compare_digest(member.token_digest, digest):
                return ResumeResult(False, reason="expired" if previous else "invalid_token")
            if generation <= member.generation:
                return ResumeResult(False, reason="stale_generation")
            self._activity(member, now_ms)
            fenced = member.transport_id
            member.generation = generation
            member.transport_id = transport_id
            member.pongs.clear()
            return ResumeResult(True, member, self.channels[member.channel_key], fenced, "accepted")

    async def transport_lost(self, member: LogicalMember, transport_id: str, now_ms: int) -> None:
        async with self.lock:
            self._advance(now_ms)
            if member.transport_id == transport_id:
                member.transport_id = None
                member.pongs.clear()

    async def intentional_leave(self, member: LogicalMember, now_ms: int, generation: int) -> None:
        async with self.lock:
            self._advance(now_ms)
            self._authority(member, generation)
            self._remove_member(member, now_ms, now_ms)

    async def remove_member(self, member: LogicalMember, now_ms: int) -> None:
        async with self.lock:
            self._advance(now_ms)
            self._remove_member(member, now_ms, now_ms)

    async def valid_activity(self, member: LogicalMember, generation: int, now_ms: int) -> None:
        async with self.lock:
            self._advance(now_ms)
            self._authority(member, generation)
            self._activity(member, now_ms)

    async def record_pong(
        self, member: LogicalMember, generation: int, ping_id: int, c1: int, s2: int, s3: int
    ) -> ClockSample:
        async with self.lock:
            self._advance(s2)
            channel = self._authority(member, generation)
            if any(sample.ping_id == ping_id for sample in member.pongs) or any(
                b.sample.transport_id == member.transport_id
                and b.sample.ping_id == ping_id
                and not b.sealed
                for b in channel.bursts.values()
            ):
                raise ValueError("Referenced ping ID")
            self._activity(member, s2)
            sample = ClockSample(member.transport_id, ping_id, c1, s2, s3, 0)
            member.pongs.append(sample)
            return sample

    def _lookup(
        self, channel: Channel, member: LogicalMember, request_seq: int
    ) -> FloorResult | None:
        outcome = channel.outcomes.get((member.member_id, request_seq))
        if outcome is not None:
            return FloorResult(
                channel.bursts.get(outcome.burst_id or ""), denial_reason=outcome.denial_reason
            )
        if request_seq <= member.last_request_seq:
            return FloorResult(None, denial_reason="result_unavailable")
        return None

    async def request_floor(
        self,
        *,
        member: LogicalMember,
        generation: int,
        request_seq: int,
        clock_sample: dict,
        now_ms: int,
    ) -> FloorResult:
        integer(request_seq, 1, MAX_SAFE_INTEGER)
        async with self.lock:
            self._advance(now_ms)
            channel = self._authority(member, generation)
            self._activity(member, now_ms)
            previous = self._lookup(channel, member, request_seq)
            if previous is not None:
                return previous
            self._reserve(channel, OUTCOME_BYTES)
            denial = None
            sample = next(
                (
                    s
                    for s in member.pongs
                    if s.ping_id == clock_sample["id"] and s.transport_id == member.transport_id
                ),
                None,
            )
            try:
                if sample is None:
                    raise ValueError
                sample = ClockSample(
                    sample.transport_id,
                    sample.ping_id,
                    sample.c1,
                    sample.s2,
                    sample.s3,
                    clock_sample["client_receive_ms"],
                )
                mapping = sample.mapping(self.audio_policy)
                safe_add(
                    safe_add(
                        safe_add(now_ms, self.audio_policy.max_burst_ms),
                        self.audio_policy.audio_lifetime_ms,
                    ),
                    self.audio_policy.resume_window_ms,
                )
            except ValueError:
                denial = "clock_sync_required"
            if denial is None and channel.current_burst is not None:
                denial = "channel_busy"
            if denial is None and channel.next_burst_index >= MAX_INDEX:
                denial = "server_busy"
            if denial is None:
                try:
                    self._reserve(channel, OUTCOME_BYTES + BURST_BYTES + RANGE_BYTES)
                except ServerBusy:
                    denial = "server_busy"
            key = (member.member_id, request_seq)
            if denial is not None:
                channel.outcomes[key] = RequestOutcome(
                    denial_reason=denial,
                    expires_at_ms=safe_add(now_ms, self.audio_policy.resume_window_ms),
                )
                self._account(channel, OUTCOME_BYTES)
                member.last_request_seq = request_seq
                return FloorResult(None, denial_reason=denial)
            # Index-derived UUIDs are unique for this incarnation, even after eviction.
            burst = TalkBurst(
                str(uuid.uuid5(uuid.UUID(channel.incarnation_id), str(channel.next_burst_index))),
                channel.next_burst_index,
                member.member_id,
                request_seq,
                now_ms,
                now_ms + min(self.audio_policy.initial_lease_ms, self.audio_policy.max_burst_ms),
                frozenset(channel.members.keys() - {member.member_id}),
                mapping,
                sample,
                self.audio_policy,
            )
            channel.bursts[burst.burst_id] = burst
            channel.burst_ids_by_index[burst.index] = burst.burst_id
            channel.outcomes[key] = RequestOutcome(burst_id=burst.burst_id)
            self._account(channel, OUTCOME_BYTES + burst.retained_bytes)
            member.last_request_seq = request_seq
            channel.next_burst_index += 1
            channel.floor_burst_id = burst.burst_id
            channel.touch()
            return FloorResult(burst, created=True)

    async def cancel_request(
        self, member: LogicalMember, generation: int, request_seq: int, now_ms: int
    ) -> FloorResult | None:
        integer(request_seq, 1, MAX_SAFE_INTEGER)
        async with self.lock:
            self._advance(now_ms)
            channel = self._authority(member, generation)
            self._activity(member, now_ms)
            previous = self._lookup(channel, member, request_seq)
            if previous is None:
                self._reserve(channel, OUTCOME_BYTES)
                channel.outcomes[(member.member_id, request_seq)] = RequestOutcome(
                    denial_reason="invalid_state",
                    expires_at_ms=safe_add(now_ms, self.audio_policy.resume_window_ms),
                )
                self._account(channel, OUTCOME_BYTES)
                member.last_request_seq = request_seq
                return None
            burst = previous.burst
            if burst is not None and not burst.sealed:
                self._release(channel, burst, "canceled", now_ms)
                burst.seal(now_ms, "canceled")
                self._changed(channel, burst)
            return previous

    def _owned(self, channel: Channel, member: LogicalMember, burst_id: str) -> TalkBurst:
        burst = channel.bursts.get(burst_id)
        if burst is None or burst.owner_member_id != member.member_id:
            raise AudioRejected("unknown_burst")
        return burst

    async def append_audio(
        self, *, member: LogicalMember, generation: int, envelope: MediaEnvelope, now_ms: int
    ) -> AdmissionResult:
        # Direct domain callers get the same structural boundary as the transport.
        encode_media(envelope, max_frames=self.audio_policy.max_frames)
        if envelope.media_type != UPLINK_MEDIA_TYPE:
            raise ValueError("Unexpected direction")
        async with self.lock:
            self._advance(now_ms)
            channel = self._authority(member, generation)
            try:
                burst = self._owned(channel, member, envelope.burst_id)
            except AudioRejected:
                self._activity(member, now_ms)
                raise
            end = envelope.first_sequence + len(envelope.frames)
            if (burst.final_next_sequence is not None and end > burst.final_next_sequence) or (
                burst.sealed and end > burst.announced_next_sequence
            ):
                self._activity(member, now_ms)
                raise AudioRejected("invalid_range")
            first = envelope.first_sequence
            new_frames = []
            check_neighbors = False
            for seq, frame in enumerate(envelope.frames, first):
                identity = burst.identities.get(seq)
                if identity is not None and not identity.matches(frame):
                    raise AudioRejected("payload_mismatch")
                if identity is None or not identity.time_valid:
                    check_neighbors = True
                safe_add(frame.source_timestamp_ms, burst.policy.audio_lifetime_ms)
                if seq not in burst.accepted and seq not in burst.missing:
                    new_frames.append((seq, frame))
            frame_ms = AUDIO_FRAME_DURATION_MS
            capacity = burst.policy.audio_lifetime_ms // frame_ms + MAX_FRAMES_PER_MESSAGE
            budget_until = max(member.audio_budget_until_ms, now_ms) + len(new_frames) * frame_ms
            if new_frames and budget_until - now_ms > capacity * frame_ms:
                self._activity(member, now_ms)
                raise AudioRejected("server_busy")
            if check_neighbors:
                # Envelope timestamps are already ordered, and enclosed identities match.
                # Only the bounds outside the envelope can conflict with its endpoints.
                earliest = envelope.frames[0].source_timestamp_ms
                latest = envelope.frames[-1].source_timestamp_ms
                for neighbor, known in burst.identities.items():
                    if known.time_valid and (
                        (neighbor < first and known.timestamp > earliest)
                        or (neighbor >= end and known.timestamp < latest)
                    ):
                        raise ValueError("Timestamp order")
            self._activity(member, now_ms)
            identities = {}
            added = []
            accepted, missing = burst.accepted, burst.missing
            rejected = []
            for seq, frame in new_frames:
                stamp = frame.source_timestamp_ms
                valid = (
                    stamp >= burst.grant_time_ms - burst.mapping.error_ms
                    and stamp <= now_ms + burst.mapping.error_ms
                    and (not burst.released or stamp <= burst.released_at_ms)
                )
                identities[seq] = FrameIdentity(
                    stamp, len(frame.payload), hashlib.sha256(frame.payload).digest(), valid
                )
                reason = (
                    "invalid_timestamp"
                    if not valid
                    else ("expired" if now_ms > stamp + burst.policy.audio_lifetime_ms else None)
                )
                if reason:
                    missing = missing.add(seq, seq + 1)
                    if rejected and rejected[-1][1] == seq and rejected[-1][2] == reason:
                        rejected[-1] = (rejected[-1][0], seq + 1, reason)
                    else:
                        rejected.append((seq, seq + 1, reason))
                else:
                    accepted = accepted.add(seq, seq + 1)
                    added.append(StoredFrame(seq, frame.payload, stamp, now_ms))
            required = len(identities) * (IDENTITY_BYTES + 2 * RANGE_BYTES) + sum(
                frame.accounted_bytes for frame in added
            )
            try:
                self._reserve(channel, required)
            except ServerBusy:
                raise AudioRejected("server_busy") from None
            if new_frames:
                member.audio_budget_until_ms = budget_until
            burst.identities.update(identities)
            burst.frames.update((frame.sequence, frame) for frame in added)
            burst.accepted, burst.missing = accepted, missing
            burst.announced_next_sequence = max(burst.announced_next_sequence, end)
            # Expired-on-arrival evidence resolves only an earlier absent prefix.
            for seq, identity in identities.items():
                if (
                    identity.time_valid
                    and now_ms > identity.timestamp + burst.policy.audio_lifetime_ms
                ):
                    burst.settle_to(seq + 1)
            burst.resolve()
            if added and not burst.released:
                old_lease = burst.lease_expires_at_ms
                burst.lease_expires_at_ms = min(
                    now_ms + burst.policy.active_lease_ms, burst.burst_deadline_ms
                )
                if old_lease != burst.lease_expires_at_ms:
                    channel.touch()
            self._account(channel, required)
            burst.maybe_seal(now_ms)
            self._changed(channel, burst)
            return AdmissionResult(channel, burst, tuple(added), tuple(rejected))

    async def skip_audio(
        self, member: LogicalMember, generation: int, burst_id: str, next_sequence: int, now_ms: int
    ) -> TalkBurst:
        async with self.lock:
            self._advance(now_ms)
            channel = self._authority(member, generation)
            self._activity(member, now_ms)
            burst = self._owned(channel, member, burst_id)
            self._extent(burst, next_sequence)
            if not burst.sealed:
                burst.announced_next_sequence = max(burst.announced_next_sequence, next_sequence)
                burst.settle_to(next_sequence)
                burst.maybe_seal(now_ms)
            self._changed(channel, burst)
            return burst

    def _extent(self, burst: TalkBurst, end: int) -> None:
        if (
            not 0 <= end <= burst.policy.max_frames
            or (burst.final_next_sequence is not None and end > burst.final_next_sequence)
            or (burst.sealed and end > burst.announced_next_sequence)
        ):
            raise AudioRejected("invalid_range")

    async def end_burst(
        self,
        member: LogicalMember,
        generation: int,
        burst_id: str,
        final_next_sequence: int,
        now_ms: int,
    ) -> TalkBurst:
        async with self.lock:
            self._advance(now_ms)
            channel = self._authority(member, generation)
            self._activity(member, now_ms)
            burst = self._owned(channel, member, burst_id)
            self._extent(burst, final_next_sequence)
            if final_next_sequence < burst.announced_next_sequence or (
                burst.final_next_sequence is not None
                and final_next_sequence != burst.final_next_sequence
            ):
                raise AudioRejected("invalid_range")
            if burst.sealed:
                return burst
            burst.final_next_sequence = final_next_sequence
            burst.announced_next_sequence = final_next_sequence
            self._release(channel, burst, "released", now_ms)
            burst.maybe_seal(now_ms)
            self._changed(channel, burst)
            return burst

    async def resolve_listen(
        self, member: LogicalMember, burst_index: int, next_sequence: int, now_ms: int,
        generation: int,
    ) -> ListenResult:
        async with self.lock:
            self._advance(now_ms)
            channel = self._authority(member, generation)
            self._activity(member, now_ms)
            if burst_index < member.eligible_from_index:
                return ListenResult("reset", member.eligible_from_index, 0, "not_eligible")
            if burst_index > channel.next_burst_index or (
                burst_index == channel.next_burst_index and next_sequence != 0
            ):
                return ListenResult("reset", channel.next_burst_index, 0, "invalid_cursor")
            burst = channel.burst_at(burst_index)
            if burst is None and burst_index < channel.next_burst_index:
                return ListenResult("reset", self.earliest_retained(channel, member, burst_index),
                                    0, "expired")
            if (burst is not None and channel.eligible(member, burst)
                    and next_sequence > burst.resolved_next_sequence):
                return ListenResult("reset", burst_index, 0, "invalid_cursor")
            return ListenResult("ready", burst_index, next_sequence)

    @staticmethod
    def earliest_retained(channel: Channel, member: LogicalMember, index: int) -> int:
        return min((burst.index for burst in channel.bursts.values()
                    if burst.index >= index and channel.eligible(member, burst)),
                   default=channel.next_burst_index)

    @staticmethod
    def _token_digest(token: str) -> bytes:
        return hashlib.sha256(token.encode("utf-8")).digest()
