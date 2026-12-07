# ZenPTT browser client

Purpose: own browser-client boundaries, local development, and verification.
The network contract remains in [`PROTOCOL_V5.md`](PROTOCOL_V5.md).

Audience: developers, testers, and operators.

Authority: this document owns browser behavior, audio and recovery boundaries, and local development. The wire contract is in [PROTOCOL_V5.md](PROTOCOL_V5.md).

Code anchors: `web/src`, `web/compose.yaml`, and `web/Dockerfile`.

Update when: browser behavior, ownership, prerequisites, or verification changes.

## Current scope

The audio client targets desktop Chrome. Its installable web-app
metadata targets Android Chrome, iPhone Safari, and desktop Chromium browsers without
changing runtime capabilities. The client supports connection to the page's server,
normal channel selection, private ECHO admission, participant counts, and explicit
disconnect, live audio, mouse/Space-held PTT, and bounded recovery. **Connect** also
prepares microphone and playback; allow the browser's microphone permission when prompted.
PTT remains disabled until audio is ready. Audio preparation failures show **Retry audio**
without disconnecting the session. Listening needs no initial PTT press.
Main and Settings follow the Android Halo design. Settings and history persist
locally. Physical audio and browser installation require operator checks.
An unavailable membership starts a fresh session without clearing accepted playback.
The browser displays the server-supplied participant count, like Android. A ready
ECHO session normally shows two connections, including the assigned bot; if the
bot is unavailable, the count is one.

The PWA layer consists only of a manifest, launcher icons, and standalone display
metadata. It has no service worker, offline cache, custom install prompt, background
service, notification integration, wake lock, or Bluetooth PTT. While the page is
active, the client retries a lost transport. If membership has expired it
joins afresh while retaining accepted playback. Installation does not provide background recovery or relax browser audio
restrictions.

`ZenPttClient` owns one transport independently of React. `connect`, `disconnect`,
`pttDown`, `pttUp`, `enableAudio`, `selectMicrophone`, `ping`, `setDiagnosticsEnabled`, `diagnosticSnapshot`,
`subscribe`, and `getState` form its UI boundary.
Changing channels waits for the old socket
to close, bounded by one second. Pending opens and stale socket events are fenced.
Page exit disconnects on a best-effort basis; a browser crash still follows server
presence and session expiry. React StrictMode and normal rerenders do not create
another client.

## Halo and browser settings

