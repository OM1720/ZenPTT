"""Additional strict raw parsing boundaries, independent of the production encoder."""
import pytest

from zenptt_headless.protocol import parse_control


def test_integral_decimal_is_exact_and_safe():
    raw = '{"type":"pong","id":1.0,"client_send_ms":9007199254740991.0,"server_receive_ms":1,"server_send_ms":1}'
    assert parse_control(raw)['client_send_ms'] == 9007199254740991
    with pytest.raises(ValueError):
        parse_control(raw.replace('9007199254740991.0','9007199254740991.1'))


def test_duplicate_keys_and_nonfinite_rejected_without_coercion():
    for raw in ('{"type":"error","code":"invalid_message","code":"internal_error","message":"x"}',
                '{"type":"pong","id":NaN,"client_send_ms":0,"server_receive_ms":0,"server_send_ms":0}'):
        with pytest.raises(ValueError):
            parse_control(raw)


def test_oversized_utf8_control_rejected():
    with pytest.raises(ValueError):
        parse_control('{"type":"error","code":"invalid_message","message":"'+'\u20ac'*1400+'"}')
