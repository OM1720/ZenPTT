# Android client

The foreground service owns the active channel, network client, audio pipeline
and headset controller across activity recreation. This guide owns Android
session, audio routing, capture, playback, cue and power-saving behavior.
The [v5 specification](PROTOCOL_V5.md) defines the wire contract and the
[headset guide](HEADSET_PTT.md) covers button discovery, learning and input.

## Connection and transmission

`ControlProtocol` validates the exact catalog before typed dispatch, including
duplicate JSON keys, nullable fields, safe integers and the six-field policy.
`AudioFrameCodec` validates the complete timestamped envelope before storage.
[Android conformance checks](../tests/README.md#android) use independent expected wire bytes.

`ZenWebSocketClient` requires `zenptt.v5`. Its application heartbeat has one
outstanding exchange, starts immediately, schedules from the original send time,
and accepts only the matching ID and client timestamp. Other traffic cannot
satisfy it. Android targets a 1000 ms ping interval when the server advertises
30000 ms for the resume window. OkHttp periodic pings are disabled. The first
recovery attempt is immediate; subsequent failed attempts retain the bounded retry schedule. Resume
generations are reserved before dialing, including failed dials and lost snapshots.
The dedicated WebSocket client's public socket factory enables and verifies
`TCP_NODELAY` on each new socket. A failed option setup closes that socket and
preserves the original failure; the caller's ordinary HTTP client is unchanged.
A rejected resume requires a fresh transport. A PTT held through session loss
must be released before requesting a floor in the new session. Coordinator dispatch checks the
transport identity inside the transition lock; graceful disconnect remains distinct
from a receiver-capacity pause (close 1001). Peer-initiated WebSocket Close is
acknowledged through the public OkHttp callback before the existing closed-socket
recovery path runs; an empty peer code is mapped to going-away (1001).

`PttSession` retains numeric request correlation across recovery. A new snapshot
cannot create a new physical press. `OutgoingTransmissionState` owns completion,
while `OutgoingAudioStore` owns immutable `(sequence, ready elapsed time, server
label, payload)` values. Labels use the grant's frozen offset. Only fresh groups
wait for N/W; a byte-full group, producer stop and retries do not. Expiry is strictly
after H. The coordinator supplies a generation/range guard to the existing
transport after ByteString construction and queue callbacks, immediately before
public binary send. A refused range cannot fall through to end handling before
its newly expired skip is sent. API return is not receipt. An expired prefix creates a pending skip sent before media until ACK;
`invalid_timestamp` removes only its named range. ACK releases payload, never the
produced count or a completion receipt. F is frozen after the capture-stop barrier,
including a ready encoder tail and locally refused production. At enqueue, Android
retains an encoded frame only if its timestamp is at or before the original burst
deadline. A later encoder result counts toward F but has no payload queued for
transmission or retry. Local finalization
waits H+R from producer completion and reports an unconfirmed failure on expiry.
Lease/B/count limits fence new production without rebasing retained labels.

## Server grant and tone semantics

A press starts a floor request. Only the matching grant authorizes capture.
The grant tone signals that the floor, recorder and route are ready. An awake
transmission has one 100 ms tone. A PTT-triggered wake has two with a 100 ms
gap. Release before capture, denial or an incoming-audio wake clears the
double tone. One recorder runs through warm-up, tones and encoding.

`AudioCapture` uses suspend-inclusive `SystemClock.elapsedRealtime`. The coordinator
fences producer, failure and stop callbacks by operation. `AudioPipeline` initializes
a new capture request only after the previous worker's cleanup; a stopped pending
request cannot reactivate the recorder after a playback/route barrier. The selected
communication route supplies the matching microphone to `VOICE_COMMUNICATION`.
Capture snapshots an already available expected input before creating the
recorder, with a post-creation lookup if the route exposes its input later. It
verifies the actual recorder input against that ID after warm-up and during every
read before sending
audio. The next request selects from the current topology. It leaves the idle
recorder on that platform route.
After recording starts, the same capture worker initializes the grant cue during
the existing 100 ms recorder warm-up. Input remains discarded until the original
warm-up deadline. Cancellation and the actual input route are checked before the
cue. One PCM buffer carries the selected tones and the intervening silence on
the communication output. The worker discards microphone input through cue
playout and releases the track before encoding speech. Capture paces new
encoded frames at most once every 20 ms, including when a Bluetooth read returns buffered samples.
A stop interrupts an in-flight blocking read. The capture thread
finishes any admitted encoded frame before stopping and releasing the recorder.
The coordinator flushes that ready tail during capture stop. The final sequence
is frozen after capture completion.
Native capture/encoding and playback/decoding use a pipeline-owned scheduled pool
of two audio-priority workers, preserving concurrent capture and incoming playback.
Its dispatcher also schedules their delays and timeouts.
Route/control work retains the existing IO scope. Route setup explicitly
requests the chosen communication device on first selection, even when it
matches the platform default. A later setup verifies the existing request
against the actual route and selects again on mismatch. A cue reuses an owned
route when Android confirms both communication mode and the same device.
Playback verifies the actual track output. An announcement may prepare the route
while the existing session is awake and its idle deadline has not expired. This
does not extend that deadline. This preparation makes the phrase's mode request
early so SDK policy work can run before the receive buffer fills. The worker
creates AudioTrack only for actual incoming media, after repeating the mode request
and checking the wake and current route; an empty or cancelled announcement creates
no track.
## Incoming audio buffer

Five ordered positions (frames or finalized losses) start playback of an open
burst. A shorter sealed burst can drain immediately. AudioPlayback conceals
up to three consecutive missing frames. A gap of four or more produces one
burst of static. The device playback head determines actual consumption.

Initial playback fill covers the platform's estimated minimum buffer, with a
20 ms floor and the existing 100 ms write-ahead limit. One Opus frame alone can
be shorter than the native output quantum. Actual capacity bounds the threshold;
playback still runs at 1x and device-head consumption remains the completion gate.
The coordinator explicitly requests a drain for a sealed prefix whose frames are
already queued, even if they have not yet been consumed. This lets a short prefix
start without waiting for the same custody credits that only playback can release;
the playback generation and FIFO remain intact.
At a drain boundary, a shorter remaining burst temporarily lowers this fill to
the pending PCM count. After actual consumption the normal threshold is restored
before the next queued burst; no silence or synthetic consumption is added.
The playback owner publishes the end marker before clearing its active flag.
A timed-out poll checks for queued events before releasing the track so the
end marker can drain the track that consumed the burst. Full close joins native cleanup,
closes the owned dispatcher, then reports completion and cancels that scope.

`IncomingAudioStore` keeps custody independently of device transfer and consumption.
Listening after a snapshot needs no clock sample. Preserve the existing admission
path without an H check: correct late audio is accepted after validation and
bounded storage, then retained through consumption. Age does not advance the
cursor as a missing position or create a local loss. Every
frame credit covers encoded storage, worst-case 20 ms decoded PCM and a transfer
slot; the credit follows the packet into playback. A separate bounded replay ledger
reserves the burst's maximum identity count before admission. Its ceiling is
two baseline bursts (6,000 identities). Outstanding frame credits follow
`B / frame duration` up to that ceiling (3,000 for the baseline).
Sealing releases only the unused reservation;
actual replay identities and held payload remain charged until their FIFO boundary
completes. These are local ceilings, not policy fields or
an RSS measurement. Protocol reset, reconnect, new membership/incarnation and
view-model cleanup close unavailable tails while retaining older accepted packets
and their original identity/policy. Gaps cannot replace held payload. Capacity
failure refuses only the unstored suffix and pauses intake; consumption can resume
intake while older audio remains held.

Playback uses the composite incarnation/burst key and one FIFO. Device enqueue and
PCM writes transfer custody; `PlaybackConsumptionLedger` releases successful
credits only when `AudioTrack.playbackHeadPosition` reaches the packet's final PCM
frame.
Playback diagnostics record the first ten observed underrun increases with the
written and played positions, write-ahead, queue depth, wait and write gap.
Drain diagnostics distinguish underruns before and during the final PCM tail.

The per-track ledger normalizes the SDK's unsigned32 head across wrap against
actual written PCM. Stopped/reset/impossible progress invalidates the head instead
of releasing credits; cross-thread backlog uses the last valid observed count.
Pending device PCM without head progress for 5,000 ms of Android uptime fails
playback without granting credits. New writes cannot renew that bound; actual
head progress can. Protocol/capture expiry continues to use suspend-inclusive time.
See the [AudioTrack head contract](https://developer.android.com/reference/android/media/AudioTrack#getPlaybackHeadPosition()).
The worker selects queue delivery or its 10 ms poll timeout atomically. A timeout
cannot remove a charged frame without handing it to the worker. That bounded
handoff records the pending frame/loss/end owner before cancellation or fallible
device reads; stop is checked before rendering and existing cleanup settles the
pending event. Poll expiry never grants consumption credit.

Decoder changes wait for the prior burst's consumed boundary. Output stays
at 48 kHz / 1x; network backlog never changes playback speed. Explicit discard,
decode/render failure and drain timeout report local loss, not successful listening.
`ChannelUiState.receiveFailure` is the bounded local identity/range/cause slot;
it distinguishes `intake_refused` and `custody_lost`. Playback activity/PCM diagnostic
observations are not listening acknowledgements. View-model close drains custody
before closing the pipeline; abrupt process death cannot provide this guarantee.
Drain failure has a separate completion after audio resource release: it permits
coordinator cleanup without reporting successful listening or playing ChannelFree.
Failure before end registration remains attached to that playback generation.

Support report reliability text is calculated from current coordinator data when
the report is requested. Queue/custody telemetry does not publish unused text into
UI state on each media frame. Functional RTT, PTT and gap metrics still update
immediately for the screen and accessibility.

## Service indicator semantics

Four additional mono PCM16/48 kHz indicators are generated locally without
audio assets or new dependencies:

| Indicator | Signal | Audience and trigger |
|---|---|---|
| Channel free | Damped 680 Hz burst, 40 ms, 22% amplitude | The sender after confirmed normal release and listeners after their local playback drains. An interrupted sender hears the interruption cue. |
| PTT queued | Dry 32 ms wooden tap: 1.2/1.9 kHz inharmonic resonances at 70/30, deterministic 2 ms noise transient, 1 ms attack, natural decay, 14% peak | Only the requester while a physical hold is deferred. It starts immediately and repeats every 800 ms through 4800 ms. |
| PTT rejected | Two 360 Hz tones of 70 ms with a 50 ms gap, 35% amplitude | The requester when PTT is pressed during reception or an attempt fails before capture starts, and the sender on the first capacity refusal for a transmission. |
| Transmission interrupted | 700-to-350 Hz sweep, 220 ms, 45% amplitude | The sender only after an active transmission ends finally because the lease or fixed burst limit expires, or capture/transport fails. |

Every signal has a short fade-in and fade-out and must remain below PCM
clipping. Service indicators are always enabled; the existing grant tone and
static loss cue keep their independent semantics.

The channel-free indicator is an ordering barrier. A listener plays it only
after all ordered speech has drained. A sender plays it only after the server
confirms the matching burst's floor release with `ptt_ended`. Its state may
still be `draining`; that is separate from final server sealing. On an abnormal local end,
the interruption indicator replaces the channel-free indicator so that the
sender never hears both.
Connection loss and reconnect alone produce no service indicators.

On the first v5 `audio_rejected(server_busy)` for a transmission, including a first refusal while its final audio is awaiting acknowledgement,
Android plays the two low rejection tones and shows the capacity warning.
Eligible uplink retries continue. A request denial before capture requires a
fresh press.

One [absolute PTT deadline](PRODUCT.md#talk-and-listen-behavior) begins at
the original press and covers local deferral, route wake, sending and recovery.
At expiry the client cancels the attempt. A late matching grant is finalized
without enabling capture.

The queued cue starts on absolute 800 ms boundaries. If the indicator player
is occupied, skip expired cycles. A ready connection, rejection, release,
Disconnect or session change ends the current local deferral and future taps. An already-started tap
finishes normally after release, and the grant or rejected sound follows it
without overlap. Explicit Disconnect and session replacement stop capture and cues immediately,
so they may truncate the current 32 ms tap. Accepted receive audio retains its
owner through drain or an explicitly recorded exceptional loss. The indefinite
Snackbar says `PTT queued — keep holding and wait for the grant tone.` If the hold is still deferred when its five-second deadline arrives,
it is canceled once, the rejection indicator plays, and the
Snackbar says `Connection unavailable — release and press PTT again.` A late
reconnect cannot send that expired request.

Android prepares the tap and rejection waveforms when it creates the indicator
player. One deferred hold reuses its communication AudioTrack for successive
taps and its closing rejection. Each playback verifies the selected output
route. The hold releases the track when its final sound finishes or the hold
ends with the track idle.

The end of a server burst moves local playback to `Draining`. PTT preserves
the accepted tail; stale callbacks cannot settle a newer playback generation.
Capture and the grant tone respect playback/cue cleanup barriers. Active incoming
speech rejects PTT. Ordinary and ECHO playback use the same custody rule.

In ECHO, capture is stopped and its recorder is released before the normal or
interruption indicator. Returned ECHO frames may arrive during the indicator
but remain buffered until it completes. Playback then starts with no lost
frames.

Every service indicator uses the current phrase's communication route and
`USAGE_VOICE_COMMUNICATION`. It does not switch to newly available Bluetooth in the
middle of a phrase. If that route disappears, the phone speaker is selected.
Off always selects the built-in speaker; On prefers Bluetooth SCO/BLE at the next
phrase boundary. Every
indicator owns one short-lived `AudioTrack`; jobs are serialized and the track is
stopped and released in `finally` cleanup. The track uses `MODE_STREAM` with
`CONTENT_TYPE_SPEECH` and matches the proven speech playback path. Before
`play()`, the complete indicator PCM is written and the streaming start threshold
is limited to the prepared frame count. If Android returns a larger threshold,
the remaining priming frames are silence. `MODE_STATIC` with voice-communication
attributes is not portable and produces an uninitialized track on some Android
versions.

Cancelling queued PTT by release, explicit Disconnect, ordinary connection or
reconnection, recovery, and incoming speech do not generate rejection or
connection indicators.

## Communication route and power saving

Joining a channel prepares the saved communication route immediately. The
microphone is not kept recording while idle. Keeping only the route ready
removes the normal SCO startup delay from active use while avoiding continuous
microphone capture.

The configurable idle timeout is stored in shared preferences and edited in
Settings. Its default and accepted range are listed in
[`CONFIGURATION.md`](CONFIGURATION.md#android-runtime-constants).

PTT press and incoming audio are both activity. Either event updates one
monotonic last-activity timestamp. Incoming packets must not create or restart
a coroutine per packet; one idle monitor observes the timestamp.
Because Android may delay that monitor while the screen is locked, every new
activity also compares the monotonic timestamp with the configured deadline.
An expired deadline is treated as a wake even when the monitor did not get CPU
time to record sleep first.

| State/event | Required behavior |
|---|---|
| Channel joined | Prepare the selected phone/Bluetooth route, mark it awake, start idle monitor |
| PTT while awake | Reset idle time; retain low-latency route |
| Incoming audio while awake | Reset idle time and play normally |
| Timeout with no active capture/playback | Clear communication device, restore `MODE_NORMAL`, keep WebSocket and SPP connected |
| PTT while sleeping | Prepare the selected route in parallel with the network request; use double grant tone after grant |
| Incoming audio while sleeping | Prepare the selected route without tones, buffer packets until playback can start |
| Disconnect | Stop capture and queued cues; drain accepted playback before releasing its route and resources |
| Transport loss | Preserve immutable queued labels and receiver custody; obey the original lease/B and membership deadlines. An interrupted operation needs release and a fresh press; recovery cannot relabel frames or renew a grant. |
| App backgrounding or screen lock | Keep WebSocket, SPP, audio reception and the active route policy running; hold a bounded partial wake lock only while PTT is pressed |

The route must never be cleared in the middle of capture or playback. Route
preparation/cleanup jobs and capture/playback cleanup are ordered under the
existing audio job lock. Capture and playback wait for an in-progress wake job
before creating their Android audio objects.

## Device routing details

`AudioRouteController` waits up to three seconds for Android to report the
selected communication device. SPP carries button commands independently of
SCO/BLE audio readiness. Headset setup cannot request the floor or start capture.

Android commonly exposes separate SCO sink and source device IDs. The
communication-device API selects the sink; the actual microphone source is
verified through `AudioRecord.routedDevice`. Playback uses
`USAGE_VOICE_COMMUNICATION` and verifies `AudioTrack.routedDevice`.

With the headset switch On, Bluetooth SCO is preferred, followed by a BLE
headset, with explicit phone fallback if unavailable. Off selects the built-in
speaker and microphone. On the phone route, capture accepts any actual
`TYPE_BUILTIN_MIC` port. On the Bluetooth route, capture requires the expected
input type and device ID. An absent or mismatched input stops capture.
A2DP is not the PTT voice
route because it does not provide the bidirectional low-latency communication
path required by this feature.

## Deferred headset changes

`PttForegroundService` owns the pending setting in memory. `AudioPipeline` captures
barriers for the current capture/playback/cleanup jobs. New speech waits for the
route-change job, preserving the incoming queue. Each playback job ends at a drained
burst boundary; it does not wait for future queued bursts. The service also waits
for held/queued PTT and releasing state, then closing indicators, before committing
through `ConnectionPreferences`. Save failure leaves the previous policy intact.
Cancelling setup cancels an unapplied Save. Repeated switch input is disabled while
pending; Reset/Undo can replace the pending value through the same path.

Communication-route preparation is serialized. Playback and indicators explicitly
prefer the selected output and verify actual routing. Missing or rejected phone
selection fails closed; system-default Bluetooth is never used as an Off fallback.
Device removal ends a capture whose selected input disappeared and releases hardware
PTT. It does not release an independent screen hold or resume a failed transmission.
Connected Bluetooth becomes eligible again at a phrase boundary, without changing
the persisted enabled flag. Route clearing remains forbidden during active audio.

## Detailed local trace

`Detailed local trace` is a default-off control of the Android acceptance
observer in debug builds. The
foreground service owns one process-local segment; activity recreation does not
restart it. The setting is not persisted. Server-controlled support collection and its
HTTP schema are independent. A server/channel change does not reset the segment;
numeric aliases distinguish operations, transports and bursts. Service stop closes
it asynchronously after session/audio teardown. Process death leaves no terminal
record and therefore incomplete evidence. Export never enables collection, restarts
the service or deletes originals; only closed segments can be collected with
`adb exec-out run-as app.zenptt cat files/detailed-trace/<segment>.jsonl` on an
explicitly authorized debug installation. A matching empty `<segment>.closed` marker, created only after flush/close
succeeds, is also required. A live snapshot cannot certify closure.

Schema 1 is newline-delimited JSON. The header contains generated segment/process
UUIDs, schema, versionCode and suspend-inclusive elapsed origin. Records contain
strictly increasing ordinals, elapsed time, an allowlisted event enum and typed
numeric/Boolean facts: generation, operation, alias, first/next sequence, count,
bytes, decision/return time, deadline, offset and accepted; reasons/control types are
allowlisted enums and inbound is a Boolean. There are
no arbitrary text fields. Protocol identities become segment-local numeric aliases
in a bounded 4096-entry map. Source/method, exact APK, host/boot and scenario identity
come from the frozen outer acceptance manifest; the product cannot invent them.
Aliases are limited to 128 characters before mapping. No payload, packet hash,
channel/server/device identifier, token or exception text
belongs in this trace. The existing private capture observer retains its separate
explicit packet-hash and independent PCM/tail contract.

Bounds: 8192 queued records; at most 768 UTF-8 bytes per record; 64 MiB per segment
including reserved terminal space; at most four retained segments (256 MiB logical
file bytes). The IO writer uses a bounded 8 KiB file buffer; successful flush and
close are required before the closed marker is written. Once all slots are occupied, enabling fails visibly and preserves all
originals. No automatic artifact retirement is performed. One maximum 60 s burst
has 3000 frames: budgeting 24 records per frame plus 4096 session/retry/finalizer
records gives 76096 * 768 = 58441728 bytes, below 64 MiB. The queue covers 341
frames at that rate while the writer drains; it does not promise arbitrary stall
absorption. Long sessions or stalled writers may fill these bounds and must be
reported incomplete. These logical bounds are not an RSS measurement.

The PTT foreground service follows the [server's support policy](SUPPORT.md#enable-collection).
The Settings diagnostics card shows the collector state across activity recreation.
The service keeps a bounded private checkpoint that can be restored after
process restart while the same server collection is open.
The debug acceptance observer controls the local trace and reads its closure status.

Support snapshots copy immutable bounded queue state under the collector monitor
and format the export after releasing it. Snapshot schema and upload ownership
remain unchanged.


Audio/protocol callbacks capture immutable scalar facts and use a nonblocking
queue offer. Serialization, directory/file access, flush and close occur on the IO
writer. No per-frame hashing occurs. Loss/rejection counters and the first bounded
failure code live outside the event queue. Disable closes admission once; a 5000 ms
close watchdog marks incomplete without blocking voice/service teardown. Writer
open/write/flush/close errors, queue/alias/record/file overflow and close timeout
latch failure; later success never repairs that segment. Re-enabling requires the
previous writer to finish and creates a new identity. A positive trace requires
zero loss/rejection, ordered records, expected scenario operations and exactly one
complete terminal record with confirmed file closure. Missing/duplicate/reordered
records, wrong identity or semantically false operations reject admission.
`scripts/read-android-detailed-trace.py <trace.jsonl> <expectations.json>` validates
this structure plus the exact ordered event projection supplied by independent
scenario observations; it reports trace completeness only, never native acceptance.

Noninterference: controlled off/on inputs must produce identical wire bytes,
labels/F, custody, public outcomes and errors. Native acceptance additionally keeps
existing signal/order/tail, consumed-head, queue/capacity and protocol deadline
criteria unchanged. Independent wire, PCM, Android elapsed clock and resource
observers remain mandatory; trace records alone cannot establish those facts.

## Verification boundary

See [Android checks and coverage](../tests/README.md#android) for managed ordering and concurrency verification.

Native acceptance requires the explicitly authorized, uniquely versioned APK pair
and local runtime evidence for JNI/AudioRecord/AudioTrack, device-head consumption,
route/permission loss, revoked permission, capture tail, service cleanup and minimal
ordinary-channel/ECHO/recovery interactions. Compilation alone cannot establish
these results. See the [Android evidence matrix](../tests/RELIABILITY_MATRIX.md#android-evidence).
Physical locked-screen headset behavior remains separate under
[MANUAL_TESTING.md](../tests/MANUAL_TESTING.md). One fixed peer suffices where a peer is
required; do not multiply isolated checks into client matrices.
