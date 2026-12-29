# Internal contracts

## Values and atomic server operations

Keep the current `ChannelRegistry.lock`. Mutating entry points acquire it once;
private `*_locked` helpers never acquire it recursively. No await/network call
occurs between reservation and commit. SessionManager parses, calls the registry,
then emits the returned ordered effects. Membership, floor and admission cannot
race on separate locks.

| Owner / signature | Contract |
|---|---|
| `protocol.AudioPolicy(audio_lifetime_ms, group_frames, initial_lease_ms, active_lease_ms, max_burst_ms, resume_window_ms)` | Frozen dataclass, six required safe integers; Settings supplies exactly 5000/3/3000/3000/60000/3000 once at construction. Derived W/M/heartbeat are properties, never policy fields. No active RecoveryPolicy/horizon alias. |
| `protocol.AudioFrame(source_timestamp_ms: int, payload: bytes)` | Immutable frame; envelope carries `first_sequence` and ordered tuple of frames. Sequence derives only position, never timestamp. |
| `protocol.decode_control(raw: str) -> dict` | Duplicate-key-aware raw parser, exact catalog/nested types and safe arithmetic, no state changes. Integrate into SessionManager.handle_text; preserve stable invalid_message. |
| `decode_media(message: bytes, *, expected_type: int, max_frames: int) -> MediaEnvelope` | Validate all structure, uint64 safe ceiling, endpoint and intra-envelope order before returning. Contextual replay/neighbors stay in domain. Encoder uses the same limits but independent tests. |
| `ClockSample(transport_id, ping_id, c1, s2, s3, c4)` / `ClockMapping(offset_ms, error_ms)` | Last two pong records per transport; active burst holds frozen mapping independently. Validate durations and safe sums before request admission; floor division for negative offsets. |
| `ChannelRegistry.request_floor(member, generation, request_seq, clock_sample, now_ms) -> FloorResult` | Process deadlines, validate authority, renew valid activity, look up retained request before high-water/sample checks, reserve outcome slot, then commit number/floor/result once. |
| `append_audio(member, generation, envelope, now_ms) -> AdmissionResult` | Same transaction; whole-envelope owner/extent/identity/order checks, classify unresolved positions, reserve payload+metadata, commit A/P/receipt/missing/lease together. Return exact rejection ranges and current ACK. |
| `skip_audio(member, generation, burst_id, next_sequence, now_ms)` / `end_burst(..., final_next_sequence, now_ms)` | Bound by M and known F; skip never erases accepted frames; end cannot lower A or change known F. |
| `cancel_request(member, generation, request_seq, now_ms)` | Ungranted consumes high-water with retained invalid_state; granted resolves announced holes and seals; sealed replay is immutable. |
| `resume(token, generation, transport_id, now_ms)` / `transport_lost(member, generation, now_ms)` | Commit exactly supplied larger generation, stable token; authoritative loss never moves last-valid-inbound. Old close callback has no effects. |
| `advance_deadlines(now_ms) -> tuple[DomainEffect, ...]` | Repeatedly choose earliest elapsed boundary `< now`; membership before B before lease at ties; deterministic remaining tie order by identity. Apply tail/retention/payload deadlines without moving anchors. |

Keep existing ChannelRegistry business ownership, settings validation and snapshot
path; do not create another write path. `AdmissionResult` carries immutable
rejection ranges, ACK `(burst_id,P,lease_or_none)` and lifecycle effects, not
encoded output. Deadline and valid-activity effects can occur even if payload
reservation is refused; burst admission facts cannot partially commit.

