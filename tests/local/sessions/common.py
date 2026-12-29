"""Standalone meter primitives; never imports a product client."""
import array
import ctypes as C
import hashlib
import json
import math
from pathlib import Path
import struct
import time
import uuid

SUBPROTOCOL = 'zenptt.v5'
MEDIA_VERSION = 5
UPLINK = 1
DOWNLINK = 2
MAX_MESSAGE_BYTES = 4096
MAX_OPUS_PACKET_BYTES = 1275
MAX_FRAMES_PER_MESSAGE = 50
MEDIA_HEADER = struct.Struct('!BB16sIH')
FRAME_HEADER = struct.Struct('!QH')
FRAME_DURATION_MS = 20
HEARTBEAT_INTERVAL_DIVISOR = 6
PONG_TIMEOUT_DIVISOR = 3
OPUS_TARGET_BITRATE_BPS = 16_000

RATE = 48_000
SAMPLE_BYTES = 2
FRAME = RATE * FRAME_DURATION_MS // 1000
PCM_FORMAT = f's16le/{RATE}/mono'
FREQUENCIES = [900, 1500, 2100, 2700, 3300, 3900]
FIXTURE_AMPLITUDE = 10_000


def save(path, value):
    path = Path(path)
    if path.exists():
        raise FileExistsError(path)
    temporary = path.with_name(path.name + '.publishing')
    with temporary.open('x', encoding='utf-8') as f:
        json.dump(value, f, indent=2)
        f.write('\n')
    # One writer owns each named artifact. Publish only complete JSON so a
    # readiness reader cannot observe a newly created but still empty file.
    temporary.rename(path)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def mono():
    return time.monotonic_ns()


def pcm(frequency):
    return array.array('h', [round(FIXTURE_AMPLITUDE * math.sin(2 * math.pi * frequency * i / RATE))
                             if frequency else 0 for i in range(FRAME)]).tobytes()


def packet(burst, sequence, stamp, payload, direction=UPLINK):
    return (MEDIA_HEADER.pack(MEDIA_VERSION, direction, uuid.UUID(burst).bytes, sequence, 1)
            + FRAME_HEADER.pack(stamp, len(payload)) + payload)


def unpack(raw):
    if not MEDIA_HEADER.size < len(raw) <= MAX_MESSAGE_BYTES:
        raise ValueError('Invalid media length')
    version, direction, burst, first, count = MEDIA_HEADER.unpack_from(raw)
    if (version != MEDIA_VERSION or direction not in (UPLINK, DOWNLINK)
            or not 1 <= count <= MAX_FRAMES_PER_MESSAGE or first + count > (1 << 32) - 1):
        raise ValueError('Invalid media header')
    pos = MEDIA_HEADER.size
    frames = []
    for sequence in range(first, first + count):
        if len(raw) - pos < FRAME_HEADER.size:
            raise ValueError('Truncated media frame header')
        stamp, size = FRAME_HEADER.unpack_from(raw, pos)
        pos += FRAME_HEADER.size
        payload = raw[pos:pos + size]
        if not 1 <= size <= MAX_OPUS_PACKET_BYTES or len(payload) != size:
            raise ValueError('Truncated media frame')
        frames.append((str(uuid.UUID(bytes=burst)), sequence, stamp, payload))
        pos += size
    if pos != len(raw):
        raise ValueError('Trailing media bytes')
    return direction, frames


class Capture:
    def __init__(self, path):
        self.path = Path(path)
        self.f = self.path.open('x', encoding='utf-8')
        self.count = 0
        self.lost = 0

    def add(self, event, *, observed_ns=None, **values):
        if self.count >= 100000:
            self.lost += 1
            raise RuntimeError('Capture capacity exceeded')
        self.f.write(json.dumps(dict(position=self.count, monotonic_ns=mono() if observed_ns is None else observed_ns,
                                    event=event, **values)) + '\n')
        self.count += 1

    def close(self):
        import os
        self.f.flush()
        os.fsync(self.f.fileno())
        self.f.close()
        save(str(self.path) + '.receipt.json', dict(records=self.count, lost=self.lost,
                                                  sha256=digest(self.path), closed=True))


class Opus:
    def __init__(self):
        self.lib = C.CDLL('libopus.so.0')
        for name, result, args in [
            ('opus_encoder_create', C.c_void_p, [C.c_int, C.c_int, C.c_int, C.POINTER(C.c_int)]),
            ('opus_decoder_create', C.c_void_p, [C.c_int, C.c_int, C.POINTER(C.c_int)]),
            ('opus_encode', C.c_int, [C.c_void_p, C.c_void_p, C.c_int, C.c_void_p, C.c_int]),
            ('opus_decode', C.c_int, [C.c_void_p, C.c_void_p, C.c_int, C.c_void_p, C.c_int, C.c_int]),
            ('opus_encoder_destroy', None, [C.c_void_p]),
            ('opus_decoder_destroy', None, [C.c_void_p])]:
            f = getattr(self.lib, name)
            f.restype, f.argtypes = result, args
        self.lib.opus_encoder_ctl.restype = C.c_int
        self.lib.opus_encoder_ctl.argtypes = [C.c_void_p, C.c_int, C.c_int]
        error = C.c_int()
        self.encoder = self.lib.opus_encoder_create(RATE, 1, 2049, C.byref(error))
        if error.value:
            raise RuntimeError('Opus encoder creation failed')
        for request, value in [(4002, OPUS_TARGET_BITRATE_BPS), (4006, 1), (4020, 1)]:
            if self.lib.opus_encoder_ctl(self.encoder, request, value):
                raise RuntimeError('Opus constrained VBR configuration failed')
        self.decoder = self.lib.opus_decoder_create(RATE, 1, C.byref(error))
        if error.value:
            raise RuntimeError('Opus decoder creation failed')

    def encode(self, raw):
        out = C.create_string_buffer(MAX_OPUS_PACKET_BYTES)
        n = self.lib.opus_encode(self.encoder, raw, FRAME, out, len(out))
        if n <= 0:
            raise RuntimeError('Opus encode failed')
        return out.raw[:n]

    def decode(self, packet):
        out = C.create_string_buffer(FRAME * SAMPLE_BYTES)
        n = self.lib.opus_decode(self.decoder, packet, len(packet), out, FRAME, 0)
        if n != FRAME:
            raise RuntimeError('Opus decode did not produce 20 ms')
        return out.raw

    def close(self):
        self.lib.opus_encoder_destroy(self.encoder)
        self.lib.opus_decoder_destroy(self.decoder)
