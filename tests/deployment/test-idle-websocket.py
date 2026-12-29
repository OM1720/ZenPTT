import asyncio
import json
import secrets
import sys
from urllib.parse import urlsplit, urlunsplit
from websockets.asyncio.client import connect

from pathlib import Path
import importlib.util

SPEC = importlib.util.spec_from_file_location(
    'live_peer', Path(__file__).resolve().parents[2] / 'scripts/test-headless-live.py')
PEER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PEER)


def websocket_url(server_url: str) -> str:
    parsed = urlsplit(server_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunsplit((scheme, parsed.netloc, "/ws", "", ""))


async def receive_type(socket, expected: str) -> dict:
    while True:
        message = json.loads(await asyncio.wait_for(socket.recv(), timeout=5))
        if message.get("type") == expected:
            return message


async def verify_media(sender, listener):
    """One ordinary source/listener pair supplies independent dispatch originals."""
    async def receive():
        started = await PEER.control_until(listener, {'burst_started'})
        frames = []
        while True:
            raw = await asyncio.wait_for(listener.recv(), timeout=5)
            if isinstance(raw, bytes):
                burst, first, packets = PEER.downlink_frames(raw)
                if burst != started['burst_id'] or first != len(frames) or len(frames) + len(packets) > 30:
                    raise RuntimeError('Ordinary dispatch changed burst or sequence')
                frames.extend(packets)
            else:
                value = json.loads(raw)
                if value['type'] == 'burst_sealed':
                    if (value['burst_id'] != started['burst_id'] or value['result'] != 'complete'
                            or value['final_next_sequence'] != len(frames) or len(frames) != 30):
                        raise RuntimeError('Ordinary dispatch did not retain the complete source')
                    return started['burst_id'], frames
    sent = []
    source, (burst_id, received) = await asyncio.gather(
        PEER.send_source(sender, PEER.Codec(), 30, sent_frames=sent), receive())
    if source['burst_id'] != burst_id or received != sent:
        raise RuntimeError('Listener burst, source timestamps or payload bytes differ from the sender')


async def verify(server_url: str, idle_seconds: float, media: bool = False) -> None:
    url = websocket_url(server_url)
    run_id = secrets.token_hex(8)
    channel = f"IDLE{run_id[:12]}".upper()
    async with (
        PEER.connect(url, subprotocols=["zenptt.v5"]) as sender,
        PEER.connect(url, subprotocols=["zenptt.v5"]) as listener,
    ):
        await sender.send(json.dumps({"type": "join", "channel": channel}))
        await listener.send(json.dumps({"type": "join", "channel": channel}))
        await receive_type(sender, "snapshot")
        await receive_type(listener, "snapshot")
        await listener.send(json.dumps({"type": "listen", "burst_index": 0, "next_sequence": 0}))

        if idle_seconds:
            await asyncio.sleep(idle_seconds)

        if media:
            await verify_media(sender, listener)
            return

        request_seq = await sender.request()
        granted = await receive_type(sender, "ptt_granted")
        if granted.get("request_seq") != request_seq:
            raise RuntimeError("Server returned the wrong PTT request id")
        started = await receive_type(listener, "burst_started")

        burst_id = granted["burst_id"]
        if started.get("burst_id") != burst_id:
            raise RuntimeError("Listener started the wrong burst")
        await sender.send(
            json.dumps(
                {
                    "type": "burst_end",
                    "burst_id": burst_id,
                    "final_next_sequence": 0,
                }
            )
        )
        await receive_type(listener, "burst_released")
        ended = await receive_type(listener, "burst_sealed")
        if ended.get("result") != "complete" or ended.get("final_next_sequence") != 0:
            raise RuntimeError(f"Unexpected listener terminal state: {ended}")


async def verify_route(server_url: str) -> None:
    channel = secrets.token_hex(8).upper()
    async with connect(websocket_url(server_url), subprotocols=["zenptt.v5"], ping_interval=None) as socket:
        if socket.subprotocol != "zenptt.v5":
            raise RuntimeError("Caddy did not negotiate the v5 WebSocket subprotocol")
        await socket.send(json.dumps({"type": "join", "channel": channel}))
        snapshot = await receive_type(socket, "snapshot")
        if snapshot["channel"] != channel or not snapshot["member_id"]:
            raise RuntimeError("The Caddy route did not carry the expected membership snapshot")


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4) or (len(sys.argv) == 4 and sys.argv[3] != '--media'):
        raise SystemExit("usage: test-idle-websocket.py SERVER_URL (--route-only | IDLE_SECONDS [--media])")
    if sys.argv[2:] == ['--route-only']:
        asyncio.run(verify_route(sys.argv[1]))
        print("WebSocket route and membership snapshot passed")
        raise SystemExit(0)
    complete = False
    try:
        idle = float(sys.argv[2])
        asyncio.run(verify(sys.argv[1], idle, '--media' in sys.argv))
        complete = True
    finally:
        if PEER.WIRE_CAPTURE is not None:
            PEER.WIRE_CAPTURE.close(complete)
    print(f"Idle WebSocket: passed after {sys.argv[2]}s")
    print('V5_ENTRY_RESULT '+json.dumps(dict(media_protocol='zenptt.v5',complete=True,argv=sys.argv[1:],
        executed_entries=['tests/deployment/test-idle-websocket.py::verify'])),flush=True)
