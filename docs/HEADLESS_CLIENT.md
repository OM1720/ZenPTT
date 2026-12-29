# ZenPTT headless client and bot handlers

Status: current

Purpose: document the reusable Python v5 client and production Echo runtime.

Audience: bot developers, operators, and testers.

Authority: this document owns the public headless API, handler lifecycle, PCM ownership,
recovery, bounded shutdown, and Echo operation.

Code anchors: `headless/src/zenptt_headless`, `headless/Dockerfile`, and
`compose.yaml`.

Update when: public types, client/runner lifecycle, queue or PCM ownership, shutdown,
bot configuration, container behavior, or Echo startup changes.

## Public API

The package is independent of the server implementation. Import supported
interfaces from the `zenptt_headless` package root. The complete export surface is:

| Export | Signature or fields | Meaning |
|---|---|---|
| `ClientConfig` | `server_url`, `channel`, `event_queue_size`, `diagnostics_enabled=False`, `debug_trace=None` | Connection settings; see defaults below. |
| `BotConfig` | `client` plus queue/retry/shutdown fields below | One runner's settings. |
| `BurstHandler` | `Callable[[ReceivedBurst], Awaitable[PcmAudio \| NoResponse \| None]]` | Async response policy; returning `None` sends no response. |
| `PcmAudio` | `data: bytes` or `chunks: tuple[bytes,...]`, `sample_rate=16000`; `byte_length`, `iter_chunks()`, `iter_frames()`, `to_bytes(budget)` | Immutable s16le mono PCM, complete samples. No session duration limit in the value; send admission enforces current M. |
| `ReceivedBurst` | Identity, segment, source outcome and PCM fields below; `complete_local_audio: bool` | One complete burst or an explicit disjoint incomplete segment. |
| `NoResponse` | `reason: str` | Explicit application decision, including incomplete or previously segmented input. |
| `BotOutcome` | `status`, `reason`, `source_burst_id`, `session_epoch`, optional `send_result` and `receive_result` | Local decision delivered to `BotConfig.on_outcome`; contains no audio or credentials. |
| `complete_input_handler` | `complete_input_handler(response: Callable[[ReceivedBurst], PcmAudio]) -> BurstHandler` | One ordered, complete-input policy instance per client; invokes the synchronous response selector once at most. |
| `ReceiveInterrupted` | Identity, `first_sequence`, `next_sequence`, `phase`, `reason`, `losses` | `intake_refused` or exceptional `custody_lost`. Known ranges and cause are local application data, never playback ACKs. |
| `SendResult` | `status`, `reason`, `request_seq`, `channel_incarnation_id`, `burst_id`, `requested_frames`, `produced_frames`, nullable terminal `final_next_sequence` and `source_result` | `sent`, `denied`, `rejected`, `interrupted`, or `unconfirmed`; source receipt is not consumption. |
| `DebugTraceConfig` | `directory`, `run_id`, `source_sha256="unknown"`, `method_sha256="unknown"`; `from_environment()` | Opt-in bounded local structured trace; source/method identities are required for qualifying evidence. |
| `HeadlessClient` | `HeadlessClient(config, *, echo_ticket=None)` | One logical session and serialized send/receive ownership. Ticket option is reserved for the Echo supervisor. |
| `load_pcm` | `load_pcm(path: str \| Path) -> PcmAudio` | Bounded prepared-PCM loading; file errors propagate, empty/invalid/oversized PCM raises `ValueError`. No runtime conversion or download. |
| `run_bot` | `async run_bot(config: BotConfig, on_burst: BurstHandler) -> None` | Runner with temporary SIGINT/SIGTERM ownership; no process-exit watchdog. |
| `run_bot_session` | `async run_bot_session(config, on_burst, client) -> None` | Same runner with a caller-provided fresh client and no signal ownership. |
| `run_standalone` | `run_standalone(config: BotConfig, handler: BurstHandler) -> None` | Synchronous process entry point with signals and shutdown watchdog. |
| `ShutdownWatchdog` | `ShutdownWatchdog(seconds=5.0)` | Explicit one-shot process deadline; `start()`, `cancel()`, and read-only `started`. |
| `MAX_MESSAGE_BYTES` | Protocol constant | Shared message limit; see [PROTOCOL_V5.md](PROTOCOL_V5.md#six-parameters-and-common-terms). |

### Configuration defaults and validation

`ClientConfig.server_url` is required and must start with `ws://` or `wss://`;
use the full WebSocket endpoint including `/ws`. `channel` defaults to `Test` and
must be nonempty. `event_queue_size` defaults to 8 and must be an integer from 1 through 1024. It bounds
client events separately from runner queues. These constructor checks are not
complete server-side URL or channel validation.

`BotConfig.client` is required. Optional fields are:

| Field | Default | Accepted bound / purpose |
|---|---|---|
| `receive_queue_size` | `4` | Integer 1 through 4; completed bursts awaiting the handler. |
| `send_queue_size` | `32` | Integer 1 through 32; responses awaiting the sender. |
| `send_queue_bytes` | `64 * 1024 * 1024` | Positive and at most 64 MiB; combined admitted PCM, including active operations. |
| `busy_retry_seconds` | `1.0` | Finite, at least 1 second; correlated busy retries. |
| `on_outcome` | `None` | Optional synchronous `Callable[[BotOutcome], None]`; must not block. Callback exceptions are isolated. |
| `shutdown_seconds` | `5.0` | Finite, positive, at most 5 seconds; shared shutdown budget. |

Invalid configuration raises `ValueError`. Queue limits may be lowered; retry
intervals may be increased. PCM ownership is explained below.

### Direct client operations

| Member | Result and lifecycle |
|---|---|
| `async start() -> None` | Starts connection/resume and waits up to 15 seconds for readiness. Timeout alone does not stop the connection task: always arrange `stop()` in cleanup. |
| `async stop() -> None` | Explicit disconnect and transport/task cleanup; transfers any accepted prefix and preserves queued events for the application. |
| `async receive() -> ReceivedBurst \| ReceiveInterrupted` | Transfers the oldest event, including older epochs. Does not declare consumption or release retained aliases. |
| `async send_audio(audio: PcmAudio, *, expected_session_epoch: int \| None = None) -> SendResult` | Allows one pending send; a concurrent call returns `rejected/send_pending`. A stale expected epoch returns `interrupted/session_lost`; empty audio returns `rejected/empty_audio`. Completion and cancellation rules appear below. |
| `take_pending_events()` | After awaiting stop/session cleanup, transfers retained runner input and remaining client events in original order. Calling before stop raises `RuntimeError`. |
| `consumed(event)` / `report_loss(event, cause)` | Explicit application handling or exceptional loss; neither implies playback. |
| `session_epoch: int` | Read-only logical-session identity for fencing work. |

### Application-managed sessions

Use `run_bot_session(config, on_burst, client)` when an application owns signals
or runs multiple bots concurrently. Supply a fresh `HeadlessClient` that has not
been started and is not shared with another task. Its `config` must equal
`config.client`; a mismatch raises `ValueError` before starting or stopping the
client. The function owns client startup and cleanup for the duration of the
session. Do not independently receive, send, start, or stop that client while
the session is running, and create a new client for a later session.

Cancel the session's asyncio task and await it to stop the bot. Successful
cleanup propagates `asyncio.CancelledError`; exceeding
`BotConfig.shutdown_seconds` raises `TimeoutError` instead. Startup and worker
failures also stop the client before propagating. Queues, PCM budgets, handler
isolation, session fencing, and transmission finalization use the same runner
as `run_bot()`. The session never installs signal handlers, arms a process
watchdog, or exits the host process. Its failure does not cancel sibling
sessions; the application chooses how to observe and recover failed tasks.

`ShutdownWatchdog` is a separate process-level tool for such applications.
Its timeout must be a finite positive number no greater than five seconds.
Call `start()` synchronously when process shutdown begins, before scheduling
async cleanup. It starts a daemon timer that calls `os._exit(1)` at the deadline,
including when the event loop is blocked. Repeated calls and signal reentry
do not extend the first deadline. `started` reports whether it was armed.
`cancel()` permanently disarms this one-shot object, even before its first
start; it cannot be restarted. Cancel it only after process-level cleanup,
including `asyncio.run()` cleanup, has finished. Never arm a shared process
watchdog merely because one independent bot is being revoked.

The v5 client follows [`PROTOCOL_V5.md`](PROTOCOL_V5.md). It does not import `server/app`, and its framing tests use literal independent vectors.
Server controls are validated completely before they can mutate client state,
including exact fields, JSON types and limits, nested structures, enumerated
reasons, duplicate keys, and non-standard numeric literals.

Pass `expected_session_epoch=burst.session_epoch` to `send_audio()` when a
response is derived from a received burst. The client rejects the call if that
logical session has already been replaced. The argument is optional for callers
that intentionally send work created in the current session.

For local development, install `headless[dev]` into the project virtual environment.
Runtime transmission requires a discoverable libopus shared library. The runtime image and the `headless[dev]` extra do not install FFmpeg. See the [Headless verification prerequisites](../tests/README.md#headless) for local codec and audio checks.

```console
.venv\Scripts\python.exe -m pip install -e ".\headless[dev]"
```

## Lifecycle and ownership

### Connection, time and sender state

The server supplies all [six v5 policy fields](PROTOCOL_V5.md#six-parameters-and-common-terms)
in each snapshot. The [baseline values](CONFIGURATION.md#server-feature-settings)
are deployment defaults.
`protocol.AudioPolicy` is immutable. The standalone package has its own codecs;
no production import depends on server source or fixture data. The exact v5 raw
catalog rejects duplicates, unsafe numbers, unknown fields and invalid extents.

`HeadlessClient` accepts `now_ms` and `sleep_until_ms` injection. Production uses
Linux CLOCK_BOOTTIME or Windows GetTickCount64; unsupported platforms fail rather
than substituting wall time. Discontinuity stops sending without relabeling audio.
The production wait rechecks the elapsed source after wake. No local timing result
qualifies the actual Linux socket/codec/process path.

Each transport owns a callback token, write lock and `HeartbeatState`. One immediate
application ping supplies clock samples; subsequent pings use ceil(R/6), timeout
strictly after ceil(R/3), and exact transport/ID/C1 matching. Library WebSocket
pings are disabled. Only two samples are retained per transport. Every burst keeps
its granted offset/error. Failed dial and lost snapshot attempts consume reserved
membership generations before connection begins; a resume snapshot must match
that generation, token, member, incarnation and immutable policy. There is no
client-side renewal of R at loss. The server decides eligibility. Retirement
detaches callbacks immediately and owns a background public `close(1001)` plus
connector-context cleanup. Recovery starts independently of that lifecycle task;
`close_timeout=0` prevents an old close handshake from delaying it, but does not
cover a paused write drain in the pinned library. Retirement starts public close,
cancels and joins its first suspended call, then finishes the idempotent public
close on the closing connection. This lets the library terminate a paused writer
without retaining abandoned close tasks. Shutdown joins owned lifecycle tasks.
The first attempt is immediate. Repeated failures follow the capped v5 retry
schedule. An ECHO assignment whose spent ticket cannot resume returns control
to the supervisor to obtain a fresh ticket. The snapshot's floor gates support
uploads immediately. Older channel-state revisions leave that decision intact.
No private socket transport or abort hook is used.

An automated send operates on prepared PCM and has no physical PTT press or
user cue. A send owns one numeric request sequence, preserved on retries and resume. Retained
busy/clock denials require a new number after the retry interval. A five-second
local request wait includes readiness and writes. Encoder construction precedes
floor acquisition. The prepared PCM producer schedules one encoded frame every
20 ms from the first actual enqueue. It can prepare one frame while waiting.
Lateness below 10 ms preserves the schedule. At 10 ms or more the actual enqueue
starts a new schedule, so a missed slot never causes a series of immediate
releases. The producer checks the floor again before enqueue. First ready enqueue
fixes sequence, source label and payload. ACK releases payload but never changes
produced count. Fresh batches use N/W and the byte ceiling; retry runs have no
batching delay. Maintenance and locked writes expire by enqueue age>H. Pending
skip is replayed before newer audio until acknowledged. `invalid_timestamp`
removes exactly the refused range and never turns it into a prefix skip.

The producer stops on learned release or after the applicable lease/B boundary.
Only its actual completion freezes F. Early terminal results wait for that count.
Resume cannot renew deadlines, and new production requires the same owned open
floor. Complete status requires source `complete`, exact produced/requested/F
agreement and no producer interruption. Finalization has a fixed local wait of
H+R from producer completion; expiry is `unconfirmed`, not server failure.
A matching result may confirm after audio expiry while that wait is pending;
callbacks after local completion cannot revive the operation or create a new send.

Cancellation sends the same operation's `ptt_cancel`; it cannot produce another
burst. Write-lock/socket waits use injected bounded deadlines. Cancellation or
failure after entering a socket retires that transport resumably, and old completion cannot
mutate its replacement. `payload_mismatch` retains the manual-reconnect requirement
while preserving accepted downlink audio.

### Receiver and application ownership

`BurstAssembler` stores identity as `(channel_incarnation_id, burst_id, sequence)`
with its original policy and epoch. It validates the entire envelope, replay
fingerprints and timestamp ordering before reserving a prefix. Preserve admission
without an H check; listen needs no receiver clock sample. Late delivery alone
cannot mark complete input as incomplete, including for ECHO and QRZ through the
shared client/assembler. Storage failure preserves the successfully stored prefix.
H never expires accepted audio. Encoded bytes, worst-case
PCM, identity metadata and transfer slots are reserved before advancing the local
resolved cursor. Decode failure afterward produces `custody_lost`, never refusal.
On an old `burst_started`, the receiver ignores replay of the finished burst.
If that old index names the currently active burst ID, the client rejects the
contradictory identity and recovers the transport from its retained cursor.
The ordered decoder survives reconnect and partial transfers; decoded PCM remains
valid independently of the decoder after the burst closes.

`ReceivedBurst` carries `channel_incarnation_id`, `burst_id`, `burst_index`,
`first_sequence`, `next_sequence`, nullable `final_next_sequence`,
`resolved_next_sequence`, nullable `source_result`, `closes_burst`, `incomplete`,
`losses`, `decode_errors`, `audio`, `session_epoch` and frozen `audio_policy`.
The range is half-open and disjoint from earlier segments. Normal complete input
emits one event. Exhaustion transfers a prefix without closing the burst; continuation
uses the next range. Reset beyond the held burst or session replacement transfers
an incomplete closing segment. A terminal-only empty continuation is permitted.
Unknown F is never inferred. Earlier partial transfer keeps later segments marked
incomplete even if the source result is complete.

Immutable `PcmAudio.chunks` transfer by reference. `PcmBudget` charges each shared
chunk identity once across assembler, event queue, application and outgoing source.
Weak-reference lifetime releases the charge only when the final admitted owner is
gone. Keep the `PcmAudio` owner while retaining a raw chunk view; an application
that needs an independent longer-lived owner should admit a chunk-sharing wrapper.
`data` remains a zero-copy convenience for zero/one chunk; multi-chunk data requires
`iter_chunks()` or explicit `to_bytes(budget)`. The latter reserves its full extra
copy before allocation and retains its charge with the original owner. Send's
frame iterator copies at most one codec frame at a time.

The existing 64 MiB ceiling now also reserves encoded intake, 128 logical bytes per
identity/gap and 512 per event transfer. Two slots at burst start ensure a prefix
and a later unknown-tail closure can both be transferred at exhaustion. Charges
are logical bounds, not RSS measurements. Native codec state and arbitrary handler
allocations remain subject to the process/container limit.

Queue-full insertion retains a pending event, closes resumably, and pauses intake.
One partially accepted envelope can leave a decode loss, its accepted prefix,
and an intake refusal pending. Stop can append one final closing segment after
those events. Capacity notifications wake recovery. Before
reconnecting, the client reserves the failed intake requirement (including a new
transfer slot when necessary). Ordinary backlog does not close the socket; enough
free capacity may permit recovery while older audio remains queued. R/H keep
elapsing. Reset and fresh membership cannot clear accepted PCM or queued events.

`receive()` means transfer, not consumption. After actual handling, call
`client.consumed(event)` to record the separate application cursor. On exceptional
handler/render/discard failure, call `client.report_loss(event, cause)` with
`handler_failure`, `rendering_failure` or `explicit_discard`. This reports the
original identity/range and never releases another owner's references. Dropping
references after handling returns capacity. Local loss events carry no wire ACK.
Diagnostics preserve existing allowlisted source outcomes and error/count fields;
no source receipt is logged as playback and payload/tokens are never included.

### Bot response policy and outcomes

ECHO and QRZ each create one `complete_input_handler` per client. A response needs
known F, source result `complete`, a closing segment covering exactly `[0,F)`,
resolved endpoint F, exactly F decoded 640-byte frames, no gaps, decode errors,
local incompleteness or earlier segment. The helper records an ordered
`(session_epoch, burst_index)` high-water mark even for rejected prefixes. A later
continuation, terminal-only close or duplicate cannot produce another response.
It uses constant metadata, not an unbounded seen-burst set. Construct a fresh
helper for every client; the shared client guarantees ordered epoch/index delivery.
Empty complete input produces `NoResponse("empty_input")`; incomplete input uses
`incomplete_input`; a continuation/duplicate uses `previous_segment`.

ECHO returns the original immutable PCM owner. QRZ returns its prepared recording
once per eligible complete input. Both enter `HeadlessClient.send_audio` with the
source epoch: a new request/grant, ordinary progressive encoding at 20 ms, and
fresh first-enqueue timestamps. There is no copied source label, server bypass,
or ECHO branch in another client. The six server policy values are unchanged.

A custom handler may process each explicit segment and return `None`, `NoResponse`
or PCM. The runner calls `consumed` only after normal handler completion in the
current epoch. `None` records `no_response/handler_declined`. Queued responses
abandoned on cleanup/capacity/session change have explicit no-response outcomes.
The sender forwards the complete `SendResult` to `BotConfig.on_outcome`, preserving
`sent`, `denied`, `rejected`, `interrupted` and `unconfirmed`; ACK/socket enqueue
cannot create a successful application outcome. `sent` means complete source
receipt for the response, never hearing. Observer callbacks contain metadata only;
retaining an outcome does not pin PCM. Default logs record the outcome status,
never handler text, tokens, source identity or PCM.

The collector waits for handler-queue capacity, retaining its one in-flight event;
it never evicts accepted input. Shared client storage and transfer reservations
bound the additional backlog. Session loss has a separate coalesced notification,
so cancellation is not blocked by a full receive queue or absence of an audio event.
Cleanup, stale epochs, cancellation (including a handler suppressing cancellation)
and handler failure retain the original `ReceivedBurst` on the client. They report
`retained` with the cause and never advance consumption. Retained events keep their
existing transfer and shared PCM charges. They are not automatically replayed into
a handler, which could repeat external side effects. After `run_bot_session` exits,
its host must call `take_pending_events()` and handle/retain those objects explicitly.
This also transfers accepted prefixes produced by `stop()`. Drop final references
only after handling; aliases remain charged and valid until their own final owner dies.

`run_bot`/`run_standalone` and the Echo supervisor own clients without an external
recipient for pending events. At permanent session disposal, after cleanup has
preserved them, these owners explicitly classify every remaining segment as
`custody_lost/explicit_discard`, reporting identity/range through `report_loss`
and the configured outcome observer, with a safe frame-count warning. `receive_result` preserves the original
incarnation, burst, range, phase and cause for local observers. This is an
exceptional process/session-disposal policy, not successful handling or normal
protocol reset. Unexpected process death remains outside in-process guarantees.

### Shutdown and handler cancellation

A handler canceled by session loss has 0.5 seconds to finish. Its result is always
discarded. If it keeps running, the runner reports `handler_cancel_timeout`, stops
accepting work, and enters the same bounded shutdown used for worker failures. The
standalone watchdog is armed for this internal shutdown as well as for signals;
library `run_bot()` reports `TimeoutError` instead of terminating its host process.

Shutdown is observed while the initial connection and handshake are still in
progress. `BotConfig.shutdown_seconds` must be positive and at most five seconds.
The first request fixes that one budget across
connection cancellation, worker cleanup, transmission finalization, and client
disconnect. It also transfers queued input to retained custody, records canceled responses,
and cancels active handler and send tasks
synchronously exactly once. Receive, handler, busy-retry, and send boundaries
check the stop state before starting more work. Canceled child tasks, including
the saved active send after its worker clears the current-task pointer, remain
tracked for bounded cleanup. A second cancellation is issued only when that
budget expires. The library raises `TimeoutError` if user code still remains and
never terminates its host process.
Signal handling is temporary: public `run_bot()` restores the preceding Python
SIGINT/SIGTERM handlers after normal shutdown, startup failure, cancellation, or
cleanup timeout. Existing event-loop signal callbacks remain registered; host
applications may also respond to signals while the bot is running.

Cleanup finalizes any active send before `HeadlessClient.stop()` disconnects and
closes the socket, within the shared shutdown budget. This includes a send whose
worker has already cleared its active-task pointer.

The public standalone wrapper and Echo supervisor entry point also start a
five-second process watchdog on the first SIGINT or SIGTERM. A synchronous Python signal handler arms it before
queuing asynchronous shutdown, including when user code blocks the event loop.
Timer creation is idempotent under signal reentry. It remains armed through
`asyncio.run()` cleanup and exits with a failure code if Python cannot finish; repeated signals do not extend
the deadline.

See [Headless verification](../tests/README.md#headless) for lifecycle coverage, readiness budgets and commands.

## Develop a bot

[`qrz_bot.py`](../examples/qrz_bot/qrz_bot.py) loads the prepared QRZ PCM once,
captures the immutable `PcmAudio`, and returns the same object once for each complete locally held
burst. It is intentionally small so the handler policy is separate from the SDK.
Startup performs no network download and no MP3 conversion.

Run the local server, Caddy, and example from the repository root:

```console
docker compose --env-file server.local.env -f compose.yaml -f examples/qrz_bot/compose.yaml --profile qrz-bot up -d --build
```

Stop the same stack with:

```console
docker compose --env-file server.local.env -f compose.yaml -f examples/qrz_bot/compose.yaml --profile qrz-bot down
```

The Compose example builds the production headless image, then mounts only the
example script and `QRZ.pcm` read-only. It does not modify the production image.
The Compose override accepts these settings.

| Variable | Default | Meaning |
|---|---|---|
| `ZENPTT_BOT_SERVER_URL` | `ws://caddy/ws` | WebSocket endpoint, including `/ws`. |
| `ZENPTT_BOT_CHANNEL` | `Test` | Ordinary channel joined by the bot. |
| `ZENPTT_BOT_LOG_LEVEL` | `INFO` | Python logging threshold. |
| `ZENPTT_BOT_MEMORY_LIMIT` | `128m` | Container memory ceiling. |
| `ZENPTT_BOT_PIDS_LIMIT` | `32` | Container PID ceiling. |

The direct script reads `ZENPTT_SERVER_URL`, `ZENPTT_CHANNEL`,
`ZENPTT_PCM_PATH`, and `ZENPTT_LOG_LEVEL`. Android server addresses omit `/ws`,
but bot URLs require it.

### Create a custom bot

1. Copy `examples/qrz_bot` to a new source-checkout directory.
2. Replace the QRZ handler with an async function that returns `PcmAudio`,
   `NoResponse` or `None`; keep transport and lifecycle work in the SDK.
3. Update the separate Compose file to mount the new script and any required
   read-only data. Do not add it to the root production `compose.yaml`.
4. Configure a dedicated ordinary channel and run the Compose profile locally.
5. Add handler unit tests and an end-to-end exchange before operating the bot.

Prepared audio must be signed 16-bit little-endian PCM, mono, 16 kHz, and no
longer than the advertised B (60 seconds in the baseline). The example includes its own
generated Morse PCM for deterministic tests; generation details and the hash
are in [`assets/README.md`](../examples/qrz_bot/assets/README.md).
FFmpeg is an offline preparation/test dependency for other MP3 input and is not
installed in the runtime image.

One ordinary-channel bot response is available for delivery to eligible listeners. Two
automatic responders can trigger an indefinite exchange; there is no loop
detection. Use a dedicated channel and do not run multiple automatic responders
there unless that behavior is intentional.

For a remote host, give the bot its own service definition, reachable
`wss://<host>/ws` endpoint and ordinary channel. The QRZ Compose override
depends on the local server. `ECHO` is reserved for personal sessions.

For several bots in one process, create a fresh client and handler per channel,
run each with `run_bot_session` in its own task, and let the host handle signals.
The host cancels and awaits each task before closing the loop. With local tracing off, this example returns unconsumed input to a host-owned
list even on cancellation. See [trace shutdown](#opt-in-debug-collection) when tracing is enabled.

```python
from zenptt_headless import HeadlessClient, complete_input_handler, run_bot_session


async def run_echo_session(config, retained):
    client = HeadlessClient(config.client)
    handler = complete_input_handler(lambda burst: burst.audio)
    try:
        await run_bot_session(config, handler, client)
    finally:
        retained.extend(client.take_pending_events())
```

Run one instance per ordinary channel and observe each task's failures. Process
the retained events under the [PCM ownership rules](#receiver-and-application-ownership).
Keep blocking handler work off the event loop, for example with `asyncio.to_thread`.
For one dedicated bot process use `run_standalone`.

## Run the Echo supervisor

From the installed runtime directory, production Compose starts
`echo-supervisor` automatically after the server healthcheck:

```console
docker compose --env-file server.env up -d --build
```

The container runs `python -m zenptt_headless.echo_supervisor`. Installing the SDK
also provides the `zenptt-echo-supervisor` command. The supervisor maintains the private control WebSocket and creates
one independent client/runner pair per assignment through public `run_bot_session()`.
The supervisor and its sessions run in one Python process in the production
`echo-supervisor` container. Only the supervisor handles process signals; its
public `ShutdownWatchdog` remains armed through `asyncio.run()` cleanup.
Capacity and per-session queue/PCM defaults are in
[CONFIGURATION.md](CONFIGURATION.md#echo-supervisor). A session failure or fencing
does not stop its siblings. Revoked tasks remain tracked and count against capacity
until cleanup finishes. A cleanup timeout is a process-level failure: the supervisor
requests shutdown and arms its entry-point watchdog; it cannot silently leave a
runaway child. Control receive/failure/stop waiters are joined on cancellation.
Reconnecting control cancels stale sessions before accepting
new assignments. Logs contain assignment UUIDs and state counters, never tickets,
hidden channel keys, or audio.

The `HeadlessClient(..., echo_ticket=...)` option is reserved for the system
Echo supervisor. Its assignment tickets and private control channel are not
required for ordinary-channel bots and are not public server-management APIs.

## Opt-in debug collection

A direct client's owner must stop it, handle or explicitly dispose transferred
pending events, then `await client.close_debug_trace()` in `finally`.
`run_bot_session` leaves that final ownership with its caller. `run_bot`, standalone
QRZ and Echo supervisor close their owned journals after disposal, within the
remaining shutdown allowance. Supervisor children share a sink with distinct
stream numbers and cannot toggle or close their parent's sink.

For local JSONL tracing, set the [headless trace variables](CONFIGURATION.md#headless-local-structured-trace)
in the running process. A local Compose override must pass the variables and
provide a writable output directory. Retain the segment's `events.jsonl` and
the separate `headless_trace_status` line from stdout. The
[trace contract](HEADLESS_DEBUG_CONTRACT.md) defines the schema, limits and closure criteria.

Use `ClientConfig(diagnostics_enabled=True)` only for an intentional reproduction;
the default is false. `client.set_diagnostics_enabled(False)` cancels HTTP and
clears the queue. `client.diagnostic_snapshot()` reads pending data without
changing it; save it before `stop()` with the runner job/build identity.
Both entry points read `ZENPTT_DIAGNOSTICS_ENABLED`. Production Compose passes it to
Echo. To enable it in the QRZ example, explicitly add it to the service environment.
Supervisor children share one 256 KiB queue/uploader and transient numeric stream
labels. Any child receiving, sending, waiting for grant, recovering or holding
queued bot audio pauses upload. Handler/queue failures use allowlisted events,
not raw exception strings. Operational supervisor lifecycle/fatal process logs
remain separate. See [SUPPORT](SUPPORT.md) for format, retries and privacy.

See the [Headless test index](../tests/README.md#headless) for independent network, PCM, timing and trace checks.
