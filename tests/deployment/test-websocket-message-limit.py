import asyncio
import json
import sys
import importlib.util
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import websockets
from websockets.exceptions import ConnectionClosed

from app.protocol import MAX_MESSAGE_BYTES

SPEC = importlib.util.spec_from_file_location(
    'live_peer', Path(__file__).resolve().parents[2] / 'scripts/test-headless-live.py')
PEER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PEER)


def observe(peer, direction, raw):
    capture = PEER.wire_capture()
    if capture:
        capture.record(peer, direction, raw)


def websocket_url(server_url: str) -> str:
    parsed = urlsplit(server_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunsplit((scheme, parsed.netloc, "/ws", "", ""))


async def expect_too_large(url: str, payload: str | bytes) -> None:
    capture = PEER.wire_capture()
    peer = capture.peer() if capture else None
    async with websockets.connect(
        url,
        max_size=None,
        subprotocols=["zenptt.v5"],
    ) as socket:
        observe(peer, 'send', payload)
        await socket.send(payload)
        try:
            raw = await asyncio.wait_for(socket.recv(), timeout=5)
            observe(peer, 'receive', raw)
        except ConnectionClosed as error:
            observe(peer, 'observer', json.dumps(dict(type='close', code=error.code)))
            if error.code != 1009:
                raise RuntimeError(f"Oversized WebSocket message closed with {error.code}") from error
            return
    raise RuntimeError("Oversized WebSocket message was accepted")


async def verify(server_url: str) -> None:
    url = websocket_url(server_url)
    await expect_too_large(url, "x" * (MAX_MESSAGE_BYTES + 1))
    await expect_too_large(url, b"x" * (MAX_MESSAGE_BYTES + 1))

    async with websockets.connect(url, subprotocols=["zenptt.v5"]) as socket:
        capture = PEER.wire_capture()
        peer = capture.peer() if capture else None
        ping = json.dumps({"type": "ping", "id": 1, "client_send_ms": 1})
        observe(peer, 'send', ping)
        await socket.send(ping)
        raw = await asyncio.wait_for(socket.recv(), timeout=5)
        observe(peer, 'receive', raw)
        response = json.loads(raw)
        if (set(response) != {"type", "id", "client_send_ms", "server_receive_ms", "server_send_ms"}
                or response["type"] != "pong" or response["id"] != 1
                or response["client_send_ms"] != 1
                or not 0 <= response["server_receive_ms"] <= response["server_send_ms"]):
            raise RuntimeError(f"Server did not recover after oversized messages: {response}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: test-websocket-message-limit.py SERVER_URL")
    complete = False
    try:
        asyncio.run(verify(sys.argv[1]))
        complete = True
    finally:
        if PEER.WIRE_CAPTURE is not None:
            PEER.WIRE_CAPTURE.close(complete)
    print("WebSocket text and binary message limits: passed")
    print('V5_ENTRY_RESULT '+json.dumps(dict(media_protocol='zenptt.v5',complete=True,argv=sys.argv[1:],
        executed_entries=['tests/deployment/test-websocket-message-limit.py::verify'])),flush=True)
