"""ECHO provisioning, tickets and supervision with explicit virtual time."""

import asyncio
import logging

import pytest
import pytest_asyncio

from app.echo import ECHO_CONTROL_SUBPROTOCOL
from tests.delivery_helpers import DeliveryHarness
from tests.test_protocol_v5_session import drain, Socket
from tests.test_protocol_v5_wire import reader


class EchoHarness(DeliveryHarness):
    def __init__(self):
        super().__init__()
        self.echo = self.manager.echo
        self.controller = Socket()
        self.echo.controller = self.controller
        self.echo.controller_id = "controller-1"
        self.echo.capacity = 16

    async def caller(self, client_key="one"):
        session = self.transport()
        session.client_key = client_key
        await self.manager.dispatch_control(session, {"type": "join_echo"})
        return session

    async def bot(self, ticket=None):
        session = self.transport()
        await self.manager.dispatch_control(session, {"type": "join_echo_bot",
            "ticket": ticket or self.controller.messages[-1]["ticket"]})
        return session


@pytest_asyncio.fixture
async def h():
    value = EchoHarness()
    yield value
    await value.finish()


@pytest.mark.asyncio
async def test_echo_returns_immediate_snapshot_and_later_ordinary_state(h):
    user = await h.caller()
    assert [m["participant_count"] for m in drain(user)] == [1]
    bot = await h.bot()
    assert [m["type"] for m in drain(bot)] == ["snapshot"]
    assert drain(user)[0]["participant_count"] == 2
    h.manager.broadcast_channel_state(user.channel)
    assert drain(user) == [] and drain(bot) == []


@pytest.mark.asyncio
async def test_echo_creates_a_private_channel_for_each_user(h):
    first, second = await h.caller(), await h.caller()
    assert first.member.channel_key != second.member.channel_key
    assert first.channel.incarnation_id != second.channel.incarnation_id
    assert first.member.channel_key.startswith("ECHO:")
    bot = await h.bot(h.controller.messages[0]["ticket"])
    assert bot.channel is first.channel
    assert len(second.channel.members) == 1


@pytest.mark.asyncio
async def test_echo_rejects_ordinary_join_and_reused_ticket(h):
    invalid = h.transport()
    result = await h.control(invalid, "join", channel="ECHO")
    assert result[0]["code"] == "invalid_channel"
    await h.caller()
    ticket = h.controller.messages[-1]["ticket"]
    await h.bot(ticket)
    with pytest.raises(ValueError):
        await h.bot(ticket)
    assert ticket.encode() not in h.echo.tickets


@pytest.mark.asyncio
async def test_echo_failed_assignment_is_reassigned(h):
    await h.caller()
    first = h.controller.messages[-1]
    await h.echo.fail_assignment(first["assignment_id"], h.echo.controller_id)
    replacement = h.controller.messages[-1]
    assert replacement["assignment_id"] != first["assignment_id"]
    assert replacement["ticket"] != first["ticket"]
    with pytest.raises(ValueError):
        await h.bot(first["ticket"])


@pytest.mark.asyncio
async def test_echo_ticket_expires_through_cleanup_without_logging_secrets(h, caplog):
    with caplog.at_level(logging.INFO, logger="zenptt.server"):
        user = await h.caller()
        first = h.controller.messages[-1]
        await h.advance(14999, [user])
        await h.echo.expire_assignments(h.now)
        assert h.controller.messages[-1] is first
        await h.advance(15000, [user])
        await h.echo.expire_assignments(h.now)
        replacement = h.controller.messages[-1]
        assert replacement["assignment_id"] != first["assignment_id"]
        with pytest.raises(ValueError):
            await h.bot(first["ticket"])
        await h.bot(replacement["ticket"])
    assert first["ticket"] not in caplog.text
    assert replacement["ticket"] not in caplog.text


@pytest.mark.asyncio
async def test_echo_status_tracks_controller(h):
    h.echo.capacity = 3
    assert h.echo.status() == {"status": "ready", "controller_connected": True,
                              "capacity": 3, "active": 0, "pending": 0}
    h.echo.controller = None
    assert h.echo.status()["status"] == "unavailable"
    assert ECHO_CONTROL_SUBPROTOCOL == "zenptt.echo-control.v1"


