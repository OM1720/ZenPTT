# ZenPTT physical observation recommendations

Status: current

Purpose: recommend observations for physical hardware, sound and real
network conditions beyond automated coverage.

Audience: testers, release owners, and support engineers.

Authority: this document owns optional physical observation scenarios.
Automated testing and acceptance use the [automated test commands](TESTING.md).

Code anchors: the production Android and browser clients, public Caddy deployment,
and the diagnostic evidence named by each scenario.

Update when: physical Bluetooth/audio, browser behavior, screen-off, degraded-network,
public deployment, or required evidence behavior changes.

Run the automated gate in [`TESTING.md`](TESTING.md) first. Use the same APK on
all phones and record the APK version, phone models, Android versions, server
environment, diagnostic session/batch IDs, and observed failures with the release or issue being
validated. Do not store historical acceptance snapshots in this repository.
The mapping from reliability risks to these scenarios and executable regressions is in
[`RELIABILITY_MATRIX.md`](RELIABILITY_MATRIX.md).

Each numbered case has a stable ID and link. Record the ID with its result; IDs
remain unchanged when new cases are added. The prefixes identify headset setup,
personal ECHO, ordinary channel (`CH`), BM008, power (`PWR`), background (`BG`),
network (`NET`), browser, deployment, and headset/audio-switch acceptance.
A scenario listed here is a procedure, not a record of completed acceptance.

Costly measurements require a human decision after a specific recommendation.
Record a declined or unperformed measurement as "not checked" and retain the
accepted criterion. Automated success does not establish hearing, BM008/SCO,
locked-screen behavior or a particular physical phone's compatibility.

## Headset discovery and PTT

