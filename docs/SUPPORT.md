# ZenPTT support and diagnostics

Status: current

Authority: diagnostic contents, privacy, client collection, server storage and
support retrieval. Code anchors: the three `DiagnosticSession`/`Diagnostics`
implementations, `server/app/diagnostics.py`, and `scripts/collect-logs.sh`.

## Enable collection

On the installed Ubuntu host, run the operator commands from the runtime
directory. One operator command opens or closes collection for the selected server.

~~~sh
sudo bash collect-logs.sh on
sudo bash collect-logs.sh status
sudo bash collect-logs.sh off
~~~

Collection is off by default. The operator state and a fresh collection UUID
persist in the volume. Repeating a command preserves the current period.
The server gates the save and the operator transition under the same lock.
After the cutoff it rejects client uploads from the closed period. The host
collector can still import service records timestamped before that cutoff.

On the first `on`, the script enables a systemd timer on the host. The timer
polls Docker logs about every 15 seconds and imports bounded segments from
`zenptt-server`, `caddy`, and `echo-supervisor` via Docker exec and the
server container's local socket. The checkpoint for each source is stored
centrally. A missing Docker cursor or changed container is recorded as a possible
gap. The source containers use Docker `local` logging with two 1 MiB files each.
This provides approximately 6 MiB of staging outside the shared history.

Android and Web poll the policy at startup and every 20 seconds, with a
five-second request timeout. A reachable server's change typically takes effect
within 30 seconds in an active client. The browser also checks when a suspended
page resumes. An unreachable server's permission expires after 90 seconds.
No participant action is needed.

Headless diagnostics remain locally opt-in through `ClientConfig` and
`ZENPTT_DIAGNOSTICS_ENABLED`. The server accepts uploads only during an open
period. Functional quality counters and local debug traces have their own
operational purposes.

## Common client contract

Each collection uses a random UUID, and each client session has a random
diagnostic UUID. The existing UTF-8 payload budgets are **4 MiB for Web** and
**256 KiB for Android or headless**, including the packet being uploaded.
Clients evict the oldest ordinary event first, then the oldest priority event.
Evictions count toward `droppedEvents`.

For period-bound policy, Android checkpoints its queue to an atomic private
file excluded from backup. Web checkpoints to IndexedDB and uses Web Locks to
avoid claiming a queue held by another tab. An immutable packet is checkpointed
before sending, then retried with that batch ID until acknowledged. A restarted
client verifies the same open period before resuming the checkpoint. Explicit
off or a new period discards old pending data. A lease lapse pauses collection
and keeps the checkpoint pending verification. Abrupt termination can lose
events that have yet to reach the checkpoint. Storage failure leaves live
collection available and records incomplete evidence.

All clients POST schema v2 to the existing `/diagnostics` route. Each JSON body is
at most **16 KiB**, with 1-256 events, and there is at most one request in flight.
The same batch ID/content is retried until acknowledged or collection is disabled.
Each client selects connection failures, clock invalidations and session
attempts/outcomes first when forming a new batch. Events within each batch
are ordered by `seq`. Older ordinary records may arrive in a later batch.
After **three seconds without voice work**, the queue drains sequentially without
a once-per-minute delay. PTT waiting for grant, capture/transmit, receive/playback,
queued bot responses and audio recovery take priority. An idle WebSocket
outage permits upload if HTTPS is reachable. The browser coalesces newly queued
trace events for up to three seconds when the queue has caught up. New voice work cancels
HTTP without awaiting it or sharing media queues/locks. Cancellation cannot
recall bytes already transmitted; this is a best-effort application priority,
not network bandwidth reservation.

HTTP has a ten-second total timeout. Network/5xx failures use exponential 1-60
second backoff plus jitter. 429 honors `Retry-After`. Permanent 4xx or an invalid
receipt suspend upload until collection is cycled off and on. Pending data stays
bounded. An old completion cannot acknowledge a
new session after off/on or a server change.

## Format and privacy contract

