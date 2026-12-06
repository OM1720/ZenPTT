# Test commands

## Repeatable Windows development battery

From the repository root, use PowerShell 7, the project `.venv`, and the
prerequisites of the selected component (Android SDK/JBR for Android, Docker
for Web). Both commands use the same component selection:

```powershell
.\scripts\test-local.ps1 -Component Headless
.\scripts\test-local.ps1 -All
```

Choose a component while changing its behavior. Run `-All` for a shared wire
format, policy or fixture change. Select the affected [local test types](README.md#local-tests).
The commands above run the local battery. The separate final measurement stage
specified in the [verification policy](../docs/TESTING.md#rules-for-writing-tests)
has no launcher in this runner.

The controlled HTTP tests distinguish the two diagnostic retry delays, invalid
release paths and disabled API documentation routes. Public headless configuration
tests exercise queue and retry bounds. Headset JVM training varies distinct
press/release values and candidate count independently. The Web motion check
builds the application from its normal entry, checks the stylesheets linked by
the generated `index.html` in document order, and renders the reconnecting state with React. Browser
rendering is checked in the local browser.

Each invocation checks discovery first and creates a unique directory under
`acceptance/artifacts/local-tests/`. See `result.json` for the build identity,
named passes, component failures and cleanup status. The working inventory
records HEAD and hashes of tracked and non-ignored working-tree files. Keep the
inputs fixed through the run. Success requires every selected case to execute
and pass, a matching inventory, successful tool exits and fresh reports.
Each component receipt must also contain a case from every reviewed owner
in `discovery.json` under `local_required_owners`. Review changes to this
list against the affected normative properties when changing the runner. On
failure, retain the directory and inspect the first failing command log.
The Server selection also runs the controlled session-race regressions for
duplicate/gap delivery, ACKs, expiry and cancellation. Infrastructure checks discovery, report parsing, build identity and publication
controls. The local reference peer retains independent wire and PCM observations.

After standalone success, the local runner removes working files and keeps
`result.json`. A successful framework reader can release its private pytest
or Gradle working directory after validating the external reports. Failed
framework commands retain their work for diagnosis. The release runner passes `-RetainEvidence` with its own
`-RunDirectory` and keeps originals through its final reader and version
closure. See the [artifact retirement policy](../docs/TESTING.md#artifact-retirement-and-dependent-checks).

### Local client sessions

Headless uses the pinned local Docker stack and an independent protocol peer.
Web uses local Chrome with an independent source and an AudioWorklet recording.
Set `ZENPTT_LOCAL_WINDOWS_CHROME` to override the Windows Chrome executable.
For Linux Chrome set both `ZENPTT_LOCAL_CHROME_IMAGE` and
`ZENPTT_LOCAL_CHROME_SECCOMP`. Keep the pinned `google-chrome.deb` and reviewed
`seccomp.json` in `private/tools/linux-chrome/`. Use the
[Chrome 157.0.8103.78 Debian package](https://dl.google.com/linux/chrome/deb/pool/main/g/google-chrome-stable/google-chrome-stable_157.0.8103.78-1_amd64.deb)
and the [Playwright 1.63.0 profile](https://raw.githubusercontent.com/microsoft/playwright/v1.63.0/utils/docker/seccomp_profile.json).
Their SHA-256 checks are in the Dockerfile and local session runner. With the pinned Web build image
available locally as `zenptt-web-build`, build and select the Linux Chrome image:

```powershell
docker build -f scripts/test-linux-chrome.Dockerfile -t zenptt-local-linux-chrome private/tools/linux-chrome
if ($LASTEXITCODE -ne 0) { throw 'Linux Chrome image build failed' }
$env:ZENPTT_LOCAL_CHROME_IMAGE = docker image inspect --format '{{.Id}}' zenptt-local-linux-chrome
$env:ZENPTT_LOCAL_CHROME_SECCOMP = (Resolve-Path private/tools/linux-chrome/seccomp.json).Path
```

For a one-off Chrome image, use the [shared-worker procedure](../docs/TESTING.md#artifact-retirement-and-dependent-checks)
before this build. The Dockerfile reads the daemon-local `zenptt-web-build` image.
Use an attempt-specific tag, protect the base tag, and save buildx metadata under
the ownership directory. Review cache IDs after the last browser consumer.

For Android native testing, set `ZENPTT_LOCAL_ANDROID` to a local settings JSON
file with `adb`, `serial`, `android-registration`, `android-sdk`,
`grpc-python` and `apk-provenance`. Keep the workstation paths for ADB, the SDK
and gRPC Python in `private/secrets/android/local.json`. For a native run, add the
running emulator's `serial` and `android-registration` file and the manifest
for the [source-matched APK pair](../docs/ANDROID_BUILD.md#record-apk-provenance) as `apk-provenance`, then set
`ZENPTT_LOCAL_ANDROID` to that file. Use the installed provenance-matched APK
pair and a local emulator with gRPC audio capture. For the gRPC Python environment
install `grpcio==1.78.0`, `grpcio-tools==1.78.0` and `protobuf==6.33.6`.
A full `-All` run requires
the native Android and browser functional sessions.

For Android 17 QPR2 PCM verification, set `QEMU_AUDIO_DAC_FIXED_FREQ=48000`
in the process environment before launching the emulator. This keeps the emulator
output at the same rate as the 48 kHz Android playback and gRPC observation.
On the dedicated Windows API 37.2 AVD, use `-lowram -memory 3072` and the
`-audio none` backend. The memory override leaves room for the Windows
observer and Docker server during an Android run. At 4 GiB the stand exhibited
second-long scheduling stalls. At 2 GiB Android killed the instrumentation
process under memory pressure. Keep the v5 heartbeat deadlines in every run.
For this AVD,
append the following arguments at the end of the emulator command:

```text
-qemu -append "virtio_snd.pcm_buffer_ms=1200 virtio_snd.pcm_period_ms_max=600 virtio_snd.pcm_period_ms_min=272"
```

These are virtual sound card driver limits. At 48 kHz stereo, four periods
of 1088 frames give the card about 91 ms of buffering. The original 544-frame
periods lost samples even with a known waveform played directly to the card.
After boot, confirm the minimum period setting on the dedicated userdebug AVD
with `adb -s <serial> shell su 0 cat /sys/module/virtio_snd/parameters/pcm_period_ms_min`
(expected `272`). Use the seven-pulse [mixer clock control](#android-emulator-sleep-deferred-ptt-and-lock)
before measuring cue timing.
Qualify the output with a known voice and channel-free cue at the calibrated
gain before relying on the receiver verdict.

## Prerequisites

- PowerShell for the repository orchestration scripts (`pwsh` on Linux CI);
- Python 3.11 or newer in a project virtual environment at `.venv` with `server[dev]` and `headless[dev]` installed;
- FFmpeg executable on PATH for the headless offline MP3 tests;
- JDK 17, Android SDK 37, NDK 27.0.12077973, and CMake 3.22.1;
- `ANDROID_HOME` set, or the SDK installed at the standard Windows location;
- Docker Engine and Docker Compose for container and live-stack checks;
- Node 22.13+ (24 recommended) and installed Google Chrome for browser checks;
- a local Android 17 QPR2 emulator for functional connected instrumentation.

Publication checks in the full gate also require the ignored
`private/secrets/android/signing.properties` and the operator's existing signing identity; see
[ANDROID_BUILD.md](../docs/ANDROID_BUILD.md#signing-and-reproducibility). CI compilation
alone does not require it.

Create the development environment when needed:

```console
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".\server[dev]"
.venv\Scripts\python.exe -m pip install -e ".\headless[dev]"
```

## One phone for Android handover and mobile Web replay

Use the Windows checkout, the project Python environment, Android platform-tools
and an authorized dedicated phone or emulator. Physical captures need an approved
v5 WSS endpoint and an observable Wi-Fi and cellular route. For timing, qualify
the exact browser, emulator, codec and network path before collecting results.
Android and Chrome measurements are sequential.

### Before connecting the phone

1. Build the debug application and instrumentation APKs with distinct reserved
   version codes. Use the source-matched APK pair and provenance described in
   [local client sessions](#local-client-sessions). Select the approved test
   endpoint and grant microphone and notification permissions on the device.
2. Use the five-second Opus/PCM inputs in `tests/local/fixtures/mobile-audio/`.
   The two encoded variants and the clean PCM are paired; keep their names and
   bytes matched. Use the current `web/dist` from the pinned build.
3. For replay, start a clean API 37.2 Pixel 8 AVD from
   `system-images;android-37.2;google_apis_ps16k;x86_64`. In a clean AVD home,
   create it with `avdmanager create avd --name zenptt-local-api37-qpr2 --package
   "system-images;android-37.2;google_apis_ps16k;x86_64" --device pixel_8`.
   Use the audio settings
   in [local client sessions](#local-client-sessions). Install the verified pair
   and choose `ws://10.0.2.2:18081` and `FIELD.LOCAL1` in the app. Use virtual
   Wi-Fi and mobile networks without ADB reverse. Start the server on loopback
   with that port and the resume value recorded in the new capture.
4. For absolute mobile delay, select a separate reference interface with a
   concurrent socket to the same server and qualify both clocks. Write a new
   JSON profile with `min_one_way_ms` and `clock_rate_ppm`, using a conservative
   propagation lower bound and a measured relative clock-rate bound. Zero is
   a conservative propagation bound where geometry is unknown. Use
   `rehearse.py HOST REFERENCE_IP REFERENCE_INDEX PROFILE OUTPUT` on the chosen
   reference path. Require a complete 1,200-sample control, no missing brackets,
   the known 80 ms added delay and a maximum clock radius of 20 ms. Record the
   calibration conditions before measuring. The companion `references.py` and
   `ntp.py` can observe independent clock references using the chosen servers.

### Collect on the phone

Record the starting device settings. Enable Wi-Fi, mobile data and authorized
ADB over USB. For Android, prepare the APKs and select the assigned unique
`FIELD.*` channel. The runner locks and wakes the phone, checks the default
route over Wi-Fi → cellular → Wi-Fi and checks all three phrases through the
playback head. Restore Wi-Fi and lock state at the end of the run.

~~~powershell
$py = Resolve-Path .venv/Scripts/python.exe
$phone = 'tests/local/sessions/phone_android.py'
& $py -B $phone prepare --adb $adb --serial $serial --apk-provenance $provenance
& $py -B $phone --adb $adb --serial $serial --apk-provenance $provenance --url $wss --room $room --output $androidCapture
~~~

For Web, disconnect the app, disable Wi-Fi on the phone and enable USB
tethering. Select the Windows USB adapter by name. Use the recorded serving
radio, including authoritative SA or NSA confirmation for 5G. The standalone
recorder provides a direct timestamp mapping and rejects incomplete or
imprecise measurements. Its variation reader also accepts a complete recording
rejected solely for wide clock bounds. For concurrent-reference measurements,
use both of these commands with a fresh output directory:

~~~powershell
& $py -B tests/local/sessions/record_field.py --host $hostName --addr $referenceIp --index $referenceIndex --adapter $usbAdapter --serial $serial --adb $adb --radio $radio --profile $calibration $fieldCapture
& $py -B tests/local/sessions/pack_field.py $fieldCapture
~~~

The exporter checks the captured route and recomputes the delay using an
independent bounds reader. Use its new `fixture.json` for absolute replay.
Restore the original phone settings and turn off USB debugging if it was
enabled for the run.

### Replay before releasing the phone and after that day

For Android replay, provide the new capture's `fixture.json` as `--replay` to
the same driver, select the prepared AVD and pass `ws://127.0.0.1:18081/ws`.
Replay checks the input phrase, exact consumed bytes, lock state and membership
through each real route transition. Use a fresh output directory.

For Web, generate a fresh loopback capture on the local server with
`mobile_web_trace.py <loopback-ws> <output> --control`. From `web/`, run
`node --experimental-strip-types tests/mobileReplay.mjs <loopback-fixture> <opus-phrase> <output> qualify`.
Pass the recorded `--resume-window-ms` for matching setup. On successful
qualification, run the same command with the new field fixture and `measure`
for absolute delay, or `variation` to reproduce delay variation from a
complete recording with insufficient absolute precision. Each run uses a
fresh directory and the matching clean PCM beside the phrase.

Qualification compares the six possible orders of two unshaped trials and
one 80 ms hold. It requires the paired differences, within-phrase deviation
and two 95% Student intervals to fit ±20 ms. Replay checks packet order,
Opus bytes and rendered PCM against the unshaped reference and reports
played-frame delay and audio breaks. Variation mode omits the unknown base
transit time. Requalify when the build or measurement setup changes.

## Browser client checks

The managed Web gate serves a run-specific binary and release metadata through
the production HTTP route. It compares the downloaded contents with that
fixture. The hosting package and installed release checks use the actual APK.

For exact Vitest discovery use `vitest list --no-staticParse --json=<output>`.
The pinned Vitest defaults to static parsing, which omits cases created by runtime
fixture loops. Keep its ordinary managed and separate codec configurations
distinct; codec execution/collection needs the pinned Linux native Opus reference.

The v5 wire/state adapters run in the ordinary Vitest suite:
`protocol.test.ts`, `protocolV5State.test.ts`, `recovery.test.ts`,
`ReceiveBuffer.test.ts`, `ZenPttClient.test.ts`, `debugTrace.test.ts`, `audio/BrowserAudio.test.ts` and
`audio/processor.test.ts`. They use literal independent vectors, supplied elapsed
clocks, virtual timers and explicit render quanta. The existing resampler/signal
negative controls remain. `scripts/build-web.ps1` runs lint, TypeScript, these
managed checks and deterministic native/WASM cross-decoding inside the pinned
Linux image; it does not launch Chrome, a server or an APK. Build elapsed time
is not product timing evidence.

The local browser and restart scenarios use one product browser.

Run the complete browser gate in a suitable environment:

```console
.\scripts\test-web.ps1
```

The gate builds in the pinned Linux container, checks lint/TypeScript/unit tests
and native/WASM Opus interoperability. The local browser gate uses installed
Chrome and an isolated Compose stack on loopback port 18081. It checks hosting,
UI, connection recovery and restart with one browser client. The restart command
runs last and interrupts only the gate's `check-<run-id>-web` project.
Failed runs retain browser and Compose diagnostics in their result directory.
Set `ZENPTT_CHROME_EXECUTABLE` to the existing launcher when
Chrome lives outside its standard location.

The browser ECHO case uses a one-shot independent peer inside the isolated
server container. It joins with a normal ECHO ticket, returns the accepted Opus
frames in a new transmission and exits. Chrome sends a known synthetic
microphone signal and the Worklet probe checks the response through the final
PCM frame. The test also rejects a copy with the last PCM frame removed. The
test-only Compose mounts keep the peer outside the production package.

For only the deterministic build and checks, use `scripts/build-web.ps1`.
It exports generated assets to `web/dist`; commit neither those assets nor test
reports under `.cache` or `web/test-results`. See
[WEB_CLIENT.md](../docs/WEB_CLIENT.md) for browser behavior and
[RELIABILITY_MATRIX.md](RELIABILITY_MATRIX.md#browser-evidence) for coverage.

The hosting case requires the existing release metadata and matching APK in
`server/releases/`. It checks the versioned download link and hashes the bytes
Chrome downloads against that release. A separate browser fixture exercises
the fallback link when metadata is unavailable.

For the desktop browser cases, install Google Chrome and run inside `web`:

```console
npm ci
../.venv/Scripts/python.exe -B ../scripts/test-run.py command npm -- run test:browser
```

Use the same direct runner with `run test` or `run test:codec` to retain a
standalone Vitest result. The codec suite requires the pinned native reference.

Playwright uses the installed Chrome. The stack must already be
running. `ZENPTT_WEB_URL` overrides the local preview URL for tests only; it does
not change the app's same-origin policy. Browser reports and traces are ignored
build/test artifacts. Do not upload traces: they may contain test session tokens.

The production gate runs `npm run test:restart` after the browser suite. It restarts the isolated project's `zenptt-server`, checks a new member
identity after resume rejection, and verifies that a held PTT cannot restart until
released and pressed again. The runner sets the matching job and Compose project
and `ZENPTT_WEB_URL=http://127.0.0.1:18081`. The restart configuration rejects missing
or different values. Docker Engine must be accessible. The preview stack and the
public deployment are not restarted.

### Detailed browser trace and additional runtime observations

Use controlled clocks for callback ordering and refusal behavior. Use local
Chrome sessions with an independent peer and AudioWorklet capture for wire and
PCM observations. See [browser evidence](RELIABILITY_MATRIX.md#browser-evidence).

Run software timing after the functional Web gate. Reuse its exported build.
Use three fresh Compose projects in sequence for calibration, with a different
project name each time. Each run retains the first press as a separate warm-up
observation before the matched controls. Each run uses five identical pairs and a third attempt
per pair with a controlled 80 ms grant hold. The test records the actual hold,
the paired spread and the observed effect. The 20 ms calibration resolution
equals one media frame. Compare the spread within each project and the
differences across project means before interpreting the measure phase.

```powershell
.\scripts\test-web.ps1 -UseExistingWebBuild -TimingPhase calibrate -ProjectName zenptt-web-timing-a
.\scripts\test-web.ps1 -UseExistingWebBuild -TimingPhase calibrate -ProjectName zenptt-web-timing-b
.\scripts\test-web.ps1 -UseExistingWebBuild -TimingPhase calibrate -ProjectName zenptt-web-timing-c
.\scripts\test-web.ps1 -UseExistingWebBuild -TimingPhase measure -ProjectName zenptt-web-timing-measure
```

The PTT proxy measures from trusted Space keydown to the main-thread receipt
of the Worklet's capture-start event on the same browser clock. The measure
phase reports the observed fraction within the product's access pause and the
sample p95 over 20 attempts on the unmodified loopback route. Its scope is
the PTT-to-Worklet path. Wire and rendered PCM observations from the independent
peer cover media order, delivery and the final samples. The full conversation
method requires its own source speech, acoustic conditions and representative
measured trace. See [conversation quality measurements](../docs/TESTING.md#conversation-quality-measurements).

## Server checks

### Dispatch observations

Select affected properties for local verification. Use one fixed source and
listener except for the isolation property.

- Actual service launcher: verify image/source, interpreter, PATH, cwd, UID,
  permissions/umask, explicit backend/loop and disabled compression; negotiate v5
  through Caddy with ordinary certificate validation and retain the handshake.
- Application handoff and intake: record immutable labels, application queue
  ownership, each public send invocation/completion and receiver custody. At
  H/H+1 verify expiry/gaps before sending. Valid bytes delivered after H by the
  standard transport must still enter custody once; age alone is not a gap.
- Recovery/retention: keep source bytes after source departure/seal/dispatch
  through H; preserve accepted receiver bytes beyond H, unknown F, exact replay
  identity and single consumption. Delayed arrival cannot extend sender/server
  storage or permit a new send after H. Listen requires no clock sample.
- Subscription changes: prove new-transport fencing for a different active
  position, idempotent repeated listen, and ordered same-transport reset followed
  by re-registration without old output after the reset.
- Isolation: one blocked and one healthy listener on the same source; only the
  blocked transport may fail, with all queue/in-flight accounting bounded.
- Provisioning: actual immediate ECHO snapshot, later ordinary state, one-use
  ticket/supervisor race protections and ordinary shared-headless response
  production. Do not infer bot response or hearing from a source receipt.

### Server suite commands

Run independently:

```console
.venv\Scripts\python.exe -B scripts/test-run.py command pytest -- server/tests -q --cov=server/app --cov-report=term-missing
.venv\Scripts\python.exe -m ruff check server\app server\tests
```

On Linux or macOS use `.venv/bin/python` and `/` separators.

The suite covers domain/protocol behavior, concurrency, recovery, security limits,
HTTP routes, and settings. Its regression anchors are in
[RELIABILITY_MATRIX.md](RELIABILITY_MATRIX.md#server-evidence).

The server and Headless support Python 3.11+. Both deployment Dockerfiles pin
Python 3.12.

After changing `server/pyproject.toml`, regenerate the hashed Linux production
lock with:

```console
.\scripts\update-server-lock.ps1
```

Review the resulting `server/requirements.lock`; do not hand-edit hashes.

## Headless checks

Run the Headless battery locally with the pinned project dependencies and
local Docker Engine.

Install FFmpeg separately; `ffmpeg -version` must succeed in the same shell.
The host gate fails before pytest if it is missing. Development dependencies do
not install this executable. Runtime QRZ loads prepared PCM; the production
headless image contains neither FFmpeg nor QRZ code/assets.

Run the host client/bot tests, Ruff, and live-scenario metadata validator:

```console
.\scripts\test-headless.ps1
```

Each test/lint invocation has a 120-second process deadline. The metadata validator
can run alone without Docker:

```console
.\scripts\test-headless-live.ps1 -CheckMetadataOnly
```

For local Linux libopus and functional process checks, use:

```console
.\scripts\test-headless.ps1 -WithDocker
```

The local Headless battery runs the QRZ and ECHO exchanges with
`test-headless-live.ps1 -FunctionalOnly`.

The live gate prepares an isolated WSS reference at `headless.test` using
`headless-live-tls.py`. It derives a test Caddyfile from the unchanged source,
enables Caddy's internal issuer and disables automatic trust installation. Only
the public root certificate is exported from the owned Caddy container and
mounted read-only into the test clients via `SSL_CERT_FILE`; certificate and
hostname verification remain enabled. No host port, DNS or trust-store change
is required. The target reference uses the standard pinned Caddy image and normal
access logging.

TLS startup has a separate 90-second bound before the scenario run. The gate
checks actual trust from the nonroot client image and rejects an untrusted root
and wrong server name. Successful existing v5 peer exchanges establish protocol
readiness; a TLS probe alone does not qualify the protocol or audio. Configuration,
public certificates and probe output remain under `.cache/headless-live/tls/`,
CA private keys stay in the owned
Caddy data volume, removed by the gate's existing volume cleanup.

The default scenarios are `before_grant`, `uplink:20`, `burst_end`, `terminal`,
`downlink:0`, `contract`, and `echo`. `-Scenarios` selects an explicit subset; a
subset is partial evidence. The image build and completed scenario run each have
600 seconds. Each ordinary scenario has a bounded 90-second startup/readiness phase,
including the independent client's Caddy connection, valid snapshot, exactly two
participants (the client and fixed bot), and a free floor on that same connection.
No PTT or media is sent before readiness. The independent client's 60-second
execution deadline starts only after readiness; the outer process bound covers
both phases and the 600-second run limit still applies. The intentional late-join
`contract` scenario retains its own timing. The execution deadline is
300 seconds for `echo`. Cleanup has 60 seconds; cleanup failure is reported
separately without replacing the original scenario error. Completion includes
cleanup, not only a passing client exchange.

The QRZ reference PCM is prepared in `examples/qrz_bot`; tests do not download it.
The production ZIP includes the required Echo runtime and excludes QRZ. Signal,
metadata, lifecycle, negative-control, and isolation evidence is indexed in
[RELIABILITY_MATRIX.md](RELIABILITY_MATRIX.md#headless-and-application-evidence).

### Protocol v5 managed library checks

`headless/tests/test_debug_trace.py` is also eligible locally. It uses a controlled
writer/sink and injected clock; it checks default-off behavior, schema/privacy,
loss/error status, exclusive files, stream isolation, generation changes and
bounded closure. It makes no real-time, throughput or native-I/O claim. Run it
with `PYTHONPATH=headless/src` in the project virtual environment. Full runtime
and logging-overhead measurements require a separate local measurement.

The pure debug helpers in `scripts/test-headless-live.py` are exercised by
`headless/tests/test_v5_gate_helpers.py`: original-byte schema/identity/closure,
literal wire-to-enqueue/terminal joins, reserve-before-store and actual handler
consumption. Negative controls retain malformed or semantically forged traces,
changed wire payloads/labels, missing skip ordering and corrupt prepared QRZ PCM.
Perceptual correlation of periodic audio alone cannot certify frame order; keep
the independent wire sequence and exact continuous-decoder/owned-PCM checks.

The managed Headless cases use independent v5 data and injected clocks. They use a scripted
peer and deterministic codec, no socket, FFmpeg, libopus, real timeout or service.
They are eligible for local execution as a complete managed set:

```powershell
$env:PYTHONPATH='headless/src'
.venv/Scripts/python.exe -m pytest headless/tests/test_protocol_v5_wire.py headless/tests/test_protocol.py headless/tests/test_protocol_limits.py headless/tests/test_outgoing.py headless/tests/test_assembler.py headless/tests/test_memory.py headless/tests/test_client.py headless/tests/test_v5_fixture_reader.py -q
```


### Protocol v5 managed application checks

The complete managed selection is `headless/tests/test_v5_applications.py`,
`test_echo_handler.py`, `test_echo_supervisor.py`, `test_fixture_contracts.py`,
`test_signals.py`, and `examples/qrz_bot/tests/test_qrz_bot.py`. Use the same
repository virtual environment and `PYTHONPATH=headless/src` as above. The actual
supervisor assignment calls the production HeadlessClient constructor and
`run_bot_session`; only transport, codecs and time are supplied test adapters.
Literal v5 media and an independent wire reader verify fresh grant/labels and
paced complete, partial and unconfirmed responses. Canonical fresh_response and
incomplete_echo traces are also consumed. Cancellation transfers active/queued
input without a second PCM copy; metadata/alias release, sibling isolation,
revocation cleanup and signal-handler restoration are covered with explicit events.
These checks do not launch services, native codecs, subprocesses or real timers.

The local Headless battery checks Linux child process shutdown and live
sessions. It validates each result against its original reports.


## Android JVM, lint, and assembly

For changes to Android Bluetooth or PTT audio:

Run JVM tests, Android lint, debug and
instrumentation APK assembly, relevant connected instrumentation, and the
physical scenarios affected by the change. An emulator cannot validate BM008
SPP behavior, SCO timing, audible tones, or physical microphone/speaker routing.

From the repository root, through the direct runner so the task output has its
own build directory:

```console
.venv/Scripts/python.exe -B scripts/test-run.py command gradle -- :headset:testDebugUnitTest :headset:lintDebug :app:testDebugUnitTest :app:lintDebug :app:assembleDebug :app:assembleDebugAndroidTest
```

Use `.venv/bin/python` on Linux or macOS. The runner selects the platform's Gradle launcher.

These tasks check both headset and app modules, then lint and package both APKs.
They catch resource, manifest, SDK, and packaging failures as well as software
regressions. Review [Android evidence](RELIABILITY_MATRIX.md#android-evidence)
for the boundary between controlled-clock coverage and device timing.

JVM cue observation, schedule and PCM tests use supplied times and samples.
They exercise the exact interval, busy boundary and stop decisions.

Capture preparation initializes the native grant cue during the existing recorder
warm-up. The `capture warmed_up` phase includes that initialization;
`grant_tone started/ended` bracket cue playback and input discard. Cue release
finishes before the first admitted capture frame. The existing stop-cleanup test
exercises cancellation at the warm-up boundary and the blocked sender boundary;
neither case may signal cleanup before its owner releases native resources.

### Protocol v5 controlled Android selection

`:app:compileDebugAndroidTestKotlin` and `:app:lintDebug` check source integration
without packaging/signing APKs. `:app:testDebugUnitTest --test-dry-run` collects
all descriptions with skipped verdicts; preserve successful execution XML before
collection replaces Gradle's output directory. For actual playback and capture use the local Android session driver described
in [local client sessions](#local-client-sessions).

### Local Android software timing

After the selected Android functional checks pass, use the same Android session
command and installed APKs with `--android-timing calibrate`. Each invocation
uses its own Compose project. Repeat in three independent jobs. The Android
controller reports its elapsed clock during a bracket on the host performance
counter. On Windows the observer requests a 1 ms timer for clock sampling and
releases it afterwards. Warm the ADB link with twelve batches of nine probes
spaced by an 80 ms wait between batches and retain those ungraded samples.
Keep all nine observations at each scored endpoint and use the one with
the smallest round-trip bound. Retain an initial ungraded warm-up pair before
rotating three A/A and 80 ms delay controls. Compare A/A clock error relative
to the host brackets because host scheduling can change the actual waits.
Both each host bracket and the difference between A/A clock errors are
bounded by half a frame period. Timestamp the inserted wait on the host
separately from the baseline wait. The insertion must be within one frame
period of 80 ms. Record the start and end of the entire wait between the probe
batches. For each arm, subtract the host time from the midpoint of the selected
first probe to the wait start, and from the wait end to the midpoint of the
selected second probe. Apply the same subtraction to the Android elapsed time
and to both ends of its host interval. The raw clock and bracket checks still
apply. The lower bound of the delayed wait minus the mean of the two baseline
waits must reach one frame period. Retain the raw probe observations, wait
boundaries, actual insertion, raw and adjusted intervals, and A/A clock error.
Fresh observations with explicit wait boundaries are required for acceptance.

During calibration the controller puts the active audio policy into its sleep
state before pressing PTT. The measurement uses an awake audio policy.
Record the public emulator mixer from before the press. Count grant tones by
detecting the simultaneous 400 and 1200 Hz components in 5 ms windows. Expect
two tones for wake and one while awake. Compare each tone and the gap in the
double signal to the 100 ms profile, with one frame of measurement tolerance.
Keep the recording and individual duration estimates.

Use `--android-timing measure` after qualification. It checks the encoder-start
intervals against [Android capture pacing](../docs/ANDROID_CLIENT.md#server-grant-and-tone-semantics)
and records the elapsed time from PTT entry to the first encoded frame. Each
burst also has an independent v5 delivery and PCM verdict. The elapsed
observations cover this software path. The [conversation measurements](../docs/TESTING.md#conversation-quality-measurements)
use their own endpoints and profiles.

### Android acoustic speech delay

Use this optional physical check for the [400 ms one-way p95](../docs/PRODUCT.md#conversation-quality).
Test one normal-channel direction and route per campaign. Use one Android 17
device and an independent peer capable of acoustic input/output. Freeze and
apply a representative **measured** network trace. Drive the sender's microphone
with a short distinctive spoken excerpt after the floor grant. Position pickup
1 at that microphone and pickup 2 at the receiving loudspeaker. Record them
as the left and right inputs of one stereo ADC. Keep the endpoints acoustically
isolated. This method also accepts original synchronized recordings from an
external rig. Emulator output, a digital loopback and independently started
mono recorders do not establish this measurement.

On Windows the capture command requests native stereo PCM16/48 kHz from the
named DirectShow input, waits for baseline samples, then plays the mono WAV
through the default playback device. Connect that output to the stimulus
loudspeaker. Arrange the live PTT grant and the trace on the rig before
acquisition. Supply one excerpt of 0.2–2.5 s with a unique amplitude envelope
per recording. Leave enough trailing silence to retain slow arrivals.

```powershell
.venv/Scripts/python.exe tests/local/android_acoustic_delay.py capture "Stereo interface" word.wav trial-001.wav
.venv/Scripts/python.exe tests/local/android_acoustic_delay.py qualify campaign.json calibration-result.json
.venv/Scripts/python.exe tests/local/android_acoustic_delay.py assess campaign.json delay-result.json
.venv/Scripts/python.exe tests/local/test_android_acoustic_delay.py -v
```

Paths in the campaign manifest are relative to that file. This excerpt shows
the fields for one direction. Expand the calibration and trial lists before
use. `qualify` needs only the calibration recordings.

```json
{
  "direction": "android-send", "route": "handset",
  "stimulus": "word.wav", "apk": "installed.apk",
  "network_trace": "applied-network-trace.json", "setup_record": "setup.json",
  "instrument_uncertainty_ms": 1,
  "calibration": [{"muted": "r1-muted.wav", "zero": ["r1-aa1.wav", "r1-aa2.wav", "r1-aa3.wav"],
                   "delayed": ["r1-delay1.wav", "r1-delay2.wav", "r1-delay3.wav"]}],
  "trials": ["trial-001.wav"]
}
```

The setup record identifies the independently verified wiring, pickup locations,
phone, peer, recorder, calibrated delay source and its uncertainty, APK installation,
network replay and independent trial schedule. Its machine-readable fields are
`scope` (`physical` or `reader-control`), `android_sdk_full` (`37.2`),
`direction` (`android-send` or `android-receive`), `route`, `apk_sha256`
and `network_trace_sha256`. Use the instrument's documented uncertainty in ms
instead of the example value. Preserve the original rig and replay logs.

Before the product trials, repeat setup in three independent calibration runs.
Mute the far-end loudspeaker and check isolation. Through the same pickup and
recording chains, present the token simultaneously and with a separately
verified 400 ms delay, at least three times each. The reader locates the token
in each channel by normalized correlation of 5 ms RMS envelopes. Calibration
reports signed residuals and within/between-run spread. Its empirical guard
is the largest absolute residual plus one 5 ms bin per channel and the stated
instrument uncertainty. Stop if it exceeds the chosen 20 ms bench resolution.

Preselect independent trials across the network profile before measuring.
Keep every attempted trial. Report nearest-rank p95 of matched events;
preserve unmatched receiver events for phrase accounting. For acceptance the
reader uses a one-sided exact binomial test at 95% confidence on the fraction
within 400 ms. It treats unmatched events and intervals crossing 400 ms
within the guard as unresolved for both decisions. For example, 59 independent
events all definitely within the limit suffice because `0.95^59 < 0.05`.
Closely spaced samples from one burst do not provide 59 independent trials.
An insufficient sample can produce an inconclusive verdict. Reader controls
always retain an unmeasured product verdict.

### Android emulator sleep, deferred PTT, and lock

Reuse the installed Android APK pair from the functional gate and its local
settings JSON. Run one scenario per invocation against a fresh report directory.
The independent protocol peer and the public 48 kHz mixer remain the network
and audio witnesses.

```powershell
$s = Get-Content $env:ZENPTT_LOCAL_ANDROID -Raw | ConvertFrom-Json
.venv/Scripts/python.exe tests/local/sessions/local_sessions.py --android --adb $s.adb --serial $s.serial --android-registration $s.'android-registration' --android-sdk $s.'android-sdk' --grpc-python $s.'grpc-python' --apk-provenance $s.'apk-provenance' --android-followup sleep-receive --directory acceptance/artifacts/android-sleep-receive
```

Use `sleep-send` for two successive PTT transmissions after idle,
`queued` for the deferred-PTT controls, and `locked` for screen-off receive.

- Both sleep scenarios let the application enter standby through the configured
  ten-minute idle timer. The control channel polls without touching the audio
  path. `sleep-send` measures the double grant cue and the next single cue in
  the same membership and checks both final uplink frames. `sleep-receive`
  requires the complete digital downlink sequence and the channel-free cue.
- `queued` closes the tested client's forwarded WebSocket while the independent
  peer stays connected. The first hold is released early. The second expires
  before the link is restored. Compare public PCM cue count and spacing to
  [the queued PTT rule](../docs/ANDROID_CLIENT.md#service-indicator-semantics).
  The reader uses 5 ms windows and a 60 ms observation band for mixer cue
  starts, allowing one frame each for callback pacing, output blocks and
  acquisition. Locate each onset in its original 48 kHz gRPC packet and use
  the packet capture times for elapsed intervals. Retain the concatenated
  sample offsets as well; gaps between captured packets can shorten them.
  Measure cadence relative to the first recorded tap of each hold. Record the
  host interval around each press to report the delay to that first mixer onset
  separately.
  Qualify this clock on the selected emulator output using
  `AudioIndicatorPlayerTest#knownPcmPulseTrainForMixerClock` in three independent
  recordings. Its seven onsets relative to the first are 0, 800, 1600, 2400,
  3200, 4000 and 4900 ms. Require all seven and at most 20 ms absolute error
  at each onset. The final 900 ms interval must be distinguished from 800 ms.
  For the local Windows stand the accepted series used 48 kHz gRPC capture
  with the emulator's `-audio none` host backend, AboveNormal emulator process
  priority and the Android build daemon stopped after assembly.
  Preserve the independent Android elapsed-time and public wire
  observations across recovery. A fresh press must complete a normal transmission.
- `locked` verifies the guest keyguard, screen sleep and foreground-service
  state before and after the downlink burst. It waits for two advertised
  recovery windows before the peer sends and verifies that the original
  membership carried all received frames.

The scope is the stock Android 17 emulator and its digital audio routes.
Keep the [physical cases](MANUAL_TESTING.md#background-and-locked-screen)
separate for actual hardware, Bluetooth radio and audible playback.

### Android service and held-PTT checks

Use the same installed APK pair, emulator PCM setup and local Android settings as above.
Start the project server behind Caddy on a dedicated loopback port. Run one case at
a time in a fresh directory. The independent v5 meter remains connected when the
driver cuts the tested phone's connection. Run the known PCM control and the
`normal` six-frame transmission first.

Run `tests/local/sessions/test_android_service_link.py` with the project Python
interpreter to check the observer against a delayed and an unavailable upstream.
The observing proxy completes the upstream WebSocket upgrade before returning
HTTP 101 to the phone. An upstream handshake failure must reach Android as a
failed connection attempt. Android starts its heartbeat once the connection opens.

The `normal` case records the preloaded seven-pulse AudioTrack before opening
the channel. Each pulse must contain all 1536 reference samples and each onset
must meet the 20 ms clock-control bound. The `normal` and `ready` cases also
match all 4800 samples of the grant itself. A failed control invalidates that
run for cue acceptance. Keep its original PCM and packet timestamps. A passing
AudioTrack write or playback-head count alone cannot establish mixer output.

```powershell
.venv/Scripts/python.exe tests/local/sessions/android_service_checks.py --settings $env:ZENPTT_LOCAL_ANDROID --server "ws://127.0.0.1:$port/ws" --case ready --directory acceptance/artifacts/android-held-ready
```

- `ready`, `disconnect` and `switch` press during a real connection interruption.
  Check the original membership resumes and completes one six-frame burst, or that
  the canceled press produces no request, speech or later cue in the new session.
- `duration` and `duration-recovery` keep native microphone input running across
  the full server grant. Compare media timestamps and sequence numbers with the
  original grant, bracket capture shutdown on the Android clock, and record the
  interruption cue on the public mixer. In the recovery case the proxy holds the
  resumed membership snapshot until capture stops. A second grant requires another press.
  Use `duration-recovery-sender` to isolate the sender in a one-member channel.
  It retains the real grant, public wire and mixer checks. In the two-member case
  the independent participant must also keep its v5 heartbeat through the run.
  Identify a single interruption by matching the complete 220 ms falling tone
  against the public PCM and checking for silence afterwards. Retain silent
  insertions and the native capture-stop interval separately from media timestamps.
- `capacity` injects two scoped `audio_rejected(server_busy)` responses for the
  same media. Compare retransmitted bytes and timestamps, count rejection sounds
  and verify complete delivery to the meter. This exercises the Android response.
- `background` removes the running task and releases the fixture's service binding.
  Check bidirectional speech and foreground service ownership in the original session.
- `notification` starts the standalone app and backgrounds it. Tap PTT and Disconnect
  in SystemUI, verify that PTT opens the same session, and check resource release
  after Disconnect and the activity's unbind.
- On the dedicated Windows AVD, `boot` powers down an active standalone session
  and cold-starts the same disk without a snapshot. It checks the boot ID, unlocked
  user, service, notification, wake lock and absence of a new connection. Run it
  last because the emulator registration changes.

## Connected Android instrumentation

The emulator runs on the host, never inside Docker. Start local Compose and use
the Android 17 QPR2 `google_apis_ps16k;x86_64` image for API 37.2, revision 7.
The launchers check `ro.build.version.sdk_full` against the test API in
`android/gradle.properties`. The emulator reaches Caddy at `ws://10.0.2.2:8080`.

```console
.\scripts\test-android-instrumentation.ps1
.\scripts\test-android-instrumentation.ps1 -ServerAddress ws://<host>:<port>
```

Retain both original `getprop` dumps for native capture and collection. Values can
span lines; reject truncated, duplicate or ambiguous records. Compare the complete
`ro.*` property maps for immutable emulator identity, alongside the existing serial,
boot ownership, actual launcher and installed-APK checks. Runtime cache and screen
properties can change during the suite; record their differences and both original
hashes. Preserve original newline framing, existing property keys and their order;
later mutable keys may be added. A stripped dump cannot certify capture fidelity.
Runtime property changes do not identify a different guest.

Instrumentation exercises Compose, native libopus, the production playback queue,
AudioRecord/AudioTrack lifecycle, foreground service, persistence, and real-server
round trips. The deterministic audio source and internal observers exist only in
`androidTest` or as internal hooks unset by default; they are not production UI.
See [Android evidence](RELIABILITY_MATRIX.md#android-evidence) for signal controls
and receive-recovery acceptance.

Synthetic capture does not prove physical BM008/SPP/SCO timing, audible tones,
microphone quality, or manufacturer-specific background behavior. Record a skipped
connected check as unperformed and follow [MANUAL_TESTING.md](MANUAL_TESTING.md)
for physical acceptance.

## Compose configuration check

Start with a static configuration validation:

```console
docker compose --env-file server.local.env config --quiet
```

Then start the bounded local stack and probe through Caddy:

```console
docker compose --env-file server.local.env up -d --build
curl http://127.0.0.1:8080/health
```

The expected result is `{"status":"ok"}`. `zenptt-server` must have no host
port mapping and its process must be `python -m app.run` with one worker.

## Local Caddy and live-stack gate

This gate publishes an APK when release files are missing, so configure signing
first. Run in a suitable environment:

```console
.\scripts\test-caddy-stack.ps1
```

The gate validates:

- Compose service ports, resource ceilings, read-only roots, capabilities, and volumes;
- Caddy security headers, JSON access logging, and hidden OpenAPI endpoints;
- HTTP 206 partial APK behavior when a Range header is supplied;
- health and idle WebSocket behavior;
- oversized text/binary WebSocket close code 1009 and recovery;
- diagnostic upload, storage, body limits, and redaction;
- APK metadata, size, SHA-256, and Android signature;
- replacement of spoofed `X-Forwarded-For` before per-client limiting;
- Linux support-bundle contents and secret exclusions.

The script releases its isolated Compose resources after collecting any failure
diagnostics. `-IdleSeconds`
changes only the bounded idle WebSocket verification interval.

Run only the already-started live stack with:

```console
.\tests\deployment\test-live-stack.ps1
```

`ANDROID_HOME` is required because the gate verifies the APK signature with
Android build tools.

## Installer and shell gates

Linux lifecycle tests use distinct fixture HTML across updates and also install and
update the exact four-file delivery, with local HTTP/cgroup overrides outside its ZIP.
These checks do not claim public DNS/TLS or physical microphone coverage.

Run the controlled permission and activation-failure fixtures independently:

```console
.venv/Scripts/python.exe -B scripts/test-run.py command pwsh -- tests/deployment/test-installer-fixtures.ps1
```

They use a pinned Linux container with file fixtures and substituted Docker/timeout
commands, without a Docker socket or product services. They verify a Windows-style
ZIP under `umask 077`, reads as UID 10001, private configuration/log permissions,
and shutdown after successful, failed or timed-out diagnostic collection. These
are deterministic checks, not live installation or timeout measurements. The full
installer gate includes them and separately exercises real lifecycle behavior
under `umask 077`, including diagnostics collected before shutdown.

Run the Ubuntu installer lifecycle independently:

```console
.\scripts\test-linux-installer.ps1
```

It uses isolated containers to verify clean Ubuntu 24.04 bootstrap, Docker
installation, initial activation, repeated update, APK-only update, failed activation, corrected installation,
volume persistence, restart, rejection of QRZ-contaminated archives, and other
invalid delivery packages. Containers cannot
prove real `systemd`, public DNS, certificate issuance, or host reboot.

Run `tests/deployment/test-install-update-systemd.sh` separately in an empty,
disposable Ubuntu 24.04 host with systemd as PID 1 and its own Docker daemon.
Copy the test, `scripts/install-update.sh` and
`scripts/install-stand-delivery.py` as LF files to `/opt/zenptt/`.
The test uses the real daemon and owns the entire fixture directory and Compose
project. It exercises timeouts, a killed installer, a competing manual run,
and a kill after publication of the successful state.

On a fresh Ubuntu systemd fixture with an empty private Docker daemon, run
`python3 tests/deployment/test-retire-stand-job.py scripts <local-image-with-sh-and-sleep>`
as root. The test owns `/opt/zenptt` and the fixture daemon. It checks finalizer
completion, rejection of foreign or changed staging files, interrupted removal,
container identity and a persistent volume witness. Dispose of the fixture
after collecting its result.

Run Bash validation and ShellCheck with:

```console
.venv/Scripts/python.exe -B scripts/test-run.py command pwsh -- scripts/test-shell-scripts.ps1
```

Run the support collector check against an already-started stack with retained
diagnostics in a suitable execution environment:

```console
.venv/Scripts/python.exe -B scripts/test-run.py command pwsh -- tests/deployment/test-support-bundle.ps1
```

It requires a complete collection and checks all three inventories against the
archived report names and sizes. Controlled negative cases run with
`pwsh tests/deployment/test-support-fixtures.ps1` and are included by the Caddy gate.
They use a disposable Linux container with a fixture Docker command and no
Docker socket, deployed server, or elapsed-time measurement. An incomplete support archive
remains useful for troubleshooting but does not pass this stable-stack check.

## Hosting candidates and acceptance

See [candidate construction and verification](../docs/DEPLOYMENT.md#build-the-delivery-package). The builder requires existing signed APK provenance,
verifies exact APK/release identity, performs or reuses a verified pinned web build,
and validates shell syntax and package structure. It never rebuilds or publishes
an APK and runs independently of test execution. `-SkipChecks` is rejected.

Each fresh `dist/candidates/<id>/package` has exactly `install-update.sh`,
`zenptt.apk`, `server.env` and `zenptt-server.zip`. Candidate records and logs live
outside those four files. Existing accepted packages are never overwritten.
The ZIP requires Echo and excludes QRZ example/runtime files.

For the commands that run the controlled pipeline regressions, see
[Delivery interface controls](#delivery-interface-controls).

These regressions use temporary repositories, fake responses and substituted runners. Their
success does not establish any real host, readiness or elapsed-time result.

## What automation cannot establish

Automated success does not establish:

- BM008 command behavior on physical firmware;
- actual SCO/BLE microphone and speaker routing;
- grant/service-tone audibility, timing, or subjective unobtrusiveness;
- confirmation that queued or server-state tones never enter captured speech;
- phone-speaker fallback after a physical Bluetooth loss;
- screen-off behavior under a device vendor's battery manager;
- subjective speech quality or mouth-to-ear latency;
- public DNS, firewall, certificate issuance, and reboot recovery.

Use [`MANUAL_TESTING.md`](MANUAL_TESTING.md) for those checks.

## Unified diagnostic checks

Check Android, browser and headless separately for full queues, draining,
retries, unavailable HTTP, local snapshots and restart/close. Use the server and
an independent scripted audio meter for voice interaction with each client.
Limit the tested client's access link and keep the meter outside that bottleneck
so each voice message traverses it once. Repeat only cases affected by changed inputs or findings.
Shared-supervisor ownership uses two controlled contexts. Shared-IP server limits
use eight HTTP sessions, without eight simultaneous voice clients.

Native audio tests use explicit cue/playback observers instead of production
text histories. These test observers retain nothing by default. Android RAM
snapshot adapters run only when explicitly selected with the required identity
arguments; they do not restart the running application to collect a snapshot.

Headless live tests mount `scripts/headless-test-hooks.py` only through the test
Compose override. The hook observes collectors, including the supervisor-owned
collector before and after its client sessions, without retaining dead clients
or duplicating a shared snapshot. Production images do not install the hook.

Browser acceptance attaches the queue with `web/tests/diagnosticSnapshot.ts` before context teardown. Set `ZENPTT_BUILD_ID` to the candidate hash.

The shared fixture is `web/fixtures/diagnostics-v2.json`. Controlled-clock unit
checks cover each client's payload budget including pinned data, 16 KiB packets, three-second idle,
voice cancellation, retries/429, off/on fencing, privacy and server quota/dedup.
Android `DiagnosticSessionTest`, browser `diagnostics.test.ts`, and headless
`test_diagnostics.py` exercise native semantics. Server
`test_diagnostic_storage.py` includes a controlled writer future proving that
HTTP cancellation retains the save slot until filesystem completion.
Headless `test_fixture_contracts.py` exercises the actual bot and supervisor
test adapters without processes, signals, network or wall-clock deadlines.
It catches diagnostic API drift before the local Linux shutdown suite.
The controlled diagnostic suite also checks upload cancellation across receive
transport recovery, stale transports, queued audio and logical session loss.
The web coordinator retries the same pending packet after the voice path has
stayed idle for three seconds. During an idle WebSocket outage it uploads the
recovery cause and resume result if HTTP is available. The browser settings
check observes a real server receipt for detailed events from the single switch.
The browser queue check retains a backlog over 3 MiB during voice and verifies
that its packets acknowledge every event in order after the idle interval.
Each client's priority check fills the ordinary queue before and after recording
a timeout and resume during a 429 delay. It verifies the unchanged retry and the
incident in the first new batch, with ascending sequence numbers within the batch.
The Android and headless heartbeat checks run the late reply and timeout callback
in both orders and correlate the sole timeout with the accepted resume generation.

For paired detailed-trace Android voice checks, close the trace after each voice,
then read, validate and retire its sealed files after both OFF/ON words of the
pair. This keeps asymmetric ADB collection work out of the pair. Keep at most one
pending ON trace; drain it before the next pair and when the second word fails.
Write an immutable pending observation first and create the final observation
only after trace assessment. A pending observation cannot pass admission. Retain
both on failure, preserve the primary error, and keep all file identity, closure,
wire, audio, clock, resource and retirement checks.

The output-clock reader starts with the estimates enclosing the first audible
sample and adds the nearest original estimates until three advancing positions
bracket it. Repeated performance-time buckets add no coverage. Only insufficient
coverage permits another estimate; invalid closest estimates fail immediately.
Keep actual render/performance clocks over the full trial and charge both enclosing
estimates, timestamp quantization and the full render quantum to the interval.

Browser tests attach read-only snapshots before closing their context; set
`ZENPTT_BUILD_ID` to the candidate identity. Headless runners must serialize
`diagnostic_snapshot()` with job/build identity before `stop()` clears it.
See [SUPPORT](../docs/SUPPORT.md#local-diagnostic-snapshots) for commands.

The optional headless test hook observes diagnostic collectors, including the
supervisor's shared collector before any sessions start and after they finish.
One signal emits one snapshot per live collector, without retaining clients or
enabling diagnostics. The controlled fixture checks this lifecycle separately.

## Verification of the revised application-expiry contract

- With controlled time, check H-1/H/H+1 at sender/server storage and sending;
  original labels survive retry/resume, and clock error never extends H.
- Preserve grant-time clock sampling, frozen sender mappings and heartbeat
  recovery. Verify that listening after a snapshot/resume needs no sample or pong,
  and that stale-transport callbacks remain fenced without discarding custody.
- Validate complete envelopes before storage, reserve bounded resources before
  advancing receiver cursors, and accept valid late frames without H filtering
  or expiry gaps. Preserve exact replay suppression, resource-failure prefixes
  and accepted audio through later consumption, regardless of age.
- Check each public send after preceding waits, bounded queue/in-flight ownership,
  uncertain-send recovery, active-subscription transport replacement and ordered
  reset/re-registration. Do not assert a final TCP deadline from send completion.

Apply [minimal coverage and reuse](../docs/TESTING.md#test-design-and-failure-diagnosis), preserving
the local and timed parts of each required scenario and their input, method and requirement identities. Text-only
revisions follow [documentation-only review](../docs/TESTING.md#documentation-only-review).

## V5 discovery and helper verification

The existing public gates invoke `scripts/check-protocol-v5.py`, the corpus
pytest suite and `tests/infrastructure/test-protocol-v5-evidence.py` as fail-fast
interface checks. They compare current test/config/fixture identity, all 67
requirements and exact named survivors. Discovery drift is an error requiring
reviewed affected recollection, never permission to silently drop a case.

Controlled helper checks (no socket, process, libopus or real-clock operation):

```powershell
$env:PYTHONPATH = "$PWD/headless/src"
.venv/Scripts/python.exe -m pytest headless/tests/test_v5_gate_helpers.py headless/tests/test_fixture_contracts.py headless/tests/test_live_acceptance.py -q
./scripts/test-headless-live.ps1 -CheckMetadataOnly
```

`test-local.ps1 -Component Headless` runs `test-headless-live.ps1 -FunctionalOnly`
against isolated local services. It checks the original QRZ application outcomes
and terminal metadata for all six fault/contract scenarios and exercises ECHO
isolation and restart. The local receipt binds the scenario transcript to the
source snapshot. The Caddy
membership-window probe selects the real RTT check. Local peers use matched
heartbeat IDs and wire clock samples to operate the protocol.

The Android native trace off/on case waits for the drain callback and checks
each decoded and consumed frame, PCM order and closed trace. Its watchdog
bounds a missing callback. The functional evidence has no drain-duration field.

### Local Headless timing

After the local Server and Headless gates pass, run the separate timing stage
in a fresh Compose project:

```console
.venv\Scripts\python.exe tests/local/sessions/local_sessions.py --timing calibrate
```

Use three independent projects for the initial qualification. Each project
records five matched repetitions of the unchanged route twice and the same
route with an 80 ms controlled hold on the first uplink frame. A proxy journal
records the applied hold. The independent receiver timestamps the first
frame after decoding and writing its PCM. Both observers use the same Linux
monotonic clock. The 20 ms calibration accuracy is the resolution needed to
distinguish one v5 frame. The software-path calibration does not establish an
acoustic product metric. The report records the paired differences and the
uplink source-label spacings. Report spread across pairs within each project
and across independent project means. After qualification, run the same
command with `--timing measure` to evaluate the live source spacing against the
[Headless producer rule](../docs/HEADLESS_CLIENT.md#connection-time-and-sender-state).

## Managed headless regression coverage

### Reproducing Headless handler checks

Keep source receipt, decoded local completeness, handler consumption and response
SendResult distinct. Product traces exclude raw PCM and credentials; independent
synthetic PCM/wire/process witnesses remain required for native evidence.

## Delivery interface controls

Run `scripts/test-local.ps1 -Component Infrastructure` to check build inputs,
candidate and diagnostic readers, publication safeguards and discovery.
Run `scripts/test-local.ps1 -Component Deployment` for the isolated local
Caddy stack and installer lifecycle.

Run the real Docker cleanup controls with
`.venv/Scripts/python.exe -B tests/infrastructure/verify-run-cleanup.py caddy:2.11.4-alpine`
after confirming the image is present locally. The control checks success,
failure, partial startup and timeout. It compares protected file bytes, Docker
identities and volume contents across all four outcomes.

Run `.venv/Scripts/python.exe -B tests/infrastructure/verify-buildkit-cleanup.py`
with Docker Desktop available and the local `zenptt-web-build:latest` tag
present. Two distinct scratch inputs exercise a private worker and selective
cache cleanup. The control checks the surviving independent cache record,
the protected image ID and layers, and repeated retirement.
