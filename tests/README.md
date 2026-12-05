# ZenPTT test batteries

Status: current

Purpose: find the checks, commands and evidence for a product requirement.

Audience: developers, testers and operators.

Authority: this index owns battery selection. Product and protocol requirements remain in the [project documentation](../docs/README.md#authority-rules).

Code anchors: [component suites](#local-tests), [v5 conformance corpus](protocol_v5/README.md).

Update when: suite composition, commands, coverage or measurement assignments change. Keep the topic anchors below when replacing a suite.

## Find a check

| Area | Commands and scenarios | Coverage |
|---|---|---|
| <a id="server"></a>Server state and dispatch | [Server checks](TESTING.md#server-checks) | [Server properties and tests](RELIABILITY_MATRIX.md#server-evidence) |
| <a id="android"></a>Android | [JVM](TESTING.md#android-jvm-lint-and-assembly) · [Instrumentation](TESTING.md#connected-android-instrumentation) · [Acoustic speech delay](TESTING.md#android-acoustic-speech-delay) | [Android properties and tests](RELIABILITY_MATRIX.md#android-evidence) |
| <a id="web"></a>Browser | [Browser checks](TESTING.md#browser-client-checks) | [Browser properties and tests](RELIABILITY_MATRIX.md#browser-evidence) |
| <a id="headless"></a>Headless and bots | [Headless checks](TESTING.md#headless-checks) · [Trace qualification](HEADLESS_DEBUG_CONTRACT.md#independent-assertions-and-semantic-negative-controls) | [Headless properties and tests](RELIABILITY_MATRIX.md#headless-and-application-evidence) · [v5 role map](HEADLESS_DEBUG_COVERAGE.json) |
| <a id="diagnostics"></a>Diagnostics | [Client snapshots and evidence](TESTING.md#unified-diagnostic-checks) | [Physical diagnostics cases](MANUAL_TESTING.md#unified-diagnostics-acceptance) |
| <a id="delivery"></a>Delivery and publication | [Local battery](TESTING.md#repeatable-windows-development-battery) · [Interface and publication controls](TESTING.md#delivery-interface-controls) | [Gate and delivery evidence](RELIABILITY_MATRIX.md#gate-and-delivery-evidence) |
| <a id="physical"></a>Device and headset observations | [Physical observation recommendations and stable case IDs](MANUAL_TESTING.md) | [Physical evidence boundary](RELIABILITY_MATRIX.md#physical-confirmation) |

For a development run, start with the [prerequisites](TESTING.md#prerequisites) and [local commands](TESTING.md#repeatable-windows-development-battery).
Automated acceptance uses the pinned browser, software peers, saved fixtures
and configured Android emulator. [Unattended stand acceptance](../docs/DEPLOYMENT.md#unattended-stand-acceptance)
checks the release upgrade, both audio directions, diagnostics and two public ECHO exchanges.
Optional physical observations include
[Android 17 with UNIWA BM008](MANUAL_TESTING.md#headset-discovery-and-ptt) and
[conversation quality measurements](../docs/TESTING.md#conversation-quality-measurements).
For a protocol clause, use the [requirement-to-test map](protocol_v5/coverage.json) and [framework discovery](protocol_v5/discovery.json).

## Test selection

Apply the [rules for writing tests](../docs/TESTING.md#rules-for-writing-tests)
to assign each observable property to the local checks or the final elapsed-time
stage. The table below lists the existing local suites.

## Local tests

| Type | What it checks in ZenPTT |
| --- | --- |
| Unit and component | Client/server state transitions, queues, PTT, configuration and deadlines with controlled clocks. |
| Contract and conformance | Independent v5 vectors exercise wire bytes, policy boundaries, ownership, ordering and invalid input. |
| Integration and interoperability | HTTP/WebSocket routes, native/WASM Opus, microphone input, decoded PCM and consumption through the final frame. |
| Functional and end-to-end | One browser, emulator or Headless client exercises normal send/receive, reconnect, duplicate suppression and backlog contents. UI cases cover permissions, keyboard input and accessibility. |
| Security and privacy | Authentication, access restrictions, diagnostic redaction, and release/signing checks. |
| Installation, smoke and infrastructure | Hosting and installer lifecycle, update and failed activation, service startup, evidence admission and rejection of corrupted or incomplete reports. |

Component suites live in [Server](../server/tests/), [Headless](../headless/tests/), [Web](../web/tests/) and [Android](../android/app/src/). Shared [conformance fixtures](protocol_v5/), [deployment](deployment/) and [infrastructure](infrastructure/) checks live here.

Regression describes the **purpose** of a test at any of these levels. Examples include stale ACKs after reconnect, a truncated audio tail and a held PTT restarting after session loss. Lint, type checks and builds accompany the local battery. See [commands and prerequisites](TESTING.md#repeatable-windows-development-battery) and [v5 fixtures](protocol_v5/README.md).

The Headless functional run checks QRZ source IDs, response counts, outcomes, metadata and decoded PCM, including after faults or a restart. ECHO isolation uses two independent scripted callers. Both the Headless peer and the Android capture-tail meter match each pong to its ping. The Android meter replays the original packets at the protocol frame cadence. Android trace off/on compares consumed frame counts, native PCM and trace closure. The local verdict uses event order and content.

The local QRZ and ECHO probes remove membership through a server-acknowledged
disconnect.
The two-tap Chrome PCM check runs locally and compares each sample with its
source ordinal. The hosting check fetches the icon URLs advertised by the build.
The local Caddy stack checks complete, ordered, byte-identical delivery to a
healthy listener while a second scripted listener has paused reads.