The [Halo design](UI_DESIGN.md#halo-grammar) defines the common shape and
quality bands. The browser respects reduced motion and exposes the current state
and link metrics to assistive technology.

Outgoing quality uses the oldest unacknowledged frame's age relative to the
sender's frame lifetime H. The ring uses the [Halo quality bands](UI_DESIGN.md#halo-grammar). Incoming quality reflects
rendered burst losses (one to three fair, more than three poor) or blocked playback.
The last active path remains displayed at rest; RTT never changes the ring. Exact
RTT, grant delay, gap count, and blockage are available to screen readers and the
debug collection switch. Screen reader/Enter activation toggles PTT; navigation, blur,
page hiding, or pointer cancellation releases it. Outside text inputs, Space is
reserved for PTT on Main, even when a navigation button retains focus. On Settings
it is consumed without transmitting or activating buttons. Enter activates focused
buttons. Text fields retain normal Space input. Key repeat and key release cannot
activate navigation after returning from Settings.

Browser adaptations are deliberate: Main centers ZenPTT between power and Settings
in its header. Its footer offers an Android download on the right; the hover hint
uses the version from `/app/latest` and links to that version's APK. If metadata
is unavailable, the latest-download link remains available without a claimed version.
Connect starts audio preparation synchronously from the user gesture,
before waiting for the WebSocket handshake. The core starts listening only after
both admission and audio preparation complete. Preparation errors survive a later
snapshot and offer Retry audio; disconnect cancels pending preparation. The
saved channel is restored as a draft and requires Connect after reload, and only
browser-applicable settings are shown. Main/Settings navigation preserves the
session and receiving audio but releases PTT. History contains the four most
recent ordinary channels plus ECHO. Invalid submission opens history; Escape
dismisses it without resubmitting. Channel history and the selected microphone ID
are saved under `zenptt.web.preferences.v1`; denied/full/corrupt storage falls back
to in-memory settings with an explanatory error on a failed save.

Settings stacks Server/Ping, Audio, and Diagnostics vertically. Audio groups the
microphone selection and system-default output. Web build appears in small text
in the footer. There is no Controls section: hovering the Halo shows
"Hold the Halo or Space. Speak after the talk tone. Release to listen." Other controls have contextual
hover hints and retain accessible names. Ping opens
an unjoined v5 connection for at most five seconds and never changes membership.
Microphone selection applies immediately; a live change replaces only the input
stream, keeping the playback graph. Failure keeps the old input. A saved device
that is no longer available requires selecting System default. Home is disabled
while microphone replacement is pending. Browser permission is requested only
through Connect, Retry audio, or an explicit microphone selection.

Local audio cues cover grant, channel free, rejection, and interrupted
transmission. The grant tone and the two rejection tones use the
[Android awake tone duration](ANDROID_CLIENT.md#server-grant-and-tone-semantics).
The browser checks the [product PTT deadline](PRODUCT.md#talk-and-listen-behavior)
against monotonic elapsed time from the first press, including when the timer
callback is delayed or the transport changes. The deadline is inclusive. An
expired or released attempt is canceled by its original request ID. A press
on a known busy floor is refused locally.

On grant, the microphone stays disabled until the grant tone's AudioBufferSourceNode
ends in the running AudioContext. Release or cancellation fences that completion
callback. The Halo remains in its waiting state until the Worklet confirms that
capture started, and the accessible status says to wait for the tone.
Cues use the default output. Local icon notices are included at
`/web/licenses/ICONS-LICENSE.txt`.

The first `audio_rejected(server_busy)` for the burst shows the capacity reason
and plays the two low rejection tones. Eligible audio retains its original
identity for retry. On the sender, the matching successful sealed result
and local capture-stop barrier allow the channel-free cue. An interrupted
outcome uses the interruption cue. On the listener, the channel-free cue
follows consumption of the final worklet boundary and all held audio.

The page-wide client follows the server's [support policy](SUPPORT.md#enable-collection).
Settings shows the current collector state. The bounded RAM queue waits for
three seconds of voice idle, uploads one batch at a time, cancels for voice and
clears on explicit disable. A reloaded page reads the policy and can reclaim an
IndexedDB checkpoint from the same open collection.
`window.zenpttDiagnostics.snapshot()` is read-only automation access to the same
queue; browser tests attach it before context teardown with job/build identity.
The diagnostic checkpoint is separate from locally persisted preferences.

The client offers only `zenptt.v5`. `protocol.ts` validates the complete strict
catalog, duplicate keys (including escaped aliases), safe integer semantics,
canonical UUIDs, nullable fields and timestamped binary envelopes before state
mutation. Lossless parsing rejects rounded fractional input. The semantic ceiling
is 2^53-1 even for uint64 wire timestamps; revision/count bigint presentation does
not relax it. Independent fixtures supply expected values, not another client.

## Detailed local trace

Browser support reports include selected trace events and voice summaries while
collection is enabled. The standalone test trace records the full sequence
described below. See [SUPPORT.md](SUPPORT.md) for upload and reading instructions.

The trace covers transport generations, recovery triggers and close codes,
resume rejection reasons, ping/clock decisions, PTT/grant/policy,
producer ready/stop/F, grouping/retry/expiry/skip, public send calls, results,
listen/reset, custody/credits and actual Worklet transfer/consume/decode boundaries.
Records have at most 512 bytes, 16 values and 4096 transient numeric identity
aliases per segment. Audio/packet payloads, channels, server URLs,
tokens, device names and arbitrary exception text are excluded.

Trace `at` uses the last sampled browser elapsed value. Support events for a
transport retry or terminal close with a valid pong sample capture the elapsed
time at the incident. Subtract the last pong's `timestamp` from `at` to obtain
its age on the browser clock when that clock remained continuous.
Worklet renderFrame is a separate clock domain. Off mode adds no
trace clocks or timers. A trace alone does not establish latency or audible sound.

With support uploads off, automation uses `await window.zenpttDebugTrace.enable(identity)` and
`await window.zenpttDebugTrace.close()`, plus `status()` and `snapshot()`. Supply a canonical
run UUID, source/method SHA-256 values and a build label for qualified observations.
The local snapshot retains up to 65536 records and 32 MiB of record payload.
It includes attempted/written/dropped/rejected counts and closure status.
A complete segment requires zero losses or rejections and a `trace_end` after
every expected Worklet source closes. The close operation waits at most 500 ms
for Worklet closure. Synthetic test PCM and original wire captures are separate
private test artifacts.

## Clock, sender and recovery

`HeartbeatState` owns one outstanding application ping and two matched samples
per transport. The first ping precedes join/resume; admission and listening do
not wait for its reply, while new PTT requires a usable sample. At the baseline,
interval is 500 ms and timeout is
strictly after 1000 ms. An overdue matching pong triggers resumable transport
recovery even if its callback runs before the timeout timer. Other traffic cannot satisfy a ping. Clock mapping uses
signed floor rounding and is frozen by each grant. New transport samples never
relabel an old burst. Settings Ping remains a separate unjoined probe.

`ZenPttClient` reserves a higher membership generation before dialing, including
failed dials and lost snapshots. It fences socket and capture-operation callbacks
separately. Resume verifies member, token, incarnation, generation, policy and
known request high-water. A rejected resume needs a new transport. Recovery starts
immediately without waiting for close; later failed attempts retain the bounded
0/250/500/1000/2000/5000 ms schedule. Browser WebSocket APIs prohibit application
close code 1001, so local resumable closure uses private code 4000; the server's
non-1000 transport-loss rule applies. Intentional leave remains 1000/disconnect.
There is no client-created membership grace or ACK heartbeat.

The browser uses all six fields from the session snapshot. The
[server profile](CONFIGURATION.md#server-feature-settings) lists their defaults. Numeric request
sequences survive resume. `UplinkBuffer` stores immutable sequence, payload,
first-ready elapsed time and source label. The worklet captures/resamples PCM and
allows three unacknowledged 320-sample transfers (3840 PCM bytes). BrowserAudio
encodes each frame with the existing Opus WASM codec, samples the main elapsed
clock and immediately passes the ready packet to the outgoing owner. Raw PCM
credits return before callbacks can request the stop tail. Transfer exhaustion
fails capture explicitly while accepted playback continues. Ready Opus never
waits in MessagePort, and render time is not converted into an enqueue clock.
The main thread rejects invalid/future ready labels, preserves the produced count
and rechecks continuity and expiry before sending. The additional codec instance
uses the existing fixed 16 MiB WASM memory; it is released with the audio owner.
Fresh groups use N/W/byte-full/stop rules; retries have no grouping wait. Strict
age>H expiry retains a pending skip before all newer/retried media until ACK.
`invalid_timestamp` removes only its range; `server_busy` keeps identity for retry.

ACK releases payload without reducing production or confirming completion. The
capture-stop barrier includes ready encoder output and the padded final frame;
only that barrier freezes F. Lease/B/count bounds stop production. Early terminal
results wait for producer completion; a retained terminal whose grant was lost
cannot start capture. Complete requires matching F and no interruption. Local
waiting lasts H+R from completion and ends as unconfirmed, without changing the
source receipt or restarting a held press. Release must precede another press.

`BrowserElapsedClock` brackets each wall reading with integer `performance.now()`
reads. Before the first valid pong on a transport the wall/elapsed comparison
allows 2 ms of rounding. A pong or an active grant supplies its own tolerance.
If the elapsed tick advances during sampling, the client retries once. In idle
use a second bracket spanning exactly 1 ms is skipped. The next check uses the
last valid baseline. During voice work or a held PTT, a second ambiguous sample
invalidates the clock. This avoids treating a scheduling pause between
reads as a clock correction without increasing the frozen clock error.
Auxiliary wall/elapsed
divergence greater than the frozen error, a backward/nonfinite clock, document
freeze/resume/visibility changes, window pagehide/pageshow, or suspended audio
invalidates sending before queued callbacks can transmit. Wall time never repairs
labels or extends deadlines. Invalidated producer output still contributes to
actual F but cannot acquire replacement labels; the operation is canceled.
A fresh transport/sample is required. This conservative policy may interrupt on
wall-clock corrections. It preserves accepted playback and asks for a gesture to
resume a suspended AudioContext instead of replacing its queue.

Unsupported or unobservable continuity must fail sending closed, not rebase labels.

## Audio custody and consumption

`BrowserAudio` preserves gesture-based permission, microphone replacement, cues,
48 kHz output, and the existing 48-to-16 kHz resampler. Encoding follows the
[v5 Opus profile](PROTOCOL_V5.md#authority-and-scope). Playback is always 1x,
with up to 260 ms of initial buffering. Playback can start as soon as fourteen
frames are queued, enough for the first frame and 260 ms of reserve. Backlog does not change speed or
initiate transport recovery. The worklet conceals the first three consecutive
confirmed losses. It renders one frame of static at the fourth and silence for
any remaining losses in that gap. The cue occupies the existing 20 ms position.
The next valid frame retains its place in the playback sequence.

`ReceiveBuffer` has independent resolved and consumed cursors. It validates the
whole envelope, replay bytes/labels and ordering before any reservation; only
capacity failure permits an accepted prefix. Preserve reception without an H
check in `ZenPttClient` and `ReceiveBuffer`; listen needs no prior clock sample,
and valid late audio is not converted into a local gap. Accepted playback is
retained through consumption. Original
incarnation, burst, sequence and frozen policy survive reset, reconnect and fresh
membership. Gaps cannot replace accepted payload. Reset closes unavailable tails
as incomplete with nullable F, never inventing silence or a source result. Every
reset re-registers its authoritative position, even when repeated or behind held
custody. Continuing listen needs no per-frame or per-burst progress messages.

Admission reserves one of `B / frame duration` frame credits across all
bursts through encoded custody, MessagePort
transfer, future 960-sample PCM and actual worklet consumption. A separate 6,000
identity ceiling reserves M entries per burst before admission. Replay entries
retain exact original payload bytes until the sealed ordering boundary is consumed;
this bounded representation avoids an asynchronous hash/admission race. Account for
up to 1,275 bytes per identity plus one transferred encoded copy, 3,840 PCM bytes
and fixed transfer metadata per outstanding credit. At the baseline there are
3,000 frame credits. A smaller B in a new session applies to intake immediately.
Playback keeps earlier accepted audio until consumption returns enough credits
to take the next frame. These logical ceilings bound the client's own storage
accounting. The browser refuses policies requiring more than 3,000 frames per burst.

Messages carry a composite cursor as the local reservation identity. `transferred`
means worklet ownership, not consumption or hearing; `played` releases a credit
only after the final PCM sample has entered the render output. Duplicate/stale
acknowledgments cannot release another frame. Burst-end markers include nullable
F, source result and local incompleteness. The worklet stores encoded frames and
decodes only the FIFO head, changing decoder at the consumed burst boundary.
Final PCM drains before the boundary acknowledgment. Reset commands cannot clear
old epochs. Actual DAC/speaker audibility remains outside this local observation.

On exhaustion, intake reports `intake_refused`, closes resumably and preserves
all accepted data. Capacity callbacks reserve the next intake credit before
recovery; older queued audio need not be empty. Receiver/storage state remains
bounded while R/H elapse. Decode, transfer or unrecoverable render loss reports
`custody_lost` with original identity/cause once; source results remain unchanged.
An overfull worklet transfer preserves its earlier FIFO. Capture-only failure
cannot clear playback. `ClientState.receiveFailure` is the bounded local failure
slot; it is neither a wire ACK nor a hearing diagnostic.

Disconnect/channel change/protocol cleanup stops capture and closes unavailable
receiver tails, retaining the audio graph until custody drains. It then disposes
tracks, ports and AudioContext. A suspended graph can be resumed by Retry audio;
no reset discards it. Explicit adapter disposal reports exceptional loss, and
abrupt process exit remains outside in-process reporting guarantees. No audio is
spooled to disk or uploaded outside `/ws`. Existing diagnostic playback activity
is not a source receipt; transmission acceptance is logged only for verified
complete source results with the actual produced count.

## Production hosting and delivery

The [deployment guide](DEPLOYMENT.md#browser-hosting) covers public paths,
response headers, packaged assets and installation checks.

## Reproducible codec build

`web/codec/CMakeLists.txt` uses the same
[libopus 1.6.1 source and SHA-256](https://opus-codec.org/release/stable/2026/01/14/libopus-1_6_1.html)
as Android. `web/Dockerfile` pins Emscripten 4.0.23 by its Linux amd64 image digest
and uses [emcmake](https://emscripten.org/docs/compiling/Building-Projects.html).
The standalone WASM has fixed memory, no filesystem, no threads, and no external
runtime scripts. BrowserAudio uses one codec instance for main-thread encoding;
the Worklet uses a second instance for ordered decoding. Each instance has fixed
16 MiB WASM memory. Vite hashes the WASM
and worklet assets in the production build; the Opus license is copied to
`/web/licenses/OPUS-LICENSE.txt`. Generated files are ignored by Git.

The build also compiles an independent native C program calling libopus directly.
The mandatory codec check cross-decodes native and WASM packets, verifies duration
and the input carriers, compares decoded samples with the pinned libopus `opus_compare` tool, and checks encoder/decoder reset.

## Start the isolated local preview

Install Docker Desktop with its Linux engine running and Docker Compose 2.24.4+
(the override uses `!override`). From the repository root:

```console
docker compose -p zenptt-web --env-file server.local.env -f compose.yaml -f web/compose.yaml up -d --build
```

The Dockerfile pins the Node image by digest, installs the locked dependencies,
and runs lint, unit tests, type checking, a production build, and native/WASM
cross-decoding before startup. The first Emscripten image download can take several minutes.
Open <http://127.0.0.1:5173/web/> in Chrome. The health probe is
<http://127.0.0.1:5173/health>. The [local proxy](CONFIGURATION.md#browser-build-and-local-proxy) forwards API requests through Caddy. The separate Compose project keeps
its own volumes and uses loopback ports 5173 and 18080. Source changes require a
rebuild in this mode. This preview is not a production hosting configuration.

Stop it without removing volumes:

```console
docker compose -p zenptt-web --env-file server.local.env -f compose.yaml -f web/compose.yaml down
```

For host development, first build the isolated preview. Copy its Linux-generated
codec into the ignored source directory from the repository root:

```powershell
New-Item -ItemType Directory -Force web/src/generated | Out-Null
docker compose -p zenptt-web --env-file server.local.env -f compose.yaml -f web/compose.yaml cp web:/app/src/generated/. web/src/generated
New-Item -ItemType Directory -Force web/public/licenses | Out-Null
Copy-Item web/src/generated/OPUS-LICENSE.txt web/public/licenses/OPUS-LICENSE.txt
```

Use Node 22.13+ (Node 24 matches the isolated build), then
run `npm ci` inside `web`. With the ordinary local Caddy stack on port 8080,
`npm run dev` serves the same preview URL. The developer-only `ZENPTT_DEV_PROXY`
environment variable can select a different local Caddy port. There is no
user-selectable server or connection URL in the web application. Public hosting
requires HTTPS; plain HTTP is accepted only on localhost/loopback.

## Verification

See [browser checks and coverage](../tests/README.md#web).

## Physical acceptance

Use [`MANUAL_TESTING.md`](../tests/MANUAL_TESTING.md#browser-client) for real microphone,
speaker, browser interaction, Android interoperability, installed mobile browsers,
and hosted-page checks.