`TalkBurst` stores A, P, nullable F, grant/mapping, lease, optional T/D, state,
release_reason, optional seal/result/E, frozen recipient member IDs. Use separate
maps for live payload and immutable receipt identity `(timestamp, length, SHA256)`;
interval sets for accepted and permanently missing ranges. A missing position
with observed bytes retains its fingerprint for conflict detection; a skip-only
hole has no invented timestamp/fingerprint. Time-refused labels are never neighbor
order anchors. Admitted labels, including expired-on-arrival labels that passed
time bounds, can constrain order. Metadata stays through E even after payload
eviction. Charge each interval/identity before allocation; huge skips allocate
intervals, not per-position arrays. Preserve existing ceilings (1 MiB per channel,
160 MiB global) and debit retained domain metadata against those same counters:
512 logical bytes per observed frame identity, 128 per range node, 2048 per cached
request outcome and 4096 per burst record, plus payload length+64 per live payload
entry. These conservative accounting units are named internal resource constants,
not wire policy or an RSS measurement. Charge range splits before commit and
release merged nodes only after commit. Reuse references rather than charging a
second stored payload; per-session output reservations remain separate. The server
must check the chosen representation fits those conservative charges and prove
refusal/rollback with tiny injected budgets. A correction needs recorded evidence,
not relaxed limits to pass a test. Bound pending results with the same reserved
outcome charge; never evict a promised outcome early.

| Transition | Fixed effects |
|---|---|
| open + unique accepted frame | renew lease to min(now+L, grant+B); duplicate/loss/skip/ping cannot renew |
| open + end/lease/B | fix first T and D=T+H; release; immediately seal if known F=P |
| draining + new live tail | require label<=T and now<=D; no lease renewal |
| draining + now>D | P=F or A; F stays null if unknown; choose result |
| open/draining + cancel/member loss | resolve announced holes; seal canceled/session_lost; keep any earlier T/D/reason |
| sealed + lookup | same A/P/F/result/E; no new acceptance; missing-position replay only ACK |

Result precedence: canceled, session_lost, end_missing, complete, partial. E is
max(seal+R, latest *retained* expiry at seal), or seal+R if no payload. Final ACK
must be flushed before owner terminal. Request high-water survives record eviction.
For delayed maintenance, T/D use the logical release boundary, whereas seal time
is the actual transition handling time; do not backdate E to T or D. Deadline
ordering still determines the terminal cause before processing the new operation.

## Clock and scheduling seam (Stages 2, 4-6)

Every state owner takes `now_ms: () -> int` and explicit handling times. Python
async adapters additionally take `sleep_until_ms(deadline)`; Kotlin uses injected
elapsed clock plus coroutine test scheduler; browser uses injected `now` and
`scheduleAt(deadline, callback)` with cancel handle. Tests advance virtual time
and drain scheduled callbacks explicitly. No `asyncio.sleep(real_seconds)` or
wall-clock timeouts in these T2 adapters. Because boundaries are inclusive, a
timer wakes at deadline+1, then rechecks actual elapsed time and generation.

