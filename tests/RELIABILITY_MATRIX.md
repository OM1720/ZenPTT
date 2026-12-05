# ZenPTT reliability evidence index

Status: current local test coverage index

Purpose: map preserved risks to executable owners without treating discovery as a pass.

Audience: developers, testers and release owners.

Authority: the tests determine pass/fail; the sole normative media contract is
[PROTOCOL_V5.md](../docs/PROTOCOL_V5.md). The discovery inventory maps current test names to their sources.

Code anchors: `tests/protocol_v5/coverage.json`, `tests/protocol_v5/discovery.json`
and the test sources below.

Update when: cases, discovery, preserved properties or acceptance boundaries change.

## Current requirement and discovery index

| Property | Requirement anchors | Test owners |
|---|---|---|
| Sender clock sampling/frozen mappings and unchanged heartbeat; listen needs no sample | V5-07, V5-08 | Existing heartbeat/transport owners in Android, Web and headless |
| H only at sender/server; valid late reception, bounded custody and no age-only loss | V5-10, V5-35, V5-36, V5-51 | Existing receiver stores/assemblers, application/bot completeness and controlled-clock cases |
| Fresh checks before each public send; opaque external buffers and retained source copies | V5-34, V5-52 | Server writer expiry, headless write-lock wait, Android queue callback and Web pressure callback before public send. Independent local peers observe live transport. |
| New transport for changed active listen; ordered reset and unchanged idempotence | V5-53 | Server listener/writer and client recovery/generation owners |
| Raw opaque token/ticket length | V5-02 | All four wire adapters read 256 and 257 non-BMP code points in snapshot, resume and bot ticket controls. Both UTF-8 message sizes fit the wire budget. |
| Atomic conflicting start and ordered suffix | V5-04, V5-33, V5-51 | Web ReceiveBuffer rejects reuse of the current burst ID at an old index with the earlier burst either held or consumed. A normal old replay and the following live audio exercise both paths. |
| Resolved cursor across replay of an earlier seal | V5-37, V5-38, V5-53 | The Web coordinator registers the supplied reset, replays the sealed burst, reconnects and requests its retained later cursor. The audio handoff receives each payload exactly once. |
| Rounded heartbeat interval and inclusive pong deadline | V5-56 | Android, Web and headless heartbeat states use the shared `heartbeat_rounding` vector with a 3001 ms resume window. |


These anchors are an impact index, not permission to omit adjacent order,
replay, resource, audio, heartbeat or source-result checks that share changed
inputs. Keep independent required assertions and record changed expectations
against the new contract before collecting fresh evidence. Existing no-receiver-TTL
checks may be reused where their relevant inputs, method and assertions match;
custom-guard results do not establish standard-stack conformance.

[coverage.json](protocol_v5/coverage.json) maps V5-01 through V5-67 and
each applicable implementation/role to concrete `resolved_nodes`. Original
planned aliases and scoped prior evidence remain visible. `not checked` never
means not applicable. Server-owned membership/eligibility proof is not a client
or physical audio verdict. `discovery.json` distinguishes framework descriptions
from static instrumentation and script inventories. `scripts/check-protocol-v5.py` rejects drift and unresolved references.

## Server evidence

