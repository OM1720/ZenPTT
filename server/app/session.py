"""Coordinates WebSocket admission, floor state, recovery, and ordered listen."""

# Dispatches validated client controls and coordinates admission, floor/recovery timers, and listeners.
# Delegates atomic channel rules to ChannelRegistry and private ECHO lifecycle to EchoCoordinator.

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import asdict
import hashlib
import json
import logging
from typing import Any
from types import MappingProxyType

from fastapi import WebSocket, WebSocketDisconnect

from .client_session import ClientSession, MessageRateLimiter, PingObservation
from .listener_delivery import ListenerDelivery
from .domain import (
    ECHO_CHANNEL,
    AudioRejected,
    Channel,
    ChannelRegistry,
    ClockSample,
    DomainError,
    InvalidChannel,
    LogicalMember,
    NotJoined,
    TalkBurst,
    normalize_channel_code,
)
from .protocol import (
    MAX_SAFE_INTEGER,
    PUBLIC_MESSAGES,
    UPLINK_MEDIA_TYPE,
    WEBSOCKET_SUBPROTOCOL,
    decode_media,
    decode_control,
    validate_control,
)
from .elapsed import elapsed_ms
from .echo import EchoCoordinator
from .security_constants import WS_ADMISSION_TIMEOUT_SECONDS
from .settings import Settings

logger = logging.getLogger("zenptt.server")


class ClientRequestedDisconnect(Exception):
    pass


