"""Controlled checks for the live acceptance oracle, without network or elapsed time."""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location(
    "live_acceptance", Path(__file__).parents[2] / "scripts/test-headless-live.py"
)
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)


class ReadySocket:
    def __init__(self, clock, messages):
        self.clock = clock
        self.messages = list(messages)
        self.sent = []

    async def recv(self):
        if not self.messages:
            self.clock[0] += 1
            raise asyncio.TimeoutError
        at, message = self.messages.pop(0)
        self.clock[0] = at
        assert not any('"ptt_request"' in raw for raw in self.sent)
        return json.dumps(message)

    async def send(self, raw):
        self.sent.append(raw)


@pytest.mark.asyncio
async def test_live_peer_must_join_before_first_ptt():
    clock = [0]
    socket = ReadySocket(clock, [
        (1, {"type": "snapshot", "channel": "TEST", "eligible_from_index": 0,
             "participant_count": 1, "floor": None}),
        (20, {"type": "channel_state", "participant_count": 1, "floor": None}),
        (55, {"type": "channel_state", "participant_count": 2, "floor": None}),
    ])

    async def exchange():
        await socket.send('{"type":"ptt_request"}')

    await live.run_live_when_ready(socket, 90, exchange, now=lambda: clock[0])
    assert clock[0] == 55
    assert [json.loads(raw)["type"] for raw in socket.sent] == ["listen", "ptt_request"]


@pytest.mark.asyncio
async def test_live_startup_expiry_never_transmits():
    clock = [0]
    socket = ReadySocket(clock, [(1, {"type": "snapshot", "channel": "TEST",
                                      "eligible_from_index": 0, "participant_count": 1, "floor": None})])
    with pytest.raises(TimeoutError, match="startup budget"):
        await live.run_live_when_ready(socket, 3, lambda: socket.send('{"type":"ptt_request"}'),
                                       now=lambda: clock[0])
    assert all('"ptt_request"' not in raw for raw in socket.sent)


@pytest.mark.asyncio
async def test_live_operation_gets_fresh_sixty_seconds_after_readiness(monkeypatch):
    clock = [0]
    socket = ReadySocket(clock, [(55, {"type": "snapshot", "channel": "TEST",
                                       "eligible_from_index": 0, "participant_count": 2, "floor": None})])
    recorded = []

    original_wait_for = asyncio.wait_for

    async def wait_for(awaitable, seconds):
        if seconds == 60:
            recorded.append((seconds, clock[0]))
        return await original_wait_for(awaitable, seconds)

    monkeypatch.setattr(live.asyncio, "wait_for", wait_for)

    async def exchange():
        await socket.send('{"type":"ptt_request"}')

    await live.run_live_when_ready(socket, 90, exchange, now=lambda: clock[0])
    assert recorded == [(60, 55)]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_echo_replacement_requires_success_and_cancels_other_waiters(monkeypatch, failed):
    cancelled = []

    async def replacement(socket):
        if socket == "replaced":
            if failed:
                raise AssertionError("replacement failed")
            return
        try:
            await asyncio.Future()
        finally:
            cancelled.append(socket)

    monkeypatch.setattr(live, "wait_for_echo_replacement", replacement)
    if failed:
        with pytest.raises(AssertionError, match="replacement failed"):
            await live.wait_for_first_echo_replacement(["replaced", "healthy"])
    else:
        await live.wait_for_first_echo_replacement(["replaced", "healthy"])
    assert cancelled == ["healthy"]
