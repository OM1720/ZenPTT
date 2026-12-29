"""Verify two real public ECHO exchanges from an existing installed delivery."""

import argparse
import asyncio
from contextlib import asynccontextmanager, closing
import ctypes
import ctypes.util
from dataclasses import asdict
import hashlib
import json
import math
import os
from pathlib import Path
import runpy
import ssl
import struct
import sys
import time
import traceback
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from zenptt_headless.client import ClientConfig, HeadlessClient
from zenptt_headless.codec import OpusDecoder, OpusEncoder
from zenptt_headless.elapsed import elapsed_ms
from zenptt_headless.protocol import SUBPROTOCOL
from zenptt_headless.types import FRAME_SAMPLES, PcmAudio, ReceivedBurst, SAMPLE_RATE


ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "acceptance/artifacts"
PIPELINE = runpy.run_path(str(ROOT / "scripts/delivery-pipeline.py"))
REQUEST = runpy.run_path(str(ROOT / "scripts/deployment-probes.py"))["request"]
ENDPOINT_CHECKS = {"trusted_https", "health", "release", "apk_hash", "apk_range", "web_content", "wss_v5"}
RELEASE_FIELDS = ("version_code", "version_name", "sha256", "size_bytes")
FRAMES = 25
WINDOWS_OPUS = ROOT / (
    "private/tools/opus/1.5.2/opus-1.5.2-1-x64-windows-ws/installed/x64-windows/bin/opus.dll"
)
WINDOWS_OPUS_SHA256 = "d3985f8f6dd5b3698f6f3276d840252bab31e3945ac0f85377d06ee74dd82a59"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, value):
    data = (json.dumps(value, indent=2) + "\n").encode()
    with path.open("xb") as stream:
        stream.write(data)
    return digest(data)


def deployment(run):
    read = PIPELINE["read"]
    result, installed, local, checks = (
        read(run / name) for name in ("result.json", "installed.json", "local/result.json", "endpoints.json")
    )
    candidate_dir = Path(result["candidate"]).resolve(strict=True)
    if candidate_dir.parent != ROOT / "dist/candidates":
        raise ValueError("Deployment candidate must come from dist/candidates")
    candidate = read(candidate_dir / "candidate.json")
    if (result["status"] != "deployed" or result["dispatch_attempted"] is not True
            or installed["status"] != "passed" or installed["installer_exit"] != 0
            or installed["files"] != candidate["files"] or installed["release"] != candidate["release"]
            or installed["release"]["sha256"] != installed["files"]["zenptt.apk"]
            or local["status"] != "passed" or local["source_sha256"] != candidate["source_sha256"]
            or set(checks) != ENDPOINT_CHECKS or not all(checks[key] is True for key in ENDPOINT_CHECKS)):
        raise ValueError("Deployment observations differ from the candidate")
    if PIPELINE["verify_retained"](ROOT, candidate) != candidate_dir / "package":
        raise ValueError("Candidate package directory differs from the deployment")
    base = result["target"]["base_url"]
    origin = urlsplit(base)
    if (origin.scheme != "https" or not origin.hostname or origin.path
            or origin.query or origin.fragment or origin.username or origin.password):
        raise ValueError("The deployment must name a trusted HTTPS origin")
    binding = {
        "commit": local["head"], "source_sha256": local["source_sha256"], "release_run_id": run.name,
        "deployed_files": installed["files"],
        "release_result_sha256": digest((run / "result.json").read_bytes()),
        "endpoints_sha256": digest((run / "endpoints.json").read_bytes()),
    }
    return base, installed["release"], binding


def observe_release(base, expected):
    status, _, body = REQUEST(base, "/app/latest", 16_384, {"Cache-Control": "no-cache"})
    observed = json.loads(body)
    if status != 200 or any(observed.get(key) != expected[key] for key in RELEASE_FIELDS):
        raise ValueError("Public release metadata differs from the installed candidate")
    return {key: observed[key] for key in RELEASE_FIELDS}


def codec_info():
    if sys.platform == "win32" and WINDOWS_OPUS.is_file():
        if digest(WINDOWS_OPUS.read_bytes()) != WINDOWS_OPUS_SHA256:
            raise ValueError("Local pinned libopus DLL differs")
        os.environ["PATH"] = str(WINDOWS_OPUS.parent) + os.pathsep + os.environ.get("PATH", "")
    library = ctypes.util.find_library("opus")
    if not library:
        raise RuntimeError("The ECHO probe requires libopus on the headless Python library search path")
    codec = ctypes.CDLL(library)
    codec.opus_get_version_string.restype = ctypes.c_char_p
    info = {"version": codec.opus_get_version_string().decode()}
    if Path(library).is_file():
        info["sha256"] = digest(Path(library).read_bytes())
    return info


def reference_pass(audio):
    with closing(OpusEncoder()) as encoder, closing(OpusDecoder()) as decoder:
        return PcmAudio(b"".join(decoder.decode(encoder.encode(frame)) for frame in audio.iter_frames()))


class Observation:
    def __init__(self):
        self.echo_ready = asyncio.Event()
        self.sockets = []
        self.pongs = []