Android uses `SystemClock.elapsedRealtime`, already used by capture/playback;
never uptimeMillis ([Android clock reference](https://developer.android.com/reference/android/os/SystemClock)).
Linux Python production uses CLOCK_BOOTTIME milliseconds
(not the existing time.monotonic, which excludes suspension on Linux). Keep
scheduling waits separate: after wake, recheck BOOTTIME and dispatch logical
deadlines ([Python clock reference](https://docs.python.org/3/library/time.html#time.CLOCK_BOOTTIME)).
Non-Linux headless needs a suspend-inclusive OS provider (Windows
GetTickCount64), or rejects sending when no provider is supported; never silently
fall back to an excluding clock. Wall time is not a deadline source.

Browser performance.now is the elapsed clock; a lifecycle freeze/resume or
discontinuity invalidates the active sending operation and its mapping, fences
capture, preserves downlink custody, and requires a fresh sample for a new burst.
Listening itself requires no clock sample; ordinary heartbeat and stale-transport
fencing still apply.
Browser engines do not uniformly count OS sleep. Track an auxiliary wall/elapsed
delta solely as a conservative invalidation signal, never to adjust labels or
extend deadlines. A backward/nonfinite sample or a detected wall/elapsed divergence
greater than the current frozen error ends sending explicitly; a wall correction
may conservatively interrupt a send. This is not a clock-accuracy promise. The browser
must cover lifecycle resume before processing queued callbacks. If the supported
browser cannot detect suspension before a send, fail that send closed; record
the applicable local behavior. Already queued labels never get rebased.
The [High Resolution Time draft](https://www.w3.org/TR/hr-time-3/) defines the
monotonic clock contract; actual supported-engine behavior still needs qualification.

## Dispatch ownership

Keep `ClientSession.outbound_queue`, the single ordered writer and existing
queue/in-flight reservations. `PendingMedia` retains immutable source references;
reserve worst-case media and replacement-gap bytes without an uncharged copy.
The queued cursor records reservations; the completed-public-send cursor records
completed API calls, never TCP delivery or receiver custody.

Immediately before each public WebSocket send call, after application waits,
recheck the transport/generation/incarnation and current media age. Reconcile
expired positions into ordered gaps while preserving the live suffix. Do not
materialize a whole batch once and send its later messages after unchecked
awaits. Keep original domain payload through H regardless of dispatch.

Use the standard Uvicorn/WebSocket implementation through public APIs. No ASGI
extension, private socket-buffer access, synchronous final-write hook, custom
Caddy module or per-frame transport-buffer withdrawal is required. External
buffers may deliver late bytes; receivers accept valid audio without an H check.
Failed/canceled/timed-out uncertain sends end the transport resumably; recovery
uses the receiver's cursor and idempotent replay, not same-socket retries.

An identical active `listen` is idempotent. A different valid active position
requires a new transport; retire old work and fence old callbacks instead of
installing a subscription behind potentially buffered bytes. Emit `listen_reset`
through the same writer, with no old-subscription output after it. It ends the
registration, so the returned position can be registered on that same transport.
Keep queue limits, finite watchdogs, message limits and independent isolation
checks. A successful send call is not a transport timing observation.

## Sender and recovery (Stages 4-6)

Extend existing OutgoingBuffer / OutgoingAudioFrame / UplinkBuffer owners:
`enqueue(packet, local_ready_ms, operation_id) -> FrameIdentity`,
`next_batch(now_ms, generation, retry)`, `acknowledge(P, lease_or_none)`,
`reject_range(first,next,reason)`, `finish_producer(actual_count, interrupted)`.
Stamp once at the first ready encoded enqueue using the grant's frozen offset.
Keep local enqueue age and immutable server label. N/W applies only to fresh
groups; retries/forwarding have no grouping delay. Timestamp entry overhead is
10 bytes. Remember pending skip until ACK covers it, before newer media on every
transport. An invalid_timestamp range removes only that range, never prefix skip.
F is producer-owned and counts all produced frames, including rejected/expired.
Stop callback is fenced by operation and transport; terminal receipt may wait
for actual producer completion. Local waiting timeout is unconfirmed and does
not start another transmission. A complete receipt requires actual F and no
interruption; it does not certify consumption.

Use one `HeartbeatState(transport_id, outstanding, last_send_ms)` inside each
existing transport owner. First ping immediately, next due at last send+ceil(R/6),
timeout strictly after send+ceil(R/3). Queueing and other inbound traffic cannot
move or satisfy it. Reserve resume generation synchronously before connecting;
failed/lost snapshots never roll it back. The socket callback token is distinct
from membership generation and send operation ID. Resume replaces an apparently
connected old generation and never renews burst deadlines.

## Receiver custody and public headless values (Stages 4-7)

Identity everywhere is `(channel_incarnation_id, burst_id, sequence)`; retain
the original policy context. Maintain `resolved_cursor` independently of
`consumed_cursor`. Validate whole envelope and replay fingerprints before any
storage. `reserve_frame(encoded_bytes, decoded_capacity, transfer_slot)` must
succeed before storing audio and marking its position accepted. Roll back an unused
reservation if storage fails; earlier stored prefix remains owned. Decode failure
after storage is local loss, not refusal. Register listen after a snapshot without
waiting for clock sampling. Keep the existing heartbeat and sender burst mappings;
do not add receiver age calculations, expiry losses or another cursor state.

After whole-envelope validation, preserve normal resource reservation and accept
valid frames even if transport delayed them beyond H. Age alone cannot advance
the cursor as missing or make bot input incomplete. Do not apply uplink
grant/future-label/tail bounds. Exact replay cannot duplicate accepted audio or
consumption; a server gap cannot replace owned bytes. Keep the exact stored
prefix on a resource failure and H-independent custody through consumption.

| Existing owner | Reservation and transfer decision |
|---|---|
| Headless `BurstAssembler`, `PcmBudget` (64 MiB), bounded `_events` | Budget encoded holding, decoded capacity, metadata and event/transfer slots before custody. Use immutable frame/chunk blocks and freeze/transfer references; no whole-burst bytearray-to-bytes copy at exhaustion. Keep accounting across assembler -> event queue -> handler -> outgoing source. |
| Android `PlaybackQueueState`, `AudioPlayback`, `VoiceAudioTrack` | Reserve queue frame and worst-case decode/metadata before accepted callback. Transfer token follows encoded/PCM/device writes until actual playback-head consumption; release exactly once. Keep old generations through reset; decoder reset only at consumed burst boundary. Current reserveFrame/clear behavior must be split, not reused as protocol reset. |
| Browser `ReceiveBuffer`, `BrowserAudio`, worklet | Main thread owns admission credits for both packet and future PCM plus message slots. Post with reservation token; worklet ACK transfers ownership but is not consumption. `played` returns consumption/credit. MessagePort queues remain charged. Worklet frames and replies identify custody by channel incarnation, burst ID, burst index and cursor position across transport changes. |

One ordered custody ledger per client survives reset, loss and new incarnation;
stored older audio drains before new audio. Replay compares label+payload
fingerprint and never decodes/plays twice; gaps cannot overwrite custody. Keep
bounded identity metadata until the local burst replay/ordering boundary closes;
earlier consumed indices can be rejected as stale without decoding again.
Reset resolves only unavailable holes, closes a retained unknown tail as locally
incomplete and forces re-registration even at the same cursor. No unbounded PLC.
Only failed reservation pauses intake and closes with 1001; recovery begins once
capacity for the next frame/transfer is reserved, not when the queue becomes empty.
Capacity callbacks, not transport-close callbacks, lift that pause. R/H keep elapsing.

Extend `types.ReceivedBurst` (retain the name) with:
`channel_incarnation_id`, `burst_id`, `burst_index`, `first_sequence`,
`next_sequence`, `final_next_sequence: int | None`, `resolved_next_sequence`,
`source_result: str | None`, `closes_burst: bool`, `incomplete: bool`, `losses`,
`decode_errors`, `audio: PcmAudio`, `session_epoch`.
Range is disjoint from prior segments; an exceptional prefix has closes_burst=false
unless reset definitively closes it. Unknown F remains null. A normal complete
burst emits one event. A later terminal-only zero-length closing segment is allowed
if audio was already transferred; it cannot duplicate audio or certify earlier loss.

Extend `PcmAudio` with immutable `chunks: tuple[bytes,...]` and `iter_chunks()`;
keep construction from `data: bytes` for callers, but internal consumers use chunks.
An explicit `to_bytes()` convenience allocates only after budget reservation;
do not concatenate implicitly during handoff. Enforce B/M at the send/session
boundary, not as a session-independent PCM class limit. `PcmBudget.admit` counts
shared chunk identities once. Preserve weak-reference release at final owner
collection; add capacity notification on release. Dropping the last reference
after actual handling frees capacity; retainers keep it charged. No early
`release()` may invalidate other references. When the event queue is full, keep
one pre-reserved pending prefix slot, pause intake, and deliver once a consumer
pulls; never evict an older accepted event to insert an interruption report.

Extend `ReceiveInterrupted` with known identity, first/next range and
`phase: intake_refused | custody_lost`, plus cause. Use a reserved bounded error
slot/coalescing by adjacent range; no payload or token in diagnostics. Process
shutdown/explicit discard/decode failure is an exceptional loss, never success.
`SendResult` carries request_seq, identity, actual produced count, nullable terminal
F/source result and local status (including unconfirmed); do not collapse them.

ECHO/QRZ default: respond once only to a complete locally held source with known
total, no gaps/decode loss and no earlier partial segment. Incomplete input emits
an explicit no-response outcome; outgoing response uses normal paced production
with fresh grant/labels. No bot readiness floor rule or second protocol engine.
