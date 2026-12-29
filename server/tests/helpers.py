"""Shared builders for ZenPTT v5 server protocol test messages."""

from app.protocol import AudioFrame, MediaEnvelope, UPLINK_MEDIA_TYPE, encode_media

TEST_TRANSMISSION_ID = "11111111-1111-4111-8111-111111111111"


def audio_message(
    sequence: int,
    payload: bytes = b"opus",
    *,
    burst_id: str = TEST_TRANSMISSION_ID,
    packets: tuple[bytes, ...] | None = None,
    direction: int = UPLINK_MEDIA_TYPE,
    timestamp_ms: int = 0,
) -> bytes:
    return encode_media(
        MediaEnvelope(
            media_type=direction,
            burst_id=burst_id,
            first_sequence=sequence,
            frames=tuple(AudioFrame(timestamp_ms, packet) for packet in (packets or (payload,))),
        )
    )