[Server validation](../server/app/diagnostics.py) defines the event and value allowlists.
Local `BotOutcome` and `receiveFailure` values may be uploaded only through fields
in that schema. Schema v2 uses fresh v4 UUIDs and 1–256 events per batch.
See [diagnostic checks](../tests/README.md#diagnostics) for independent queue, audio and snapshot verification.

The shared fixtures are `web/fixtures/diagnostics-v2.json` and
`web/fixtures/diagnostics-v2-recovery.json`. A batch contains
`schemaVersion`, `sessionId`, `batchId`, `platform` (android/web/headless),
`appVersion`, the session UTC origin `createdAtMs`, cumulative `droppedEvents`,
and `events`. Events have increasing `seq`, monotonic `offsetMs` and an `event`
name. Gaps in sequence numbers indicate loss/eviction. The UTC
origin is for approximate correlation, not cross-device latency measurement.

Common events cover session start, user action/result, state transitions,
transmission/playback start/end, recovery, displayed errors, device changes and
permissions. Metrics include RTT/grant time, loss, queue/frame counts and burst
summaries. Android adds headset/audio-route and power transitions. Browser
uploads include blocked playback/microphone outcomes, voice summaries and
trace records for session changes and exceptions. The browser filters routine
per-frame audio and buffer operations, successful heartbeat samples, audio
acknowledgments and channel-state messages before assigning upload sequence
numbers. Android and headless emit compact connection events at their transport
and heartbeat boundaries. Their routine exchanges and per-frame operations are
available in local test traces. Headless reports received audio at delivery to
its consumer and records bot handler failures separately.
Repeated identical ordinary errors are coalesced for one
second and counted as dropped. The server checks allowlisted values and rejects
unknown fields, arbitrary text, invalid types and unordered events.

Group batches by `sessionId` and sort by event `seq`. For headless supervisor
reports, use the transient numeric `stream` to distinguish its child clients.
For `ux` events, group `attempt` within the same `sessionId`. `action` names
the interaction and `state` names the observation. `source`, `reason`, and
`result` are allowlisted categories. Use `new_attempt` as the denominator,
separate automatic connection attempts, and distinguish a confirmed completion
from an interrupted or missing outcome. Compare durations within the same
client's monotonic clock. Count only `action=route_change`
for the UX metric. Use `status` and archive `summary.txt`
to distinguish server eviction or collector gaps from client-side sequence gaps.
Entries with `event: "web_trace"` wrap a record in `trace` with its own event
name, ordinal and browser elapsed-time sample `at`. The outer `offsetMs`
records when the browser queued the event. `rejected` counts trace validation
and source failures cumulatively. A backward elapsed clock holds the outer
`offsetMs` at its last value until the clock catches up. Use this counter, sequence gaps and
`droppedEvents` to identify incomplete evidence. Some gaps can be filled by later
batches. The last acknowledged batch may be the end of the available record.

For `clock` invalidation, the trace gives the failure `kind` and the active
`limit` in milliseconds. The `offset` is the signed wall/elapsed delta for
`clock_diverged` or the width of the second sample for `clock_unstable`.
For `pong_timeout`, match the client's `operation` and `pingSent` against
`ping_id` and `ping_client_ms` in the server's disconnect log for the same
time window. The server records `ping_received_ms` and `pong_send_ms` on
its own elapsed clock. `pong_send_completed` confirms that the server's
WebSocket write returned. The client's `waitMs` measures elapsed wait and
`late_pong` identifies a matching reply handled after its deadline.
A timely matched pong with unusable timing data produces `clock/refuse`.
Incoming frame losses belong to playback observations. A terminal WebSocket
close records its numeric code, and `not_joined` records the failed transport's
generation before reconnection.
On a transport retry, `timestamp` and `rtt` describe the last successful
pong when available. Match a `send` with `kind: "resume"` to a `transport`
record with the same generation and either `action: "complete"` or
`kind: "resume_rejected"`. A subsequent completed `join` or `join_echo`
marks a new logical session.

Android and headless send `transport`, `send` and `clock` as top-level event
names with the same connection fields in `values`. A completed
`join_echo_bot` marks a newly assigned ECHO bot. After a definitive resume
rejection the supervisor reports the failed assignment and accepts a fresh ticket.
Roll out the server validator before shipping clients that emit these events.

Android capture-route rejections use `error` with reason `microphone`, result
`rejected`, and the failed stage. `requesting` means communication-route setup,
`preparing` means the expected input was absent, and `disconnect` means the
selected device disappeared during capture. At `ready` (after recorder warm-up)
or `transmitting` (during a read), the recorder failed the capture-route check.
A `device_changed` event with the same stage and result `requesting` records the
expected route family. The rejection records the actual family and whether
Android reported an input. Build 26018 required exact input IDs for the phone
route. From build 26019, any built-in microphone port satisfies that route.
Bluetooth capture still checks the expected input type and ID. An available
`unknown` input is outside the listed route families.

From Android build 26020, a playback `device_changed` event with `count` and
`durationMs` records an increase in the native AudioTrack underrun counter.
`durationMs` is the time since the previous write and `queueFrames` is the
application queue depth at observation. `frames` counts 20 ms of submitted
PCM per unit. Up to ten increases are reported per track. The closing event
with `state=ending` gives the final native count, including any increase
during drain. An unavailable native counter is omitted.

V2 excludes audio and packet payloads, channel codes, server URLs, credentials,
resume tokens, persistent device identifiers, microphone/device names, Bluetooth
addresses and arbitrary exception messages. Legacy v1 Android reports remain
accepted and may include broader operational/device information. Caddy access
logs can contain client IP addresses. Treat all bundles as private material.
Do not attach complete bundles, secrets or audio to public issues; use the
bug-report form
for reviewed redacted observations. Security reports follow [SECURITY.md](../SECURITY.md).

## Server retention and limits

Deploy the server before updated clients. Android and Web v2 uploads carry the
`collectionId` returned by `/diagnostics/policy`. A stale or closed period
returns 403. Legacy v1 and opted-in headless v2 use the open period at HTTP
admission, which must still be open when the save runs. A matching v2 retry
returns its existing `report_id` while the file remains retained. A conflicting
payload using the same batch ID returns 409. Successful uploads are acknowledged
only after the report is flushed and renamed.

The one retention setting is `DIAGNOSTICS_MAX_STORAGE_BYTES`, default **1 GiB**.
The server counts allocated report and service segment blocks on the Linux
volume. It removes the oldest complete file by central receipt time when it
needs space. Reports and service segments up to 256 KiB share this ordering
across collection periods. Temporary report writes reserve space against the
same limit. The bounded Docker source buffer and filesystem metadata sit
outside the history budget. `status` reports quota, usage, oldest and newest
receipt times, evicted bytes, and source gap counts.

The existing HTTP body, rate and concurrency limits apply. See
[CONFIGURATION.md](CONFIGURATION.md) for their values.

## Local diagnostic snapshots

Read the same RAM queue before teardown; snapshots never enable collection,
clear data, acknowledge a packet or create a second upload channel. An already
acknowledged packet is no longer available locally. Save build and job identity
alongside the snapshot and explicitly record unavailable/crashed processes.

- Browser: `window.zenpttDiagnostics.snapshot()` is a read-only automation API.
  Capture it before context teardown and record the candidate build identity.
- Headless: `client.diagnostic_snapshot()` (or supervisor `diagnostics.snapshot()`).
  The runner serializes it with its job/build identity before `stop()`.
- Android: use `scripts/save-android-diagnostics.py --serial <adb-serial>
  --job <job-id> --build <build-id> --output <ignored-output.json>` before teardown.
  The helper preserves the running service, checks that the application PID remains unchanged, and validates
  job/build identity before saving the result. Job/build IDs use letters, digits,
  dots, underscores and hyphens, at most 80 characters. Ordinary instrumentation
  restarts the target and destroys its RAM queue; do not use it for this export.
  The adapter binds only an existing service and never enables collection.
  `available=false` means there was no running process/service; binding timeout
  or a changed process fails the export. An existing output is never overwritten.

## Headless local structured traces

Headless protocol traces are separate from the support HTTP/RAM queue above.
They are opt-in through `ClientConfig.debug_trace` or the bundled entry points'
`ZENPTT_DEBUG_TRACE_DIRECTORY`; see [CONFIGURATION](CONFIGURATION.md#headless-local-structured-trace).
They are not automatically included in a `/diagnostics` upload or support bundle.
Retain the owned segment's `events.jsonl`, separately captured
`headless_trace_status` (or explicitly captured `debug_trace_status()` for direct
library use), exact source/method/run identity and original process
exit. Preserve failed originals before another reproduction.

First check complete start/end/status, contiguous ordinals, identity and clock
domain. A missing end/status, drop, rejection, overflow or writer error makes
the dependent claim incomplete. Re-enabling the trace does not repair the old
segment. Use session/transport/operation aliases and sequence ranges to join
decisions to independent wire and synthetic PCM observations. Send completion,
ACK, decoded custody and application consumption are different facts. Do not
compare process timestamps without a qualified clock mapping/error bound.
No raw user PCM, tokens, channel text, secret URLs or exception text belongs in
this production trace; synthetic test audio is a separate ignored artifact.

If WSS upgrades then immediately closes with `v5 upgrade requires TLS` despite
verified TLS, inspect the guard/Caddy response-recorder boundary. The retained
Caddy 2.11.4 access-log wrapper is a known incompatible reference configuration;
[Diagnostics verification](../tests/README.md#diagnostics) describes the isolated derived fixture.
Keep that dependency failure distinct from a headless protocol verdict and
retain TLS/guard validation while diagnosing it.

## Inspect a local report

For a validated v2 batch UUID or legacy report code:

```console
docker compose --env-file server.local.env exec zenptt-server cat /data/diagnostics/<batch-id-or-legacy-code>.json
```

List retained reports without copying the complete volume:

```console
docker compose --env-file server.local.env exec zenptt-server sh -c "ls -1 /data/diagnostics"
```

Do not expose the diagnostics directory through Caddy or another file server.

## Local logs

Application server:

```console
docker compose --env-file server.local.env logs --since 10m zenptt-server
```

Caddy access/proxy logs:

```console
docker compose --env-file server.local.env logs --since 10m caddy
```

Android process:

```console
$zenPttPid = adb shell pidof app.zenptt
adb logcat --pid=$zenPttPid
```

Use bounded `--since` output for support. `docker compose logs -f` is suitable
for interactive operation but not for attaching a finite diagnostic snapshot.

## Export retained diagnostics

From Windows, run `.\scripts\fetch-logs.ps1`. The script streams the gzip
archive over SSH and extracts it in `support/inbox/<UTC-timestamp>`. The remote
user needs root or passwordless sudo. Set `-SshTarget` and `-RemoteDirectory`
for a non-default host or install path.

On the server, export to a destination with sufficient space, or stream stdout
to the support computer.

~~~sh
sudo bash /opt/zenptt/runtime/collect-logs.sh export >zenptt-diagnostics.tar.gz
~~~

The bundle contains `summary.txt` with collection state and retention bounds,
`diagnostics/` with retained JSON reports, and `services/` with the retained
timestamped segments. Caddy access records keep bounded path categories and
response information. The archive marks an incomplete snapshot if files changed
during export or the collector detected a source gap. Export after `off` for
a stable inventory. The exporter streams its result without keeping an archive
on the server.

### Generate a UX report

Use the collection UUID from operator status and the archive or extracted
directory from the standard export. This offline reader uses Python's standard
library. Add `--json` for machine-readable output.

~~~sh
python scripts/ux-report.py zenptt-diagnostics.tar.gz --collection COLLECTION_UUID
~~~

The report groups Android and Web by build, orders each session by sequence,
and counts outcomes by action and input source. An observed start with no
terminal event is unknown. A terminal event without a start is partial and
stays outside the denominator. The successful-attempt median spans start to
terminal outcome, including speech duration for PTT. A next start after an
observed failure is a behavioral signal and has no explicit retry identity.

On Web, a fresh tab reads policy and acquires its diagnostic journal
asynchronously. The initial connection state in the session snapshot can
already be connecting or connected. Count this as left-censored observation.
The first observed attempt may occur later in that session. An unsuccessful
visit that never obtained collection permission is outside the export.

In build 26054 Web `playback/blocked` means the render queue became empty
while a phrase was still open. This also happens after its final audio frame
when the end marker arrives later. The report names this signal
`playback/queue_empty` and shows which playback observation followed it.
A subsequent ready transition alone does not establish how many silent
samples were inserted mid-phrase. Permission failures and the Retry audio
notice are reported separately. An audio-output notice is a displayed
recovery action and may accompany a microphone preparation failure.
An end-only playback cursor can also complete after an early PTT release.
Interpret playback completion counts as application signals. Positive audio
frame counts from an independent receiver confirm delivery of media.

## Initial triage order

1. Enable collection, note build/platform and reproduce one bounded case.
2. Identify connection, PTT, input device, route, capture, playback or recovery.
3. Save pending local snapshots before teardown and collect server JSON/bundle.
4. Check `droppedEvents`, sequence gaps and collection completeness before drawing
   conclusions from missing events. Correlate session/batch IDs and UTC windows.
5. Compare with [MANUAL_TESTING.md](../tests/MANUAL_TESTING.md) and the protocol invariants.

Use an independent observer in one clock domain to measure audio delay. Client
UTC clocks and debug-event offsets alone do not establish network or audio
latency. Do not add audio recording or unbounded logs to a support case.

## V5 media observations

Source enqueue age, server admission/dispatch, receiver custody and actual
consumption are distinct observations. ACK/complete receipts and device/worklet
enqueue do not certify hearing. Nullable source totals remain unknown; local
intake refusal, custody loss and interrupted/unconfirmed output remain explicit.
Application BotOutcome/receiveFailure records do not expand the diagnostic upload
allowlist. Keep tokens, audio, arbitrary exceptions and permanent identities out
of uploads. Diagnostic UUID v4 and schema v1/v2 references are unrelated to media v5.


### Diagnosing incomplete headless evidence

Read `headless_trace_status` and native `closed.json`/observer status together with
original files. A gap, dropped/rejected event, writer failure, missing close or
mismatched run/source/method invalidates the dependent result. Preserve the first
failure; re-enabling a new segment does not repair the earlier one. No-op zero-byte
budget releases are omitted because accounting does not change; actual releases
and capacity decisions remain recorded.

For native test capture, safe causes distinguish `metadata`, `record_capacity`,
`queue_capacity`, `contention`, `writer_start`, `writer_io` and close failure.
Inspect the owning input/receipt and bounded queue, not only the application exit.
For a profiled QRZ bot, verify the explicit bot stop and separately collected
`headless_trace_status` before server teardown/cleanup. A raw successful test with
failed independent admission is incomplete evidence. See
[Headless verification](../tests/README.md#headless) for reports and
[the debug contract](HEADLESS_DEBUG_CONTRACT.md) for observation decisions and
the local verification procedure.
