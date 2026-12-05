"""Independent application peer and controlled call-path helpers (no network/codec)."""

import asyncio
import json
import struct
from zenptt_headless import ClientConfig, HeadlessClient
from v5_helpers import Decoder, Encoder, ID, snapshot, turns

RESPONSE = "11223344-5566-7788-99aa-bbccddeeff00"


class Peer:
    subprotocol = "zenptt.v5"

    def __init__(self, clock, result="complete"):
        self.clock = clock
        self.result = result
        self.inbound = asyncio.Queue()
        self.controls = []
        self.frames = []
        self.aborted = False
        self.cancel_started = asyncio.Event()
        self.cancel_release = None
        self.order = []
        self.denials = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def close(self, code=1000):
        self.aborted = code == 1001
        self.order.append("close")

    async def recv(self):
        return await self.inbound.get()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.recv()

    def feed(self, value):
        self.inbound.put_nowait(value if isinstance(value, bytes) else json.dumps(value))

    async def send(self, raw):
        if isinstance(raw, bytes):
            # Independent wire reader: never use production decoder as expected output.
            assert raw[:2] == b"\x05\x01"
            assert raw[2:18].hex() == RESPONSE.replace("-", "")
            first, count = struct.unpack(">IH", raw[18:24])
            offset = 24
            for n in range(count):
                label, size = struct.unpack(">QH", raw[offset : offset + 10])
                offset += 10
                packet = raw[offset : offset + size]
                offset += size
                self.frames.append((first + n, label, packet))
            assert offset == len(raw)
            self.feed(
                dict(
                    type="uplink_ack",
                    burst_id=RESPONSE,
                    next_sequence=first + count,
                    lease_expires_at_ms=self.clock.now + 3000,
                )
            )
            self.order.append("audio")
            return
        m = json.loads(raw)
        self.controls.append(m)
        kind = m["type"]
        self.order.append(kind)
        now = self.clock.now
        if kind == "ping":
            self.feed(
                dict(
                    type="pong",
                    id=m["id"],
                    client_send_ms=m["client_send_ms"],
                    server_receive_ms=now,
                    server_send_ms=now,
                )
            )
        elif kind in {"join", "join_echo", "join_echo_bot"}:
            channel = m["channel"].upper() if kind == "join" else "ECHO"
            self.feed(snapshot(channel=channel, next_burst_index=1, participant_count=2))
        elif kind == "ptt_request":
            if self.denials:
                self.denials -= 1
                self.feed(
                    dict(
                        type="ptt_denied",
                        request_seq=m["request_seq"],
                        reason="channel_busy" if self.denials else "server_busy",
                    )
                )
            else:
                self.feed(
                    dict(
                        type="ptt_granted",
                        request_seq=m["request_seq"],
                        burst_id=RESPONSE,
                        burst_index=1,
                        granted_at_ms=now,
                        lease_expires_at_ms=now + 3000,
                        burst_deadline_ms=now + 60000,
                        clock_offset_ms=0,
                        clock_error_ms=1,
                    )
                )
        elif kind == "burst_end" and self.result is not None:
            req = next(
                c["request_seq"] for c in reversed(self.controls) if c["type"] == "ptt_request"
            )
            self.feed(
                dict(
                    type="ptt_ended",
                    request_seq=req,
                    burst_id=RESPONSE,
                    burst_index=1,
                    state="sealed",
                    release_reason="released",
                    result=self.result,
                    final_next_sequence=m["final_next_sequence"],
                    resolved_next_sequence=m["final_next_sequence"],
                    released_at_ms=now,
                    drain_until_ms=now + 5000,
                    sealed_at_ms=now,
                    result_expires_at_ms=now + 5000,
                )
            )
        elif kind == "ptt_cancel":
            self.cancel_started.set()
            if self.cancel_release is not None:
                await self.cancel_release.wait()
            self.order.append("cancel_finished")

    def source(self, incomplete=False):
        self.feed(dict(type="burst_started", burst_id=ID, burst_index=0))
        # Literal source labels 100/120/140: expired at server, valid once received.
        self.feed(
            bytes.fromhex(
                "050200112233445566778899aabbccddeeff000000000003"
                "0000000000000064000101"
                "0000000000000078000102"
                "000000000000008c000103"
            )
        )
        if incomplete:
            self.feed(
                dict(
                    type="burst_gaps",
                    burst_id=ID,
                    burst_index=0,
                    reason="expired",
                    ranges=[dict(first_sequence=3, count=1)],
                )
            )
        count = 4 if incomplete else 3
        self.feed(
            dict(
                type="burst_sealed",
                burst_id=ID,
                burst_index=0,
                result="complete",
                final_next_sequence=count,
                resolved_next_sequence=count,
            )
        )


def make_client(clock, peer, config=None, **kwargs):
    def connector(*args, **options):
        assert options["subprotocols"] == ["zenptt.v5"]
        assert options["ping_interval"] is None and options["compression"] is None
        return peer

    return HeadlessClient(
        config or ClientConfig("ws://test"),
        now_ms=lambda: clock.now,
        sleep_until_ms=clock.sleep_until,
        encoder_factory=Encoder,
        decoder_factory=Decoder,
        connector=connector,
        **kwargs,
    )


async def settle():
    for _ in range(5):
        await turns()
