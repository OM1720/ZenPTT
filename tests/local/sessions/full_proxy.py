"""Public-WebSocket fault boundary. Every action and forwarded byte is original evidence."""

import asyncio
import base64

from common import Capture, packet, unpack
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed


class Link:
    def __init__(self, path, upstream, case, role, *, calibration_delay_ms=0):
        self.upstream, self.case, self.role = upstream, case, role
        self.log = Capture(path / "link.jsonl")
        self.connections = 0
        self.injected = False
        self.calibration_delay_ms = calibration_delay_ms

    def record(self, event, conn, direction, data=None, **values):
        self.log.add(
            event,
            connection=conn,
            direction=direction,
            binary=isinstance(data, bytes),
            data=base64.b64encode(data).decode() if isinstance(data, bytes) else data,
            **values,
        )

    async def handle(self, client):
        self.connections += 1
        conn = self.connections
        self.record("connect", conn, "both")
        try:
            async with connect(
                self.upstream,
                subprotocols=["zenptt.v5"],
                compression=None,
                close_timeout=0.2,
                ping_interval=None,
                max_size=65536,
            ) as server:

                async def forward(source, target, direction):
                    async for data in source:
                        self.record("ingress", conn, direction, data)
                        if isinstance(data, bytes):
                            version, frames = unpack(data)
                            for burst, seq, stamp, payload in frames:
                                raw = packet(burst, seq, stamp, payload, version)
                                if await self.media(target, raw, conn, direction, seq):
                                    return
                        else:
                            await self.emit(target, data, conn, direction)

                tasks = [
                    asyncio.create_task(forward(client, server, "up")),
                    asyncio.create_task(forward(server, client, "down")),
                ]
                try:
                    done, _ = await asyncio.wait(
                        tasks, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in done:
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    # The proxy owns the upstream transport, not membership.
                    await server.close(code=1011, reason="resumable test disconnect")
                    await client.close(code=1011, reason="test link closed")
        except ConnectionClosed:
            pass
        finally:
            self.record("closed", conn, "both")

    async def emit(self, target, data, conn, direction):
        await target.send(data)
        self.record("egress", conn, direction, data)

    async def media(self, target, data, conn, direction, sequence):
        affected = "up" if self.role == "send" else "down"
        if direction == "up" and sequence == 0 and self.calibration_delay_ms and not self.injected:
            self.injected = True
            self.record("calibration_start", conn, direction)
            await asyncio.sleep(self.calibration_delay_ms / 1000)
            self.record("calibration_end", conn, direction)
        if (direction == affected and sequence == 2 and not self.injected
                and self.case in ("disconnect", "duplicate")):
            self.injected = True
            if self.case == "disconnect":
                self.record("injection", conn, direction, action="disconnect")
                await target.close(code=1011)
                return True
            await self.emit(target, data, conn, direction)
            self.record("injection", conn, direction, action="duplicate")
        await self.emit(target, data, conn, direction)
        return False