@pytest.mark.asyncio
async def test_echo_intentional_bot_loss_keeps_ptt_and_assigns_replacement(h):
    user = await h.caller()
    bot = await h.bot()
    first = h.controller.messages[-1]
    burst = await h.create(user)
    bot.intentional_close = True
    await h.manager.disconnect(bot)
    assert burst.state == "open" and user.channel.current_burst is burst
    replacement = h.controller.messages[-1]
    assert replacement["assignment_id"] != first["assignment_id"]
    fresh = await h.bot(replacement["ticket"])
    assert not user.channel.eligible(fresh.member, burst)
    assert any(m["type"] == "channel_state" and m["participant_count"] == 1
               for m in drain(user))


@pytest.mark.asyncio
async def test_echo_capacity_keeps_excess_users_pending(h):
    h.echo.capacity = 1
    first, second = await h.caller(), await h.caller()
    assert len(h.echo.assignments) == len(h.echo.pending) == 1
    assert [m["participant_count"] for m in drain(first)] == [1]
    assert [m["participant_count"] for m in drain(second)] == [1]


@pytest.mark.asyncio
async def test_echo_client_quota_counts_pending_tickets_and_preserves_other_clients(h):
    first = await h.caller()
    await h.caller()
    waiting = await h.caller()
    other = await h.caller("other")
    assert [item.client_member_id for item in h.echo.assignments.values()][-1] == other.member.member_id
    assert waiting.member.channel_key in h.echo.pending

    resumed = h.transport()
    resumed.client_key = "new-address"
    await h.manager.resume(resumed, first.resume_token, 2)
    assert waiting.member.channel_key in h.echo.pending
    resumed.intentional_close = True
    await h.manager.disconnect(resumed)
    assert waiting.member.channel_key not in h.echo.pending
    assert any(item.client_member_id == waiting.member.member_id for item in h.echo.assignments.values())


@pytest.mark.asyncio
async def test_bot_admission_updates_the_resumed_client_transport(h):
    user = await h.caller()
    drain(user)
    resumed = h.transport()
    await h.manager.resume(resumed, user.resume_token, 2)
    await h.bot()
    assert not user.authoritative and not user.outbound_queue
    messages = drain(resumed)
    assert [m["type"] for m in messages] == ["snapshot", "channel_state"]
    assert [m["participant_count"] for m in messages] == [1, 2]
    assert messages[0]["generation"] == 2


@pytest.mark.asyncio
async def test_supervisor_replacement_during_bot_join_revokes_old_ticket(h, monkeypatch):
    user = await h.caller()
    first = h.controller.messages[-1]
    entered, release = asyncio.Event(), asyncio.Event()
    join_existing = h.manager.registry.join_existing_echo
    async def paused_join(*args):
        entered.set()
        await release.wait()
        return await join_existing(*args)
    monkeypatch.setattr(h.manager.registry, "join_existing_echo", paused_join)
    joining = asyncio.create_task(h.bot(first["ticket"]))
    await entered.wait()
    h.echo.controller_id = "controller-2"
    await h.echo.reset_assignments("controller-1")
    await h.echo.offer_assignments()
    second = h.controller.messages[-1]
    release.set()
    with pytest.raises(ValueError):
        await joining
    assert len(user.channel.members) == 1
    rejected = list(h.manager.sessions.values())[-1]
    assert rejected.member is None and rejected.channel is None and rejected.resume_token is None
    assert not rejected.outbound_queue
    assert second["assignment_id"] != first["assignment_id"]
    await h.bot(second["ticket"])
    assert [m["type"] for m in drain(user)] == ["snapshot", "channel_state"]


