"""Observe the production Headless client's public WebSocket and application PCM."""

import argparse
import asyncio
import base64
from contextlib import asynccontextmanager
import hashlib
import json
import math
from pathlib import Path
import struct

from common import Capture, FREQUENCIES, digest, save
from websockets.asyncio.client import connect
from zenptt_headless import ClientConfig, HeadlessClient, PcmAudio, ReceivedBurst
import zenptt_headless


async def run(args):
    path = Path(args.path)
    package = Path(zenptt_headless.__file__).resolve().parents[2]
    source = {
        ("headless/" + p.relative_to(package).as_posix()): digest(p)
        for p in (package / "src").rglob("*")
        if p.is_file()
        and "__pycache__" not in p.parts
        and "zenptt_headless.egg-info" not in p.parts
    }
    source["headless/pyproject.toml"] = digest(package / "pyproject.toml")
    build = (
        "headless:"
        + hashlib.sha256(
            json.dumps(source, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
    wire, events = (
        Capture(path / "reference.jsonl"),
        Capture(path / "client-events.jsonl"),
    )
    transports = 0
    snapshot = {}
    sealed = False
    heartbeat_after_seal = asyncio.Event()

    @asynccontextmanager
    async def observe(*arguments, **options):
        nonlocal transports
        transports += 1
        transport = transports
        async with connect(*arguments, **options) as ws:

            def record(event, raw):
                nonlocal sealed
                binary = isinstance(raw, bytes)
                wire.add(
                    event,
                    binary=binary,
                    transport=transport,
                    data=base64.b64encode(raw).decode() if binary else raw,
                )
                if event == "receive" and not binary:
                    message = json.loads(raw)
                    if message["type"] == "snapshot":
                        snapshot.update(message)
                    elif message["type"] == "burst_sealed":
                        sealed = True
                    elif message["type"] == "pong" and sealed:
                        heartbeat_after_seal.set()

            class Observed:
                subprotocol = ws.subprotocol
                close = ws.close

                async def recv(self):
                    raw = await ws.recv()
                    record("receive", raw)
                    return raw

                async def send(self, raw):
                    record("send_enter", raw)
                    await ws.send(raw)

                async def __aiter__(self):
                    async for raw in ws:
                        record("receive", raw)
                        yield raw

            yield Observed()

    client = HeadlessClient(ClientConfig(args.url, args.channel), connector=observe)
    pcm = path / "client-output.s16le"
    try:
        await client.start()
        save(
            path / "peer-ready.json",
            dict(
                role=args.role,
                channel=args.channel,
                url=args.url,
                build=build,
                device="local-linux-headless",
                incarnation=snapshot["channel_incarnation_id"],
            ),
        )
        while not (path / "go.json").exists():
            await asyncio.sleep(0.01)
        with pcm.open("xb") as output:
            if args.role == "send":
                audio = b"".join(
                    struct.pack(
                        "<h", round(10000 * math.sin(2 * math.pi * hz * i / 16000))
                    )
                    for hz in FREQUENCIES
                    for i in range(320)
                )
                member = snapshot["member_id"]
                for index in range(json.loads((path / "assignment.json").read_bytes())["bursts"]):
                    if index:
                        while snapshot["member_id"] == member:
                            await asyncio.sleep(0.01)
                    outcome = await client.send_audio(PcmAudio(audio))
                    events.add(
                        "source_result", status=outcome.status, reason=outcome.reason,
                        result=outcome.source_result, burst_id=outcome.burst_id,
                        produced_frames=outcome.produced_frames,
                        final_next_sequence=outcome.final_next_sequence,
                    )
                save(path / "client-done.json", dict(burst_id=outcome.burst_id))
            if args.case == "backlog":
                # Keep the application consumer closed while the real transport receives the burst.
                await heartbeat_after_seal.wait()
            drained = set()
            while not (path / "stop.json").exists():
                if args.role == "send":
                    await asyncio.sleep(0.02)
                    continue
                source = path / "meter-source-done.json"
                if drained and source.exists() and not (path / "client-done.json").exists():
                    final = json.loads(source.read_bytes())["burst_id"]
                    if final in drained:
                        save(path / "client-done.json", dict(burst_id=final))
                try:
                    burst = await asyncio.wait_for(client.receive(), 0.05)
                except TimeoutError:
                    continue
                if isinstance(burst, ReceivedBurst):
                    wire_count = wire.count
                    for chunk in burst.audio.iter_chunks():
                        output.write(chunk)
                    client.consumed(burst)
                    if args.case == "backlog":
                        events.add("consumed", wire_count=wire_count, burst=burst.burst_id,
                                   first=burst.first_sequence, next=burst.next_sequence,
                                   cursor=client.consumed_cursor)
                    if burst.closes_burst:
                        drained.add(burst.burst_id)
        save(
            path / "client-output.json",
            dict(
                format="s16le/16000/mono",
                tap="software-consumption",
                samples=pcm.stat().st_size // 2,
                sha256=digest(pcm),
                closed=True,
                lost=0,
            ),
        )
    finally:
        await client.stop()
        wire.close()
        events.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in ("role", "url", "channel", "path", "case", "arm", "observer"):
        parser.add_argument("--" + key, required=True)
    asyncio.run(asyncio.wait_for(run(parser.parse_args()), 35))
