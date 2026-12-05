"""Controlled parser, custody and recovery boundaries used by client admission."""
import json

import pytest

from zenptt_headless.protocol import AudioFrame, MediaEnvelope, DOWNLINK, encode_media
from v5_helpers import ID, Socket, client, snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['malformed', 'wrong_direction', 'conflict'])
async def test_downlink_validation_atom_preserves_custody_across_recovery(fault):
    c, _ = client()
    context = c._attach_transport(Socket([json.dumps(snapshot())]))

    def media(sequence, payload=None):
        packet = bytes([sequence + 1]) if payload is None else payload
        return encode_media(MediaEnvelope(DOWNLINK, ID, sequence, (AudioFrame(10000 + sequence, packet),)))

    def control(kind, **values):
        return json.dumps(dict(type=kind, burst_id=ID, burst_index=0, **values))

    try:
        assert await c._handshake(context)
        context.socket.inbound = [control('burst_started'), media(0)]
        await c._receive_loop(context)
        invalid = (media(1)[:-1] if fault == 'malformed' else
                   bytes([5, 1]) + media(1)[2:] if fault == 'wrong_direction' else media(0, b'changed'))
        context.socket.inbound = [invalid]
        with pytest.raises(ValueError):
            await c._receive_loop(context)
        assert c._listen_cursor == c._assembler.cursor == (0, 1)
        assert c._assembler._burst.decoder.count == 1
        c._detach_transport(context)
        context = c._attach_transport(Socket([json.dumps(snapshot(generation=2))]))
        assert await c._handshake(context)
        assert context.socket.controls()[-1] == dict(type='listen', burst_index=0, next_sequence=1)
        context.socket.inbound = [media(0), media(1), media(2), control(
            'burst_sealed', result='complete', final_next_sequence=3, resolved_next_sequence=3)]
        await c._receive_loop(context)
        event = await c.receive()
        assert event.audio.chunks == tuple(bytes([n]) * 640 for n in (1, 2, 3))
        assert c._listen_cursor == (1, 0)
        assert c._events.empty()
    finally:
        await c.stop()
