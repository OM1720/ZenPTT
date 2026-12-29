# Server runtime and HTTP endpoints

This guide covers the FastAPI routes, session state, and ordered WebSocket output.
[Protocol v5](PROTOCOL_V5.md) defines the media contract.

## Owners and transaction boundary

`protocol.py` owns duplicate-key-aware raw JSON validation, canonical identifiers,
safe integers, the immutable six-field `AudioPolicy`, `AudioFrame`, and the v5
binary envelope. Integral decimal JSON spellings are converted exactly; fractional
or nonfinite numbers are rejected before conversion. Binary timestamp entries
have ten bytes of overhead. Direct oversized input is invalid_message; the
Uvicorn launcher still enforces the 4096-byte transport limit with 1009.

`Settings.audio_policy` constructs the policy once for `SessionManager` and its
`ChannelRegistry` using the [server profile](CONFIGURATION.md#server-feature-settings).
`main.create_app` constructs the manager. `python -m app.run` starts one Uvicorn worker.

`ChannelRegistry.lock` serializes deadlines, membership authority, floor admission,
request outcomes and source receipt. Private helpers do not await. Media admission
validates structure, ownership, extent, identity and timestamp ordering, classifies
all new positions at one handling time, reserves capacity, then commits. Resource
refusal changes no burst admission facts. Elapsed deadlines and valid authoritative
activity remain independent of that refusal.

See [ChannelRegistry](../server/app/domain.py) for floor requests, admission,
skip, end, cancel, resume, and deadline processing. The session manager sends
ACKs and owner-state changes after the registry transaction.

Member `last_valid_inbound_ms` owns R. Transport loss clears the transport without
moving that anchor. Each transport stores its own generation, so an old close or
intentional-disconnect callback cannot remove a resumed member. Presence uses the
same logical members. Snapshot records the initialized channel state and suppresses
an unchanged follow-up. Request high-water survives eviction; lookup precedes
sample validation and cannot regrant. Denials reserve an outcome slot before the
number is committed. No retained promise is evicted to make room for another.

The last two pong records belong to the current transport; an active burst also
retains its frozen sample/mapping. Writer `send_control` stamps S3 immediately
before the WebSocket control send, replacing the corresponding record. Queuing a
pong reserves the maximum decimal width for S3. That application send boundary
is not a claim of TCP dispatch or receiver custody.

## Time and retained facts

Production elapsed time uses Linux CLOCK_BOOTTIME (Windows GetTickCount64 for
supported local construction). `now_ms` and `sleep_until_ms` are injected for
deterministic checks. A maintenance wake selects the next boundary+1 with a
bounded poll for independent ECHO coordination. Every domain operation rechecks
elapsed deadlines. At ties membership precedes B, then lease; elapsed events are
processed chronologically. Delayed handling preserves logical T/D and uses the
actual seal handling time for E.

`TalkBurst` keeps announced A, resolved P and nullable declared F separately.
`frames` contains only live payload with source and server-receive timestamps.
Payload expiry uses these live frames. At a shared expiry time the server
releases their storage and settles any newly exposed gap through the highest
expired sequence once. This bounds the work done under the registry lock
while other channel members are waiting for a pong.
`identities` retains timestamp, size, SHA-256 and whether time admission passed.
`accepted` and `missing` are disjoint compact intervals. Time-refused identities
never constrain later neighbors or prove missing-neighbor expiry. Accepted facts
survive payload eviction; replay cannot resurrect bytes. Skip-only missing
positions have no invented timestamp. A timer can settle earlier absent positions
from the expiry of a valid known later timestamp.

Release fixes T and D once. Unique accepted audio renews the open lease, capped
by B. End, replay, skip and draining admission cannot renew it. Cancellation and
member loss seal announced positions immediately and preserve any earlier release.
Unknown F remains null. The immutable result precedence is canceled, session_lost,
end_missing, complete, partial. E is frozen at seal as max(seal+R, retained payload
expiry); without payload it is seal+R. Lookup is valid through E. Valid inbound
lookup renews membership under the ordinary rule, but retention itself cannot
extend membership, E, H or any burst deadline.

The owner receives cumulative ACK before terminal output, with a null lease after
release. Neither output means receiver custody or playback. Ordered delivery uses the [session writer](#ordered-dispatch).

## Bounded storage

The global ceiling is 160 MiB of logically accounted channel state per server
process. The per-channel cap is 8 MiB. Conservative logical
charges are 4096 bytes per burst, 2048 per promised outcome, 512 per observed
identity, 128 per interval node, and payload length+64 per live frame. One spare
interval is reserved at burst creation; two more are reserved per identity. This
bounds all accepted and missing interval splits (`<= 2*identities+1`) and makes
skip/deadline/abort settlement infallible after admission. Merge does not release
these reserved credits before the record expires. Large skips allocate intervals,
never one object per position. These are accounting units, not RSS measurements
or extra wire-policy fields. Per-session queued/in-flight bytes remain separately
bounded, including coalesced ACKs and pong timestamp replacement.

With the [baseline](CONFIGURATION.md#server-feature-settings), a single maximum
burst has 3000 positions. Charging one outcome, the burst,
its spare interval and every position at the maximum v5 Opus packet size gives
`2048 + 4096 + 128 + 3000 * (512 + 2 * 128 + 1275 + 64) = 6,327,272` bytes
(less than 6.04 MiB). The chosen cap leaves about 33% headroom above that
bound. Older retained bursts and other outcomes also count toward both caps.
The cap is an upper bound per channel, subject to available global capacity.
Both ceilings and the logical accounting charges are named constants in
`server/app/domain.py`.

At grant the server reserves only the initial burst, its spare interval and
the promised outcome. A full minute of speech is never reserved in advance.
Each incoming envelope reserves the additional storage it requires before
committing. If either ceiling would be exceeded, v5 refuses the audio with
`server_busy`. See [sender notification](PRODUCT.md#talk-and-listen-behavior)
for the corresponding product behavior.

## Ordered dispatch

`SessionManager.listen` keeps the original registration and its revision. Repeating
the registration is idempotent even after cursor advancement or history eviction.
A different valid active registration retires the transport. A serialized
`listen_reset` invalidates pending work and requires explicit re-registration.
Callbacks from a retired revision cannot restart the subscription.

`ListenerDelivery.pump` resolves the next eligible record and reserves immutable
work under the registry lock. It skips excluded bursts, including the listener's
own. Missing history resets to the earliest eligible retained record or next
index. It queues started, media or gaps, and seal in order. Floor release can
pass an unresolved tail. Accepted positions whose payload expired yield `expired`,
resolved unreceived positions yield `not_received`, and unresolved positions wait.

`PendingMedia` references the stored frame, identity, revision and frozen H.
`PendingControl` holds validated control JSON. Each frame reserves the larger of
a singleton media envelope and its replacement gap, plus 64 bytes. Groups obey
the 4096-byte, 50-frame and per-session limits. The 16 KiB session bound includes
in-flight work. Exhaustion pauses the pump until capacity returns. A reservation
that can never fit closes the transport resumably.

The queued cursor advances on reservation. The dispatched cursor advances when
the public send completes. The receiver separately records custody. Before **each**
Starlette `send_text` or `send_bytes` call the writer checks the current transport,
revision and original frame age. It converts expired frames to ordered gaps.
Uncertain completion, including the ten-second send watchdog, retires the
transport. Writer cancellation joins the send task before releasing its charge.
Recovery uses the receiver cursor on the replacement transport.

`server_public_send_invoked` and `server_public_send_completed` measure the public
API boundary. The writer timestamps the call before invocation and completion
before logging. It reports failure without a completion event. Caddy, TLS and the
kernel may still buffer bytes after a successful call.

## ECHO provisioning

Caller admission sends one snapshot with a participant count of one. Caller
and bot import their pre-join pong records and current generation. Bot admission
sends the bot its own snapshot and broadcasts ordinary membership state to the
caller. A caller can resume during R while retaining the assignment.

`EchoCoordinator` checks single-use tickets by SHA-256, with a five-second
expiry rechecked after awaited admission. Each assignment has its own channel.
Revocation removes even disconnected bot membership and preserves another
member's floor. Grant-time eligibility survives resume. An ordinary shared
headless client carries ECHO media.

## WebSocket admission

In `SessionManager.connect` an unsupported subprotocol or a full connection
quota triggers ASGI close `1002` or `1013` **before** `websocket.accept`.
The configured Uvicorn `websockets` backend rejects the HTTP upgrade with `403`.
The ASGI test client observes the requested close code. This is a known difference
from the [v5 close-code table](PROTOCOL_V5.md#errors-and-close-codes) at the public endpoint.

## HTTP endpoints

HTTP responses use their own schemas, separate from WebSocket control messages.
Caddy serves the browser client at `GET /` (also `/web/`); FastAPI exposes the endpoints below
through that proxy. `/docs`, `/redoc`, and `/openapi.json` are disabled.

| Endpoint | Successful response | Failure behavior |
|---|---|---|
| `GET /health` | `200`, `{"status":"ok"}` | Describes process availability, not end-to-end audio delivery. |
| `GET /app/latest` | `200`, release metadata described below | `404` when current metadata or the matching APK is unavailable or invalid. |
| `GET /app/download` | Current APK, `application/vnd.android.package-archive` | `404` when the current release is unavailable. |
| `GET /app/releases/{version_code}/download` | Retained immutable APK of that positive integer version | `404` for a missing/nonpositive version; `422` for a non-integer path value. |
| `POST /diagnostics` | `201` with `report_id` (date/code in v1, batch UUID in v2) | Conflicting v2 batch ID `409`, invalid report `422`, size limit `413`, admission/concurrency limit `429`, or unavailable storage `503`. |

APK downloads support HTTP Range requests, including `206` partial responses.
`/app/latest` has exactly four fields:

| Field | Value |
|---|---|
| `version_code` | Positive integer. |
| `version_name` | 1 through 40 characters from `0-9`, `A-Z`, `a-z`, `.`, `_`, `-`. |
| `sha256` | 64 hexadecimal characters. |
| `size_bytes` | Positive integer matching the APK size. |

The publication command verifies the artifact hash. Android independently
checks size and SHA-256 before installation and rejects downloads above 200 MiB.
Release storage and immutable publication are described in
[`server/releases/README.md`](../server/releases/README.md).

Legacy diagnostic schema 1 accepts exactly the fields below. The
[v2 format and privacy contract](SUPPORT.md#format-and-privacy-contract) defines structured batches.

| Field | Value |
|---|---|
| `schemaVersion` | `1`. |
| `createdAtMs` | Non-negative integer timestamp. |
| `appVersion` | String, 1 through 40 characters. |
| `androidVersion` | String, 1 through 80 characters. |
| `networkStatus` | String, 1 through 40 characters. |
| `headsetStatus` | String, 1 through 80 characters. |
| `audioRoute` | String, 1 through 40 characters. |
| `details` | String, at most 48000 characters; channel values must be redacted and audio payload markers are rejected. |

Invalid diagnostic JSON or schema returns `422` with `{"detail":"Invalid diagnostic report"}`.
A non-integer APK version path returns `422` with FastAPI's validation error list.
An invalid diagnostic `Content-Length` reaching the route produces `400`. Rate-limited
diagnostic uploads return `429` with `Retry-After: 60`. When all concurrent-save
slots are occupied, a valid upload returns `429` with `Retry-After: 1`.
Both header values are in seconds. Proxy-generated errors may use Caddy's response format. See
[`SUPPORT.md`](SUPPORT.md) for privacy and retention and
[`CONFIGURATION.md`](CONFIGURATION.md) for the enforced ceilings.

## Verification boundary

See [server state and dispatch checks](../tests/README.md#server) for requirement coverage, controlled-clock tests and local runtime observations.
