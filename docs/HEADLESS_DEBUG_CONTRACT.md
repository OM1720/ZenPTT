# Headless v5 debug implementation contract

This contract covers the headless client, its tests and documentation.
[PROTOCOL_V5.md](PROTOCOL_V5.md) remains normative. Protocol policy, support HTTP
schema, release metadata and hosting contracts are preserved.

## Trace ownership

[DebugTrace](../headless/src/zenptt_headless/debug_trace.py) writes bounded
scalar JSONL records on a background thread. Each subsystem emits facts at
its decision point. The separate [test observer](../scripts/headless-test-hooks.py)
records and hashes synthetic PCM for independent checks. The HTTP support
collector has its own [format and privacy contract](SUPPORT.md#format-and-privacy-contract).

## Activation and ownership

Library entry points:

- `await client.set_debug_trace_enabled(enabled)` activates a new trace segment
  using its configured identity or disables/drains the current segment. Enabling
  without configured trace settings is a caller configuration error. Repeating
  the current setting is idempotent. Failed sink activation leaves protocol
  startup operational and reports failed trace status.
- `client.debug_trace_status()` returns a small immutable/copy snapshot: enabled,
  segment ID, last attempted/written ordinals, dropped count, rejected field
  count, sink-error count, file bytes, writer alive, closed, complete and safe
  failure code. This reads no file, flushes nothing and exposes no audio.
- `await client.close_debug_trace()` finalizes the current segment, bounded as
  below. It is idempotent. It never changes the client's protocol state.

Configured clients activate tracing at `start()` before reserving their first
transport. Default-off constructs no file/writer/timer/identity map and does no
trace payload processing. Guard hot-path calls before creating trace values.
`stop()` records client stop and retained custody but does not falsely declare
that pending application audio was consumed. The owning application drains or
explicitly disposes pending events, then calls `close_debug_trace()` in `finally`.
Document this direct-client lifecycle. `run_bot_session` stops the client but
leaves trace closure with its caller, who owns pending custody. `run_bot` and
standalone close their owned trace after their existing explicit-discard path.
Keep the existing shared five-second shutdown deadline; trace closure consumes
only its remaining allowance and cannot postpone the watchdog.

EchoSupervisor accepts `debug_trace: DebugTraceConfig | None = None`. It owns
one process sink and supplies it through an internal constructor argument to
children, as with the existing shared Diagnostics. Children emit stream_open /
stream_close but cannot close/disable their parent's sink. Supervisor closes
only after joining retiring sessions and their explicit disposal. Trace metadata
does not retain clients. At most the existing 16 child sessions remain active;
one additional supervisor stream is permitted. A shared-child toggle is rejected
as a configuration misuse rather than silently toggling siblings.

## Schema 1 and privacy

One exclusively created segment directory named by a new UUID below the explicit
directory; no overwrite, traversal or symlink escape. Local Linux permissions
0700 directory / 0600 file; Windows uses the existing directory ACL. One
`events.jsonl`; no rotation which silently loses the prefix. Original failed
segments remain available. A run may contain multiple segments after off/on.

Each record has exactly `schema` (1), `run_id`, `segment_id`, `ordinal` (starting
at 1), `stream` (positive transient number), `component`, `clock_domain`, `at_ms`,
`event`, and `values`. Values have only the event's allowlisted scalar fields.
No arbitrary dictionary/string/exception representation is accepted. Integers
are safe JSON integers, booleans are distinct, signed offset is allowed, and null
appears only for explicitly nullable protocol values. Strings are fixed enums,
32-digit transient aliases or SHA-256 values. A normal event has <=16 fields.
Use separate records for disjoint ranges, not arbitrarily long arrays. Each
record is <=2048 encoded UTF-8 bytes, including newline.

First event is `trace_start`, binding source/method hashes, package version,
mode=`debug`, configured limits and clock domain. Numeric policy is emitted by
`policy_applied`, all six fields, once per session snapshot/policy context.
Use the state owner's already sampled elapsed value; a trace call must not
perform an extra protocol-clock read which could move managed tests or cause
clock invalidation. Events outside a transition use the same injected clock.
Linux production domain is `boottime_ms`; Windows is `tickcount64_ms`; managed
tests are `controlled_ms`. Never label `time.monotonic()` as BOOTTIME.
An invalid clock event uses the last valid time with `clock_valid=false` and a
fixed cause, and cannot qualify a timing claim. Wall UTC is retained only in
the outer report/clock mapping; it is not used for a protocol decision.

Correlate by stream, logical `epoch`, transport callback token `transport`,
membership `generation`, monotone local `operation`, numeric `request_seq`,
`incarnation`, `burst`, index and half-open sequence range. Operation is separate
from request_seq because a busy retry allocates a new request within one send.
Incarnation/burst values are transient aliases: first 32 hex characters of
SHA-256 of UTF-8 `run_id + ':' + kind + ':' + canonical_uuid`, where kind is
`incarnation` or `burst`. Compute only on validated identity establishment,
cache only with the bounded active owner, and never hash audio. The independent
synthetic wire reader derives the same alias from its own observed UUID; verify
join one-to-one within the run and reject ambiguous joins. No raw member UUID,
channel text, server URL, assignment ID, resume token or ticket is recorded.

Malformed input records only direction, binary/control category, bounded length
and fixed `invalid_message`/`invalid_media` reason; never arbitrary type text,
raw content, payload prefix, parser exception or digest of user audio. Validated
controls emit only explicitly listed scalars, not a sanitized copy of all fields.
No microphone/encoded/decoded bytes go into production debug output. Synthetic
PCM and raw synthetic wire remain separate ignored test witnesses.

## Bounded recording and completeness

Constants, not new user tuning options:

| Bound | Value and consequence |
|---|---|
| Queue | 2048 immutable event slots, conservatively charged 2048 bytes each; <=4 MiB accounted payload plus bounded Python metadata |
| Fields | <=16 scalar values; strings <=64 ASCII characters except fixed package version <=40; no collections/buffers/objects |
| File | 64 MiB per segment, includes start/end; stop accepting before exceeding it, mark incomplete |
| Active streams | 17 (one supervisor + 16 children); stream numbers never wrap/reuse within a segment |
| Optional ownership aliases | <=4096 live aliases, weak references only; exhaustion marks incomplete, never refuses client custody |
| Drain | <=500 ms and <=remaining application shutdown budget; timeout marks incomplete, never extends five-second watchdog |
| Writer flush | after at most 256 records or 100 ms while pending; one writer thread per process sink; no periodic work while off |

Producer capture is nonawaiting and has no disk/network operation. Use immutable
primitive tuples and a bounded queue; the media path cannot wait for a writer
lock. A contended nonblocking publication attempt counts as a dropped event.
Serialize/write only in the writer. The observer must not hold an audio/event/
client reference. If tracing an ownership finalizer, copy scalar identity while
the owner lives and fence the callback by trace segment. Do not retain PCM merely
to log its eventual release. Existing budget lock protects budget changes; tracing
must not call a handler under it. No unbounded pending Futures or executor tasks.

Allocate ordinals for attempted accepted-schema events, including dropped events;
never reuse a dropped ordinal. Record invalid field attempts in separate status
counters. Loss of a final event is detectable even if no subsequent ordinal
appears: outside the trace, retain final status and process-exit observation.
Counters must not silently wrap. Disable emission on counter exhaustion.

On close, stop producers for that segment, drain within the shared remaining
budget and write final `trace_end` with attempted/written/drop/reject/error totals,
last data ordinal, stream-open balance and close cause. The end ordinal is the
next ordinal after attempted data, and its own write is included consistently
in final status. Compare the exact line count and contiguous ordinal sequence
with the independent status, not a producer's `complete` boolean alone.

On queue overflow, serialization/write/open/flush failure, field rejection,
file limit, close timeout or process death: client behavior continues, the
dependent trace claim is incomplete. Do not block media to conceal loss. A writer
blocked in OS I/O is a daemon and cannot delay process exit; do not launch another
writer or re-enable while it remains alive. Freeze the failed generation and
require explicit closure/process recovery before a new sink. Do not delete a
file still owned by that worker. Normal close must join its writer.

Out-of-band detection is mandatory: status captured through public API by the
test harness, process exit/owned-resource observation, and one safe warning
`headless_trace_failed code=<enum>` through isolated logging. A missing status or
end marker is incomplete even if the file is parseable. A failed warning handler
cannot mask the primary product error or make the application fail. This is not
a second protocol success signal. Off/on starts a new segment and does not
erase the failed segment/status needed by the harness.

For standalone/Echo/QRZ test processes, the owning entry point emits one bounded
`headless_trace_status` JSON line to its separately collected process stdout
after close (or a bounded failed-close status). Emission is enabled only with
the configured trace. The harness compares it to `debug_trace_status()` where
in-process access exists and to actual process exit/trace bytes externally.
Do not depend on writing a second status file through the same failed sink.
This status line is not a verdict and cannot substitute for independent witnesses.

## Exact event families and owner seams

`values` common optional fields are epoch, transport, generation, operation,
request_seq, incarnation, burst and burst_index. Omit irrelevant fields; do not
fill absent protocol totals with zero. Event-specific fields below complete the
allowlist. Enumerated `cause`/`action` values must be the listed actions or the
normative protocol enum / fixed existing local cause at the named owner, mapped
to `other_local_error` for arbitrary application text. H2 defines a literal
allowlist from these owners; no dynamic registration is permitted.

| Event | Actions / additional facts | Actual owner |
|---|---|---|
| trace_start, trace_end | Binding/completeness fields above; limits may be separate fixed `trace_limits` record to fit 16 fields | debug_trace lifecycle |
| stream_open, stream_close | role=`client`/`supervisor`, cause, pending_events, retained_frames | client start; bot disposal; supervisor child join/retire |
| policy_applied | H/N/L0/L/B/R using their six wire names | client._accept_snapshot |
| validation | direction, category, message_type (catalog only), size_bytes, accepted, cause; no mutation on reject | parse_control/decode_media call boundaries; assembler contextual validation |
| session | action=`attempt_reserved`/`attached`/`join_sent`/`resume_sent`/`snapshot_applied`/`resume_rejected`/`lost`/`detached`/`stale_callback`, cause, resuming, eligible_from_index, next_burst_index, revision | client reservation, handshake, snapshot, fencing, loss |
| heartbeat | action=`ping`/`pong`/`timeout`/`ignored`, ping_id, c1, deadline_ms, cause | heartbeat and client scheduler/write boundary |
| clock_sample | action=`accepted`/`rejected`/`frozen`/`invalidated`, ping_id, c1,s2,s3,c4,offset_ms,error_ms, cause | HeartbeatState.pong/ClockSample.mapping and grant/clock invalidation |
| floor | action=`request`/`cancel`/`grant`/`denial`/`release`/`producer_stop`, grant_ms, lease_ms, burst_deadline_ms, released_at_ms, drain_until_ms, cause | client._request_floor/_accept_grant/_stop_producer/control branches |
| producer | action=`ready`/`enqueued`/`closed`, sequence, ready_ms, source_timestamp_ms, payload_bytes, produced_frames, requested_frames, final_next_sequence (nullable), interrupted, cause | _produce_audio and OutgoingBuffer.append/freeze |
| group | action=`selected`/`waiting`, first_sequence,next_sequence,count,bytes,send_after_ms (nullable), cause=`full`/`wait_elapsed`/`byte_limit`/`producer_stop`/`replay`/`waiting` | OutgoingBuffer.batch_at and _upload_retained, using actual selection facts |
| send | action=`call`/`return`/`throw`/`suppressed`, call_id, category, message_type, first_sequence,next_sequence,bytes,cause | client._write after lock/revalidation, immediately around socket.send |
| recovery | action=`expired`/`refused`/`retry`/`skip`/`ack`/`transport_replay`, first_sequence,next_sequence,ack_next,pending_skip,produced_frames,final_next_sequence (nullable),cause | OutgoingBuffer and client ACK/rejection/upload paths |
| terminal | action=`received`/`ignored`/`local_result`, state,result,final_next_sequence (nullable),resolved_next_sequence,produced_frames,requested_frames,interrupted,status,cause | client control/_finish_outgoing/_result; no promoted ACK success |
| listen | action=`register`/`reset`/`advance`/`excluded`, next_sequence, resolved_next_sequence, cause | snapshot/register/reset and accepted cursor paths |
| custody | action=`reserve`/`refused`/`stored`/`replay`/`gap`/`transfer`/`retained`/`consumed`/`lost`, first_sequence,next_sequence,resolved_next_sequence,final_next_sequence (nullable),pcm_bytes,incomplete,closes_burst,cause | assembler before/after reservation/store; client queue/receive/consume/loss; bot retention |
| decode | action=`start`/`complete`/`loss`/`closed`, sequence,pcm_bytes,cause | assembler's actual decoder call/close; no claim from source ACK |
| budget | action=`reserve`/`refused`/`admit`/`release`, bytes,used_bytes,limit_bytes,owner_alias,shared,cause | PcmBudget under existing accounting, publish after lock |
| application | action=`queued`/`handler_enter`/`handler_return`/`response_queued`/`response_send`/`outcome`/`retained`, source_burst alias, response_operation, first_sequence,next_sequence,pcm_bytes,status,cause | _BotRunner collection/handler/send/outcome; complete_input_handler caller |
| supervisor | action=`assignment_started`/`revoked`/`retiring`/`joined`/`failed`/`stopping`, child_stream,active,retiring,cause | EchoSupervisor; no assignment credential/identifier |
| shutdown | action=`requested`/`cancelled`/`client_stopped`/`pending_transferred`/`discarded`/`complete`, pending_events,retained_frames,cause | client, bot, standalone and supervisor ownership boundaries |

Split dense facts into adjacent correlated records if common+specific fields
would exceed 16. Record source labels one scalar frame at a time; range events
must not pretend every frame has the same label. Capture group reason where
chosen, not by re-running the decision algorithm in the logger. Send return
means API return, never TCP handoff or peer receipt. Receiver cursor may advance
on explicit gaps but never on merely received/validated bytes before custody.

<a id="independent-assertions-and-semantic-negative-controls"></a>
<a id="observer-design-review"></a>
<a id="native-selection-and-server-reference-contract"></a>

## Verification

See the [Headless test index](../tests/README.md#headless) for requirement assignments, independent assertions, native selection and observer qualification.

See [independent observations and controls](../tests/HEADLESS_DEBUG_CONTRACT.md#independent-assertions-and-semantic-negative-controls) and the [coverage map](../tests/HEADLESS_DEBUG_COVERAGE.json) for the witnesses required by each check.