The development selection exercises the [HTTP routes](../docs/SERVER_STATE.md#http-endpoints) through
the in-process application, including old-version Range downloads, failed release
lookups and diagnostic body/header limits. [Server retention](../docs/SUPPORT.md#server-retention-and-limits)
is observed at the actual file write, on startup with a smaller quota and after a cancelled
save. The deployment probe fixtures separately check the observer's interpretation
of controlled responses and target identity.

[Configuration limits](../docs/CONFIGURATION.md) are exercised by
`test_settings_contract.py::test_public_env_template_satisfies_settings_contract`
and `test_rejects_security_settings_above_compiled_ceiling`. They load the
public template and exercise actual settings validation on controlled inputs.

| Property | Current executable owner |
|---|---|
| Independent literal wire/catalog, duplicate JSON keys, safe integers, malformed atomicity | `server/tests/test_protocol_v5_wire.py`, `test_protocol.py`, `test_protocol_contract.py` |
| Six immutable fields, settings and compiled security ceilings | `test_settings.py`, `test_settings_contract.py` |
| A/P/nullable F, permanent loss, timestamp refusal precedence, source receipt and replay identity | `test_protocol_v5_state.py`, `test_domain.py` |
| Membership/R, chronological deadlines, request replay/cancel, generations and callback authority | `test_protocol_v5_session.py`, `test_session_races.py` |
| Continued/replaced listen, reset, ordered gaps/seals, retained payload and own-stream exclusion | `test_protocol_v5_delivery.py`, `test_listener_delivery.py` |
| Normal-channel isolation for live audio and burst notifications | `test_session_races.py::test_burst_delivery_stays_in_its_normal_channel` |
| Final writable expiry check, unsafe buffer abort, ACK-before-terminal, cancellation cleanup, slow-listener isolation | `test_dispatch_transport.py`, `test_outbound.py`, `test_media_timing.py` |
| Immediate ECHO snapshot, ordinary floor, late/fresh eligibility, resumed eligibility, ticket/private isolation | `test_echo.py`, `test_protocol_v5_delivery.py` |
| Admission, shared resource limits, HTTP/releases and diagnostics privacy/storage | `test_admission.py`, `test_rate_limiter.py`, `test_http_edges.py`, `test_releases.py`, `test_diagnostics.py`, `test_diagnostic_storage.py` |
| Actual single-worker launcher and pinned transport selection | `test_run.py`; local launcher and Caddy checks cover live transport |

The [baseline and environment overrides](../docs/CONFIGURATION.md#server-feature-settings)
are pinned independently in `test_settings.py`. The server's protocol defaults
live in `server/app/protocol.py`. Admission ceilings live in
`server/app/security_constants.py`, with actual joins and session admission
checked at 12 and 180 by `test_domain.py` and `test_admission.py`.
`test_domain.py` exercises the [logical byte limits](../docs/SERVER_STATE.md#bounded-storage)
owned by `server/app/domain.py`, including a full baseline burst, refusal under
each ceiling and one successful retry after expiry frees space.
`test_listener_delivery.py` observes ordered wire output past position 3000
under a longer configured burst.

The local Server battery reports line coverage across the complete registered suite.

## Android evidence

For [Main/Settings](../docs/UI_DESIGN.md), AccessiblePttTest checks independent held inputs,
HaloVisualSpecTest checks state projection and AppUpdateCoordinatorTest fences stale
responses and reuses a verified download. FrequencyHistoryTest, InputValidatorTest,
ConnectionBehaviorTest and ReconnectPolicyTest cover the corresponding decisions.
For [audio](../docs/ANDROID_CLIENT.md), AudioPowerSaveStateTest and QueuedCueScheduleTest
use supplied time. AudioIndicatorTest checks PCM samples, AudioFramePacerTest checks
pacing decisions, CueObservationTest checks start reporting and DiagnosticsTest
checks the measured loss range. Device output has a separate observation boundary.

For [headset PTT](../docs/HEADSET_PTT.md), `ButtonInputTest` checks hold deduplication,
toggle edges and stale releases; `SetupSearchTest` checks ordered fallback
between learning sources. These JVM inputs observe button decisions. Radio
delivery, headset compatibility and device wake still require their physical checks.
For [support diagnostics](../docs/SUPPORT.md#common-client-contract),
`DiagnosticSessionTest.offPrivacyAndClear` and
`disableFencesCompletionAndPermanentErrorsSuspend` observe disabled collection,
queue state and late completions with supplied time and transport.

Classes are in `android/app/src/test/java/app/zenptt` unless marked connected.

| Property | Current executable owner |
|---|---|
| Literal v5 wire, six-field policy and state projections | `ProtocolV5WireTest`, `ProtocolV5StateTest`, `ProtocolV5FixtureReaderTest`, `ControlProtocolContractTest`, `AudioFrameCodecTest` |
| Clock samples, heartbeat, transport authority and generation reservation | `ZenWebSocketClientTest`, `ProtocolV5ClockAndCustodyTest` |
| Fresh grouping, immutable retry/skip, actual encoder tail/F, early terminal, interruption and unconfirmed completion | `OutgoingTransmissionStateTest`, `ReliableAudioStateTest`, `PttSessionTest`, `ChannelViewModelTest`, `ProtocolV5OperationBoundaryTest` |
| Store-before-cursor, partial exhaustion, no reset eviction, capacity recovery and consumed device credits | `ProtocolV5ClockAndCustodyTest`, `ProtocolV5IntegrationBoundaryTest`, `PlaybackQueueStateTest`, `PlaybackDrainTest` |
| PTT preserves ordinary/ECHO drain tails, active reception rejects PTT, stale drain/capture callbacks | `ChannelViewModelTest` (`pttPreservesOrdinaryDrainingTail`, `pttPreservesEchoTailAndRejectsActiveEchoBurst`, capture-stop cases) |
| Single PTT deadline from the original press, including deferral and recovery | `ChannelViewModelTest` (deferred, grant-boundary, release and reconnect cases), with an independent supplied clock |
| Receive credits follow negotiated burst duration and return on consumption | `ReliableAudioStateTest.negotiatedBurstSizeLimitsOutstandingFramesAndConsumptionReturnsOneCredit` and `ChannelViewModelTest.capacityPauseWaitsForConsumptionAndRetainsOriginalPrefix` |
| One warning for server capacity refusal per transmission, with retained retry | `ChannelViewModelTest.capacityWarningSoundsOncePerTransmissionAndRetainsUplinkForRetry` checks the visible notice, indicator request, held PTT and immutable retransmission bytes |
| Android 17 local server permission | `InputValidatorTest` covers the endpoint decision. Connected `MicrophonePermissionFlowTest` exercises phone-mode connection, microphone denial and grant on a local endpoint. |
| Deferred press/cue, busy hold, release/cancel, settings and diagnostic priority | `ChannelViewModelTest`, `QueuedCueScheduleTest`, `AudioIndicatorTest`, `CueObservationTest`, `DiagnosticSessionTest`, `DiagnosticsTest`, `LinkMetricsLifecycleTest` |
| Default-off trace, bounded storage/failures, closure/privacy, controlled off/on equivalence | `DetailedTraceTest`; `tests/infrastructure/test-android-detailed-trace.py`; connected Settings isolation in `ConnectionScreenTest` |
| Real thread barriers | `ChannelViewModelConcurrencyTest`; local JVM with observed monitor contention |
| Hardware learning/input/settings, HID/SPP/BLE/media isolation | Existing `android/headset/src/test` classes, `HeadsetControllerTest`, `HeadsetAudioPolicyTest`, `PttButtonSetupUiTest` |
| Service/wake lock/manifest/notification, accessibility, updates and input validation | Existing `ForegroundServiceLifecycleTest`, `ForegroundServiceManifestTest`, `PttNotificationTest`, `AccessiblePttTest`, app-update, connection/preferences and UI suites |
| Actual JNI codec, receiver recovery, decoder boundaries, final PCM and capture lifecycle | Local `OpusCodecTest`, `NativeCaptureTailTest`, one-client meter sessions and server floor-arbitration fixtures. Native playback and capture lifecycle remain covered by connected suites. |
| Independent signal oracle and negative controls | Connected `AudioSignalOracleTest.realOpusPreservesBothSignalsAndRejectsCorruptions` |
| Five conversational quality thresholds | [Separate conversation measurements](../docs/TESTING.md#conversation-quality-measurements), with actual acoustic endpoints and listening observations where applicable |
| Permission isolation, installer/signing and read-only diagnostics | Connected `MicrophonePermissionFlowTest` separately revoked phase; existing installer/UI suites; `DiagnosticsSnapshotTest` separately parameterized |

## Browser evidence

For [V5-04/11/51](../docs/PROTOCOL_V5.md), the late-gap receiver regressions in
`ReceiveBuffer.test.ts`, `ReliableAudioStateTest.lateGapFrameChecksUpperNeighborAndPreservesOutput`
and `test_assembler.py::test_late_gap_frame_checks_upper_neighbor_and_preserves_output`
place a late frame between two known labels. A timestamp beyond the upper
neighbor is rejected by Android and headless across one or two missing positions.
Equality preserves the original gap and subsequent output. Web rejects either
payload against the recorded gap. A separate Web regression submits a fresh suffix
after two missing positions, rejects a timestamp below the last stored frame and
accepts equality, checking the cursor and every handoff to the audio queue.

| Property | Current executable owner |
|---|---|
| Independent wire and state projections | `web/src/protocol.test.ts`, `protocolV5State.test.ts`, `protocolV5Fixtures.test.ts` |
| Clock invalidation, heartbeat, lease/B, fresh grouping/skip, producer barrier and honest result | `recovery.test.ts`, `ZenPttClient.test.ts` |
| Receiver custody/reset/capacity and ordered worklet transfer/consumption | `ReceiveBuffer.test.ts`, `audio/BrowserAudio.test.ts`, `audio/processor.test.ts` |
| Original PTT press deadline, capture after cue, busy floor, one capacity warning and confirmed release cue | `ZenPttClient.test.ts` and `audio/BrowserAudio.test.ts` |
| Smaller B during retained playback, credit returned after consumption, and static once per confirmed long gap at 1× | `ReceiveBuffer.test.ts` and `audio/processor.test.ts` |
| Resampling and independent native/WASM/signal negatives | `audio/Resampler.test.ts`, `audio/SignalOracle.test.ts`, `web/tests/codec.test.ts` |
| PTT input, preferences, Halo and diagnostics/privacy/voice priority | `PttHold.test.ts`, `preferences.test.ts`, `haloSpec.test.ts`, `diagnostics.test.ts` |
| Detailed trace bounds/privacy/default-off, identity, closure and non-interference | `debugTrace.test.ts`, `ZenPttClient.test.ts`, `audio/BrowserAudio.test.ts`, `audio/processor.test.ts`, browser settings/recovery cases |
| Real Chrome permissions, settings, downloads/hosting/CSP, recovery and sound | `web/tests/browser/*.spec.ts`; actual render observer `audioRenderProbe.ts` with its controlled regression file |
| Server restart through actual production path | `web/tests/restart/restart.spec.ts` |
| Channel switch fences callbacks from the previous socket and retains accepted playback | `web/src/ZenPttClient.test.ts` |
| Private ECHO through the server with an independent ticketed peer, one reply and complete Chrome render | `web/tests/browser/echo.spec.ts` |

Check complete rendered frame inventory and the stimulus envelope and spectrum.
Report independently captured signal lengths. Aligned fixtures require every sample. Nonzero PCM, ACK counts and successful
enqueue are insufficient. Local Chrome sessions retain wire and AudioWorklet evidence for the selected
client build.

### Browser client behavior

Status: complete. The desktop Chrome gate and all six independent send and
receive scenarios passed on the final Web build. The local measurements
include a control without network shaping and automated speech and distortion
scoring on 40 matched replay trials. The [mobile WebSocket replay](#mobile-websocket-replay)
uses field recordings from the LTE and 5G routes below.

### Mobile WebSocket replay

The [one-phone capture and replay procedure](TESTING.md#one-phone-for-android-handover-and-mobile-web-replay)
provides the recorder and the desktop Chrome controls. Field evidence requires a trace from
the operator's actual mobile route. Two Pixel 6 Pro LTE fixtures retain the original
playback-variation measurements. Two further LTE recordings on the Pixel 6 Pro
and two 5G recordings on a Pixel 9 Pro XL include a concurrent home Wi-Fi clock
reference. All four contain 1,200 messages and met the ±20 ms criterion for
absolute WebSocket downlink delay. Android reported an LTE anchor with serving
secondary NR at three points during each 5G recording. Desktop Chrome replayed
all 22 five-second 5G speech windows without a render break. Each matched the
rendered PCM of its unshaped control.

Capture server-to-PC WebSocket messages at roughly 20 ms intervals on a real
4G/5G connection. Use a phone in USB tethering mode and an approved test
endpoint. Record sequence numbers, send and receive timestamps, clock offset
uncertainty, and any disconnects. Then use the same five-second phrases and
Chrome build for local runs with the trace and with the link unshaped. Report
p95 speech-to-playback delay, p95 total added break duration per phrase, and
the count of phrases with no breaks. Use the
[conversation targets](../docs/PRODUCT.md#conversation-quality) when interpreting
the software measurements. The replay will show whether mobile WebSocket
delivery stalls seen on the recorded route exceed the browser's playback reserve.

## Headless and application evidence

For the [diagnostic contract](../docs/SUPPORT.md#common-client-contract),
`test_diagnostics.py::test_voice_cancels_and_preserves_packet` observes packet
ownership during voice activity; `test_off_privacy_and_read_only_snapshot`
checks the disabled state. The [trace contract](../docs/HEADLESS_DEBUG_CONTRACT.md)
has controlled writer/failure coverage in `test_debug_trace.py`.

| Property | Current executable owner |
|---|---|
| Literal wire, source labels, controlled state and producer outcome | `headless/tests/test_protocol_v5_wire.py`, `test_client.py`, `test_outgoing.py` |
| Custody segments, replay, bounded memory, alias lifetime and capacity recovery | `test_assembler.py`, `test_memory.py` |
| V5-04/33/51 ordered receiver identity | `test_client.py::test_stale_start_preserves_active_burst` contrasts an old identity with the active UUID at an old index. The latter retires the transport; the saved prefix and subsequent application PCM are checked across resume. |
| Public [BotConfig](../docs/HEADLESS_CLIENT.md) queue and shutdown limits | `test_v5_applications.py::test_public_bot_config_bounds` constructs the public API at the boundaries and checks rejection before startup. |
| Complete-input-only ECHO/QRZ, fresh paced response, retained cancellation cleanup and sibling isolation | `test_v5_applications.py`, `test_echo_handler.py`, `test_echo_supervisor.py`, QRZ tests |
| Adapter API and live oracle negatives | `test_fixture_contracts.py`, `test_live_acceptance.py`, `test_v5_gate_helpers.py` |
| Real codec, exact decoder continuity and corruption controls | `scripts/test-headless-audio.py` |
| Actual contention, late join/restart, private ECHO and one-shot faults | `scripts/test-headless-live.ps1`, independent live peer, contract and fault-proxy helpers |

The [Headless lifecycle](../docs/HEADLESS_CLIENT.md#lifecycle-and-ownership)
uses named defaults in its own protocol, client, codec, memory and bot modules.
`test_client.py::test_custom_profile_and_capacity_retry_preserve_wire_identity`
observes the six received fields, derived millisecond intervals, identical
retry bytes and a receiver reset beyond the baseline frame extent.
`test_client.py::test_grant_budget_includes_readiness_write_and_retry` checks
the 5000 ms automatic request deadline and stops retries or a blocked write
when the same budget expires.
`test_v5_gate_helpers.py` exercises the separate meter's transport matching,
PCM order and complete tail. The functional Compose run observes the real
codec and PCM in both directions.

The long downlink outage expires membership. Its old incomplete segment stays
retained with an explicit outcome and produces no reply; the next complete input
gets exactly one response. This replaces the obsolete partial-tail QRZ response
expectation without changing S7 custody or response policy.

## Gate and delivery evidence

For V5-10 the Web client's post-H delivery and exact replay reach the audio handoff
in ZenPttClient.test.ts. For V5-65 the server freezes grant eligibility and permits
an immediate snapshot. Its scripted peer observes server output. Headless application
response and ordinary send ownership are covered under V5-45/66.
For V5-50, the V5-34 validator requires each implementation's reviewed public-send
evidence. Headless must retain the three write-lock cases at H−1, H and H+1.
V5-56 requires the platform's rounded-heartbeat test for each sender and receiver
role on Android, Web and headless. Infrastructure regressions remove each boundary
or role separately. Other controls substitute the server writer for Android's
callback, remove a sender role, or omit an entire JVM class. Each omission or
substitution must fail its check.

## Physical confirmation

The [physical observation recommendations](MANUAL_TESTING.md) retain stable
scenario IDs for external microphones and speakers, SCO/BLE routing, tones,
screen-off behavior and mobile radio. Automated verdicts require only the
listed software, container, browser and emulator observations. Physical
properties stay **not checked** until observed on the relevant device or route.
