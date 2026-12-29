"""Real Opus resume and independent QRZ-oracle checks in the pinned Linux image."""

import asyncio
from array import array
from dataclasses import asdict
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import random

from zenptt_headless.client import ClientConfig, HeadlessClient
from zenptt_headless.codec import OpusDecoder, OpusEncoder
from zenptt_headless.protocol import AudioFrame, AudioPolicy, DOWNLINK, MediaEnvelope, encode_media

from test import assert_qrz_audio, energy_envelope

BURST_ID = "11111111-1111-4111-8111-111111111111"
NEXT_ID = "22222222-2222-4222-8222-222222222222"
INCARNATION = "33333333-3333-4333-8333-333333333333"


def retain_pcm(name, reference, received, **identity):
    """Keep observed bytes before assertions, including the expected corruptions."""
    directory = os.environ.get('ZENPTT_V5_NATIVE_DIRECTORY')
    if not directory:
        return
    path = Path(directory) / name
    path.mkdir(parents=True)
    files = {}
    for role, raw in (('reference', reference), ('received', received)):
        output = path / (role + '.pcm')
        with output.open('xb') as stream:
            stream.write(raw)
        files[role] = dict(path=output.name, sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
    with (path / 'binding.json').open('x') as stream:
        json.dump(dict(schema=1, media_protocol='zenptt.v5', case=name, format='s16le-mono',
            rate=16000, files=files, **identity), stream, indent=2, sort_keys=True)


def downlink(burst_id, first, packets):
    return encode_media(MediaEnvelope(DOWNLINK, burst_id, first, tuple(
        AudioFrame(10000 + first + index, packet) for index, packet in enumerate(packets))))


def encode(pcm):
    encoder = OpusEncoder()
    try:
        pcm += bytes((-len(pcm)) % 640)
        return [encoder.encode(pcm[offset:offset+640]) for offset in range(0, len(pcm), 640)]
    finally:
        encoder.close()


def decode(packets):
    decoder = OpusDecoder()
    try:
        return b"".join(decoder.decode(packet) for packet in packets)
    finally:
        decoder.close()


class Socket:
    def __init__(self, messages=(), *, generation=2):
        self.messages = messages
        self.writes = []
        self.generation = generation

    async def send(self, message):
        self.writes.append(json.loads(message))

    async def recv(self):
        return json.dumps({
            "type": "snapshot", "channel": "TEST", "member_id": NEXT_ID,
            "resume_token": "token", "generation": self.generation, "channel_incarnation_id": INCARNATION,
            "revision": 1, "participant_count": 2, "eligible_from_index": 0,
            "next_burst_index": 1, "audio_policy": asdict(AudioPolicy()), "floor": None,
            "last_request_seq": 0,
        })

    async def __aiter__(self):
        for message in self.messages:
            yield message if isinstance(message, bytes) else json.dumps(message)


async def verify_resume_decoder(reset_decoder=False):
    pcm = array("h", (round(6000 * math.sin(i * (0.08 + i / 500000)))
                      for i in range(30 * 320))).tobytes()
    packets = encode(pcm)
    expected = decode(packets)
    client = HeadlessClient(ClientConfig("ws://test"))
    start = {"type": "burst_started", "burst_id": BURST_ID, "burst_index": 0}
    first = client._attach_transport(Socket([start, downlink(BURST_ID, 0, packets[:10])], generation=1))
    assert await client._handshake(first)
    await client._receive_loop(first)
    assert client._listen_cursor == (0, 10)
    original_decoder = client._assembler._burst.decoder
    client._detach_transport(first)
    socket = Socket()
    resumed = client._attach_transport(socket)
    assert await client._handshake(resumed)
    assert client.session_epoch == 0
    assert socket.writes[-1] == {"type": "listen", "burst_index": 0, "next_sequence": 10}
    assert client._assembler._burst.decoder is original_decoder
    decoder_preserved_at_resume = client._assembler._burst.decoder is original_decoder
    if reset_decoder:
        original_decoder.close()
        client._assembler._burst.decoder = OpusDecoder()
    seal = {"type": "burst_sealed", "burst_id": BURST_ID, "burst_index": 0,
            "final_next_sequence": len(packets), "resolved_next_sequence": len(packets),
            "result": "complete"}
    try:
        socket.messages = [start, downlink(BURST_ID, 9, packets[9:]), seal]
        await client._receive_loop(resumed)
        result = await client.receive()
        received = b''.join(result.audio.iter_chunks())
        retain_pcm('reset-decoder' if reset_decoder else 'resume', expected, received,
            burst_id=BURST_ID, incarnation=INCARNATION, first_sequence=result.first_sequence,
            final_next_sequence=len(packets), session_epoch=result.session_epoch,
            losses=list(result.losses), decode_errors=list(result.decode_errors),
            packets=[base64.b64encode(packet).decode() for packet in packets],
            resume_next_sequence=10, resumed_first_sequence=9,
            decoder_preserved_at_resume=decoder_preserved_at_resume,
            decoder_released=original_decoder._state is None)
        assert received == expected, "Resumed PCM differs from continuous decoding"
        assert (result.first_sequence, result.session_epoch, result.losses, result.decode_errors) == (0, 0, (), ())
        assert client._events.empty()
        assert original_decoder._state is None

        socket.messages = [
            {**start, "burst_id": NEXT_ID, "burst_index": 1},
            downlink(NEXT_ID, 0, packets),
            {**seal, "burst_id": NEXT_ID, "burst_index": 1},
        ]
        await client._receive_loop(resumed)
        independent = await client.receive()
        independent_pcm = b''.join(independent.audio.iter_chunks())
        retain_pcm('new-burst', expected, independent_pcm, burst_id=NEXT_ID, incarnation=INCARNATION,
            first_sequence=independent.first_sequence, final_next_sequence=len(packets),
            session_epoch=independent.session_epoch, losses=list(independent.losses),
            decode_errors=list(independent.decode_errors))
        assert independent_pcm == expected, "Independent burst reused the old decoder state"
    finally:
        client._detach_transport(resumed)
        await client.stop()


def verify_qrz_oracle():
    reference = Path("/audio/QRZ.pcm").read_bytes()
    padded = reference + bytes((-len(reference)) % 640)
    decoded = decode(encode(reference))
    retain_pcm('qrz-positive', reference, decoded)
    positive = assert_qrz_audio(reference, decoded)
    print(f"QRZ positive control passed: correlation={positive:.6f}")
    quieter = array("h", (value // 2 for value in array("h", padded))).tobytes()
    shifted = bytes(160) + decode(encode(quieter))[:-160]
    retain_pcm('qrz-gain-delay', reference, shifted)
    assert_qrz_audio(reference, shifted)
    print("QRZ gain and delay positive control passed")
    wrong_tone, noise = array("h"), array("h")
    rng = random.Random(172)
    for mean in energy_envelope(padded):
        amplitude = round(mean)
        wrong_tone.extend(amplitude if i % 4 < 2 else -amplitude for i in range(320))
        noise.extend(rng.randint(-min(32767, 2*amplitude), min(32767, 2*amplitude)) for _ in range(320))
    fragments = [padded[offset:offset+640] for offset in range(0, len(padded), 640)]
    rng.shuffle(fragments)
    controls = {
        "wrong-tone": wrong_tone.tobytes(), "noise": noise.tobytes(),
        "reordered": b"".join(fragments), "silence": bytes(len(padded)),
        "truncated": padded[:-640],
    }
    for name, pcm in controls.items():
        decoded = decode(encode(pcm))
        retain_pcm('qrz-' + name, reference, decoded)
        try:
            assert_qrz_audio(reference, decoded)
        except AssertionError:
            print(f"QRZ negative control rejected: {name}")
        else:
            raise AssertionError(f"QRZ oracle accepted {name}")


async def main():
    await verify_resume_decoder()
    try:
        await verify_resume_decoder(reset_decoder=True)
    except AssertionError as error:
        assert str(error) == "Resumed PCM differs from continuous decoding"
    else:
        raise AssertionError("Decoder reset negative control was not detected")
    print("Real Opus resume, deduplication, and independent-burst checks passed")
    verify_qrz_oracle()


if __name__ == "__main__":
    asyncio.run(main())
