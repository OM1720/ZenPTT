"""Independent live acceptance for contention, late join, PCM, and server restart."""

import asyncio
from contextlib import suppress
import json
from pathlib import Path
import time
import sys

from websockets.exceptions import ConnectionClosed, InvalidStatus

from test import Codec, WS_URL, assert_quiet, connect, control_until, elapsed_ms, media, receive_qrz, send_source, wait_for_participants


async def join():
    deadline = time.monotonic() + 15
    while True:
        socket = None
        try:
            socket = await connect(WS_URL, subprotocols=["zenptt.v5"], open_timeout=2,
                                   measure_pong="--functional-only" not in sys.argv)
            await socket.send('{"type":"join","channel":"Test"}')
            snapshot = await control_until(socket, {"snapshot"})
            return socket, snapshot
        except (OSError, ConnectionClosed, InvalidStatus, asyncio.TimeoutError):
            if socket is not None:
                await socket.close()
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(0.2)


async def main():
    sockets = []
    pingers = []
    decoded = Path("/audio/QRZ.pcm").read_bytes()
    frames = (len(decoded) + 639) // 640
    try:
        sender, initial = await join()
        competitor, _ = await join()
        sockets.extend((sender, competitor))
        await sender.send('{"type":"listen","burst_index":0,"next_sequence":0}')
        await sender.request()
        grant = await control_until(sender, {"ptt_granted"})
        request_seq = await competitor.request()
        denied = await control_until(competitor, {"ptt_denied"})
        assert denied["request_seq"] == request_seq and denied["reason"] == "channel_busy"
        print("contract_late_join_ready", flush=True)
        codec = Codec()
        bot_joined = False
        sequence = 0
        deadline = time.monotonic() + 20
        while not bot_joined:
            assert time.monotonic() < deadline, "Bot did not join the occupied channel"
            batch = []
            for index in range(3):
                if index:
                    await asyncio.sleep(0.02)
                packet = codec.encode_silence()
                batch.append((elapsed_ms() + grant["clock_offset_ms"], packet))
            await sender.send(media(grant["burst_id"], sequence, batch))
            sequence += 3
            while True:
                message = await control_until(sender, {"channel_state", "uplink_ack"}, grant["burst_id"])
                if message["type"] == "channel_state":
                    bot_joined = message["participant_count"] == 3
                else:
                    assert message["next_sequence"] == sequence
                    break
            await asyncio.sleep(0.02)
        await sender.send(json.dumps({"type": "burst_end", "burst_id": grant["burst_id"],
                                      "final_next_sequence": sequence}))
        while True:
            ended = await control_until(sender, {"ptt_ended"}, grant["burst_id"])
            if ended["state"] == "sealed":
                break
        await assert_quiet(sender)
        print("contract_late_join_and_participant_count_passed", flush=True)
        await competitor.send(json.dumps({"type": "listen", "burst_index": grant["burst_index"]+1,
                                          "next_sequence": 0}))
        first = await send_source(competitor, Codec(), 32, verify_input_pcm=True)
        await receive_qrz(competitor, decoded, frames, first["burst_id"])
        print("contract_restart_ready", flush=True)
        # The parent restarts the real server; transport loss alone is insufficient.
        with suppress(ConnectionClosed, EOFError):
            while True:
                await asyncio.wait_for(competitor.recv(), 15)
        for task in pingers:
            task.cancel()
        await asyncio.gather(*pingers, return_exceptions=True)
        pingers.clear()
        sender, current = await join()
        competitor, _ = await join()
        sockets.extend((sender, competitor))
        assert current["channel_incarnation_id"] != initial["channel_incarnation_id"]
        participants = current["participant_count"]
        while participants != 3:
            state = await control_until(sender, {"channel_state"})
            participants = state["participant_count"]
        await sender.send(json.dumps({"type": "listen", "burst_index": current["eligible_from_index"],
                                      "next_sequence": 0}))
        second = await send_source(sender, Codec(), 64, verify_input_pcm=True)
        await receive_qrz(sender, decoded, frames, second["burst_id"])
        await assert_quiet(sender)
        print("contract_contention_and_restart_passed", flush=True)
        print("headless_live_result " + json.dumps({"sources": [first, second],
                                                   "expected_frames": frames}), flush=True)
    finally:
        for task in pingers:
            task.cancel()
        await asyncio.gather(*pingers, return_exceptions=True)
        await asyncio.gather(*(socket.close() for socket in sockets), return_exceptions=True)


async def measure_restart():
    """Measure the response producer on either side of the supervised server restart."""
    sources = []
    for _ in range(2):
        peer, snapshot = await join()
        try:
            await wait_for_participants(peer, snapshot, 2)
            await peer.send(json.dumps(dict(type="listen", burst_index=snapshot["eligible_from_index"], next_sequence=0)))
            source = await send_source(peer, Codec(), 1)
            await receive_qrz(peer, None, None, source["burst_id"])
            sources.append(source)
            if len(sources) == 1:
                print("contract_restart_ready", flush=True)
                with suppress(ConnectionClosed, EOFError):
                    while True:
                        await asyncio.wait_for(peer.recv(), 15)
        finally:
            await peer.close()
    print("headless_live_result " + json.dumps(dict(sources=sources)), flush=True)


if __name__ == "__main__":
    import test as live
    complete=False
    try:
        asyncio.run(main() if "--functional-only" in sys.argv else measure_restart())
        complete=True
    finally:
        if live.WIRE_CAPTURE is not None:
            live.WIRE_CAPTURE.close(complete)
    print('V5_ENTRY_RESULT '+json.dumps(dict(media_protocol='zenptt.v5',complete=True,argv=sys.argv[1:],
        executed_entries=['scripts/test-headless-contract.py::script_entry'])),flush=True)