@pytest.mark.asyncio
async def test_client_departure_revokes_assignment_and_closes_bot(h):
    user = await h.caller()
    assignment = h.controller.messages[-1]
    bot = await h.bot()
    user.intentional_close = True
    await h.manager.disconnect(user)
    assert h.controller.messages[-1] == {"type": "revoke", "assignment_id": assignment["assignment_id"]}
    assert bot.websocket.close_codes[-1] == 1000
    assert not h.echo.assignments and not h.echo.tickets and not h.echo.pending
    assert all(not channel.members for channel in h.manager.registry.channels.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", ["echo_immediate", "echo_resume_eligibility"])
async def test_trace(h, case_id):
    case = next(c for c in reader.load("traces.json") if c["id"] == case_id)
    user = h.transport()
    await h.control(user, "ping", id=1, client_send_ms=h.now)
    await h.manager.dispatch_control(user, {"type": "join_echo"})
    assert user.member.pongs and user.generation == 1
    snapshot = drain(user)[0]
    assert snapshot["participant_count"] == 1
    if case_id == "echo_immediate":
        messages = await h.control(user, "ptt_request", request_seq=1,
                                  clock_sample={"id": 1, "client_receive_ms": h.now})
        assert any(m["type"] == "ptt_granted" for m in messages)
        burst = user.channel.current_burst
        bot = await h.bot()
        assert user.channel.eligible(bot.member, burst) == case["expect"]["bot_recipient"]
        bot.intentional_close = True
        await h.manager.disconnect(bot)
        assert not burst.released and burst.result is None
    else:
        bot = await h.bot()
        burst = await h.create(user, 2)
        token, member = bot.resume_token, bot.member
        h.now = 11000
        await h.manager.disconnect(bot)
        resumed = h.transport()
        h.now = 12000
        await h.manager.resume(resumed, token, 2)
        assert resumed.member is member and user.channel.eligible(member, burst)
        resumed.intentional_close = True
        await h.manager.disconnect(resumed)
        h.now = 12001
        fresh = await h.bot()
        assert fresh.member is not member and not user.channel.eligible(fresh.member, burst)
        assert burst.state == "open"

@pytest.mark.asyncio
async def test_bot_join_preserves_prejoin_sample_and_allows_disconnected_live_caller(h):
    user = await h.caller()
    bot = h.transport()
    await h.control(bot, "ping", id=1, client_send_ms=h.now)
    await h.manager.disconnect(user)
    await h.manager.echo.join_bot(bot, h.controller.messages[-1]["ticket"])
    assert bot.member.pongs and bot.generation == 1
    messages = await h.control(bot, "ptt_request", request_seq=1,
                              clock_sample={"id": 1, "client_receive_ms": h.now})
    assert any(m["type"] == "ptt_granted" for m in messages)


@pytest.mark.asyncio
async def test_internal_control_loop_replacement_and_protocol_protection(h):
    import json
    from starlette.websockets import WebSocketDisconnect

    class Control(Socket):
        scope = {"subprotocols": [ECHO_CONTROL_SUBPROTOCOL]}
        def __init__(self):
            super().__init__()
            self.incoming = asyncio.Queue()
            self.ready = asyncio.Event()
            self.incoming.put_nowait({"type": "hello", "capacity": 3})
        async def accept(self, subprotocol):
            assert subprotocol == ECHO_CONTROL_SUBPROTOCOL
        async def receive_text(self):
            if self.incoming.empty():
                self.ready.set()
            message = await self.incoming.get()
            if message is None:
                raise WebSocketDisconnect(1001)
            return json.dumps(message)
        async def close(self, code):
            await super().close(code)
            self.incoming.put_nowait(None)

    invalid = Control()
    invalid.scope = {"subprotocols": []}
    await h.echo.handle_control(invalid)
    assert invalid.close_codes == [1002]
    first, second = Control(), Control()
    task1 = asyncio.create_task(h.echo.handle_control(first))
    await first.ready.wait()
    task2 = asyncio.create_task(h.echo.handle_control(second))
    await second.ready.wait()
    assert first.close_codes == [1001]
    assert h.echo.controller is second and h.echo.status()["capacity"] == 3
    second.incoming.put_nowait(None)
    await asyncio.gather(task1, task2)
    assert h.echo.controller is None and h.echo.status()["status"] == "unavailable"

@pytest.mark.asyncio
async def test_ticket_expiry_is_rechecked_after_awaited_bot_admission(h, monkeypatch):
    user = await h.caller()
    ticket = h.controller.messages[-1]["ticket"]
    entered, release = asyncio.Event(), asyncio.Event()
    original = h.manager.registry.join_existing_echo
    async def paused(*args):
        entered.set()
        await release.wait()
        return await original(*args)
    monkeypatch.setattr(h.manager.registry, "join_existing_echo", paused)
    joining = asyncio.create_task(h.bot(ticket))
    await entered.wait()
    await h.advance(15000, [user])
    release.set()
    with pytest.raises(ValueError):
        await joining
    assert list(user.channel.members) == [user.member.member_id]
    rejected = list(h.manager.sessions.values())[-1]
    assert rejected.member is None and not rejected.outbound_queue


@pytest.mark.asyncio
async def test_supervisor_revokes_disconnected_bot_membership_without_canceling_caller(h):
    user = await h.caller()
    bot = await h.bot()
    burst = await h.create(user)
    member = bot.member
    await h.manager.disconnect(bot)
    assert member.member_id in user.channel.members
    h.echo.controller_id = "controller-2"
    await h.echo.reset_assignments("controller-1")
    assert member.member_id not in user.channel.members
    assert burst.state == "open" and user.channel.current_burst is burst
    await h.echo.offer_assignments()
    fresh = await h.bot()
    assert not user.channel.eligible(fresh.member, burst)
