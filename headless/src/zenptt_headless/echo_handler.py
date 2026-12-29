"""Response policy for personal Echo sessions."""

# Reuses the original PCM chunks to reply once to a complete, nonempty burst.

from __future__ import annotations

from .bot import BurstHandler
from .response_policy import complete_input_handler


def make_echo_handler() -> BurstHandler:
    """Return one complete local recording by reference, or an explicit outcome."""
    return complete_input_handler(lambda burst: burst.audio)
