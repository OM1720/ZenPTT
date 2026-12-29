"""One continuing subscription; queued position is separate from dispatch."""

# Turns retained channel bursts into ordered media, gaps, and seal messages for each listener.

import asyncio
from collections.abc import Callable, Iterable

from .client_session import ClientSession, MAX_LISTENER_OUTBOUND_BYTES
from .domain import ChannelRegistry, StoredFrame
from .media_timing import OutboundMediaContext
from .ordered_output import (PendingMedia, pending_control, MEDIA_ITEM_REFERENCE_BYTES,
                             MAX_SINGLETON_GAP_BYTES)
from .protocol import MAX_FRAMES_PER_MESSAGE, MAX_MESSAGE_BYTES, MEDIA_HEADER, FRAME_HEADER


class ListenerDelivery:
    def __init__(self, registry: ChannelRegistry, now_ms: Callable[[], int]) -> None:
        self.registry = registry
        self.now_ms = now_ms

    def reset(self, session: ClientSession, index: int, reason: str) -> None:
        session.replace_subscription()
        session.listen_registration = None
        session.listen_burst_index = None
        session.listen_next_sequence = 0
        session.offer_json({"type": "listen_reset", "burst_index": index,
                            "next_sequence": 0, "reason": reason})

    async def pump(self, session: ClientSession) -> None:
        session.outbound_capacity_callback = lambda: self.schedule(session)
        session.resume_window_ms = self.registry.audio_policy.resume_window_ms
        async with self.registry.lock:
            # No mutable domain reference crosses a scheduling point below.
            self.registry._advance(self.now_ms())
            member, channel = session.member, session.channel
            if (member is None or channel is None or session.listen_burst_index is None
                    or session.closing or not session.authoritative
                    or channel.members.get(member.member_id) is not member
                    or member.transport_id != session.session_id
                    or member.generation != session.generation):
                return
            session.released_bursts.intersection_update(channel.bursts)
            # Release is independent of ordered audio and can pass an earlier tail.
            for burst in channel.bursts.values():
                if (channel.eligible(member, burst) and burst.released
                        and burst.index >= session.listen_registration[0]
                        and burst.burst_id not in session.released_bursts):
                    if not session.offer_resumable_json({
                        "type": "burst_released", "burst_id": burst.burst_id,
                        "burst_index": burst.index, "reason": burst.release_reason,
                        "released_at_ms": burst.released_at_ms,
                        "drain_until_ms": burst.drain_until_ms,
                    }):
                        return
                    session.released_bursts.add(burst.burst_id)
            while session.listen_burst_index < channel.next_burst_index:
                index = session.listen_burst_index
                burst = channel.burst_at(index)
                if burst is None:
                    target = self.registry.earliest_retained(channel, member, index)
                    self.reset(session, target, "expired")
                    return
                if not channel.eligible(member, burst):
                    session.listen_burst_index += 1
                    session.listen_next_sequence = 0
                    continue
                revision = session.subscription_revision
                if burst.burst_id not in session.announced_bursts:
                    if not session.offer_ordered(pending_control(revision, {
                        "type": "burst_started", "burst_id": burst.burst_id,
                        "burst_index": index,
                    }, (index, session.listen_next_sequence))):
                        return
                    session.announced_bursts.add(burst.burst_id)
                cursor = session.listen_next_sequence
                while cursor < burst.resolved_next_sequence:
                    frame = burst.frames.get(cursor)
                    if frame is not None:
                        frames = []
                        for seq in range(cursor, burst.resolved_next_sequence):
                            frame = burst.frames.get(seq)
                            if frame is None:
                                break
                            frames.append(frame)
                        for chunk in self.frame_chunks(frames, session.max_outbound_bytes):
                            work = PendingMedia(revision, channel.incarnation_id, burst.burst_id,
                                                index, chunk,
                                                burst.policy.audio_lifetime_ms, burst.policy.max_frames)
                            context = OutboundMediaContext(
                                burst.burst_id, chunk[0].sequence, len(chunk),
                                min(f.received_at_ms for f in chunk),
                                max(f.received_at_ms for f in chunk), self.now_ms(),
                            )
                            if not session.offer_ordered(work):
                                return
                            session.media_timing.downlink_queued(context, session.queued_bytes)
                            cursor = chunk[-1].sequence + 1
                            session.listen_next_sequence = cursor
                    else:
                        first = cursor
                        reason = "expired" if cursor in burst.accepted else "not_received"
                        while cursor < burst.resolved_next_sequence and cursor not in burst.frames:
                            if ("expired" if cursor in burst.accepted else "not_received") != reason:
                                break
                            cursor += 1
                        if not session.offer_ordered(pending_control(revision, {
                            "type": "burst_gaps", "burst_id": burst.burst_id,
                            "burst_index": index, "reason": reason,
                            "ranges": [{"first_sequence": first, "count": cursor - first}],
                        }, (index, cursor))):
                            return
                        session.listen_next_sequence = cursor
                if not burst.sealed:
                    return
                if not session.offer_ordered(pending_control(revision, {
                    "type": "burst_sealed", "burst_id": burst.burst_id,
                    "burst_index": index, "final_next_sequence": burst.final_next_sequence,
                    "resolved_next_sequence": burst.resolved_next_sequence, "result": burst.result,
                }, (index + 1, 0))):
                    return
                session.announced_bursts.discard(burst.burst_id)
                session.listen_burst_index += 1
                session.listen_next_sequence = 0

    def schedule(self, session: ClientSession) -> None:
        if session.closing or session.listen_burst_index is None:
            return
        task = session.downlink_task
        if task is None or task.done():
            session.downlink_task = asyncio.create_task(self.pump(session))

    @staticmethod
    def frame_chunks(frames: Iterable[StoredFrame],
                     reservation_limit: int = MAX_LISTENER_OUTBOUND_BYTES
                     ) -> list[tuple[StoredFrame, ...]]:
        chunks = []
        chunk = []
        size = MEDIA_HEADER.size
        reserved = 0
        for frame in frames:
            extra = FRAME_HEADER.size + len(frame.payload)
            charge = (max(MEDIA_HEADER.size + extra, MAX_SINGLETON_GAP_BYTES)
                      + MEDIA_ITEM_REFERENCE_BYTES)
            if chunk and (frame.sequence != chunk[-1].sequence + 1
                          or len(chunk) == MAX_FRAMES_PER_MESSAGE
                          or size + extra > MAX_MESSAGE_BYTES
                          or reserved + charge > reservation_limit):
                chunks.append(tuple(chunk))
                chunk, size, reserved = [], MEDIA_HEADER.size, 0
            chunk.append(frame)
            size += extra
            reserved += charge
        if chunk:
            chunks.append(tuple(chunk))
        return chunks
