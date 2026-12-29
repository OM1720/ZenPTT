"""Independent byte-exact reference decode at the Headless consumer sample rate."""

import ctypes
import ctypes.util
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def native_decode(packets, name):
    """Independently decode original Opus packets at the public consumer's native rate."""
    lib = ctypes.CDLL(name)
    error = ctypes.c_int()
    lib.opus_decoder_create.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.opus_decoder_create.restype = ctypes.c_void_p
    lib.opus_decode.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int16),
        ctypes.c_int,
        ctypes.c_int,
    ]
    lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
    decoder = lib.opus_decoder_create(16000, 1, ctypes.byref(error))
    if not decoder or error.value:
        raise ValueError("Independent native decoder unavailable")
    try:
        samples = (ctypes.c_int16 * 320)()
        blocks = []
        for packet in packets:
            if lib.opus_decode(decoder, packet, len(packet), samples, 320, 0) != 320:
                raise ValueError("Incomplete native 20 ms Opus frame")
            blocks.append(bytes(samples))
        return blocks
    finally:
        lib.opus_decoder_destroy(decoder)


@lru_cache(maxsize=1)
def reader_image():
    recipe = Path(__file__).resolve().parents[3] / "headless"
    image = subprocess.check_output(
        ["docker", "build", "--pull=false", "-q", str(recipe)], text=True, timeout=600
    ).strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("Expected immutable native reader image")
    return image


@lru_cache(maxsize=32)
def decode(packets):
    name = os.environ.get("ZENPTT_METER_OPUS_LIBRARY") or ctypes.util.find_library(
        "opus"
    )
    if name:
        return native_decode(packets, name)
    program = str(Path(__file__).resolve()) + ":/reader.py:ro"
    raw = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network=none",
            "-v",
            program,
            reader_image(),
            "python",
            "/reader.py",
        ],
        input=json.dumps([p.hex() for p in packets]).encode(),
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout
    if len(raw) != 640 * len(packets):
        raise ValueError("Incomplete independent native decode")
    return tuple(raw[i : i + 640] for i in range(0, len(raw), 640))


if __name__ == "__main__":
    packets = [bytes.fromhex(p) for p in json.load(sys.stdin)]
    sys.stdout.buffer.write(b"".join(native_decode(packets, "libopus.so.0")))
