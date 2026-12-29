"""Owned native fixture: observe public sends and hold one ZenPTT writer await.

The upstream WebSocket implementation and standard launcher are unchanged. Only
the V5QUEUE member that joins second is held; other listeners run independently.
"""
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path

from app import session as sessions
from app.elapsed import elapsed_ms
from app.run import main

DIRECTORY = Path(os.environ['ZENPTT_SERVER_OBSERVER_DIRECTORY'])
PATH = DIRECTORY / 'server.jsonl'
STREAM = PATH.open('xb')
ORDINAL = 0
FAILED = False


def record(session, action, **values):
    global ORDINAL, FAILED
    if session.channel is None or session.channel.code not in {'V5QUEUE', 'V5REG'}:
        return
    try:
        if ORDINAL >= 1024:
            raise ValueError('Server observer record capacity exceeded')
        row = dict(ordinal=ORDINAL + 1, session=session.session_id,
                   channel=session.channel.code,
                   action=action, queue_bytes=session.queued_bytes,
                   queue_limit=session.max_outbound_bytes, **values)
        if session.channel.code == 'V5QUEUE':
            row['at_ms'] = elapsed_ms()
        raw = (json.dumps(row, separators=(',', ':')) + '\n').encode()
        if STREAM.tell() + len(raw) > 1024 * 1024 or STREAM.write(raw) != len(raw):
            raise ValueError('Server observer byte capacity exceeded')
        STREAM.flush()
        ORDINAL += 1
    except BaseException:
        FAILED = True
        raise


class ObservedSocket:
    def __init__(self, session, socket):
        self.session, self.socket = session, socket
        self.hold = False
        self.held = False

    async def send_text(self, raw):
        value = json.loads(raw)
        session = self.session
        if (value.get('type') == 'snapshot' and session.channel is not None
                and session.channel.code == 'V5QUEUE' and len(session.channel.members) == 2):
            self.hold = True
        record(session, 'invoke', binary=False, raw=raw)
        if (session.channel is not None and session.channel.code == 'V5REG'
                and session.generation == 2 and not self.held and value.get('type') == 'burst_started'):
            self.held = True
            revision = session.subscription_revision
            record(session, 'registration_hold_enter', revision=revision,
                   registration=session.listen_registration)
            deadline = elapsed_ms() + 2000
            while session.subscription_revision == revision:
                if elapsed_ms() > deadline or session.closing:
                    raise TimeoutError('Active-registration reset did not release held writer')
                await asyncio.sleep(0.005)
            record(session, 'registration_hold_exit', revision=session.subscription_revision,
                   registration=session.listen_registration)
        if self.hold and not self.held and value.get('type') == 'burst_started':
            self.held = True
            burst = session.channel.bursts[value['burst_id']]
            while 0 not in burst.identities:
                if session.closing or burst.sealed:
                    raise RuntimeError('First frame missing during writer hold')
                await asyncio.sleep(0.001)
            deadline = burst.identities[0].timestamp + burst.policy.audio_lifetime_ms + 1
            record(session, 'hold_enter', deadline_ms=deadline)
            while elapsed_ms() < deadline:
                record(session, 'hold_sample')
                await asyncio.sleep(min(0.05, max(0, deadline - elapsed_ms()) / 1000))
            record(session, 'hold_exit')
        await self.socket.send_text(raw)
        record(session, 'return', binary=False, raw=raw)

    async def send_json(self, value):
        await self.send_text(json.dumps(value, separators=(',', ':')))

    async def send_bytes(self, raw):
        encoded = base64.b64encode(raw).decode()
        record(self.session, 'invoke', binary=True, raw=encoded)
        await self.socket.send_bytes(raw)
        record(self.session, 'return', binary=True, raw=encoded)

    async def close(self, code=1000, reason=None):
        record(self.session, 'close', code=code)
        await self.socket.close(code=code, reason=reason)


class ObservedSession(sessions.ClientSession):
    def __post_init__(self):
        super().__post_init__()
        self.websocket = ObservedSocket(self, self.websocket)


if __name__ == '__main__':
    sessions.ClientSession = ObservedSession
    complete = False
    try:
        main()
        complete = True
    finally:
        STREAM.close()
        with PATH.with_suffix('.jsonl.receipt.json').open('x') as output:
            json.dump(dict(execution_complete=complete and not FAILED, observer_closed=True,
                           dropped_records=0, records=ORDINAL, record_limit=1024,
                           file_bytes=PATH.stat().st_size, file_limit_bytes=1024 * 1024,
                           sha256=hashlib.sha256(PATH.read_bytes()).hexdigest(),
                           source_sha256=os.environ['ZENPTT_BUILD_ID'],
                           method_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                           clock_domain='boottime_ms', time_namespace=os.readlink('/proc/self/ns/time')), output)
