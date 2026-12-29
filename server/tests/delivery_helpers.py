"""Controlled production delivery harness; no sockets, sleeps or real timers."""

import json

from app.protocol import AudioFrame, MediaEnvelope
from tests.test_protocol_v5_session import SessionHarness, drain


class DeliveryHarness(SessionHarness):
    def transport(self):
        session = super().transport()
        socket = session.websocket
        async def send_text(message):
            socket.messages.append(json.loads(message))
        async def send_bytes(message):
            socket.messages.append(message)
        socket.send_text = send_text
        socket.send_bytes = send_bytes
        return session

    async def pair(self):
        self.owner, _ = await self.join()
        self.listener, _ = await self.join()
        drain(self.owner)
        self.burst = await self.create(self.owner)
        return self

    async def create(self, owner, seq=1):
        grant = await self.grant(owner, seq)
        return owner.channel.bursts[grant["burst_id"]]

    async def audio(self, first, labels, packets=None, burst=None, owner=None):
        burst, owner = burst or self.burst, owner or self.owner
        return await self.manager.registry.append_audio(
            member=owner.member, generation=owner.generation, now_ms=self.now,
            envelope=MediaEnvelope(1, burst.burst_id, first, tuple(
                AudioFrame(t, p) for t, p in zip(labels, packets or [b"a"] * len(labels))
            )),
        )

    async def end(self, final, burst=None, owner=None):
        return await self.manager.registry.end_burst(
            (owner or self.owner).member, (owner or self.owner).generation,
            (burst or self.burst).burst_id, final, self.now,
        )

    async def skip(self, end, burst=None):
        return await self.manager.registry.skip_audio(
            self.owner.member, self.owner.generation, (burst or self.burst).burst_id,
            end, self.now,
        )

    async def advance(self, target, keep=None):
        # Explicit valid activity preserves only the requested live members.
        sessions = keep if keep is not None else list(self.manager.sessions.values())
        while self.now < target:
            self.now = min(self.now + 2000, target)
            for session in sessions:
                if (session.member is not None and session.authoritative
                        and session.member.transport_id == session.session_id):
                    await self.manager.registry.valid_activity(
                        session.member, session.generation, self.now)
            await self.manager.registry.advance_deadlines(self.now)

    async def flush(self, session=None):
        session = session or self.listener
        while session.outbound_queue:
            item, size = session.outbound_queue.popleft()
            if isinstance(item, dict):
                await session.send_control(item)
            else:
                await session.send_ordered(item)
            session.queued_bytes -= size
        result, session.websocket.messages = session.websocket.messages, []
        return result

    async def finish(self):
        for session in self.manager.sessions.values():
            await session.stop_outbound()
