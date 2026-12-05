"""Independent offline reader. Does not import endpoint, codec or expectation code.

Reports observations first. An independent caller compares with frozen answers.
All interval ranks are calculated separately for lower and upper endpoints.
"""
import array
import base64
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys
import uuid


def load(path):
    return json.loads(Path(path).read_bytes())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def records(path, allow_loss=False):
    receipt = load(str(path) + '.receipt.json')
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
    assert receipt['sha256'] == sha(path) and receipt['closed']
    assert receipt['records'] == len(rows) and (allow_loss or receipt['lost'] == 0)
    assert [r['position'] for r in rows] == list(range(len(rows)))
    return rows


def media(raw, *, direction=None, max_frames=0xffffffff):
    if not 24 <= len(raw) <= 4096 or raw[0] != 5 or raw[1] not in (1, 2):
        raise ValueError("Invalid v5 media envelope")
    if direction is not None and raw[1] != direction:
        raise ValueError("Unexpected media direction")
    burst = str(uuid.UUID(bytes=raw[2:18]))
    first = int.from_bytes(raw[18:22], 'big')
    count = int.from_bytes(raw[22:24], 'big')
    if not 1 <= count <= 50 or first + count > min(max_frames, 0xffffffff):
        raise ValueError("Invalid media sequence extent")
    pos = 24
    result = []
    for seq in range(first, first + count):
        timestamp = int.from_bytes(raw[pos:pos + 8], 'big')
        size = int.from_bytes(raw[pos + 8:pos + 10], 'big')
        pos += 10
        if not 1 <= size <= 1275 or pos + size > len(raw):
            raise ValueError("Invalid media entry length")
        if timestamp > 2**53 - 1 or (result and timestamp < result[-1]['timestamp']):
            raise ValueError("Invalid media timestamp")
        result.append(dict(burst=burst, sequence=seq, timestamp=timestamp,
                           payload=raw[pos:pos + size].hex()))
        pos += size
    if pos != len(raw):
        raise ValueError("Trailing media bytes")
    return result