For optional physical headset verification on Android 17, start with UNIWA BM008.
The recommended checks cover setup, [hardware PTT and two-way audio](#uniwa-bm008-control-and-routing),
[route switching and fallback](#connected-headset-and-audio-switch-acceptance),
[audio sleep and wake](#audio-power-saving-and-wake), and
[PTT with the screen locked](#bg-03). Repeat on other headsets as they become
available. Automated tests do not prove radio compatibility.

1. <a id="headset-01"></a>**HEADSET-01:** Pair BM008 in Android settings. In ZenPTT Settings, select **Set up headset**
   and select BM008 as a new device. Follow each prompt. Select Continue if the
   wizard offers another method. Confirm the indicator follows the button, then
   Save. **Connection: SPP** must be offered first. If SPP passes, BLE and Media
   must not be tested. On **Press other buttons.**, leave PTT released for at
   least five seconds. Delayed Bluetooth notifications must not cause an error.
2. <a id="headset-02"></a>**HEADSET-02:** Join the channel assigned by the meter. Verify one transmission per press and that release stops it.
   Repeat with the screen locked. Disconnect BM008 during transmission, reconnect
   it, and verify that only a new press starts transmission.
3. <a id="headset-03"></a>**HEADSET-03:** Start setup again and cancel from different steps, including Android Back and
   app backgrounding. The saved setup and switch position must remain unchanged.
4. <a id="headset-04"></a>**HEADSET-04:** While idle, disable known protocol hints with the command below. It stops the
   running app. Repeat [HEADSET-01](#headset-01), then run the same command with `false` to restore
   hints for later setup runs.

   `adb shell am start -S -n app.zenptt/.MainActivity --ez headset_disable_protocol_hints true`

5. <a id="headset-05"></a>**HEADSET-05:** After a failure, ask the operator to enable log collection before repeating and record the diagnostic session/batch ID, failed step,
   screen-lock state, phone/headset models, Android version, and APK version.
   Expected metadata includes `headset.source=Spp` and a selected Hold rule.
   Setup must not create real PTT presses.

Check the two settings actions, every English instruction and Cancel/Back,
background/rotation cancellation, no audio or floor requests during learning,
independent verification, other-button rejection, and Save gating. A failed
attempt must retain the previous configuration and switch position. Off retains
the setup; Reset restores factory/off; Undo restores everything.

After saving, test with the meter with the screen on and locked, music-app competition,
disconnection while held, reconnection, denial, queue cancellation, and the
60-second limit. Repeats must not restart a terminated transmission. Confirm
that hardware release does not release an independently held screen button.

## Physical audio and personal ECHO

For physical audio, use one installed phone on an isolated server with the
independent meter. The meter supplies the receiving stimulus and records the
phone's outbound audio in separate runs. Check the ECHO application itself
with its independent protocol peer. The older ECHO case IDs identify the
corresponding properties for retained evidence.

1. <a id="echo-01"></a>**ECHO-01:** Start the intended server and confirm `/health` through Caddy.
2. <a id="echo-02"></a>**ECHO-02:** Install the APK on one Android 17 phone.
3. <a id="echo-03"></a>**ECHO-03:** Pair the UNIWA BM008 when Bluetooth behavior is in scope.
4. <a id="echo-04"></a>**ECHO-04:** Open Settings, enter `ws://<LAN-IP>:8080` or `wss://<DNS-name>`, use Ping, and return Home.
5. <a id="echo-05"></a>**ECHO-05:** Join the meter's assigned channel and grant microphone
   permission. Grant notifications and the Nearby Devices permissions needed by the configured server and headset.
6. <a id="echo-06"></a>**ECHO-06:** Confirm Ready and the participant count for the meter and the phone.
7. <a id="echo-07"></a>**ECHO-07:** Hold PTT, confirm the grant tone and **Transmitting**, speak a
   short phrase and release. Check the meter's independently captured output.
8. <a id="echo-08"></a>**ECHO-08:** Send a known input from the meter and confirm complete
   playback, the channel-free indicator after consumption, and return to Ready.
9. <a id="echo-09"></a>**ECHO-09:** Press PTT while the meter's burst is actively playing.
   Confirm the two-tone rejection and continued playback.
10. <a id="echo-10"></a>**ECHO-10:** With BM008 disabled, confirm uninterrupted capture of a phrase
    below the configured burst limit using the meter's original PCM.
11. <a id="echo-11"></a>**ECHO-11:** Hold PTT to the configured burst limit. Confirm one interruption
    indicator and no further audio until a fresh request.
12. <a id="echo-12"></a>**ECHO-12:** Ask the operator to enable log collection before reproducing and save the v2 session/batch IDs,
    grant time, loss/queue summaries, route/recovery events and independent audio observations.
13. <a id="echo-13"></a>**ECHO-13:** Verify the bot's personal-session isolation and restart with the
    independent ECHO protocol driver.

Pass criteria: capture starts only after a grant, the complete phrase is heard,
received and played frame counts match, `underruns=0`, `Gaps 0`, reconnect is zero,
no audio is retained after playback, and another cycle works without reconnect.

## Single phone on a normal channel

1. <a id="ch-01"></a>**CH-01:** Join one phone and the independent meter to the assigned normal channel.
2. <a id="ch-02"></a>**CH-02:** Hold PTT on the phone. Confirm **Transmitting** and check the meter's
   complete received phrase. In a separate trial, send a known phrase from the meter and check the phone's playback.
3. <a id="ch-03"></a>**CH-03:** On phone receive, check the channel-free cue follows the final syllable.
   On phone send, check the cue follows confirmation of floor release.
4. <a id="ch-04"></a>**CH-04:** Check exclusive floor ownership with the controlled server
   floor-arbitration trace. Use the assigned meter to check the phone's reaction to a busy floor.
5. <a id="ch-05"></a>**CH-05:** Press PTT on the receiving phone. It must play the PTT-rejected indicator
   immediately, continue incoming playback, and return to Receiving when released.
6. <a id="ch-06"></a>**CH-06:** In the sender trial interrupt the phone's transport during a burst.
   Observe the interruption outcome after its applicable recovery deadline.
   In the receiver trial interrupt the meter's transport and verify accepted speech drains and the floor is released.
7. <a id="ch-07"></a>**CH-07:** Hold one transmission past the configured maximum. The server must end it;
   the sender must hear one interruption indicator rather than channel free, and
   no further audio may be accepted until a new PTT request.
8. <a id="ch-08"></a>**CH-08:** Restore the phone's route after [CH-06](#ch-06) and check the
   resulting membership and silent recovery.
9. <a id="ch-09"></a>**CH-09:** Interrupt heartbeat while Ready or Receiving using the
   server's R-derived timeout. Confirm that loss and recovery remain silent.
10. <a id="ch-10"></a>**CH-10:** Start PTT while a connection or channel switch is pending. Hear a quiet
    wooden tap at 0, 800, 1600, 2400, 3200, 4000, and 4800 ms while continuously
    holding. Confirm the indefinite queued Snackbar. A ready connection stops
    future taps; the later grant follows an already-started tap without overlap. With no connection, at
    exactly 5000 ms hear one rejected signal and see `Connection unavailable —
    release and press PTT again.` Confirm no eighth tap and no request after a
    late reconnect. Repeat release, Disconnect, and session-change cancellation;
    each must be silent. A tap already playing at release must finish, while
    Disconnect or session change may truncate it as part of immediate audio
    cleanup. Occupy the indicator player and confirm missed taps are
    skipped rather than played in a burst. No tap may be present in recorded
    speech.
11. <a id="ch-11"></a>**CH-11:** End an ordinary incoming burst with accepted playback still
    draining, then press PTT. Preserve the tail and its device-consumption credits;
    the grant/capture barrier must not overwrite it. Use the meter to start a newly
    active incoming burst and confirm PTT is rejected until a fresh press.
    Hardware source equivalence belongs to isolated button tests, not this case.
12. <a id="ch-12"></a>**CH-12:** Tap explicit **Disconnect** during an active session. Capture
    and queued cues stop promptly without a service indicator; already accepted
    receiver audio retains ownership until drain or explicit exceptional loss.
    With one fixed peer, confirm intentional leave releases the floor. If the
    network is unavailable, observe the original server lease instead of assuming
    immediate remote release. Record the actual outcome and output tail.
13. <a id="ch-13"></a>**CH-13:** Ask the operator to enable log collection. Preserve the phone's snapshot
    and the independent meter's originals. Compare complete receiver output, final queue state,
    and explicit gap or loss events with the protocol and Android audio contract.

## UNIWA BM008 control and routing

1. <a id="bm008-01"></a>**BM008-01:** Pair BM008 in Android Bluetooth settings before opening ZenPTT.
2. <a id="bm008-02"></a>**BM008-02:** Allow Nearby devices and microphone permissions.
3. <a id="bm008-03"></a>**BM008-03:** Enable **Headset on/off** with the factory or learned BM008 setup, join the meter's assigned channel, and confirm **Ready**.
4. <a id="bm008-04"></a>**BM008-04:** Turn **Headset on/off** off and confirm **Disabled**. Diagnostics must show no
   receiver or MediaSession; turn it on again.
5. <a id="bm008-05"></a>**BM008-05:** Hold the hardware PTT button. Confirm one request and one transition to
   **Transmitting** after the grant tone.
6. <a id="bm008-06"></a>**BM008-06:** Speak into BM008 and release. Check the meter's receive recording. Send known speech from the meter and confirm playback through BM008.
7. <a id="bm008-07"></a>**BM008-07:** Repeat to verify that SPP and the audio route remain reusable.
8. <a id="bm008-08"></a>**BM008-08:** Press/release rapidly several times. Duplicate edges must not create a stuck
   transmission or a permanent **Channel busy** state.
9. <a id="bm008-09"></a>**BM008-09:** On a normal channel, hold PTT and power off BM008. The controller must
   synthesize exactly one release and the descending interruption indicator must
   play through the phone speaker, not the disconnected headset.
10. <a id="bm008-10"></a>**BM008-10:** Confirm normal channel-free and PTT-rejected indicators use the active
   communication route while Bluetooth remains available.
11. <a id="bm008-11"></a>**BM008-11:** Disconnect Bluetooth and trigger a channel-free indicator and
    a PTT-rejected indicator. Each signal must use the built-in phone
    speaker. Each completed signal must report `indicator prepared` with
    `threshold` no greater than `primed`, followed by `indicator drain` with
    `completed=true`; diagnostics must contain no drain timeout.
12. <a id="bm008-12"></a>**BM008-12:** Ask the operator to enable log collection before reproducing.
    Verify the saved SPP/Hold setup in Settings, observe actual input/output on
    the physical device, and preserve headset/route transitions and burst summaries.

For failures, record the setup step and diagnostic session/batch IDs. Raw learning
payloads and device addresses are not uploaded. Accompanying media-key events
must not control an SPP assignment.

## Audio power saving and wake

1. <a id="pwr-01"></a>**PWR-01:** In Settings choose an available **Power save** interval, return Home, and join the meter's assigned channel.
2. <a id="pwr-02"></a>**PWR-02:** Leave capture and playback idle until the configured interval expires.
3. <a id="pwr-03"></a>**PWR-03:** Ask the operator to enable log collection before reproducing and confirm the route entered the sleeping state while the
   WebSocket and BM008 SPP remained connected.
4. <a id="pwr-04"></a>**PWR-04:** Press PTT. Confirm route preparation, exactly two grant tones, and preservation
   of all speech after the second tone.
5. <a id="pwr-05"></a>**PWR-05:** Press PTT again before the next timeout. Confirm one tone and normal low-latency start.
6. <a id="pwr-06"></a>**PWR-06:** Let the route sleep again, then send speech from the meter. Confirm the
   beginning is delayed if necessary but preserved while the route wakes, with no tone.
7. <a id="pwr-07"></a>**PWR-07:** Disconnect and confirm Android audio mode returns to normal.

No timeout may clear the route during active capture or queued playback.

## Background and locked screen

1. <a id="bg-01"></a>**BG-01:** Join the meter's assigned channel and confirm the ongoing notification.
2. <a id="bg-02"></a>**BG-02:** Lock the phone through the server's advertised R. Confirm the original membership stays live and the phone receives a complete phrase from the meter.
3. <a id="bg-03"></a>**BG-03:** With the screen locked, transmit through BM008 and confirm release.
4. <a id="bg-04"></a>**BG-04:** Remove ZenPTT from Recents and repeat one receive and transmit cycle.
5. <a id="bg-05"></a>**BG-05:** Disable and restore Wi-Fi. Reconnect attempts must continue until rejoin or
   explicit Disconnect; the notification status must follow the connection.
6. <a id="bg-06"></a>**BG-06:** Expand the notification and confirm **PTT** is left of **Disconnect**.
7. <a id="bg-07"></a>**BG-07:** Tap **PTT** and confirm it opens the existing session rather than creating a
   new connection.
8. <a id="bg-08"></a>**BG-08:** Return to the expanded notification, tap **Disconnect**, and confirm the WebSocket, BM008
   connection, wake lock, audio route, service, and notification all stop.
9. <a id="bg-09"></a>**BG-09:** Reconnect, reboot without Disconnect, and confirm no session or notification
   is restored after boot.

For Android Doze, use:

```console
adb shell dumpsys deviceidle force-idle
adb shell dumpsys deviceidle unforce
```

If a vendor suspends the WebSocket, repeat after allowing unrestricted battery
use and record that device-specific requirement.

## Degraded-network buffering

Use the fixed six-field baseline: H=5000, N=3, L0=3000, L=3000,
B=60000 and R=3000. Verify isolated properties on one client; add one fixed
validated peer only for delivery, contention or another named shared resource.
Record shaping and actual clock/PCM observations. Do not sweep policy values or
multiply these cases across clients, directions and network profiles.

Run at least these cases:

1. <a id="net-01"></a>**NET-01:** Establish a healthy baseline. Confirm 16 kbit/s Opus, playback near 100 ms,
   cumulative ACK progress, no gaps, no replay, and no reconnect.
2. <a id="net-02"></a>**NET-02:** Introduce frequent 100-500 ms full outages while PTT remains held. Confirm
   capture continues, reconnect resumes the same owned burst, retained frames
   replay idempotently, and no speech is lost. Audible delay may accumulate.
3. <a id="net-03"></a>**NET-03:** Delay one matched application pong across the R-derived timeout. Verify
   immediate recovery with a reserved higher generation; unrelated traffic and
   queued-but-unsent ping do not satisfy it. Observe the actual platform clock.
4. <a id="net-04"></a>**NET-04:** Keep a sender offline past its original lease. Capture must stop at
   the learned/locally tracked boundary, preserve actual produced F and immutable
   retained labels, and report interruption. A held button cannot create a new grant.
5. <a id="net-05"></a>**NET-05:** Keep the sender offline beyond R and H. Confirm membership loss and
   expired queued frames are distinct, retries move neither deadline, and a new
   transmission requires release and a fresh press. No relabeling or false sent result.
6. <a id="net-06"></a>**NET-06:** Interrupt one receiver within membership and media lifetime. Confirm
   ordered idempotent recovery from its stored/resolved cursor and 1x playback.
   Then observe a separately justified reset/new-incarnation boundary: held audio
   drains first, unavailable holes are explicit, unknown F stays null and reset
   causes re-registration even at the same cursor. No accepted PCM is discarded.
7. <a id="net-07"></a>**NET-07:** Create one-to-three missing frames and confirm Opus PLC. Create a gap of four
   or more frames and confirm exactly one 80 ms static cue regardless of length,
   then inspect the support report for
   `audio.playback_write_ahead=max=<value>ms,limit=100ms`; `<value>` must not
   exceed `100`.
8. <a id="net-08"></a>**NET-08:** Use ECHO only for its application-specific property: complete locally
   received input produces one response on a new grant with fresh paced timestamps.
   A source complete receipt plus local gap/decode loss/earlier segment must not
   produce an echo. A bot joining after the source grant is ineligible for it.
9. <a id="net-09"></a>**NET-09:** Hold PTT beyond 60 seconds on a stable connection and while reconnecting.
   Confirm capture stops at the same absolute burst-duration boundary, an
   interruption indicator sounds, no position `>= 3000` is sent, and a new
   transmission requires release and a fresh press.
10. <a id="net-10"></a>**NET-10:** With an instrumented isolated receiver, exhaust custody reservations.
    Intake pauses without eviction or premature cursor advancement. Free enough
    capacity for the next frame while the queue remains nonempty; recovery may
    resume. Preserve original identities and explicit exceptional loss records.
11. <a id="net-11"></a>**NET-11:** Inject `payload_mismatch` for the active uplink. Capture and automatic
    outgoing replay stop with an explicit conflict; accepted downlink custody is
    preserved. Manual recovery cannot silently repair conflicting source identity.
12. <a id="net-12"></a>**NET-12:** Block one server writer while a fixed healthy listener remains live.
    Verify final handoff rechecks expiry and ordered gap/live suffix output, or
    aborts resumably when safe withdrawal is impossible. A transport abort may
    appear as abnormal loss; do not require a delivered 1001 close frame. Resume
    uses the receiver's stored cursor, not its playback position.
13. <a id="net-13"></a>**NET-13:** With a controlled proxy, drop a granted PTT response before it reaches the
    phone. Confirm resume with an owned snapshot floor repeats the original
    numeric request sequence and accepts only its matching grant, with no microphone audio
    before that grant. Repeat reconnect while still awaiting the response, then
    repeat with a physical release during the outage: the recovered request must
    be canceled rather than becoming a phantom transmission.
14. <a id="net-14"></a>**NET-14:** Release PTT during an outage and separately drop `burst_end` or its terminal
    confirmation. Confirm capture cleanup finishes, the retained tail and original
    terminal control precede any replacement request, and replay uses the same
    final watermark. After completion, start an adjacent burst and confirm a
    duplicate old terminal cannot stop it.

Pass criteria:

- no microphone audio is sent before the matching grant;
- each cumulative ACK permanently resolves every lower sequence;
- `burst_end` releases the floor without waiting for final uplink resolution;
- unintentional transport loss preserves the floor until replayed `burst_end` or
  the current lease boundary;
- downlink frames and gaps play once in strict order;
- an interrupted outgoing tail remains attached only to its original burst;
- Receiving ends only after playback drains;
- sender, playback, server, and WebSocket queues remain bounded;
- a stable channel produces matched heartbeat progress and no false PTT success;
- a recovered good network does not leave the tested client in a permanently stale
  transmitting, receiving, or busy state.

The repository does not claim a universal recovery-time guarantee without a
recorded network profile.

## Browser client

Run the browser preview as described in
[`WEB_CLIENT.md`](../docs/WEB_CLIENT.md#start-the-isolated-local-preview). Open
<http://127.0.0.1:5173/web/> in desktop Chrome. Use the isolated server and its independent meter for the browser. Test microphone
capture and playback in separate trials. The checks below cover real devices.

### Browser audio

1. <a id="web-audio-01"></a>**WEB-AUDIO-01:** Connect to the assigned channel and allow the microphone.
   Hold the Halo, speak, and release. Check the grant cue, transmit core and the meter's
   recorded output. Disconnect and verify Chrome releases the microphone.
2. <a id="web-audio-02"></a>**WEB-AUDIO-02:** Send known speech from the meter. Verify the browser
   plays it completely and can take the floor after release.
3. <a id="web-audio-03"></a>**WEB-AUDIO-03:** Open Settings during audio from the meter and return Home.
   Confirm playback and membership continue. Change microphone and confirm the output uses the system default.

For Android over trusted local Wi-Fi, bind only the preview's Caddy port to the
PC's LAN address. Keep the browser development server on loopback:

```powershell
$env:ZENPTT_LAN_ADDRESS = '<PC-LAN-IP>'
docker compose -p zenptt-web --env-file server.local.env -f compose.yaml -f web/compose.yaml -f web/compose.lan.yaml up -d --no-deps caddy
```

Set Android Settings > Server to `ws://<PC-LAN-IP>:18080` and check Ping.
Use the meter's assigned channel on Android. Allow TCP 18080 from the local
subnet on the Windows LAN interface; do not expose the preview through a
router. If Ping fails, open `http://<PC-LAN-IP>:18080/health` on the phone and
expect `{"status":"ok"}`. Guest Wi-Fi isolation can block the connection.
After the check, restore Android's previous server address and remove the LAN
binding:

```console
docker compose -p zenptt-web --env-file server.local.env -f compose.yaml -f web/compose.yaml up -d --no-deps caddy
```

Remove any temporary firewall rule created for this check.

For Android over USB, enable USB debugging, authorize the PC, and run:

```powershell
& "$env:LOCALAPPDATA/Android/Sdk/platform-tools/adb.exe" reverse tcp:18080 tcp:18080
```

Set Android Settings > Server to `ws://127.0.0.1:18080`, check Ping, and join
the meter's channel. After the check, restore Android's previous address and
run `adb reverse --remove tcp:18080`. An emulator can use
`ws://10.0.2.2:18080` but cannot prove physical audio.

### Controls, permissions, and installed browsers

1. <a id="web-ui-01"></a>**WEB-UI-01:** Join the meter's channel in Chrome. Hold Space outside the channel field, speak, and
   release. The meter must record the transmission. Hold Space again, switch windows, then return:
   PTT must be idle and must not restart. A new press must work. Space inside
   the channel field must type normally.
2. <a id="web-ui-02"></a>**WEB-UI-02:** Check Main at normal zoom and 200% zoom: power and Settings in the header,
   channel/count above the Halo, and no clipped controls. Open Settings during
   reception. Check Ping, the grouped Audio section, build footer, hover hints,
   and keyboard focus. On Settings, Space must not activate Home. After returning
   Home, Space must control PTT without activating navigation.
3. <a id="web-ui-03"></a>**WEB-UI-03:** Switch server collection on and verify
   **Log collection on** in the open tab. Reconnect and verify that the server
   accepted ordinary events and `web_trace` entries for the same diagnostic
   session. Turn collection off. Reload and verify the off status, recent channels
   and microphone choice. Connection still requires Connect. Deny microphone access for a fresh connection:
   the channel must stay connected with PTT disabled and **Retry audio** visible.
   Allow access in Chrome site settings, select **Retry audio**, and verify the
   next transmission appears in the meter. Disconnect must release audio resources.
4. <a id="web-ui-04"></a>**WEB-UI-04:** On each target Android Chrome or iPhone Safari device, follow the installation
   steps in [`USER_GUIDE.md`](../docs/USER_GUIDE.md#before-starting). Open the installed
   app, allow microphone access, and test capture and playback with the meter. Hide and
   reopen it while PTT is held: transmission must not restart on return. Record
   browser/device versions and whether audio or page state survived. Do not
   assume background reception or recovery.

### Hosted browser smoke check

To observe physical sound, use an existing test endpoint and listen to a known
signal at a comfortable volume. The browser gate automates connection,
download version and byte identity, and independent PCM verification.

For a physical observation, record the browser, device and audio route, and
whether microphone and speaker audio were audible.

## Unified diagnostics acceptance

On one authorized test server, connect the updated Android and browser clients
to the same channel and confirm both show **Log collection off**. Run the
[operator commands](../docs/SUPPORT.md#enable-collection) in the order
`status → on → off`. Keep both clients running in the same channel.

1. Record the server command time and when each active client shows **Log
   collection on**. Each client must apply the change within 30 seconds. Exchange
   audio, then wait for idle uploads. Save one HTTP 201 and stored v2 session and
   batch ID from each platform.
2. Hold browser PTT and run `off` during the transmission. Within 30 seconds,
   verify `enabled: false` in the browser's read-only queue snapshot while PTT
   is still held and **Log collection off** on Android. Then release PTT and
   confirm Android played the complete transmission. The browser Settings
   indicator must also show off. Capture both queue snapshots after another PTT
   action and verify that neither contains pending or newly recorded events.
   Record command times, client build identities and observations.

## Public deployment

After installing the hosting package:

- <a id="deploy-01"></a>**DEPLOY-01:** Confirm DNS resolves to the intended host.
- <a id="deploy-02"></a>**DEPLOY-02:** Confirm HTTPS certificate validity and redirects/entry page behavior.
- <a id="deploy-03"></a>**DEPLOY-03:** Confirm public `/health`, `/app/latest`, and the versioned APK download URL.
- <a id="deploy-04"></a>**DEPLOY-04:** Confirm port 8000 is not reachable from the internet.
- <a id="deploy-06"></a>**DEPLOY-06:** Check update discovery and the Android installer flow.
- <a id="deploy-07"></a>**DEPLOY-07:** Reboot the host and confirm all containers return healthy.
- <a id="deploy-08"></a>**DEPLOY-08:** Fetch a support bundle with `scripts/fetch-logs.ps1`.

## Evidence to record outside the repository

For each release or defect, retain only the evidence needed for the decision:

- APK version code/name and signature source;
- server environment and deployment identifier;
- phone model and Android/API version;
- BM008 identifying label or firmware when available;
- scenario and expected/actual result;
- diagnostic session/batch IDs and a pending local snapshot when available;
- relevant server/Caddy logs;
- whether battery optimization was enabled.

Do not record conversation audio, clear normal-channel codes, secrets, or full
support bundles in public issue trackers.

## Connected headset and audio switch acceptance

Physical phone/BM008 checks remain unperformed when only an emulator is available.

1. <a id="headset-audio-01"></a>**HEADSET-AUDIO-01:** Keep several devices paired but disconnected. Open **Set up headset**: only
   connected profiles/external inputs appear; connect/disconnect BM008 and check
   live addition/removal without duplicate addresses. No scan permission is asked.
2. <a id="headset-audio-02"></a>**HEADSET-AUDIO-02:** On a fresh install or Reset, verify **Headset on/off** is Off. With BM008 still
   connected, send speech from the meter and speak near the phone, then near the
   headset. Capture, playback, grant tones and service signals must use only the phone.
3. <a id="headset-audio-03"></a>**HEADSET-AUDIO-03:** Enable the switch. Verify headset capture/playback, then restart and confirm the
   choice persists. Disable during transmission and during reception: **Wait.**
   remains until the phrase/closing signal ends. The next phrase uses the phone.
4. <a id="headset-audio-04"></a>**HEADSET-AUDIO-04:** Reset and Undo while waiting. Confirm the final accepted setting and audio route
   agree. Cancel a Save waiting for reception; the previous setup must remain.
5. <a id="headset-audio-05"></a>**HEADSET-AUDIO-05:** Disconnect during hardware transmission. Verify it ends, phone audio becomes
   available, and reconnect does not resume transmission. A fresh press works.
   Reconnect during phone reception and verify Bluetooth returns between phrases.
6. <a id="headset-audio-06"></a>**HEADSET-AUDIO-06:** Repeat capture and playback with the meter and screen locked. Save diagnostic session/batch ID, failed step,
   and phone/Android model if microphone, speaker, timing or recovery differs.

## Unified diagnostics acceptance

Use the server and an independent scripted meter for voice interaction. Name the property
requiring multiple participants before running it. Shared-supervisor ownership
needs two controlled client contexts; shared-IP server limits need eight HTTP
sessions, without eight voice clients. Neither requires a client combination matrix.

1. Verify off after service/page restart: no diagnostic queue or POST. Enable,
   reproduce actions and verify initial state, event enums and privacy allowlists.
2. Fill queues with HTTP unavailable. Verify the
   [client payload budget](../docs/SUPPORT.md#common-client-contract) including
   the pinned packet, eviction order, loss counts and a visible pending dot.
   Confirm that ordinary events are evicted before recovery records on each client.
3. Restore HTTP and verify <=16 KiB sequential drain after three seconds of
   voice idle; no one-minute throttle. Test 429/Retry-After, 5xx/network retry,
   identical batch content/UUID, restart deduplication and permanent 4xx suspension.
4. Begin PTT while HTTP is active, then repeat for receive/playback and recovery.
   HTTP cancels without delaying voice. Toggle off/on during a late response and
   change the Android server; old completions must not acknowledge new data.
   A specifically scoped voice-priority check may use one send and one receive
   with a fixed peer: withhold the diagnostic response, observe request cancellation,
   no new requests during voice, and receiver PCM before the HTTP timeout. Keep
   collection enabled and pending data retained. A snapshot's `inFlight` packet
   may remain for retry after HTTP cancellation; use transport evidence to establish
   request activity. Report reused evidence and its network profile explicitly.
5. Read local snapshots with HTTP unavailable; confirm they neither enable,
   clear nor acknowledge data. Verify off clears and process death loses RAM.
6. Collect a bundle during quota eviction; summary must mark incomplete copying.
   Verify v1/v2 JSON, echo-supervisor logs, startup quota reduction, parallel saves,
   safe disk failures and no change to the v5 media contract or release routes.
