"""ACK accounting and backpressure with fixed inputs and an injected clock."""
import logging

from app.client_session import ClientSession
from tests.test_outbound import FakeWebSocket, pending_media


def test_uplink_ack_coalesces_before_websocket_and_counts_toward_capacity() -> None:
    session = ClientSession(FakeWebSocket(), max_outbound_bytes=160)
    burst_id = "00000000-0000-0000-0000-000000000001"
    for cursor in (3, 6, 4, 9):
        assert session.queue_uplink_ack(burst_id, cursor)
    assert session.uplink_acks_offered == 4
    assert not session.outbound_queue
    assert session.queued_bytes > 0
    session.flush_uplink_acks()
    assert session.uplink_acks_queued == 1
    assert [message["next_sequence"] for message, _ in session.outbound_queue] == [9]
    assert session.queued_bytes > 0


def test_resumable_backpressure_is_one_completed_interval(caplog) -> None:
    caplog.set_level(logging.INFO, logger="zenptt.server")
    clock = [100]
    first, second = pending_media(b"12345"), pending_media(b"x", 1)
    limit = first.reserved_bytes
    session = ClientSession(FakeWebSocket(), max_outbound_bytes=limit, now_ms=lambda: clock[0])
    assert session.offer_ordered(first)
    assert not session.offer_ordered(second)
    clock[0] = 120
    assert not session.offer_ordered(second)
    session.replace_subscription()
    clock[0] = 150
    second = pending_media(b"x", 1, revision=session.subscription_revision)
    assert session.offer_ordered(second)
    assert "outbound_backpressure" in caplog.text
    assert f"duration_ms=50 blocked_offers=2 peak_queued_bytes={limit} recovered=true" in caplog.text
    assert "outbound_backlog_limit" not in caplog.text