class SessionManager:
    def __init__(
        self,
        settings: Settings,
        wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
        now_ms: Callable[[], int] = elapsed_ms,
        sleep_until_ms: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        self.settings = settings
        self.wait = wait
        self.now_ms = now_ms
        self.sleep_until_ms = sleep_until_ms or self._sleep_until_ms
        self.policy = settings.audio_policy
        self.registry = ChannelRegistry(
            max_participants=settings.max_channel_participants,
            max_code_length=settings.max_channel_code_length,
            audio_policy=self.policy,
            now_ms=now_ms,
        )
        self.listener_delivery = ListenerDelivery(self.registry, now_ms=lambda: self.now_ms())
        self.sessions: dict[str, ClientSession] = {}
        self.sessions_per_client: dict[str, int] = {}
        self.connect_lock = asyncio.Lock()
        self.cleanup_task: asyncio.Task[None] | None = None
        self.echo = EchoCoordinator(
            registry=self.registry,
            sessions=MappingProxyType(self.sessions),
            now_ms=lambda: self.now_ms(),
            snapshot=self.snapshot,
            broadcast_channel_state=self.broadcast_channel_state,
        )

    async def connect(self, websocket: WebSocket) -> ClientSession | None:
        if WEBSOCKET_SUBPROTOCOL not in websocket.scope.get("subprotocols", []):
            logger.info("unsupported_websocket_subprotocol")
            await websocket.close(code=1002)
            return None
        client_key = websocket.client.host if websocket.client else "unknown"
        async with self.connect_lock:
            if len(self.sessions) >= self.settings.max_active_sessions:
                await websocket.close(code=1013)
                return None
            client_active = self.sessions_per_client.get(client_key, 0)
            if client_active >= self.settings.max_active_sessions_per_client_ip:
                await websocket.close(code=1013)
                return None
            await websocket.accept(subprotocol=WEBSOCKET_SUBPROTOCOL)
            session = ClientSession(
                websocket=websocket,
                client_key=client_key,
                now_ms=self.now_ms,
                rate_limiter=MessageRateLimiter(
                    control_limit=self.settings.max_control_messages_per_second,
                    audio_message_limit=self.settings.max_audio_messages_per_second,
                ),
            )
            session.start_outbound()
            self.sessions[session.session_id] = session
            self.sessions_per_client[client_key] = client_active + 1
            if self.cleanup_task is None or self.cleanup_task.done():
                self.cleanup_task = asyncio.create_task(self.run_cleanup())
        logger.info("connect session=%s protocol=v5", session.session_id)
        return session

    async def disconnect(self, session: ClientSession) -> None:
        session.closing = True
        channel = session.channel
        if session.member is not None:
            try:
                if session.intentional_close and session.authoritative:
                    await self.registry.intentional_leave(
                        session.member, self.now_ms(), session.generation
                    )
                else:
                    await self.registry.transport_lost(
                        session.member, session.session_id, self.now_ms()
                    )
            except NotJoined:
                pass
        await self.emit_effects()
        if channel is not None:
            self.broadcast_channel_state(channel)
        await session.stop_outbound()
        removed = self.sessions.pop(session.session_id, None)
        if removed is not None:
            remaining = self.sessions_per_client.get(session.client_key, 1) - 1
            if remaining:
                self.sessions_per_client[session.client_key] = remaining
            else:
                self.sessions_per_client.pop(session.client_key, None)
        ping = session.last_ping
        logger.info(
            "disconnect session=%s audio_frames=%d intentional=%s "
            "ping_id=%s ping_client_ms=%s ping_received_ms=%s pong_send_ms=%s pong_send_completed=%s",
            session.session_id,
            session.audio_frames_received,
            session.intentional_close,
            ping.ping_id if ping else None,
            ping.client_send_ms if ping else None,
            ping.received_ms if ping else None,
            ping.pong_send_ms if ping else None,
            ping.pong_send_completed if ping else None,
        )
        if channel is not None and channel.code == ECHO_CHANNEL:
            await self.echo.reconcile()

    async def handle(self, websocket: WebSocket) -> None:
        session = await self.connect(websocket)
        if session is None:
            return
        loop = asyncio.get_running_loop()
        admission_deadline = loop.time() + WS_ADMISSION_TIMEOUT_SECONDS
        try:
            while True:
                if session.member is None:
                    try:
                        event = await asyncio.wait_for(
                            websocket.receive(), admission_deadline - loop.time()
                        )
                        if loop.time() >= admission_deadline:
                            raise asyncio.TimeoutError
                    except asyncio.TimeoutError:
                        await session.close(code=1008)
                        break
                else:
                    event = await websocket.receive()
                if event["type"] == "websocket.disconnect":
                    if event.get("code") == 1000:
                        session.intentional_close = True
                    break
                if event.get("text") is not None:
                    await self.handle_text(session, event["text"])
                elif event.get("bytes") is not None:
                    await self.handle_audio(session, event["bytes"])
                else:
                    self.send_error(session, "invalid_message")
        except WebSocketDisconnect as error:
            if error.code == 1000:
                session.intentional_close = True
        except ClientRequestedDisconnect:
            pass
        except Exception:
            logger.exception("connection_error session=%s", session.session_id)
            self.send_error(session, "internal_error")
        finally:
            await self.disconnect(session)

    async def handle_text(self, session: ClientSession, text: str) -> None:
        if not session.rate_limiter.allow_control():
            await session.close(code=1008)
            raise ClientRequestedDisconnect
        message: dict[str, Any] = {}
        try:
            message = decode_control(text)
            await self.dispatch_control(session, message)
        except (ValueError, TypeError, UnicodeError):
            self.send_error(session, "invalid_message")
        except AudioRejected as error:
            self.send_audio_rejected(
                session,
                message["burst_id"],
                0,
                message.get("final_next_sequence", message.get("next_sequence", 0)),
                error.reason,
            )
        except DomainError as error:
            self.send_error(session, error.code, message.get("type", "unknown"))
        finally:
            await self.emit_effects()

    async def dispatch_control(self, session: ClientSession, message: dict[str, Any]) -> None:
        validate_control(message)
        kind = message["type"]
        if session.closing or not session.authoritative or session.join_attempt_failed:
            raise NotJoined
        if kind == "join":
            await self.join(session, message["channel"])
        elif kind == "join_echo":
            await self.echo.join(session)
        elif kind == "join_echo_bot":
            await self.echo.join_bot(session, message["ticket"])
        elif kind == "resume":
            await self.resume(session, message["resume_token"], message["generation"])
        elif kind == "ping":
            await self.ping(session, message["id"], message["client_send_ms"])
        elif kind == "ptt_request":
            await self.request_floor(session, message["request_seq"], message["clock_sample"])
        elif kind == "ptt_cancel":
            await self.cancel_request(session, message["request_seq"])
        elif kind == "burst_end":
            await self.end_burst(session, message["burst_id"], message["final_next_sequence"])
        elif kind == "uplink_skip":
            burst = await self.registry.skip_audio(
                self.require_member(session),
                session.generation,
                message["burst_id"],
                message["next_sequence"],
                self.now_ms(),
            )
            self.send_uplink_ack(session, burst)
        elif kind == "listen":
            await self.listen(session, message["burst_index"], message["next_sequence"])
        elif kind == "disconnect":
            await self.registry.valid_activity(
                self.require_member(session), session.generation, self.now_ms()
            )
            session.intentional_close = True
            await session.close(code=1000)
            raise ClientRequestedDisconnect

    async def join(self, session: ClientSession, raw_code: str) -> None:
        if session.channel is not None or session.member is not None or session.join_attempt_failed:
            raise ValueError
        code = normalize_channel_code(raw_code, self.settings.max_channel_code_length)
        if code == ECHO_CHANNEL:
            raise InvalidChannel
        channel, member, token = await self.registry.fresh_join(
            code, session.session_id, self.now_ms()
        )
        session.bind_member(channel, member, token, member.generation)
        session.offer_json(self.snapshot(session))
        self.broadcast_channel_state(channel)
        logger.info("join session=%s channel=%s", session.session_id, self.channel_reference(code))

    async def resume(self, session: ClientSession, token: str, generation: int) -> None:
        if session.channel is not None or session.member is not None or session.join_attempt_failed:
            raise ValueError
        result = await self.registry.resume(
            token=token,
            generation=generation,
            transport_id=session.session_id,
            now_ms=self.now_ms(),
        )
        if not result.accepted or result.member is None or result.channel is None:
            session.offer_json({"type": "resume_rejected", "reason": result.reason})
            session.join_attempt_failed = True
            return
        session.bind_member(result.channel, result.member, token, generation)
        fenced = self.sessions.get(result.fenced_transport_id or "")
        if fenced is not None and fenced is not session:
            fenced.authoritative = False
            fenced._schedule_close(1001)
        session.offer_json(self.snapshot(session))
        self.broadcast_channel_state(result.channel)
        logger.info("resume session=%s generation=%d", session.session_id, generation)

    def snapshot(self, session: ClientSession) -> dict[str, Any]:
        member = self.require_member(session)
        channel = self.require_channel(session)
        state = self.channel_state(channel, member)
        session.last_channel_state = state
        return {
            **state,
            "type": "snapshot",
            "channel": channel.code,
            "member_id": member.member_id,
            "resume_token": session.resume_token or "",
            "generation": member.generation,
            "channel_incarnation_id": channel.incarnation_id,
            "eligible_from_index": member.eligible_from_index,
            "audio_policy": self.audio_policy,
            "last_request_seq": member.last_request_seq,
        }

    @property
    def audio_policy(self) -> dict[str, int]:
        return asdict(self.policy)

    async def request_floor(
        self, session: ClientSession, request_seq: int, clock_sample: dict
    ) -> None:
        result = await self.registry.request_floor(
            member=self.require_member(session),
            generation=session.generation,
            request_seq=request_seq,
            clock_sample=clock_sample,
            now_ms=self.now_ms(),
        )
        burst = result.burst
        if burst is None:
            session.offer_json(
                {"type": "ptt_denied", "request_seq": request_seq, "reason": result.denial_reason}
            )
        elif burst.released:
            self.send_ptt_ended(session, burst)
        else:
            session.offer_json(
                {
                    "type": "ptt_granted",
                    "request_seq": burst.request_seq,
                    "burst_id": burst.burst_id,
                    "burst_index": burst.index,
                    "granted_at_ms": burst.grant_time_ms,
                    "lease_expires_at_ms": burst.lease_expires_at_ms,
                    "burst_deadline_ms": burst.burst_deadline_ms,
                    "clock_offset_ms": burst.mapping.offset_ms,
                    "clock_error_ms": burst.mapping.error_ms,
                }
            )
        if result.created:
            await self.pump_channel_listeners(self.require_channel(session))
            self.broadcast_channel_state(self.require_channel(session))

    async def cancel_request(self, session: ClientSession, request_seq: int) -> None:
        result = await self.registry.cancel_request(
            self.require_member(session), session.generation, request_seq, self.now_ms()
        )
        if result is not None and result.burst is not None:
            self.send_ptt_ended(session, result.burst)
            self.registry.changed_bursts.pop(result.burst.burst_id, None)

    async def end_burst(
        self, session: ClientSession, burst_id: str, final_next_sequence: int
    ) -> None:
        burst = await self.registry.end_burst(
            self.require_member(session),
            session.generation,
            burst_id,
            final_next_sequence,
            self.now_ms(),
        )
        self.send_ptt_ended(session, burst)
        self.registry.changed_bursts.pop(burst.burst_id, None)

    async def listen(self, session: ClientSession, burst_index: int, next_sequence: int) -> None:
        if session.listen_registration == (burst_index, next_sequence):
            await self.registry.valid_activity(
                self.require_member(session), session.generation, self.now_ms())
            await self.listener_delivery.pump(session)
            return
        result = await self.registry.resolve_listen(
            self.require_member(session), burst_index, next_sequence, self.now_ms(),
            session.generation,
        )
        if result.status == "reset":
            self.listener_delivery.reset(session, result.burst_index, result.reason)
            return
        if session.listen_registration is not None:
            # Public sends may already be buffered outside the application. A new
            # position must recover on a new transport, never rewind this writer.
            session._schedule_close(1001)
            return
        session.replace_subscription()
        session.listen_registration = (burst_index, next_sequence)
        session.listen_burst_index = result.burst_index
        session.listen_next_sequence = result.next_sequence
        await self.listener_delivery.pump(session)

    async def pump_channel_listeners(self, channel: Channel) -> None:
        for recipient in self.channel_sessions(channel):
            if recipient.listen_burst_index is not None:
                await self.listener_delivery.pump(recipient)

    async def handle_audio(self, session: ClientSession, message: bytes) -> None:
        if not session.rate_limiter.allow_audio():
            await session.close(code=1008)
            raise ClientRequestedDisconnect
        try:
            envelope = decode_media(
                message, expected_type=UPLINK_MEDIA_TYPE, max_frames=self.policy.max_frames
            )
            result = await self.registry.append_audio(
                member=self.require_member(session),
                generation=session.generation,
                envelope=envelope,
                now_ms=self.now_ms(),
            )
            for first, end, reason in result.rejections:
                self.send_audio_rejected(session, envelope.burst_id, first, end, reason)
            session.audio_frames_received += len(result.added)
            session.media_timing.uplink_received(
                envelope.burst_id,
                envelope.first_sequence,
                len(envelope.frames),
                len(message),
                self.now_ms(),
            )
        except (ValueError, TypeError):
            self.send_error(session, "invalid_message", "audio")
        except AudioRejected as error:
            self.send_audio_rejected(
                session,
                envelope.burst_id,
                envelope.first_sequence,
                envelope.first_sequence + len(envelope.frames),
                error.reason,
            )
        except DomainError as error:
            self.send_error(session, error.code, "audio")
        finally:
            await self.emit_effects()

    def send_audio_rejected(
        self,
        session: ClientSession,
        burst_id: str,
        first_sequence: int,
        next_sequence: int,
        reason: str,
    ) -> None:
        session.offer_json(
            {
                "type": "audio_rejected",
                "burst_id": burst_id,
                "first_sequence": first_sequence,
                "next_sequence": next_sequence,
                "reason": reason,
            }
        )

    async def ping(self, session: ClientSession, ping_id: int, client_send_ms: int) -> None:
        received = self.now_ms()
        session.last_ping = PingObservation(ping_id, client_send_ms, received)
        if session.member is not None:
            sample = await self.registry.record_pong(
                self.require_member(session),
                session.generation,
                ping_id,
                client_send_ms,
                received,
                self.now_ms(),
            )
        else:
            if any(sample.ping_id == ping_id for sample in session.clock_pongs):
                raise ValueError("Referenced ping ID")
            sample = ClockSample(
                session.session_id, ping_id, client_send_ms, received, self.now_ms(), 0
            )
        session.clock_pongs.append(sample)
        message = {
            "type": "pong",
            "id": ping_id,
            "client_send_ms": client_send_ms,
            "server_receive_ms": sample.s2,
            "server_send_ms": sample.s3,
        }
        # Reserve the maximum safe decimal width for the writer's S3 replacement.
        reserved = len(
            json.dumps(
                {**message, "server_send_ms": MAX_SAFE_INTEGER}, separators=(",", ":")
            ).encode("utf-8")
        )
        session._offer(message, reserved)

    async def _sleep_until_ms(self, deadline: int) -> None:
        await self.wait(max(0, deadline - self.now_ms()) / 1000)

    async def emit_effects(self, effects=None) -> None:
        if effects is None:
            effects = self.registry.take_effects()
        for channel, burst in effects:
            owner = self.session_for_member(channel, burst.owner_member_id)
            if owner is not None:
                self.send_uplink_ack(owner, burst)
                if burst.released:
                    self.send_ptt_ended(owner, burst)
        for transport_id in tuple(self.registry.closed_transports):
            session = self.sessions.get(transport_id)
            if session is not None:
                session.authoritative = False
                session._schedule_close(1001)
            self.registry.closed_transports.discard(transport_id)
        for channel in tuple(self.registry.channels.values()):
            await self.pump_channel_listeners(channel)
            self.broadcast_channel_state(channel)
        for session in self.sessions.values():
            session.flush_uplink_acks()

    async def run_cleanup(self) -> None:
        try:
            while True:
                await self.sleep_until_ms(self.registry.next_wake_ms(self.now_ms()))
                effects = await self.registry.advance_deadlines(self.now_ms())
                await self.emit_effects(effects)
                await self.echo.reconcile()
                await self.echo.expire_assignments(self.now_ms())
                if not self.sessions and not self.registry.channels:
                    return
        except asyncio.CancelledError:
            pass
        finally:
            if self.cleanup_task is asyncio.current_task():
                self.cleanup_task = None

    def channel_state(self, channel: Channel, member: LogicalMember) -> dict[str, Any]:
        return {
            "type": "channel_state",
            "revision": channel.revision,
            "participant_count": self.participant_count(channel),
            "next_burst_index": channel.next_burst_index,
            "floor": self.floor_payload(channel, member),
        }

    def broadcast_channel_state(self, channel: Channel) -> None:
        for recipient in self.channel_sessions(channel):
            state = self.channel_state(channel, recipient.member)
            if state != recipient.last_channel_state:
                if recipient.offer_json(state):
                    recipient.last_channel_state = state

    def participant_count(self, channel: Channel) -> int:
        return max(1, len(channel.members))

    @staticmethod
    def floor_payload(channel: Channel, member: LogicalMember) -> dict[str, Any] | None:
        burst = channel.current_burst
        if burst is None:
            return None
        return {
            "burst_id": burst.burst_id,
            "burst_index": burst.index,
            "owned": burst.owner_member_id == member.member_id,
            "granted_at_ms": burst.grant_time_ms,
            "lease_expires_at_ms": burst.lease_expires_at_ms,
            "burst_deadline_ms": burst.burst_deadline_ms,
        }

    def send_ptt_ended(self, session: ClientSession, burst: TalkBurst) -> None:
        self.send_uplink_ack(session, burst)
        session.flush_uplink_acks(burst.burst_id)
        queued = session.offer_json(
            {
                "type": "ptt_ended",
                "request_seq": burst.request_seq,
                "burst_id": burst.burst_id,
                "burst_index": burst.index,
                "state": burst.state,
                "release_reason": burst.release_reason,
                "result": burst.result,
                "final_next_sequence": burst.final_next_sequence,
                "resolved_next_sequence": burst.resolved_next_sequence,
                "released_at_ms": burst.released_at_ms,
                "drain_until_ms": burst.drain_until_ms,
                "sealed_at_ms": burst.sealed_at_ms,
                "result_expires_at_ms": burst.result_expires_at_ms,
            }
        )
        if queued:
            session.terminal_queued_at_ms.setdefault(burst.burst_id, deque()).append(self.now_ms())

    @staticmethod
    def send_uplink_ack(session: ClientSession, burst: TalkBurst) -> None:
        session.queue_uplink_ack(
            burst.burst_id,
            burst.resolved_next_sequence,
            None if burst.released else burst.lease_expires_at_ms,
        )

    def channel_sessions(self, channel: Channel) -> list[ClientSession]:
        recipients = []
        for member in channel.members.values():
            recipient = self.sessions.get(member.transport_id or "")
            if recipient is not None and recipient.authoritative and not recipient.closing:
                recipients.append(recipient)
        return recipients

    def session_for_member(self, channel: Channel, member_id: str) -> ClientSession | None:
        member = channel.members.get(member_id)
        return self.sessions.get(member.transport_id or "") if member is not None else None

    @staticmethod
    def require_channel(session: ClientSession) -> Channel:
        if session.channel is None:
            from .domain import NotJoined

            raise NotJoined
        return session.channel

    @staticmethod
    def require_member(session: ClientSession) -> LogicalMember:
        if (
            session.member is None
            or session.closing
            or not session.authoritative
            or session.member.transport_id != session.session_id
            or session.member.generation != session.generation
        ):
            from .domain import NotJoined

            raise NotJoined
        return session.member

    @staticmethod
    def send_error(session: ClientSession, code: str, operation: str = "unknown") -> None:
        logger.info(
            "protocol_error session=%s operation=%s code=%s",
            session.session_id,
            operation,
            code,
        )
        session.offer_json(
            {"type": "error", "code": code, "message": PUBLIC_MESSAGES.get(code, "Server error")}
        )

    @staticmethod
    def channel_reference(code: str) -> str:
        return hashlib.sha256(code.encode("utf-8")).hexdigest()[:8]
