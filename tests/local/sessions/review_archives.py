"""Read the registered local archives only. Print the review evidence as JSON."""
from array import array
import base64
from collections import defaultdict
from functools import lru_cache
import hashlib
import io
import json
from pathlib import Path
import shutil
import statistics
import struct
import subprocess
import tarfile
import uuid


ROOT = Path(__file__).resolve().parent
FFMPEG = shutil.which("ffmpeg")


def ogg_page(packet, index, flags, granule):
    # These archived single-frame packets all fit one Ogg lacing entry.
    assert len(packet) < 255
    page = bytearray(struct.pack("<4sBBqIIIBB", b"OggS", 0, flags, granule, 1,
                                 index, 0, 1, len(packet)) + packet)
    crc = 0
    for byte in page:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ (0x04C11DB7 if crc & 0x80000000 else 0)) & 0xffffffff
    struct.pack_into("<I", page, 22, crc)
    return page


@lru_cache(maxsize=128)
def decoded(packets):
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, 1, 0, 48000, 0, 0)
    stream = ogg_page(head, 0, 2, 0) + ogg_page(b"OpusTags" + bytes(8), 1, 0, 0)
    for i, packet in enumerate(packets):
        stream += ogg_page(packet, i + 2, 4 if i == len(packets) - 1 else 0, (i + 1) * 960)
    value = subprocess.run([FFMPEG, "-v", "error", "-c:a", "libopus", "-i", "pipe:0",
                            "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1"],
                           input=stream, capture_output=True, check=True, timeout=30).stdout
    assert len(value) == len(packets) * 1920
    return tuple(value[i:i + 1920] for i in range(0, len(value), 1920))
