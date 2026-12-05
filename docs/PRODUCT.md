# ZenPTT product requirements

Status: current and normative

Purpose: define the supported product, its user-visible outcomes, and its intentional
scope without duplicating implementation or wire-level detail.

Audience: product owners, developers, testers, operators, and AI coding assistants.

Authority: this document owns product intent. `PROTOCOL_V5.md`, `UI_DESIGN.md`, and
`ANDROID_CLIENT.md` own their respective technical contracts; source code and
executable tests show the currently implemented behavior.

Code anchors: `android/app/src/main`, `server/app`, `headless/src/zenptt_headless`,
and `web/src`.

Update when: supported use cases, platforms, user-visible behavior, security outcomes,
or intentional product scope changes.

## Product purpose

ZenPTT is a small Push-to-Talk system with Android, browser, and Python headless
clients. Users connect to one server and one channel code, take turns transmitting,
and automatically play received speech for listeners on the channel.
The product also provides a private ECHO test, optional BM008 or assigned-button PTT, an
independent Python headless client and reference bots, support diagnostics, and server-hosted
APK updates.

The design favors predictable bounded behavior over feature breadth. It deliberately
uses one server process with in-memory channel state and has no account or message
service.

A browser client for Chrome on Windows supports connecting to
the page's server, selecting channels, live audio prepared by the Connect gesture,
grant-gated mouse/Space PTT, bounded session/audio recovery, the Halo UI, microphone
selection, channel history, and a local diagnostic download. The static `/web/`
build is part of the hosting package. See [`WEB_CLIENT.md`](WEB_CLIENT.md).

## Supported system

- Android 17, with phone-oriented portrait and landscape layouts.
- Desktop Chrome on Windows for the browser audio client; installed mobile browser
  behavior requires physical checks on each target device.
- One FastAPI/Uvicorn worker behind Caddy as the only public ingress.
- Docker Compose for local development and the supported Ubuntu 24.04 deployment.
- Public `wss://` transport through Caddy; debug-only `ws://` for trusted local use.
- English application UI.
- One active channel per client and one active transmitter per normal channel.

Implementation topology and ownership are defined in
[`ARCHITECTURE.md`](../ARCHITECTURE.md). Configuration and supported deployment limits
are defined in [`CONFIGURATION.md`](CONFIGURATION.md).

## Core user experience

The Android application provides two screens:

- Main: connect/disconnect, select a frequency, see the participant count, and use the
  Concentric Halo press-and-hold PTT control.
- Settings: server health, PTT button setup, audio power saving, diagnostics, battery settings,
  and application updates.

The foreground service, rather than the UI, owns the active WebSocket, PTT state,
Bluetooth control, audio pipeline, notification, and wake lock. Destroying or recreating
the activity must not create a second session. Exact visual and accessibility behavior
is defined in [`UI_DESIGN.md`](UI_DESIGN.md); user procedures are in
[`USER_GUIDE.md`](USER_GUIDE.md).

## Normal-channel communication

