# Exercises v5 WebSocket sessions for floor/media flow, sparse replay, resume, and safe logging.
from dataclasses import asdict

from app.protocol import AudioPolicy

from fastapi.testclient import TestClient

from tests.helpers import audio_message

SUBPROTOCOLS = ["zenptt.v5"]


def connect(client: TestClient):
    return client.websocket_connect("/ws", subprotocols=SUBPROTOCOLS)


def join(socket, channel: str = "ROOM") -> dict:
    socket.send_json({"type": "join", "channel": channel})
    snapshot = socket.receive_json()
    assert snapshot["type"] == "snapshot"
    assert snapshot["audio_policy"] == asdict(AudioPolicy())
    return snapshot


def event(socket, kind):
    while True:
        message = socket.receive_json()
        if message["type"] == kind:
            return message
        assert message["type"] == "channel_state", message


def request_floor(socket, now_ms, request_seq: int = 1) -> dict:
    sent = now_ms()
    socket.send_json({"type": "ping", "id": request_seq, "client_send_ms": sent})
    pong = event(socket, "pong")
    assert pong["client_send_ms"] == sent
    received = now_ms()
    socket.send_json({"type": "ptt_request", "request_seq": request_seq,
                     "clock_sample": {"id": request_seq, "client_receive_ms": received}})
    return event(socket, "ptt_granted")


def end_burst(socket, burst_id: str, final_next_sequence: int) -> None:
    socket.send_json(
        {"type": "burst_end", "burst_id": burst_id, "final_next_sequence": final_next_sequence}
    )


# Ordered session delivery moved to test_session_races.py; TestClient has no final writable hook.


def test_sparse_ranges_are_accepted_and_acknowledged_exactly(clocked_app) -> None:
    with TestClient(clocked_app) as client:
        with connect(client) as sender:
            join(sender)
            grant = request_floor(sender, clocked_app.state.session_manager.now_ms)
            sender.receive_json()
            sender.send_bytes(audio_message(2, payload=b"three", burst_id=grant["burst_id"], timestamp_ms=grant["granted_at_ms"]))
            ack = event(sender, "uplink_ack")
            assert ack["next_sequence"] == 0
            sender.send_bytes(
                audio_message(0, burst_id=grant["burst_id"], packets=(b"one", b"two"), timestamp_ms=grant["granted_at_ms"])
            )
            ack = event(sender, "uplink_ack")
            assert ack["next_sequence"] == 3


def test_conflicting_duplicate_payload_is_rejected(clocked_app) -> None:
    with TestClient(clocked_app) as client:
        with connect(client) as sender:
            join(sender)
            grant = request_floor(sender, clocked_app.state.session_manager.now_ms)
            sender.receive_json()
            sender.send_bytes(audio_message(0, payload=b"one", burst_id=grant["burst_id"], timestamp_ms=grant["granted_at_ms"]))
            ack = event(sender, "uplink_ack")
            assert ack["burst_id"] == grant["burst_id"]
            assert ack["next_sequence"] == 1
            sender.send_bytes(audio_message(0, payload=b"other", burst_id=grant["burst_id"], timestamp_ms=grant["granted_at_ms"]))
            rejected = event(sender, "audio_rejected")
            assert rejected["reason"] == "payload_mismatch"
            assert (rejected["first_sequence"], rejected["next_sequence"]) == (0, 1)


def test_late_joiner_is_reset_past_an_ineligible_burst(clocked_app) -> None:
    with TestClient(clocked_app) as client:
        with connect(client) as sender:
            join(sender)
            grant = request_floor(sender, clocked_app.state.session_manager.now_ms)
            sender.receive_json()
            with connect(client) as late:
                snapshot = join(late)
                assert snapshot["floor"] is not None
                late.send_json({"type": "listen", "burst_index": 0, "next_sequence": 0})
                reset = late.receive_json()
                assert reset["type"] == "listen_reset"
                assert reset["burst_index"] == 1
            end_burst(sender, grant["burst_id"], 0)


def test_higher_resume_generation_fences_old_transport(clocked_app) -> None:
    with TestClient(clocked_app) as client:
        with connect(client) as original:
            snapshot = join(original)
            with connect(client) as replacement:
                replacement.send_json(
                    {"type": "resume", "resume_token": snapshot["resume_token"], "generation": 2}
                )
                assert replacement.receive_json()["generation"] == 2
                with connect(client) as stale:
                    stale.send_json(
                        {
                            "type": "resume",
                            "resume_token": snapshot["resume_token"],
                            "generation": 2,
                        }
                    )
                    assert stale.receive_json() == {
                        "type": "resume_rejected",
                        "reason": "stale_generation",
                    }


def test_audio_payload_and_resume_token_are_never_logged(clocked_app, caplog) -> None:
    with TestClient(clocked_app) as client:
        with connect(client) as sender:
            snapshot = join(sender)
            grant = request_floor(sender, clocked_app.state.session_manager.now_ms)
            sender.receive_json()
            with caplog.at_level("INFO", logger="zenptt.server"):
                sender.send_bytes(
                    audio_message(0, payload=b"SECRET_AUDIO", burst_id=grant["burst_id"], timestamp_ms=grant["granted_at_ms"])
                )
                ack = event(sender, "uplink_ack")
                assert ack["burst_id"] == grant["burst_id"]
                assert ack["next_sequence"] == 1
    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert "SECRET_AUDIO" not in logs
    assert snapshot["resume_token"] not in logs
