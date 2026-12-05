"""Healthy far-end meter using existing meter transport and native codec owners."""

import argparse
import asyncio
from contextlib import suppress
import hashlib
import json
from pathlib import Path
import time

from common import (
    Capture, DOWNLINK, FRAME_DURATION_MS, FREQUENCIES, HEARTBEAT_INTERVAL_DIVISOR,
    PCM_FORMAT, SAMPLE_BYTES, Opus, packet, pcm, save, unpack,
)
from meter import Endpoint

CONTROL_FILE_POLL_SECONDS = 0.01
INTAKE_POLL_SECONDS = 0.03


async def heartbeat(endpoint):
    resume_ms = endpoint.snapshot["audio_policy"]["resume_window_ms"]
    interval_ms = (resume_ms + HEARTBEAT_INTERVAL_DIVISOR - 1) // HEARTBEAT_INTERVAL_DIVISOR
    while True:
        next_ping_ms = endpoint.last_ping_ms + interval_ms
        await asyncio.sleep(max(0, next_ping_ms - endpoint.clock_ns() // 1_000_000) / 1000)
        await endpoint.sample()


async def run(args):
    path = Path(args.path)
    assignment = json.loads((path / "assignment.json").read_bytes())
    endpoint = Endpoint(path, "meter")
    try:
        await endpoint.open(args.url, args.channel)
        await endpoint.sample()
        if args.role == "receive":
            await endpoint.send(dict(type="listen", burst_index=0, next_sequence=0))
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(heartbeat(endpoint))
            try:
                await transfer(args, path, assignment, endpoint)
            finally:
                task.cancel()
    finally:
        await endpoint.close()


async def transfer(args, path, assignment, endpoint):
    save(
        path / "meter-ready.json",
        dict(
            channel=args.channel,
            incarnation=endpoint.snapshot["channel_incarnation_id"],
            role=args.role,
            url=args.url,
        ),
    )
    while not (path / "go.json").exists():
        await asyncio.sleep(CONTROL_FILE_POLL_SECONDS)
    output = (path / "meter-output.s16le").open("xb", buffering=0)
    evidence = Capture(path / "meter-events.jsonl")
    decoder, burst = Opus(), None
    try:
        if args.role == "send":
            for index in range(assignment["bursts"]):
                await endpoint.send(
                    dict(
                        type="ptt_request",
                        request_seq=index + 1,
                        clock_sample=endpoint.clock_sample,
                    )
                )
                grant = await endpoint.wait("ptt_granted")
                codec = Opus()
                sent_frames = 0
                try:
                    for hz in FREQUENCIES:
                        payload = codec.encode(pcm(hz))
                        await endpoint.send(
                            packet(
                                grant["burst_id"],
                                sent_frames,
                                time.monotonic_ns() // 1000000
                                + grant["clock_offset_ms"],
                                payload,
                            )
                        )
                        sent_frames += 1
                        await asyncio.sleep(FRAME_DURATION_MS / 1000)
                finally:
                    codec.close()
                await endpoint.send(
                    dict(
                        type="burst_end",
                        burst_id=grant["burst_id"],
                        final_next_sequence=sent_frames,
                    )
                )
                await endpoint.wait("ptt_ended")
            save(path / "meter-source-done.json", dict(bursts=assignment["bursts"], burst_id=grant["burst_id"]))
        # Remain alive and keep membership while delayed transport and recovery
        # deliver the retained stream. The job controls finite stop separately.
        sealed = set()
        while not (path / "stop.json").exists():
            if args.role == "receive":
                with suppress(TimeoutError):
                    raw = await asyncio.wait_for(endpoint.frames.get(), INTAKE_POLL_SECONDS)
                    direction, frames = unpack(raw)
                    if direction != DOWNLINK:
                        raise ValueError("Meter expected downlink media")
                    for b, seq, _, payload in frames:
                        if b != burst:
                            decoder.close()
                            decoder, burst = Opus(), b
                        output.write(decoder.decode(payload))
                        evidence.add("consumed", burst=b, sequence=seq)
                while not endpoint.messages.empty():
                    message = endpoint.messages.get_nowait()
                    if message["type"] == "burst_sealed":
                        sealed.add(message["burst_id"])
                # Endpoint.read queues media before the matching seal. Drain
                # that prefix even if the sender finishes before the decoder.
                done = path / "client-done.json"
                if endpoint.frames.empty() and sealed and done.exists() and not (path / "meter-output-done.json").exists():
                    final = json.loads(done.read_bytes())["burst_id"]
                    if final in sealed:
                        save(path / "meter-output-done.json", dict(burst_id=final))
            else:
                await asyncio.sleep(INTAKE_POLL_SECONDS)
    finally:
        output.close()
        evidence.close()
        decoder.close()
    raw = (path / "meter-output.s16le").read_bytes()
    save(
        path / "meter-output.json",
        dict(
            format=PCM_FORMAT,
            tap="software-consumption",
            samples=len(raw) // SAMPLE_BYTES,
            sha256=hashlib.sha256(raw).hexdigest(),
            closed=True,
            lost=0,
        ),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for field in ("role", "url", "channel", "path", "case", "arm", "observer"):
        p.add_argument("--" + field, required=True)
    asyncio.run(run(p.parse_args()))