Senders, the server and listeners follow the [v5 responsibility boundaries](PROTOCOL_V5.md#responsibility-boundaries).
A server receipt confirms source admission. Other members eligible at the time
of grant can receive that transmission, including after resuming the same
membership. A later join starts with the next eligible transmission. A person
alone in a normal channel can still transmit. Listeners retain accepted speech
through playback.

- Channel codes use uppercase `A-Z`/`0-9` segments separated by single periods.
- The server grants one transmitter at a time. A request on a busy channel is
  denied. The user releases PTT and presses again to retry.
- The sender may prepare its audio route before the grant. Speech for
  transmission starts after the sender receives the matching grant and plays
  the grant cue to completion.
- Release makes the floor available while bounded recovery may finish the old audio.
- Listeners receive server-resolved frames and losses in strict order and remain in the
  receiving state until local playback drains.
- Transport loss may resume the logical session and bounded audio custody, but must not
  create duplicate or untracked transmissions.
- A final recovery failure requires the user to release and press PTT again.

[Protocol v5](PROTOCOL_V5.md) defines media and floor control. The
[HTTP reference](SERVER_STATE.md#http-endpoints) covers the independent service routes.

### Conversation quality

These targets apply per eligible human listener in ordinary half-duplex
conversation on a normal channel. Use the PTT control, the sound entering
the speaker's microphone and the sound at the listener's loudspeaker as the
measurement endpoints.

| Parameter | Requirement |
|---|---|
| Access to speech | With the channel available, the pause needed between pressing PTT and starting to speak for the listener to understand the first word in at least 95% of attempts is at most 500 ms. Evaluate the first transmission after idle and a reply immediately after hearing the preceding turn end as separate cases. Where supported, score the first press with the audio route asleep separately. |
| Speech delay | The 95th percentile of the one-way delay from sound at the microphone to the corresponding sound at the listener's speaker is at most 400 ms. |
| Phrase accuracy | The listener understands at least 99% of five-second utterances word for word on the first presentation, including the first and last words and their order. Omissions, substitutions, repetitions and wholly lost utterances count as failures. |
| Speech continuity | The 95th percentile of the total duration of added audible breaks in a five-second utterance is at most 50 ms. Exclude pauses present in the original speech. |
| Listening quality | The mean subjective listening-only score (MOS-LQS) is at least 3.5 on a five-point scale. |

Assess phrase accuracy and listening quality separately for normal speech in a
car with road noise and on a moderately noisy street with moderate wind. For
testing over a network, use a representative measured trace with delays and
losses in their original time order. Freeze the trace for repeatable
comparisons and report each profile separately.

At the [baseline session ceiling](CONFIGURATION.md#server-security-and-capacity-settings),
the full design load includes 15 channels of 12 people or 90 channels of two,
with one talker per channel. Both layouts are outside required development
checks. See [conversation quality measurements](TESTING.md#conversation-quality-measurements)
for the evidence needed to establish these targets. The [design choices](CONFIGURATION.md#conversation-design-choices)
link the ten baseline inputs to their definitions.

### Talk and listen behavior

For a human PTT attempt, allow at most five seconds from the original press
to the matching grant, including local waiting. On timeout, end the attempt
and require a fresh press. A release cancels a pending attempt
and a stale grant cannot enable speech. If the client already knows the
channel is busy, it rejects the press promptly. The PTT and media-retention
clocks are independent.

Listeners play speech in order at its original speed. The target for queued,
unplayed speech across all bursts is one maximum transmission, with space
reused as audio finishes playing. A listener pauses intake when it cannot take
custody of the next audio and can resume as soon as enough space returns.
After a gap is confirmed permanent, conceal a short gap and play one brief
burst of static for a longer gap. The clients own their concealment settings.

Play the channel-free cue after the listener's local speech has drained and,
for the sender, after the server confirms floor release. A final interruption
uses the interruption cue in place of the sender's channel-free cue. On the
first server refusal of audio for lack of capacity in a transmission, play the
existing two low rejection tones to the sender once and display the capacity
reason. Continue eligible retries under v5. Repeat refusals during that
transmission do not repeat the warning.

These rules describe the product target. The [Android audio documentation](ANDROID_CLIENT.md#server-grant-and-tone-semantics)
and [browser client documentation](WEB_CLIENT.md#halo-and-browser-settings)
record current implementation differences.

## ECHO

`ECHO` is a private resumable session used to verify capture, transport, server,
headless response, and playback. The server assigns one real headless bot through a
short-lived ticket, and both participants use the ordinary v5 media path. ECHO sessions
are isolated from each other and audio remains memory-only.

## BM008, audio, and background operation

- UNIWA BM008 control uses an already paired Bluetooth SPP device.
- The common, non-transmitting wizard checks SPP, BLE, then media keys (or a selected
  external HID input) using bounded observed-signal rules. It shows the current
  method and stops at the first verified result. Three training cycles and two independent
  verification cycles are required. One uniform setup is saved; the initial
  disabled setup is an explicit BM008 rule. Physical compatibility, especially
  with the screen locked, must be tested. See `HEADSET_PTT.md`.
- SPP commands control PTT; Android SCO/BLE communication devices carry speech audio.
- **Headset on/off** controls hardware PTT and audio together. Off explicitly uses
  the phone microphone and loudspeaker. On uses Bluetooth when available, with phone
  fallback. A disappearing headset microphone ends the transmission. Using
  the phone microphone then requires a fresh press. A disappearing headset
  output falls back to the phone speaker. Manual changes and a return to
  Bluetooth wait for phrase boundaries.
- Grant and service indicators follow the selected communication route.
- The route may sleep only while capture and playback are idle; the WebSocket and SPP
  control connection remain active.
- An active session runs in a foreground service and is not intentionally stopped by
  activity recreation, screen lock, or removal from Recents.
- Explicit Disconnect releases all owned network, Bluetooth, audio, wake-lock, and
  notification resources.
- Force stop, Android's Active apps stop control, and reboot may terminate the session;
  ZenPTT does not restart it automatically.

The [headset guide](HEADSET_PTT.md) covers button input. The [Android audio guide](ANDROID_CLIENT.md#device-routing-details) covers communication routes.

## Headless client and reference bots

The independent Python package implements protocol v5 without importing server code.
It owns reconnect/resume, ordered burst assembly, Opus, serialized transmission,
bounded queues, logical-session fencing, and bounded shutdown. A handler receives a
complete burst or explicit disjoint incomplete segment and may return immutable
PCM or no response. ECHO and QRZ answer once only for complete locally held input
without loss; a server receipt alone cannot establish that condition.

The required Echo supervisor runs one isolated headless response session for each
personal ECHO user and is included in the server hosting package. The QRZ bot is a
runnable, tested developer example that joins an ordinary channel and responds with
its own generated QRZ Morse audio; its code and audio are excluded from the production
image and delivery. The runtime API is defined in [`HEADLESS_CLIENT.md`](HEADLESS_CLIENT.md),
and example development is defined in [the QRZ guide](HEADLESS_CLIENT.md#develop-a-bot).

## Diagnostics and updates

ZenPTT provides local sharing and bounded server upload of redacted diagnostic reports.
Reports must not contain audio payloads, conversation audio, secrets, or clear normal
channel codes. Retention and support handling are defined in [`SUPPORT.md`](SUPPORT.md).

The server publishes validated version metadata and immutable APK artifacts. Android
downloads within a fixed bound, verifies size and SHA-256, and then delegates user
consent, signature, and version enforcement to the Android package installer. There is
no silent installation.

## Security and resource outcomes

The supported system must preserve:

- Caddy-only public ingress and public TLS;
- replacement of client-supplied forwarding chains;
- strict and bounded WebSocket and HTTP input;
- global and per-client admission limits;
- bounded network queues, audio retention, diagnostics, filesystem work, and bot PCM;
- safe public errors without internal tracebacks;
- no conversation audio in logs, reports, or persistent storage;
- read-only container roots, declared writable volumes, dropped capabilities, and
  resource ceilings;
- a single Uvicorn worker while channel state remains process-local.

Exact configurable and fixed limits are cataloged in
[`CONFIGURATION.md`](CONFIGURATION.md).

## Acceptance

Applicable [automated checks](../tests/README.md) must pass for software
acceptance. For changes affecting physical Bluetooth, Android routing, audibility,
screen-off operation, public TLS or reboot, apply the corresponding required
[physical scenarios](../tests/MANUAL_TESTING.md) in their separate acceptance scope.
The [Android 17 and BM008 checks](../tests/MANUAL_TESTING.md#headset-discovery-and-ptt)
and [conversation quality measurements](TESTING.md#conversation-quality-measurements)
are recommended checks. Claims about conversation quality require observations at
the acoustic endpoints defined above. Follow the
[verification policy](TESTING.md#local-verification-boundary).

## Intentional exclusions

See [`KNOWN_LIMITATIONS.md`](KNOWN_LIMITATIONS.md) for the current exclusions and
their operational effects. The supported browser client is described above;
there is no native iOS client.
