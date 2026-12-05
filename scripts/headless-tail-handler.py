"""Integration-only bot handler that exposes received metadata through logs."""

from __future__ import annotations

import asyncio
import json
import logging
import hashlib
import os

from zenptt_headless import BotConfig, ClientConfig, DebugTraceConfig, ReceivedBurst, complete_input_handler, run_bot
from zenptt_headless.audio import load_pcm


async def main() -> None:
    logging.basicConfig(
        level=os.environ.get("ZENPTT_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    response = load_pcm(os.environ["ZENPTT_PCM_PATH"])

    def respond(_burst):
        return response

    complete = complete_input_handler(respond)

    async def on_burst(burst: ReceivedBurst):
        pcm_digest = hashlib.sha256()
        for chunk in burst.audio.iter_chunks():
            pcm_digest.update(chunk)
        print(
            "tail_observer_result "
            + json.dumps(
                {
                    "burst_id": burst.burst_id,
                    "burst_index": burst.burst_index,
                    "first_sequence": burst.first_sequence,
                    "frames": burst.audio.byte_length // 640,
                    "next_sequence": burst.next_sequence,
                    "final_next_sequence": burst.final_next_sequence,
                    "resolved_next_sequence": burst.resolved_next_sequence,
                    "incomplete": burst.incomplete,
                    "closes_burst": burst.closes_burst,
                    "losses": [
                        {
                            "first_sequence": item.first_sequence,
                            "count": item.count,
                        }
                        for item in burst.losses
                    ],
                    "decode_errors": list(burst.decode_errors),
                    "source_result": burst.source_result,
                    "session_epoch": burst.session_epoch,
                    "pcm_sha256": pcm_digest.hexdigest(),
                },
                separators=(",", ":"),
            ),
            flush=True,
        )
        return await complete(burst)

    def outcome(value):
        if value.status in {'no_response', 'retained'}:
            print(f"response_finished source={value.source_burst_id} status={value.status} reason={value.reason}",
                  flush=True)

    await run_bot(
        BotConfig(
            ClientConfig(
                os.environ["ZENPTT_SERVER_URL"],
                os.environ.get("ZENPTT_CHANNEL", "Test"),
                debug_trace=DebugTraceConfig.from_environment(),
            ),
            on_outcome=outcome,
        ),
        on_burst,
    )


if __name__ == "__main__":
    asyncio.run(main())
