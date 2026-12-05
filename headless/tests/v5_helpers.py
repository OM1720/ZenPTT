"""Managed headless adapters: no sockets, libopus, sleeps or real-clock verdicts."""
import asyncio
from dataclasses import asdict
import json
from pathlib import Path

from zenptt_headless.client import HeadlessClient, ClientConfig, _Outgoing
from zenptt_headless.heartbeat import ClockSample
from zenptt_headless.protocol import AudioFrame, AudioPolicy

ID = '00112233-4455-6677-8899-aabbccddeeff'
INC = '10213243-5465-7687-98a9-bacbdcedfe0f'
TRACES = {c['id']: c for c in json.loads((Path(__file__).resolve().parents[2] /
          'tests/protocol_v5/traces.json').read_text())}


class Clock:
    def __init__(self, now=10000):
        self.now = now
        self.waiters = []

    async def sleep_until(self, deadline):
        if deadline <= self.now:
            return
        future = asyncio.get_running_loop().create_future()
        self.waiters.append((deadline, future))
        try:
            await future
        finally:
            self.waiters.remove((deadline, future))

    async def advance(self, now):
        self.now = now
        for deadline, future in tuple(self.waiters):
            if deadline <= now and not future.done():
                future.set_result(None)
        await turns()


def event_loop_clock(monkeypatch):
    # asyncio registers its own timers on this clock, including the bot cleanup deadline.
    clock = Clock(now=0)
    monkeypatch.setattr(asyncio.get_running_loop(), 'time', lambda: clock.now / 1000)
    return clock


async def turns():
    # Event-loop turns only; all elapsed time belongs to Clock.
    for _ in range(20):
        await asyncio.sleep(0)


class Decoder:
    def __init__(self):
        self.count = 0
        self.closed = False

    def decode(self, packet):
        assert not self.closed
        self.count += 1
        if packet == b'bad':
            raise RuntimeError('controlled decode failure')
        return (packet * FRAME_BYTES)[:FRAME_BYTES]

    def close(self):
        self.closed = True


FRAME_BYTES = 640


class Encoder:
    def encode(self, frame):
        return frame[:1] or b'x'

    def close(self):
        pass


class Socket:
    subprotocol = 'zenptt.v5'

    def __init__(self, inbound=()):
        self.sent = []
        self.inbound = list(inbound)
        self.aborted = False
        self.close_codes = []
        self.on_send = None

    async def close(self, code=1000):
        self.close_codes.append(code)
        self.aborted = code == 1001

    async def send(self, value):
        self.sent.append(value)
        if self.on_send:
            await self.on_send(value)

    async def recv(self):
        return self.inbound.pop(0)

    async def __aiter__(self):
        for value in self.inbound:
            yield value

    def controls(self):
        return [json.loads(v) for v in self.sent if isinstance(v, str)]


def client(clock=None, **kwargs):
    clock = clock or Clock()
    c = HeadlessClient(ClientConfig('ws://test', **kwargs), now_ms=lambda: clock.now,
                       sleep_until_ms=clock.sleep_until, decoder_factory=Decoder,
                       encoder_factory=Encoder)
    c._incarnation = INC
    return c, clock


def connected(c):
    socket = Socket()
    context = c._attach_transport(socket)
    c._ready.set()
    context.heartbeat.samples.append(ClockSample(context.generation, 7, 9990, 9990, 9990, 9990))
    return socket, context


def grant(request_seq=1, **changes):
    return {'type': 'ptt_granted', 'request_seq': request_seq, 'burst_id': ID, 'burst_index': 0,
            'granted_at_ms': 10000, 'lease_expires_at_ms': 13000, 'burst_deadline_ms': 70000,
            'clock_offset_ms': 0, 'clock_error_ms': 1, **changes}


def outgoing(c, count=3):
    o = _Outgoing(c._new_request(), c.session_epoch, count)
    c._outgoing = o
    c._accept_grant(o, grant(o.request_seq))
    return o


def terminal(o, count=3, result='complete', **changes):
    return {'type': 'ptt_ended', 'request_seq': o.request_seq, 'burst_id': ID, 'burst_index': 0,
            'state': 'sealed', 'release_reason': 'released', 'result': result,
            'final_next_sequence': count, 'resolved_next_sequence': count or 0,
            'released_at_ms': 10050, 'drain_until_ms': 15050, 'sealed_at_ms': 10050,
            'result_expires_at_ms': 15050, **changes}


def snapshot(**changes):
    return {'type': 'snapshot', 'channel': 'TEST', 'member_id': ID, 'resume_token': 'opaque',
            'generation': 1, 'channel_incarnation_id': INC, 'revision': 0, 'participant_count': 1,
            'eligible_from_index': 0, 'next_burst_index': 0, 'audio_policy': asdict(AudioPolicy()),
            'last_request_seq': 0, 'floor': None, **changes}


def frames(count, first=0, label=10000):
    return tuple(AudioFrame(label + n, bytes([first+n+1])) for n in range(count))
