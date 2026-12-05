"""Blind downstream-output and causal-time reader. No endpoint/oracle imports."""
import array
import json
import statistics

from read_originals import load, media, records, sha
import base64


def locate(candidate, right):
    cursor, found = 0, []
    for frame in candidate:
        pcm = bytes.fromhex(frame['pcm'])
        position = right.find(pcm, cursor)
        if position < 0 or position % 2 or any(right[cursor:position]):
            return None
        found.append(dict(sequence=frame['sequence'], first=position // 2, next=(position + len(pcm)) // 2))
        cursor = position + len(pcm)
    return found if not any(right[cursor:]) else None


