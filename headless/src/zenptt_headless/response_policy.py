"""Complete-input response policy for ordered, single-session consumers."""

# Wraps a bot response with a per-client cursor to skip repeated, incomplete, or empty bursts.

from __future__ import annotations

from collections.abc import Awaitable, Callable

from .types import NoResponse, PcmAudio, ReceivedBurst


def complete_input_handler(
    response: Callable[[ReceivedBurst], PcmAudio],
) -> Callable[[ReceivedBurst], Awaitable[PcmAudio | NoResponse]]:
    """Fence fragments and duplicate delivery with one ordered high-water mark.

    Construct one handler per client. Epoch/index ordering comes from the shared
    client's FIFO, so no unbounded per-burst deduplication set is required.
    """
    latest = (-1, -1)

    async def handle(burst: ReceivedBurst) -> PcmAudio | NoResponse:
        nonlocal latest
        position = (burst.session_epoch, burst.burst_index)
        if position <= latest:
            return NoResponse("previous_segment")
        latest = position
        if not burst.complete_local_audio:
            return NoResponse("incomplete_input")
        if not burst.audio.byte_length:
            return NoResponse("empty_input")
        return response(burst)

    return handle
