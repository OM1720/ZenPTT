"""Public API for reusable ZenPTT v5 headless clients and bots."""

# Re-exports the supported client, bot runner, and PCM interfaces for application code.


from .audio import load_pcm
from .bot import BotConfig, BurstHandler, run_bot, run_bot_session
from .client import ClientConfig, HeadlessClient
from .debug_trace import DebugTraceConfig
from .protocol import MAX_MESSAGE_BYTES
from .standalone import ShutdownWatchdog, run_standalone
from .types import BotOutcome, NoResponse, PcmAudio, ReceiveInterrupted, ReceivedBurst, SendResult
from .response_policy import complete_input_handler

__all__ = [
    "BotConfig",
    "BotOutcome",
    "BurstHandler",
    "ClientConfig",
    "DebugTraceConfig",
    "HeadlessClient",
    "MAX_MESSAGE_BYTES",
    "PcmAudio",
    "NoResponse",
    "ReceiveInterrupted",
    "ReceivedBurst",
    "SendResult",
    "ShutdownWatchdog",
    "load_pcm",
    "complete_input_handler",
    "run_bot",
    "run_bot_session",
    "run_standalone",
]
