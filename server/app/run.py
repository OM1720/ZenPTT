"""Starts the single-worker Uvicorn server with bounded WebSocket and connection settings."""

# Keeps Uvicorn single-process because channel membership and floor state live in memory.
# Sets trusted-proxy handling, WebSocket ceilings, and the shared server log configuration.

from copy import deepcopy

import uvicorn
from uvicorn.config import LOGGING_CONFIG

from .protocol import MAX_MESSAGE_BYTES
from .security_constants import MAX_ACTIVE_SESSIONS

UVICORN_WORKERS = 1
HTTP_CONCURRENCY_RESERVE = 20
WS_RECEIVE_QUEUE_SIZE = 16
TRANSPORT_PING_INTERVAL_SECONDS = 20
TRANSPORT_PING_TIMEOUT_SECONDS = 60


def server_log_config() -> dict:
    config = deepcopy(LOGGING_CONFIG)
    config["loggers"]["zenptt.server"] = {
        "handlers": ["default"],
        "level": "INFO",
        "propagate": False,
    }
    return config


def main() -> None:
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        workers=UVICORN_WORKERS,
        loop="asyncio",
        ws="websockets",
        ws_per_message_deflate=False,
        proxy_headers=True,
        # Port 8000 is private and Caddy replaces X-Forwarded-For.
        forwarded_allow_ips="*",
        # Keep a small reserve above the active WebSocket session ceiling.
        limit_concurrency=MAX_ACTIVE_SESSIONS + HTTP_CONCURRENCY_RESERVE,
        ws_max_size=MAX_MESSAGE_BYTES,
        ws_max_queue=WS_RECEIVE_QUEUE_SIZE,
        ws_ping_interval=TRANSPORT_PING_INTERVAL_SECONDS,
        ws_ping_timeout=TRANSPORT_PING_TIMEOUT_SECONDS,
        log_config=server_log_config(),
    )


if __name__ == "__main__":
    main()
