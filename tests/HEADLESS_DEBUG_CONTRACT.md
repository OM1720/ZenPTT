# Headless trace verification

Status: current

Purpose: verify trace completeness, noninterference and the identity of independent witnesses.

Authority: the [Headless trace contract](../docs/HEADLESS_DEBUG_CONTRACT.md) defines product behavior. This guide owns the independent checks of those requirements.

Code anchors: [Headless test coverage](RELIABILITY_MATRIX.md#headless-and-application-evidence).

Update when: the managed trace checks, negative controls or native measurement method changes.

## Independent assertions and semantic negative controls

The all-ID map is [HEADLESS_DEBUG_COVERAGE.json](HEADLESS_DEBUG_COVERAGE.json).
It references current coverage and case assignments. Server nodes establish
server dependencies. Use current client run receipts for client verdicts.
New trace assertions belong beside the same managed state tests and in existing
`test_v5_gate_helpers.py`; no standalone acceptance framework is needed.

Extend the existing live reader with small pure schema/completeness/correlation
helpers. It must not import production protocol decisions. Expected raw bytes,
clock cases and semantics come from the corpus and literal independent reader.
The checker joins local run, source, method and image identity, independent peer
wire, native PCM and process observations before applying scenario assertions.
Required events depend on actual scenario operations, not an arbitrary event
count. A complete trace with no required operation cannot pass a positive case.

| Mutation of retained synthetic evidence | Required independent rejection |
|---|---|
| Drop middle/last event, reorder, duplicate ordinal, truncate line, omit end/status | Count/ordinal/closed/status mismatch; incomplete |
| Change frame label, sequence/range or skip order | Literal wire and source identity/order disagree |
| Change ACK/resolved cursor/F or mark interrupted send sent | Actual produced frames, wire ACK/terminal and custody ledger disagree |
| Substitute run/source/method/stream/incarnation or reuse prior successful file | Outer frozen manifest or alias/correlation mismatch |
| Remove accepted PCM, replace with silence, swap chunks, truncate tail | Existing independent signal/content/order/native decode oracle rejects |
| Forge store-before-reserve or consumption-at-enqueue | Managed small-budget transition and independent handler observation disagree |
| Claim send return as receipt, or change wire without changing trace | Peer raw wire/order and API boundary comparison disagree |
| Queue overflow, writer/open/flush failure, file bound, close timeout | External status and missing clean closure reject even with valid JSON |
| Omit required rejection/clock/recovery event but keep contiguous rewritten ordinals | Scenario-specific literal expectation rejects; syntax alone cannot pass |
| Secret/URL/channel/exception/audio field, boolean-as-integer, nonfinite or extra key | Exact allowlist/type/privacy checker rejects before semantic assessment |

Keep ordinary direct-state tests; log assertions supplement them. Test default-off
using spies proving no writer/files/timers/hash/payload capture. Use controlled
writer scheduling, fake sink failures and virtual close budget locally. On/off
equivalence uses identical managed inputs and compares public results, wire,
labels, custody/capacity and errors, excluding trace metadata. Do not double the
entire test suite across debug modes.

### Observer design review

Before changing a scenario/reference or accepting an observer, check its full
input domain and rejecting examples as described in
[TESTING.md](../docs/TESTING.md#test-design-and-failure-diagnosis). Recalculate finite
capacity for media and control copies, heartbeat, metadata and shutdown/finalizer
bursts. Preserve literal independent expected limits when testing the real hook
module. Zero-change accounting events may be removed only with proof that no
ownership, capacity transition or required diagnostic fact disappears. Required
records, ordinal gaps and incomplete closure must never be filtered or relabeled
to admit a run. Changes to executable observation inputs require their affected
checks and new dependent runtime evidence; documentation updates do not.

## Native selection and server reference contract

Run the local Headless battery for native codec, process, interoperability and
bot outcomes. Collect trace closure and original wire and PCM from the
independent peer. A kill/watchdog case expects an incomplete trace.

Before relying on the live reference, the same headless job's independent peer
must establish only these needed behaviors, reusing its ordinary scenarios:
v5 negotiation/strict envelopes; explicit six-field snapshot and prompt matched
pong; request correlation and grant mapping; ACK versus terminal with exact F;
immutable replay/range refusal and fixed leases/tail; continuous ordered
listen/gaps/reset; resume eligibility/generation; private ECHO admission and
grant-time recipient eligibility. Reuse unchanged controlled server evidence by
identity for exact deadline arithmetic, but runtime wire facts require runtime
witnesses. No server-wide qualification prerequisite or server code refactor.
A demonstrated dependency error blocks its dependent headless claim and retains
a minimal reproduction; it cannot be relabeled a headless pass.

Use the fixed independent Python peer; two private sessions only for isolation.
No web/Android pairing, direction or network-profile matrix. Preserve existing
fault proxy and independent packet capture. Native PCM checks keep their
existing thresholds and negative controls. Actual client timing uses same-host
BOOTTIME or independently captured four-timestamp mapping with error bound;
never subtract arbitrary trace UTC timestamps across processes/hosts.
