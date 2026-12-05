"""One independent ECHO responder for the isolated Chrome test stack."""

import asyncio
import json

from websockets.asyncio.client import connect

from common import DOWNLINK, FRAME_DURATION_MS, SUBPROTOCOL, mono, packet, unpack

BASE = "ws://127.0.0.1:8000"


async def send(ws, kind, **fields):
    await ws.send(json.dumps(dict(type=kind, **fields)))


async def wait(ws, kind):
    while True:
        message = json.loads(await ws.recv(decode=True))
        if message["type"] == kind:
            return message
        if message["type"] in ("error", "ptt_denied", "audio_rejected"):
            raise ValueError(f"Peer received {message['type']} while waiting for {kind}")


async def receive_burst(ws):
    frames = []
    source = None
    async for data in ws:
        if isinstance(data, bytes):
            direction, batch = unpack(data)
            for burst, sequence, _, payload in batch:
                if direction != DOWNLINK or burst != source or sequence != len(frames):
                    raise ValueError("Noncontiguous ECHO source")
                frames.append(payload)
        else:
            message = json.loads(data)
            if message["type"] == "burst_started":
                if source is not None:
                    raise ValueError("Unexpected second ECHO source")
                source = message["burst_id"]
            elif message["type"] == "burst_sealed":
                if (not frames or source != message["burst_id"] or message["result"] != "complete"
                        or message["final_next_sequence"] != len(frames)):
                    raise ValueError("Incomplete ECHO source")
                return source, frames
            elif message["type"] in ("error", "listen_reset", "downlink_gap"):
                raise ValueError(f"Cannot echo after {message['type']}")
    raise ConnectionError("ECHO source closed before sealing")


async def sample_until_complete(ws, interval):
    ping_id = 1
    while True:
        await send(ws, "ping", id=ping_id, client_send_ms=mono() // 1_000_000)
        ping_id += 1
        await asyncio.sleep(interval)


async def echo(ticket):
    async with connect(BASE + "/ws", subprotocols=[SUBPROTOCOL], ping_interval=None) as ws:
        await send(ws, "join_echo_bot", ticket=ticket)
        snapshot = await wait(ws, "snapshot")
        window = snapshot["audio_policy"]["resume_window_ms"]
        await send(ws, "listen", burst_index=snapshot["eligible_from_index"], next_sequence=0)
        heartbeat = asyncio.create_task(sample_until_complete(ws, (window + 5) // 6 / 1000))
        try:
            source, frames = await receive_burst(ws)
            sent_at = mono() // 1_000_000
            clock_id = 10000
            await send(ws, "ping", id=clock_id, client_send_ms=sent_at)
            while (pong := await wait(ws, "pong"))["id"] != clock_id:
                pass
            received_at = mono() // 1_000_000
            if pong["client_send_ms"] != sent_at:
                raise ValueError("ECHO clock sample did not match")
            await send(ws, "ptt_request", request_seq=1,
                       clock_sample=dict(id=clock_id, client_receive_ms=received_at))
            grant = await wait(ws, "ptt_granted")
            for sequence, payload in enumerate(frames):
                stamp = mono() // 1_000_000 + grant["clock_offset_ms"]
                await ws.send(packet(grant["burst_id"], sequence, stamp, payload))
                await asyncio.sleep(FRAME_DURATION_MS / 1000)
            await send(ws, "burst_end", burst_id=grant["burst_id"], final_next_sequence=len(frames))
            ended = await wait(ws, "ptt_ended")
            if (ended["burst_id"] != grant["burst_id"] or ended["result"] != "complete"
                    or ended["final_next_sequence"] != len(frames)):
                raise ValueError("ECHO response did not complete")
            await send(ws, "disconnect")
            return dict(source=source, response=grant["burst_id"], frames=len(frames))
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)


async def main():
    async with asyncio.timeout(25):
        async with connect(BASE + "/internal/echo/control",
                           subprotocols=["zenptt.echo-control.v1"], ping_interval=None) as control:
            await send(control, "hello", capacity=1)
            assignment = await wait(control, "assign")
            print(json.dumps(await echo(assignment["ticket"])), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
