# Checks public control errors and connection behavior for invalid or out-of-order requests.
# Verifies rejection of an unsupported WebSocket protocol version.
import json

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import create_app
from app.protocol import MAX_MESSAGE_BYTES
from tests.helpers import audio_message

SUBPROTOCOLS = ["zenptt.v5"]


@pytest.mark.parametrize(
    "message",
    [
        pytest.param({}, id="empty-object"),
        pytest.param([], id="array"),
        pytest.param({"type": "unknown"}, id="unknown-type"),
        pytest.param({"type": "join"}, id="missing-channel"),
        pytest.param({"type": "join", "channel": "ROOM", "extra": True}, id="extra-join-field"),
        pytest.param({"type": "ptt_request", "request_id": "one"}, id="legacy-ptt-request"),
        pytest.param({"type": "ptt_request", "request_seq": 0,
                      "clock_sample": {"id": 1, "client_receive_ms": 10_000}}, id="zero-request-seq"),
        pytest.param({"type": "listen", "burst_index": -1, "next_sequence": 0}, id="negative-listen-index"),
        pytest.param({"type": "burst_end", "burst_id": "bad", "outcome": "complete"}, id="invalid-burst-end"),
        pytest.param({"type": "ping", "id": "1", "client_send_ms": 1}, id="string-ping-id"),
        pytest.param({"type": "disconnect", "extra": True}, id="extra-disconnect-field"),
    ],
)
def test_invalid_control_returns_stable_error_and_connection_survives(message, clocked_app) -> None:
    with TestClient(clocked_app) as client:
        with client.websocket_connect("/ws", subprotocols=SUBPROTOCOLS) as socket:
            socket.send_text(json.dumps(message))
            assert socket.receive_json() == {
                "type": "error",
                "code": "invalid_message",
                "message": "Invalid message",
            }
            socket.send_json({"type": "ping", "id": 7, "client_send_ms": 9})
            pong = socket.receive_json()
            assert {k: pong[k] for k in ("type", "id", "client_send_ms")} == {"type": "pong", "id": 7, "client_send_ms": 9}
            assert pong["server_receive_ms"] < pong["server_send_ms"]


def test_oversized_json_and_invalid_binary_are_rejected_without_disconnect() -> None:
    oversized = json.dumps({"type": "join", "channel": "A" * MAX_MESSAGE_BYTES})
    with TestClient(create_app()) as client:
        with client.websocket_connect("/ws", subprotocols=SUBPROTOCOLS) as socket:
            socket.send_text(oversized)
            assert socket.receive_json()["code"] == "invalid_message"
            socket.send_bytes(b"not-an-audio-frame")
            assert socket.receive_json()["code"] == "invalid_message"
            socket.send_json({"type": "ping", "id": 1, "client_send_ms": 2})
            assert socket.receive_json()["type"] == "pong"


def test_actions_before_join_and_duplicate_join_have_stable_errors() -> None:
    with TestClient(create_app()) as client:
        with client.websocket_connect("/ws", subprotocols=SUBPROTOCOLS) as socket:
            socket.send_json({"type": "ptt_request", "request_seq": 1,
                              "clock_sample": {"id": 1, "client_receive_ms": 0}})
            assert socket.receive_json()["code"] == "not_joined"
            socket.send_json({"type": "join", "channel": "ROOM"})
            assert socket.receive_json()["type"] == "snapshot"
            socket.send_json({"type": "join", "channel": "OTHER"})
            assert socket.receive_json()["code"] == "invalid_message"


def test_audio_before_join_has_stable_error_and_connection_survives() -> None:
    with TestClient(create_app()) as client:
        with client.websocket_connect("/ws", subprotocols=SUBPROTOCOLS) as socket:
            socket.send_bytes(audio_message(0))
            assert socket.receive_json()["code"] == "not_joined"
            socket.send_json({"type": "ping", "id": 7, "client_send_ms": 9})
            assert socket.receive_json()["type"] == "pong"


def test_v3_subprotocol_is_rejected() -> None:
    with TestClient(create_app()) as client:
        with pytest.raises(WebSocketDisconnect) as error:
            with client.websocket_connect("/ws", subprotocols=["zenptt.v3"]):
                pass
    assert error.value.code == 1002
