"""Independent WebSocket endpoint for local media tests."""

import asyncio
import base64
import json

from websockets.asyncio.client import connect

from common import Capture, MAX_MESSAGE_BYTES, PONG_TIMEOUT_DIVISOR, SUBPROTOCOL, mono

OPEN_TIMEOUT_SECONDS = 5
CLOSE_TIMEOUT_SECONDS = 2
CONTROL_TIMEOUT_SECONDS = 5

class Endpoint:
    def __init__(self, path, name, *, clock_ns=mono):
        self.clock_ns = clock_ns
        self.path = path
        self.name = name
        self.capture = Capture(path / (name + '.jsonl'))
        self.messages = asyncio.Queue()
        self.frames = asyncio.Queue()
        self.ping_id = 0
        self.ws = None
        self.task = None
        self.read_error = None
        self._pending_pong = None
        self._ping_lock = asyncio.Lock()

    async def open(self, url, channel):
        self.ws = await connect(
            url, subprotocols=[SUBPROTOCOL], compression=None, ping_interval=None,
            max_size=MAX_MESSAGE_BYTES, open_timeout=OPEN_TIMEOUT_SECONDS,
            close_timeout=CLOSE_TIMEOUT_SECONDS,
        )
        if self.ws.subprotocol != SUBPROTOCOL:
            raise ValueError('Meter did not negotiate protocol v5')
        self.task = asyncio.create_task(self.read())
        await self.send(dict(type='join', channel=channel))
        self.snapshot = await self.wait('snapshot')

    async def read(self):
        ws = self.ws
        try:
            async for data in ws:
                received = self.clock_ns()
                self.capture.add('receive', binary=isinstance(data, bytes),
                                 observed_ns=received,
                                 data=base64.b64encode(data).decode() if isinstance(data, bytes) else data)
                if isinstance(data, bytes):
                    await self.frames.put(data)
                else:
                    message = json.loads(data)
                    if message['type'] == 'pong':
                        pending = self._pending_pong
                        if pending is not None:
                            origin, ping_id, sent, result = pending
                            if (ws is origin is self.ws and not result.done()
                                    and type(message.get('id')) is int
                                    and type(message.get('client_send_ms')) is int
                                    and type(message.get('server_receive_ms')) is int
                                    and type(message.get('server_send_ms')) is int
                                    and 0 <= message['server_receive_ms'] <= message['server_send_ms']
                                    and (message['id'], message['client_send_ms']) == (ping_id, sent)):
                                result.set_result(received // 1_000_000)
                    else:
                        await self.messages.put(message)
        except Exception as error:
            self.read_error = error
            self.capture.add('read_error', error=repr(error))

    async def send(self, data):
        binary = isinstance(data, bytes)
        self.capture.add('send_enter', binary=binary,
                         data=base64.b64encode(data).decode() if binary else data)
        await self.ws.send(data if binary else json.dumps(data))
        self.capture.add('send_return', binary=binary)

    async def wait(self, kind):
        async def matching():
            while True:
                data = await self.messages.get()
                if data['type'] == kind:
                    return data
                if data['type'] in ('error', 'ptt_denied', 'resume_rejected'):
                    raise RuntimeError('Endpoint rejected: ' + repr(data))
        return await asyncio.wait_for(matching(), CONTROL_TIMEOUT_SECONDS)

    async def sample(self):
        async with self._ping_lock:
            resume_ms = self.snapshot['audio_policy']['resume_window_ms']
            timeout_ms = (resume_ms + PONG_TIMEOUT_DIVISOR - 1) // PONG_TIMEOUT_DIVISOR
            self.ping_id += 1
            sent = self.clock_ns() // 1_000_000
            result = asyncio.get_running_loop().create_future()
            self._pending_pong = (self.ws, self.ping_id, sent, result)
            try:
                async def exchange():
                    await self.send(dict(type='ping', id=self.ping_id, client_send_ms=sent))
                    return await result

                # The protocol permits a pong in the deadline millisecond.
                received = await asyncio.wait_for(exchange(), (timeout_ms + 1) / 1000)
                if received > sent + timeout_ms:
                    raise TimeoutError('Meter received a late pong')
                self.last_ping_ms = sent
                self.clock_sample = dict(id=self.ping_id, client_receive_ms=received)
                self.capture.add('clock_ready', sample=self.clock_sample)
            finally:
                self._pending_pong = None

    async def grant(self):
        await self.send(dict(type='ptt_request', request_seq=1,
                             clock_sample=self.clock_sample))
        return await self.wait('ptt_granted')

    async def close(self):
        try:
            if self.ws is not None:
                await self.ws.close()
                if self.task is not None:
                    await self.task
                if self.read_error is not None:
                    raise RuntimeError('Meter reader failed') from self.read_error
        finally:
            self.capture.close()