class ObservedSocket:
    def __init__(self, socket, observation):
        self.socket = socket
        self.observation = observation

    def __getattr__(self, name):
        return getattr(self.socket, name)

    def _observe(self, data):
        if isinstance(data, str):
            message = json.loads(data)
            kind = message.get("type")
            if kind in {"snapshot", "channel_state"} and message.get("participant_count") == 2:
                self.observation.echo_ready.set()
            elif kind == "pong":
                self.observation.pongs.append({
                    "id": message["id"], "elapsed_ms": elapsed_ms() - message["client_send_ms"],
                })
        return data

    async def recv(self):
        return self._observe(await self.socket.recv())

    async def __aiter__(self):
        async for message in self.socket:
            yield self._observe(message)


async def probe(endpoint, output):
    observation = Observation()
    origin = urlsplit(endpoint)
    tls = ssl.create_default_context()

    @asynccontextmanager
    async def connector(url, **options):
        async with connect(url, **(options | {"ssl": tls, "close_timeout": 2})) as socket:
            observation.sockets.append(socket)
            if (socket.request.path != origin.path or socket.request.headers["Host"] != origin.netloc
                    or socket.transport.get_extra_info("ssl_object").server_hostname != origin.hostname):
                raise ValueError("ECHO socket connected to a different public endpoint")
            yield ObservedSocket(socket, observation)

    client = HeadlessClient(ClientConfig(server_url=endpoint, channel="ECHO"), connector=connector)
    exchanges = []
    try:
        await client.start()
        await asyncio.wait_for(observation.echo_ready.wait(), 15)
        for number, frequency in enumerate((424, 711), 1):
            samples = [round(5500 * math.sin(index * 2 * math.pi * frequency / SAMPLE_RATE))
                       for index in range(FRAME_SAMPLES * FRAMES)]
            audio = PcmAudio(struct.pack(f"<{len(samples)}h", *samples))
            expected = b"".join(reference_pass(reference_pass(audio)).iter_chunks())
            (output / f"reference-{number}.pcm").write_bytes(expected)
            started = time.perf_counter_ns()
            sent = await asyncio.wait_for(client.send_audio(audio), 20)
            sent_at = time.perf_counter_ns()
            write_json(output / f"send-{number}.json", asdict(sent))
            if (sent.status, sent.source_result, sent.final_next_sequence) != ("sent", "complete", FRAMES):
                raise ValueError(f"ECHO did not receive complete input {number}")
            reply = await asyncio.wait_for(client.receive(), 20)
            received_at = time.perf_counter_ns()
            if (not isinstance(reply, ReceivedBurst) or not reply.complete_local_audio
                    or reply.final_next_sequence != FRAMES or reply.burst_id == sent.burst_id):
                raise ValueError(f"Incomplete or unrelated reply for ECHO exchange {number}")
            received = b"".join(reply.audio.iter_chunks())
            (output / f"received-{number}.pcm").write_bytes(received)
            if received != expected:
                raise ValueError(f"ECHO {number} differs from its PCM reference")
            exchanges.append({
                "number": number, "reply_burst_id": reply.burst_id, "exact_decoded_match": True,
                "reply_pcm_sha256": digest(received), "frames": FRAMES,
                "send_ms": (sent_at - started) / 1e6, "round_trip_ms": (received_at - started) / 1e6,
            })
    finally:
        try:
            await asyncio.wait_for(client.stop(), 10)
        finally:
            write_json(output / "transport.json", {
                "connections": [{"subprotocol": item.subprotocol, "close_code": item.close_code}
                                for item in observation.sockets],
                "pongs": observation.pongs,
            })
    sockets = observation.sockets
    if len(sockets) != 1 or (sockets[0].subprotocol, sockets[0].close_code) != (SUBPROTOCOL, 1000):
        raise ValueError("Both ECHO exchanges must use one v5 socket with a normal close")
    if len({item["reply_burst_id"] for item in exchanges}) != len(exchanges):
        raise ValueError("ECHO exchanges did not produce two distinct replies")
    return exchanges


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deployed_run", type=Path)
    parser.add_argument("output", type=Path, help="Fresh evidence directory under acceptance/artifacts")
    args = parser.parse_args()
    run, output = args.deployed_run.resolve(strict=True), args.output.resolve()
    allowed = (ARTIFACTS / "releases", ARTIFACTS / "accepted-versions/evidence" / run.name / "releases")
    if run.parent not in allowed or not output.is_relative_to(ARTIFACTS):
        parser.error("Use a deployed run and output directory from this checkout's acceptance/artifacts")
    base, release, binding = deployment(run)
    endpoint = "wss://" + urlsplit(base).netloc + "/ws"
    output.mkdir()
    try:
        codec = codec_info()
        before = observe_release(base, release)
        exchanges = asyncio.run(probe(endpoint, output))
        after = observe_release(base, release)
        result = {
            "status": "passed", "mode": "public-echo", "protocol": SUBPROTOCOL, "endpoint": endpoint,
            "reconnects": 0, "close_code": 1000, "binding": binding, "exchanges": exchanges,
            "codec": codec, "public_release_before": before, "public_release_after": after,
        }
        sha256 = write_json(output / "result.json", result)
        write_json(output / "verification.json", {
            "status": "passed", "result_sha256": sha256, "exchanges": len(exchanges),
        })
    except Exception:
        (output / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
        raise
    print(output / "verification.json")


if __name__ == "__main__":
    main()
