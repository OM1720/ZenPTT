# ZenPTT support and diagnostics

Status: current

Authority: diagnostic contents, privacy, client collection, server storage and
support retrieval. Code anchors: the three `DiagnosticSession`/`Diagnostics`
implementations, `server/app/diagnostics.py`, and `scripts/collect-logs.sh`.

## Enable collection

On the installed server, run the following commands from `/opt/zenptt/runtime`.
Use an account with Docker access. Run `on` before reproducing the problem and
`off` when collection is complete.

~~~sh
docker compose --env-file server.env exec -T zenptt-server python -m app.diagnostic_policy on
docker compose --env-file server.env exec -T zenptt-server python -m app.diagnostic_policy status
docker compose --env-file server.env exec -T zenptt-server python -m app.diagnostic_policy off
~~~

The default is off. The operator's setting persists in the diagnostics volume.
Android and browser Settings show the collector's actual state as **Log
collection on** or **Log collection off**. Both clients read the selected server
over HTTP with the same scheme and origin as their existing diagnostic uploads.
They check at startup, on connection recovery and every 20 seconds, with a
five-second request timeout. A reachable server's change takes effect within 30
seconds in an active client. The browser also checks when a suspended page resumes.

An enabled collector can continue through a brief outage. Permission expires
90 seconds after the last valid enabled response. Applying off or reaching the
deadline cancels uploads and discards the queue immediately. A browser reload
starts with an empty queue and reads the policy again. Changing the Android
server clears pending data before reading the new server's policy.

Browser support reports include selected connection, clock, PTT and audio
events through the same upload queue. Successful heartbeat exchanges leave
the queue empty once earlier events are acknowledged. On transport recovery or
terminal close, the report includes the last valid pong's elapsed timestamp and
round-trip time when available for that connection. Reproduce the issue in the
same tab and leave collection enabled while events upload. See
[WEB_CLIENT.md](WEB_CLIENT.md#detailed-local-trace) for browser automation evidence.

The Android acceptance observer can enable a bounded, private detailed local
trace in debug builds.
Collection requires the closed JSONL and matching closure marker. Contents,
storage limits and the read-only ADB collection route belong to
[ANDROID_CLIENT.md](ANDROID_CLIENT.md#detailed-local-trace).

Headless uses `ClientConfig(diagnostics_enabled=False)` by default and supports
`set_diagnostics_enabled(bool)`. The QRZ example and echo supervisor read
`ZENPTT_DIAGNOSTICS_ENABLED=false`; the supervisor owns one collector/uploader
for the whole process, with transient numeric stream labels for its children.

When off, these diagnostic collectors retain no events and send nothing.
Functional link/quality counters, protocol recovery/audio buffers, headset
learning state, fatal system errors and server/proxy process logs have their own
operational purposes and are independent of the debug queue.

## Common client contract

Each enabled session uses fresh random UUIDs and RAM only. The retained UTF-8
payload budget is **4 MiB for a browser client** and **256 KiB per Android client
or headless process**, including the immutable packet being uploaded. A canceled
request keeps its reservation until completion, even
after off/on; its old-session data is excluded from snapshots and the pending dot.
Bounded bookkeeping is additional; this is not an exact heap-size
claim. Evictions count toward `droppedEvents`. Clients evict the oldest ordinary
event first, then the oldest priority event when only priority events remain.
No duration limit applies: at high event rates old events disappear sooner.
Successful upload removes acknowledged events. Process death loses the queue.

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

Deploy the server before new clients. V2 returns the existing response shape
`{"report_id":"<batch UUID>"}`. An identical persisted batch is idempotent, even
after restart; different content with the same ID returns 409. Legacy v1 retains
its date/code receipt. A batch can be accepted again after its previous file was
evicted. This is bounded support storage, not an archive or backup guarantee.

The sole retention setting is `DIAGNOSTICS_MAX_STORAGE_BYTES`, default **1 GiB**.
There is **no age or report-count limit**. The server evicts oldest files by
server receipt time before writing, and enforces a lower quota at startup.
Both v1 and v2 files and the in-progress atomic write count toward the quota.
Interrupted temporary files are removed at startup. ACK follows a flushed,
atomically renamed JSON file. Deduplication, eviction and writes share a lock
on a worker thread; canceling HTTP retains the save slot until that worker ends.

Update old intake limits too if configured: defaults are
**512 requests/minute globally**, **256/minute per IP**, **two saves concurrently**.
Eight clients may share an IP. Both Caddy and FastAPI retain the **128 KiB**
legacy body ceiling; FastAPI applies the stricter **16 KiB** v2 limit.
See [CONFIGURATION.md](CONFIGURATION.md) for configuration constraints.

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

## Fetch a public support bundle

From the Windows development computer:

```console
.\scripts\fetch-logs.ps1
```

By default the script:

1. reads `ZENPTT_DOMAIN` from `private/secrets/server.env`;
2. connects to `root@<domain>` using normal OpenSSH configuration;
3. runs `/opt/zenptt/runtime/collect-logs.sh` through `sudo`;
4. downloads and validates the archive;
5. extracts it under `support/inbox/<UTC-timestamp>`.

Override the SSH target or installation path when needed:

```console
.\scripts\fetch-logs.ps1 -SshTarget admin@example.your-domain.net -RemoteDirectory /srv/zenptt
```

A non-root account needs passwordless `sudo` for the collector. Windows must
provide `ssh`, `scp`, and `tar`. Credentials are resolved by OpenSSH and are
never read from repository files.

## Bundle contents

The downloaded directory contains:

- `summary.txt` with collection time, installed version, and container state;
- `server.log` with retained application output from at most the last seven days;
- `caddy.log` with retained proxy/access output from at most the last seven days;
- `echo-supervisor.log` with retained supervisor process output from the same window;
- `diagnostics/` with currently retained v1/v2 JSON reports;
- `diagnostics-before.txt`, `diagnostics-after.txt`, and `diagnostics-copied.txt` inventories.

`summary.txt` explicitly marks diagnostics incomplete if files change during
copying (including quota eviction), the server is unavailable, or copying or
inventory creation fails. Collected logs are still included in the archive.
Only acknowledged atomic JSON files belong to diagnostics; interrupted temporary
writes are excluded. A complete collection covers files visible during copying,
not reports already evicted before collection.

The bundle excludes:

- `server.env` and other configuration secrets;
- APK files and signing material;
- Caddy certificates and private keys;
- SSH configuration and credentials.

The remote collector atomically replaces one server-side
`zenptt-support-latest.tar.gz`; it does not accumulate archives. Docker uses
rotated local logs, so older output may already be unavailable.

## Manual public collection

On the server:

```console
cd /opt/zenptt
sudo bash runtime/collect-logs.sh
```

Copy `/opt/zenptt/support/zenptt-support-latest.tar.gz` to the support
computer and extract it in a private working directory.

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
