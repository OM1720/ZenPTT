# Protocol v5 conformance inputs

## Files and evidence

- `controls.json`: raw JSON (including duplicate keys), catalog positives and
  focused negative field/type/range cases. `direction` identifies the receiving
  parser; client commands also exercise each client's serializer in its port.
- `binary.json`: literal wire hex and independently written expected fields.
  Opaque packets test wire preservation, not Opus validity. Boundary expansion
  recipes in `binary_boundaries.json` contain literal entry bytes, not an encoder.
- `traces.json`: virtual-time inputs and expected observable facts. Each case
  names transport/generation, roles, requirements and forbidden effects. A trace
  adapter calls the actual owner; it must never calculate expected transitions.
- `coverage.json`: all 67 requirements, named subcases, production owners and
  concrete `resolved_nodes` and requirement ownership. Each client exercises
  its own applicable assertions.
- `test_disposition.json` maps each current test node to its source, collector
  and applicable named contract case.
- `discovery.json`: exact current framework descriptions and separately identified
  static scenarios, normalized test-input hashes and required local cases.
  A changed test source/config/fixture requires affected recollection and ledger
  reconciliation before the existing gates can admit it.
- `CONTRACTS.md`: internal reservation, ownership and state transition contracts.
- `reader.py`: data loading and exact observation comparison only; no protocol
  runtime, clock arithmetic or state simulator.

All paths in corpus metadata are repository relative. Case IDs are stable ASCII
identifiers. Times are integer elapsed milliseconds, ranges are half-open,
packets are lowercase hex, identities are canonical UUIDs. Input actions execute
in listed order; a repeated `at_ms` is intentional. `setup` describes an admissible
state to establish through production operations, not permission to bypass its
validation. Where a trace supplies a state checkpoint, its adapter must also
cover reachability. `expect` lists observable values; `forbid` lists absent
messages/mutations. Explicit pings keep membership alive in long traces; adapters
must not invent activity, sleep in real time or alter policy values.

## Controlled checks and discovery

From the repository root, use the existing virtual environment:

```console
.venv/Scripts/python.exe scripts/check-protocol-v5.py
.venv/Scripts/python.exe -m pytest tests/protocol_v5 -q
.venv/Scripts/python.exe tests/infrastructure/test-protocol-v5-evidence.py
```

These are existing-gate infrastructure checks, not an additional release gate.
Exact wire assertions
belong to server/headless `test_protocol_v5_wire.py`, Android `ProtocolV5WireTest`
and browser `protocol.test.ts`. Explicit v4 rejection is still required.

The normal framework reader tests are
`server/tests/test_v5_fixture_reader.py`,
`headless/tests/test_v5_fixture_reader.py`,
`web/src/protocolV5Fixtures.test.ts`, and Android
`ProtocolV5FixtureReaderTest`. They exercise existing compatible production
validation and test exact field/byte/trace comparison with deliberate mutations.
These are infrastructure tests, not coverage of all cases they can read.
Run the cases assigned in `coverage.json` in their normal suites. Required nodes must be collected.

Read-only discovery: pytest `--collect-only -q` from each component (headless
requires `PYTHONPATH=src`); Vitest `list --no-staticParse --json=...`; Playwright `test --list` for
each configured project; JUnit/Gradle `testDebugUnitTest --test-dry-run` for JVM
descriptions once prerequisites are available. The flag is task-specific: use
`:app:testDebugUnitTest --test-dry-run :headset:testDebugUnitTest --test-dry-run`,
not one flag after both tasks. Instrumentation methods are a
static inventory until collected from the local installed APK.
Do not run mixed suites locally merely to obtain collection. Reconcile expanded
parameter IDs from the real framework, never call regex inventory execution.

## Resource packaging

Python reads this directory relative to the test file, independent of cwd.
Vitest reads byte-identical copies in `web/fixtures/protocol-v5` using Node `fs`
in test files only; Vite application imports never reference them. The existing
Docker context is `web/`, so parent-directory runtime reads would break its gate.
Run `python tests/protocol_v5/sync_web.py --write` after reviewing canonical edits;
without `--write` it verifies copies. `test_corpus.py` also rejects drift.
Android JVM tests use a test-only resource source set. APK inspection confirmed
that the instrumentation APK contains byte-identical copies of `policy.json`,
`controls.json`, `binary.json`, and `traces.json` under `assets/`. Instrumentation
tests read them through the test context. The application APK excludes all four.

Verify packaging against the built archives by comparing the four test assets
with their canonical files and checking the application APK for their absence.
Record APK provenance and follow the [versionCode rules](../../docs/ANDROID_BUILD.md#versioning-and-apk-updates)
for newly built APKs.

## Verdict discipline

Each implementation must separately report case ID, node, exact source/fixture
identity, pass/fail/not checked and evidence path. A T0 reader pass, a structurally
valid fixture, a counterpart's pass or a source inventory is not a T1/T2 pass.
No client pairing matrix is needed. Keep existing signal negative controls and
security/infrastructure coverage; add interaction only for a named shared resource.

`resolved_nodes` names the local checks that implement each assignment.
Reconcile discovery separately from execution.
Collect affected frameworks first, review added/missing cases and property owners,
then freeze discovery, coverage and disposition with the candidate inputs. Use the
real framework output; static scenarios remain static until their actual runner
executes them. Use this run's evidence to establish its verdict.
