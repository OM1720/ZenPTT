"""Headless public codec boundaries; literal conformance lives in test_protocol_v5_wire."""
import pytest

from zenptt_headless.protocol import (AudioFrame, MediaEnvelope, encode_media, parse_control,
                                     DOWNLINK, decode_control)
from v5_helpers import ID


def test_server_parser_cannot_accept_client_command():
    with pytest.raises(ValueError):
        parse_control('{"type":"disconnect"}')
    assert decode_control('{"type":"disconnect"}',direction='client') == {'type':'disconnect'}


def test_media_encoder_requires_immutable_frames_payloads_and_safe_labels():
    for frames in ([AudioFrame(0,b'a')], (AudioFrame(0,bytearray(b'a')),),
                   (AudioFrame(2**53,b'a'),), (AudioFrame(2,b'a'),AudioFrame(1,b'b'))):
        with pytest.raises(ValueError):
            encode_media(MediaEnvelope(DOWNLINK,ID,0,frames))


def test_v4_catalog_and_negotiation_are_not_accepted():
    from zenptt_headless.protocol import SUBPROTOCOL, VERSION
    assert SUBPROTOCOL == 'zenptt.v5' and VERSION == 5
    with pytest.raises(ValueError):
        parse_control('{"type":"pong","id":1,"sent_at_ms":2}')
