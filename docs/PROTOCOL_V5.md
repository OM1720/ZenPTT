# ZenPTT protocol v5

## The delivery chain

A sender requests the floor with `ptt_request`. On `ptt_granted` it can send
timestamped Opus frames. [Sender recovery](#sending-recovery-and-closing-a-burst)
uses the original frame labels and cumulative acknowledgements.

An eligible listener registers with `listen`. The server sends `burst_started`,
ordered media or explicit gaps, then `burst_sealed`. Sender receipt, receiver
custody and playback are three different observations. The [receiver rules](#receiver-intake-and-retained-custody)
describe what happens to accepted frames during recovery and playback.

## Authority and scope

This is the permanent, platform-independent normative specification of v5.
It defines the wire contract and observable behavior for independent server,
sender, receiver, and automated-consumer implementations. MUST and MUST NOT
express conformance requirements; unqualified rules have the same force.
It specifies v5 behavior, not whether any particular product implements it.
The ECHO profile also requires reuse of the shared headless client code.
Implementation plans, code paths, test runners, and deployment procedures are
outside this document. No older protocol document is needed to implement v5.

Transport is WebSocket `GET /ws` with required subprotocol `zenptt.v5`. Binary
version is 5; there is no older-version fallback. Audio is mono Opus, 20 ms per
frame, 16 kbit/s constrained VBR. HTTP services, hardware routing, user interface,
and internal bot provisioning are outside the media protocol. ECHO application
traffic is defined below and uses the same media rules.

The protocol guarantees neither durable storage across process loss nor proof
of playback. There is no receiver-to-server receipt or playback ACK.
Implementations must distinguish source receipt, receiver custody, and actual
playback/application consumption.

## Responsibility boundaries

Each duty has one responsible role. A component performing several roles must
keep their duties distinct; retaining a recovery copy does not transfer or
duplicate responsibility for producing, admitting, serving, receiving or
consuming audio.

| Role | Sole responsibility |
|---|---|
| Sender | Produce conforming Opus audio, label it immutably, account for the actual produced total and perform uplink recovery |
| Server receiving uplink | Enforce admission rules and atomically record accepted bytes or resolved losses; issue the source receipt |
| Server serving downlink | Keep accepted bytes available until H, serve eligible subscriptions in order and explicitly represent unavailable positions |
| Receiver/application consumer | Maintain the subscription, receive valid audio without an H check and recover from its local cursor; take custody, decode and preserve audio through playback or application consumption |

The server validates the wire contract; it is not responsible for decoding or
certifying audible content. A source receipt certifies admitted frame bytes,
not codec success, sound quality or receiver consumption. The sender remains
responsible for producing valid audio even if a later decode exposes a defect;
handling that failure and accounting for any local loss belong to the receiver.

The sending, retention and receiver-custody sections define when each duty ends.
Session eligibility still limits recovery, and process loss remains outside the
storage guarantee. No receipt delegates one listener's custody to another party.

## Six parameters and common terms

The server supplies exactly these six independent fields in `audio_policy`.
One policy applies within a server incarnation and remains unchanged for its
sessions and resumed bursts. A new policy cannot reinterpret retained state.

| Symbol | Field | Meaning | Defined default |
|---|---|---|---|
| H | `audio_lifetime_ms` | Sender/server payload retention and send/retry lifetime from first sender enqueue; not a receiver-admission or playback deadline | 5000 ms |
| N | `group_frames` | Target fresh uplink group size | 3 |
| L0 | `initial_lease_ms` | Floor lease before first accepted audio | 3000 ms |
| L | `active_lease_ms` | Lease after newly accepted audio | 3000 ms |
| B | `max_burst_ms` | Maximum duration from grant | 60000 ms |
| R | `resume_window_ms` | Membership window from last valid inbound activity; also terminal-result retention duration | 3000 ms |

Durations are positive integer milliseconds; N is an integer in 1..50. With
`delta = 20 ms`, define `W = (N - 1) * delta` and `M = B / delta`. Require
B divisible by delta, `1 <= M <= 2^32 - 1`, `W < H`, `L0 > N * delta`, and
`L > N * delta`. All arithmetic must fit its defined integer range. H need not
be divisible by delta. R<H and B<N*delta are valid. The defined defaults are
the v5 baseline; the server still supplies all six values explicitly. No field
may be omitted or inferred from another. Equal default values for L0, L and R
do not couple their deadlines: starting audio, continuing audio and retaining
membership remain distinct duties. The default B permits one minute per grant;
neither continuing audio nor resume extends that limit.

| Derived deadline | Definition |
|---|---|
| Sender/server payload expiry | Immutable frame timestamp + H |
| Initial floor deadline | `min(grant + L0, grant + B)` |
| Renewed floor deadline | `min(new-frame acceptance time + L, grant + B)` |
| Absolute burst deadline | `grant + B` |
| Tail deadline D | First logical release time T + H |
| Membership/resume deadline | Last valid inbound activity on the authoritative transport + R |
| Result expiry E | `max(seal time + R, latest retained frame expiry at seal)` |

If no payload remains at seal, E is `seal time + R`. This includes an empty burst
and a burst whose accepted payload has already expired.

Expiration occurs strictly **after** a deadline: a frame of age exactly H,
tail at D, resume at its deadline, or lookup at E is still eligible. Before
processing an operation, apply earlier elapsed deadlines in chronological order.
At equal deadlines, membership expiry precedes burst deadlines, and B expiry
precedes lease expiry. Delayed timer execution does not move the logical deadline.
Heartbeat timing is derived from R as defined
below. Resource/traffic limits and client-local buffering, retry and waiting
policies are not extra audio-policy fields.

A logical member survives transport replacement. A burst is one granted shipment
and has an ordered channel index. All frame range endpoints are exclusive:
`next_sequence = K` refers to positions below K. Define F as the sender-declared
final count or null; A as the largest recorded announced endpoint (media, skip, or F);
and P as the contiguous resolved endpoint. `0 <= P <= A <= M`. If F exists,
A=F and sealing requires P=F; otherwise sealing uses P=A without inventing F.
Resolved means accepted at least once or permanently missing. Recording a media
endpoint includes positions closed as missing by per-frame admission; it does
not imply that their payload was accepted.

## Time, identity and immutable frames

Use monotonic elapsed milliseconds; wall-clock or timezone changes must not
alter deadlines. Elapsed suspension must not renew lifetimes. A discontinuous
or invalid local clock ends the affected sending operation explicitly; never
repair it by relabeling queued audio. Preserve accepted receiver audio. Ordinary
heartbeat/transport failure rules remain independent of receiver audio age.

Clock sampling records client send C1, server receive S2, server send S3, and
client receive C4. The server echoes C1 in `pong`. Compute:

- `rtt = (C4 - C1) - (S3 - S2)`.
- `offset = floor(((S2 - C1) + (S3 - C4)) / 2)`.
- `clock_error_ms = ceil(rtt / 2) + 1`, including integer rounding.

This is the four-timestamp calculation in
[RFC 5905 section 8](https://www.rfc-editor.org/rfc/rfc5905.html#section-8).
It does not require NTP or changing operating-system clocks. The uncertainty
estimate is not a physical bound for arbitrarily drifting or dishonest clocks
and does not extend H or D.

Obtain a sample after connection establishment before a new grant. Existing
ping/pong exchanges refresh the estimate without a separate exchange per PTT
request. Allow one outstanding sample, retain the last two pong records, and
retain every active burst's mapping. Match samples to their transport and ID;
a missing or timed-out pong follows the heartbeat recovery rules below.
`ptt_request.clock_sample` identifies a recorded pong and supplies C4; the server
validates C1/S2/S3/C4 and returns the calculated mapping in `ptt_granted`.
Reject inconsistent time ordering, negative rtt, or a full client exchange
duration >=min(H,L0,L) with `clock_sync_required`. No separate sample-age
parameter or compulsory H-age refresh applies.

Freeze the sender's mapping for each burst, including recovery. A new connection
supplies new sender mappings only for future bursts. Request-result lookup precedes new-sample
validation, so replaying an old request does not require its sample to survive.

### Receiver timing

H is not a receiver admission or playback deadline. Do not reject a valid frame
or create a local loss solely because its age exceeds H. Listening after a
snapshot, including after resume, does not require a clock sample or a new pong.
Clock samples remain necessary for new sender grants; all clients still run the
existing heartbeat and obey transport/generation, identity and resource rules.

This contract does not promise end-to-end freshness. An additional requirement
to refuse old speech would require an explicit protocol decision; no optional
receiver TTL mode or extra policy field is defined here.

### Immutable frames

At the first insertion of a ready encoded frame into the outgoing queue, assign
`(burst_id, sequence, source_timestamp_ms, payload)` once. Sequence starts at zero;
timestamp is local monotonic time plus the frozen offset. Preserve all four
fields across grouping, retries and resume. Timestamps are nondecreasing within
a burst, including across envelopes; they need not be ordered across bursts.
Do not hide live frames in a pre-enqueue queue to avoid aging. Pre-existing
recordings are released progressively by their normal real-time producer.
Age is enqueue age, not `grant + sequence * delta` or microphone sample age.

The server budgets new frame identities per logical member across bursts and
resume. The budget replenishes one frame per 20 ms of server elapsed time.
It holds up to floor(H / 20 ms) plus the maximum frames in one envelope.
An envelope exceeding that budget receives the existing `server_busy` refusal
without committing any positions or renewing the floor. Replays and already
resolved positions consume no frame budget.

For uplink audio, timestamp order is an envelope-wide check, including against
known neighboring timestamps that passed time-bound admission. For each new
unresolved position, timestamps below `grant - clock_error_ms` or above
`server_now + clock_error_ms` fail time-bound admission; during draining,
timestamp>T also fails it. Equality at each bound is allowed. Such a failure
permanently closes only that position under the frame-accounting rules below.
These bounds do not extend expiry at timestamp+H. Exact old duplicates and
already permanently missing positions are lookups, not newly admitted tail audio.

`request_seq` increases per member, survives resume, and may contain gaps. Retries
reuse the number for the same request. Burst IDs MUST NOT be reused within a
channel incarnation, even after server history expires. Receiver identity is
`(channel_incarnation_id, burst_id, sequence)`;
a new incarnation cannot collide with audio still held from an older one.

## Wire types and messages

### Common validation

Each text message is one UTF-8 JSON object with exactly the fields specified
below, including strict nested objects. `type` and enumerations are strings.
Reject missing/extra/duplicate keys, wrong types, booleans or numeric strings
as integers, nonintegral/nonfinite numbers, invalid identifiers, and overflow.
Only explicitly nullable fields accept null. Object field order is irrelevant.
Both text and binary messages are limited to 4096 bytes. Oversized transport
messages close with 1009; an oversized message presented directly to application
validation produces `invalid_message` before mutation.

| Fields | Type and range |
|---|---|
| `burst_id`, `member_id`, `channel_incarnation_id` | Canonical lowercase hyphenated UUID string; treat assigned identity as opaque |
| `resume_token`, bot `ticket` | Nonempty opaque string, at most 256 characters; never expose as diagnostic data |
| `burst_index`, `eligible_from_index`, `next_burst_index`, ping `id` | Integer 0..2^31-1 |
| `generation` | Integer 1..2^31-1; resume command requires >=2 |
| Sequence endpoints | Integer 0..2^32-1; valid burst endpoints additionally <=M |
| Range `count` | Positive integer with endpoint <=M |
| Times, durations, `revision`, `last_request_seq` | Integer 0..2^53-1; durations positive |
| `request_seq`, `participant_count` | Integer 1..2^53-1 |
| `clock_offset_ms` | Integer -(2^53-1)..2^53-1 |
| `owned` | Boolean |

Ping IDs cannot be reused while still referenced on their transport. Never wrap
indices/counters; establish a new session/incarnation before exhaustion. Validate
deadline arithmetic before accepting it. The 2^53-1 semantic timestamp ceiling
also applies to the uint64 binary field so all implementations preserve it exactly.

### Binary envelope

| Offset | Bytes | Field |
|---|---:|---|
| 0 | 1 | Version 0x05 |
| 1 | 1 | Direction 0x01 uplink or 0x02 downlink |
| 2 | 16 | Burst UUID bytes |
| 18 | 4 | First sequence, uint32 |
| 22 | 2 | Frame count, uint16 |
| 24 onward | Variable | Consecutive frame entries |

The 16 UUID bytes follow the hexadecimal pairs of its canonical string from
left to right, with hyphens removed. For example,
`00112233-4455-6677-8899-aabbccddeeff` encodes as
`00 11 22 33 44 55 66 77 88 99 aa bb cc dd ee ff`.

Each entry contains uint64 `source_timestamp_ms`, uint16 Opus byte length, and
the Opus bytes. All integers are big-endian. Count is 1..50; length is 1..1275;
`24 + sum(10 + length)` must be <=4096. The exclusive sequence endpoint must fit
uint32 and be <=M. Reject wrong version/direction, truncation, trailing bytes,
empty entries and structural violations before any state change. Reject identity
conflicts or timestamp-order violations for the whole envelope. A timestamp-order
violation is a malformed envelope (`invalid_message` on uplink), not a per-frame
time-bound refusal. These structural, identity and ordering checks apply in both
directions. After those checks pass, uplink admission treats each new position
separately: accept eligible live frames and permanently resolve expired frames or
frames with an invalid time bound as specified below. Resource reservation still
precedes committing the outcomes. On downlink, receivers apply neither H nor
uplink time-admission bounds nor the tail deadline. Validate structure, identity
and ordering before resource reservation and custody. Exact replay cannot
acquire duplicate custody or consumption. Downlink preserves source labels and
payloads; age alone never turns a delivered valid frame into a local gap.

### Control catalog

Each row lists all fields **other than** its string `type`. Names in the common
table have those types. `channel` is defined under Sessions; `reason`, `result`
and `state` have the enumerations below. `ranges` is an array of gap objects,
each exactly `{first_sequence, count}`, ordered and nonoverlapping.

| Client command | Fields |
|---|---|
| `join` | `channel` |
| `join_echo` | None |
| `join_echo_bot` | `ticket` |
| `resume` | `resume_token`, `generation` |
| `listen` | `burst_index`, `next_sequence` |
| `ping` | `id`, `client_send_ms` |
| `ptt_request` | `request_seq`, `clock_sample` exactly `{id, client_receive_ms}` |
| `ptt_cancel` | `request_seq` |
| `uplink_skip` | `burst_id`, `next_sequence` |
| `burst_end` | `burst_id`, `final_next_sequence` (non-null) |
| `disconnect` | None |

| Server event | Fields |
|---|---|
| `snapshot` | `channel`, `member_id`, `resume_token`, `generation`, `channel_incarnation_id`, `revision`, `participant_count`, `eligible_from_index`, `next_burst_index`, `audio_policy`, `last_request_seq`, `floor` |
| `channel_state` | `revision`, `participant_count`, `next_burst_index`, `floor` |
| `resume_rejected` | `reason` |
| `pong` | `id`, `client_send_ms`, `server_receive_ms`, `server_send_ms` |
| `ptt_granted` | `request_seq`, `burst_id`, `burst_index`, `granted_at_ms`, `lease_expires_at_ms`, `burst_deadline_ms`, `clock_offset_ms`, `clock_error_ms` |
| `ptt_denied` | `request_seq`, `reason` |
| `uplink_ack` | `burst_id`, `next_sequence`, `lease_expires_at_ms` (nullable) |
| `audio_rejected` | `burst_id`, `first_sequence`, `next_sequence`, `reason` |
| `burst_started` | `burst_id`, `burst_index` |
| `burst_released` | `burst_id`, `burst_index`, `reason`, `released_at_ms`, `drain_until_ms` |
| `burst_gaps` | `burst_id`, `burst_index`, `reason`, `ranges` |
| `burst_sealed` | `burst_id`, `burst_index`, `result`, `final_next_sequence` (nullable), `resolved_next_sequence` |
| `listen_reset` | `burst_index`, `next_sequence`, `reason` |
| `ptt_ended` | `request_seq`, `burst_id`, `burst_index`, `state`, `release_reason`, `result` (nullable), `final_next_sequence` (nullable), `resolved_next_sequence`, `released_at_ms`, `drain_until_ms`, `sealed_at_ms` (nullable), `result_expires_at_ms` (nullable) |
| `error` | `code`, `message` |

`audio_policy` is exactly the six-field parameter object. `floor` is null or
exactly `{burst_id, burst_index, owned, granted_at_ms, lease_expires_at_ms,
burst_deadline_ms}`. `last_request_seq` is initially zero. `clock_error_ms` is a
nonnegative duration. `uplink_ack.lease_expires_at_ms` is null after release.
`ptt_ended.state` is `draining` or `sealed`: draining has null result/seal/expiry
times; sealed has a non-null result and seal/expiry times. Both carry fixed T/D
as `released_at_ms`/`drain_until_ms`. Unknown F remains null even when P=0.

| Enumeration | Values |
|---|---|
| Resume rejection | `invalid_token`, `expired`, `stale_generation` |
| PTT denial | `channel_busy`, `invalid_state`, `server_busy`, `clock_sync_required`, `result_unavailable` |
| Audio rejection | `unknown_burst`, `expired`, `invalid_range`, `payload_mismatch`, `invalid_timestamp`, `server_busy` |
| Release reason | `released`, `canceled`, `lease_expired`, `duration_limit`, `member_left` |
| Terminal result | `complete`, `partial`, `end_missing`, `canceled`, `session_lost` |
| Gap reason | `not_received`, `expired` |
| Reset reason | `expired`, `not_eligible`, `invalid_cursor` |

`audio_rejected` identifies the rejected media range, or `[0,F)` for a rejected
end and `[0,K)` for a rejected skip; an empty range is possible for an operation
at zero. Malformed messages use generic errors instead. Split gap lists to fit
the message size. An expired previously accepted copy causes a delivery gap,
not retroactive source loss. `burst_sealed.result` describes source receipt,
not completeness of this particular recipient's copy.

`audio_rejected(invalid_timestamp)` reports only newly committed permanent losses
from per-frame time-bound admission. Send one event per contiguous rejected range,
without including accepted frames or unchanged lookup positions. It does not
settle positions outside its range; cumulative ACK retains its usual meaning.

Gap reasons describe server custody facts, not who caused the loss:
`not_received` means the position was permanently resolved without ever accepting
its payload; `expired` means the server accepted the payload at least once but
its storage lifetime ended before this dispatch. A frame first presented after
expiry can receive `audio_rejected(expired)` on uplink but produces a downlink
`not_received` gap if it was never accepted. A position permanently closed by
`invalid_timestamp` likewise produces `not_received`. An unresolved position remains
pending and cannot be reported as a gap before one of the resolution rules closes
it. No gap reason changes accepted-at-least-once facts or receiver custody.

## Sessions, eligibility and requests

Apart from ping, a transport begins with exactly one join or resume. A successful
join creates generation 1 and returns a snapshot. Its resume token remains
unchanged through every resume until membership is removed or expires.
A resume requires an eligible token and a generation strictly greater than the
server's current generation; otherwise return the corresponding rejection.
Success commits exactly the supplied generation and returns the same logical
membership and policy. The new generation fences all old sends, callbacks and
closure effects; it closes the old transport with 1001.

The client initializes its generation counter to 1 from the join snapshot.
Before each resume attempt, increment and record that counter, then send its
value. Preserve it with the token across transport replacement; failed attempts
and unknown outcomes never roll it back. A successful resume snapshot must match
the generation sent on that transport. A lost snapshot therefore cannot cause
the next attempt to reuse its generation. A rejected resume leaves the transport
unjoined; another join or resume attempt requires a new transport.

Snapshot initializes channel state. Send `channel_state` on subsequent changes
to revision, participant count, next index or floor; do not send an unchanged
copy solely because a snapshot was sent. Revision is nondecreasing within an
incarnation. A snapshot with a new incarnation cannot resume old uplink state.

Normal channel strings are uppercased without trimming and must match
`[A-Z0-9]+(?:\.[A-Z0-9]+)*`, at most 256 characters or a lower admission limit.
`ECHO` is reserved for `join_echo`. Fresh membership starts with
`eligible_from_index = channel.next_burst_index`. At grant, freeze recipients to
other members whose membership deadline has not passed; exclude the owner and
later joiners. Preserve this set across resume. Presence uses the same deadline,
including during transport recovery; there is no separate presence timeout.
Report participant_count as at least 1.

A successful join or resume sets the membership deadline to server_now+R.
Each subsequent valid inbound member message on the authoritative transport
renews it to that message's server handling time+R. This includes ping, media
and valid commands whose requested work is refused by admission policy.
Malformed input, traffic on an unjoined or fenced transport, failed resume,
duplicate loss notifications and stale callbacks do not renew it. Apply elapsed
deadlines before renewal: traffic arriving after expiry cannot revive membership.

Explicit disconnect or close 1000 removes membership, releases any owned floor
with `member_left`, and immediately seals all still-unsealed owned bursts with
`session_lost`, resolving their announced missing positions.
Other authoritative transport loss leaves only the time remaining until the
existing membership deadline; detection does not start an additional R window.
Resume through that deadline may replace a transport that the server still
considers connected. Successful resume renews membership and fences the old
generation atomically; it does not renew the floor lease or B.
After the deadline, remove membership and close any remaining transport with
1001. Release an owned floor with `member_left` and seal any still-unsealed
owned bursts with `session_lost`, resolving their announced missing positions.
Retained audio/results do not extend session eligibility and remain subject to
their own retention rules. Server state loss requires a fresh incarnation/session;
queued receiver audio keeps its identity.

### Heartbeat and transport recovery

Every client, including a speaker, listener and ECHO bot, uses the existing
application `ping`/`pong` exchange. It also supplies clock samples. WebSocket
control ping/pong is not a substitute; no platform-specific heartbeat mode is
negotiated. Heartbeats indicate connection progress, never receipt of audio.

Derive the ping interval as `ceil(R / 6)`, except that Android uses 1000 ms when
`R = 30000 ms` to allow for scheduling delays while the screen is off.
Derive the pong timeout as `ceil(R / 3)` on every client. At the defaults the
interval and timeout are 500 ms and 1000 ms. On transport establishment,
send the first ping immediately. Until a snapshot supplies policy, use the last
known R for this session, or its defined default when no policy is known.

Allow at most one outstanding ping. The next ping is due one interval after the
previous ping's send time; if its pong is still pending, wait for that pong or
its timeout. After a late but timely pong, send an overdue next ping immediately.
The server answers each valid ping promptly, independently of media grouping.
Only a valid pong matching the current transport, ID and echoed client send time
completes the exchange. Continue heartbeats during media transmission, reception
and ordinary playback backlog; other inbound messages do not replace the pong.

The pong deadline is the ping's original client send time plus its timeout;
queueing cannot move that time. A pong received at the deadline is still timely.
On transport failure or after that deadline without a matching pong, the client
abandons the transport and immediately starts reconnection, without waiting for
the old close handshake. Local intake resource exhaustion is the exception:
recovery waits for sufficient intake capacity as defined under receiver custody.
Close resumably, never with intentional-leave semantics.
Treat `not_joined` as transport loss, using a retained token to attempt resume.
Codes 1002, 1008 and 1009 end the current session. Code 1013 permits retry.
Repeated unsuccessful transports use a bounded schedule of 0, 250, 500,
1000, 2000 and then 5000 ms. A valid snapshot resets the schedule.
Ignore later callbacks from the abandoned transport. Recovery does not get a
fresh R budget: the server applies its existing membership deadline. After a
successful resume, restore uplink recovery and the listener's registration from
their retained local state. L0/L/B, frame expiry and receiver custody still apply.

The server alone owns membership eligibility and expiry; the client alone owns
detecting its unusable transport and initiating recovery. Both use R for sending
and listening, without a second grace stage or audio-delivery acknowledgments.

### Requests and floor ownership

Process request and floor transitions atomically. For `ptt_request`, first
return an existing active operation or retained outcome for that member/number,
without regranting or renewing. For an open granted operation, return
`ptt_granted` with its current `lease_expires_at_ms`; its request/burst identity,
grant time, absolute burst deadline and frozen clock mapping remain unchanged.
For a draining or sealed operation, return the corresponding `ptt_ended`;
for a retained denial, return its `ptt_denied`. Otherwise a number <=last_request_seq yields
`result_unavailable`; a larger number is processed once and advances the maximum,
including denial. An ungranted cancellation consumes its number to fence a late
request; its retained lookup outcome is `ptt_denied(invalid_state)`. It need not
send an immediate reply. Repeated older cancellation cannot lower the maximum.
An active/sealed operation is looked up before that maximum check. A clock sample
is admission evidence, not a different request identity.

The same floor admission rules apply to every channel, including ECHO. An empty
recipient set or a participant count of one is not a PTT denial condition.
Changes to other members' presence or membership do not release the floor or
cancel the owner's burst. A departing member's own bursts follow the ordinary
membership-loss rules; other members' bursts remain unchanged.

There is at most one floor owner per channel. Grant assigns a burst/index,
mapping and initial deadline. A new incarnation starts `next_burst_index` at zero;
each grant uses that index and increments it once. A newly accepted unique frame while open renews
L, capped by grant+B; this includes a retransmitted frame not previously received.
Duplicates, skips, pings, ACKs, end retries and draining recovery do not renew it.
Reserve resources before committing admission or promising result retention.
If even a denial record cannot be retained, return generic `server_busy` or
close resumably without committing the request. Never evict a promised result
early to admit new work.

## Sending, recovery and closing a burst

Uplink media, `uplink_skip` and `burst_end` require the burst owner on the
authoritative session transport. Reject an unknown or foreign burst with
`unknown_burst`, without disclosing its state or result.

### Grouping and frame accounting

Fresh sending groups up to N consecutive frames. Send when full, when W from
the first enqueued frame elapses, when required by the byte ceiling, or on
producer stop. Stop flushes a partial group. Available retry runs may use the
wire limits and do not wait for N; server forwarding adds no grouping wait.

Expire sender payload when its monotonic enqueue age>H, before every fresh/retry
public WebSocket send invocation, after application waits, and through maintenance.
The transport boundary defined under Retention also applies to the sender.
Nondecreasing labels allow expired-prefix removal;
remember its skip boundary. ACK permits releasing settled payload, but never
changes the produced count; a client rejects ACK beyond that count.

The server separately records accepted-at-least-once positions, retained payload,
immutable identity, and permanently missing positions. Keep enough identity
information to reject conflicting replay after payload eviction. Exact replay
is idempotent and cannot resurrect expired data. A changed payload or label is
`payload_mismatch`. Validate the whole envelope's owner, extent, structure,
identity and timestamp order before changing its burst state. A failure of those
checks rejects the whole envelope; it does not announce A or close any position.

After these checks, classify each new unresolved position using the same server
handling time, applying the first matching rule:

| Condition | Per-position outcome |
|---|---|
| Timestamp fails a time bound defined above | Discard payload and permanently mark missing; report `invalid_timestamp` |
| Otherwise, age>H | Discard payload and permanently mark missing as expired on arrival |
| Otherwise | Accept the frame under the ordinary admission rules |

Reserve resources for all new payload and receipt/loss metadata before committing
the envelope's outcomes atomically. The commit records its announced endpoint in
A, the new accepted/missing facts and the resulting P together; new acceptance
while open renews the lease under the ordinary rule. If reservation fails, return
`audio_rejected(server_busy)` for the envelope and leave its A, identities,
accepted/missing facts, P and lease unchanged. Elapsed deadlines and membership
activity processing remain independent. Never report an `invalid_timestamp` loss
that was not committed. Validation or queue insertion alone is not acceptance.

A time-bound refusal affects only that new position and never renews the floor
lease. It is final even if a future timestamp would become admissible later;
retries cannot reopen it. Preserve identity information required for conflict
detection, but do not use its rejected timestamp as a bound for later envelopes
or as evidence of any other position's age. Other eligible frames in the envelope
are accepted normally. A new range whose timestamps pass the time bounds but
whose frames have all expired gets `audio_rejected(expired)`.
After committing the outcomes, emit the applicable rejection ranges and current
cumulative ACK, including when no payload was accepted or P did not advance.

On `audio_rejected(invalid_timestamp)`, the sender removes only those payload
ranges from recovery, without relabeling, renumbering or reducing its produced
count or F. Continue recovery of other unresolved positions. Do not turn this
range refusal into a prefix skip that abandons earlier still-live unresolved
frames. The existing terminal-result rules account for the permanent source loss.

After envelope-wide structure, identity and timestamp-order validation, media
for an already permanently missing position is a resolution lookup: discard
that position's payload and keep its missing status unchanged. Do not renew the
floor lease or record acceptance for it. Process any other positions under their
normal admission or replay rules and return the current cumulative ACK. Do not
emit a rejection solely because a position is already permanently missing. This
also applies to missing positions in a retained sealed burst, without changing
its endpoints or result; envelope-wide validation failures still reject the
whole envelope, and positions beyond the sealed extent remain invalid.

`uplink_ack(P)` permanently settles every position below P, including losses.
It is never by itself a successful-shipment receipt. Expiring an accepted payload
does not change its accepted-at-least-once fact. Emit cumulative ACK after media
admission and whenever P advances, including through skip or deadline processing.
Exact media replay and repeated skip return the current ACK without renewal.

### Skipping and missing timestamps

The owner sends `uplink_skip(K)` before newer audio on the current or replacement
connection and repeats it until ACK>=K. Require `0 <= K <= M` and K<=F when known.
It announces A>=K and closes only unaccepted positions below K. Accepted live
payload stays until its own expiry; receiver-owned audio is untouched. Repeated
or lower K is idempotent. A finalized missing position cannot reopen.

An absent frame has no known timestamp: never derive it from sequence. It can
be resolved by skip, expiration of a known later timestamp that passed time-bound
admission (proving an earlier prefix expired), tail deadline, or explicit abort.
A time-bound refusal closes its own position only; it cannot prove that an absent
neighbor expired. Timers must make progress without further audio. Represent
resource use boundedly even for large ranges.

### Release and result

States are `open -> draining -> sealed`; cancellation or definitive membership
loss seals immediately, including directly from open. A valid `burst_end`, lease
expiry or B expiry releases an open floor into draining, unless the sealing
conditions below are already satisfied.
First release fixes T and D=T+H. Lease/B or membership expiration uses its
scheduled deadline as T; accepted end, cancellation or explicit departure uses
its first server handling time. Retries/resume do not change these times.

`ptt_cancel` for an open or draining granted burst immediately resolves its
announced missing positions and seals it with `canceled`. If still open, release
its floor with `canceled`; if already draining, preserve its original T, D and
release reason. Definitive membership loss similarly resolves and seals every
still-unsealed owned burst with `session_lost`, preserving any earlier release.
Immediate sealing sets P=F when F is known, otherwise P=A with F=null. It never
deletes accepted live payload. Cancellation or departure after sealing cannot
change the result; a repeated cancellation for a retained granted operation
returns its existing outcome. An ungranted cancellation follows the request rule.
Notify the owner with `ptt_ended(draining)`, or the sealed result if closure is
immediate, and notify eligible listeners with `burst_released`. When a draining
burst seals, send the owner its terminal `ptt_ended(sealed)`. Retain these states
for request lookup if the owner is disconnected.

After producer/capture completion includes the final ready frames, freeze local
F. Send pending skip, remaining live group, then `burst_end(F)`. Require F>=A,
F<=M and agreement with any earlier F. Identical end is idempotent; conflicting
end or media/skip beyond F is `invalid_range`.

While draining, acceptance of new tail frames requires an unresolved position,
timestamp<=T, age<=H and now<=D. A new frame with timestamp>T is permanently
closed by the per-frame rule above; already accepted frames are not revoked. If F
is known and P=F, seal immediately. Otherwise at now>D settle all announced
positions: P=F if known, or P=A with F=null if not. Do not invent an unknown tail.

Choose the immutable terminal result in this precedence:

| Condition | Result |
|---|---|
| Explicit cancellation | `canceled` |
| Definitive member/session loss | `session_lost` |
| F unknown | `end_missing` |
| All F positions accepted at least once | `complete` |
| Otherwise | `partial` |

F=0 may be an empty complete shipment, not evidence of speech. Queue final ACK
before owner `ptt_ended(sealed)`. A late end cannot reopen or convert an
`end_missing` result. The declared F in a cached known-F result remains immutable.
After sealing, A/P/F, accepted facts and the result are immutable. Accepted media
replays and permanently missing position lookups follow the rules above; neither
can create new acceptance. Media outside the sealed extent or an enlarged
skip/end boundary is rejected with `invalid_range` while the burst record remains
available. Other idempotent replay/lookup remains allowed.

A sender confirms complete receipt only if the terminal result is `complete`,
terminal F equals its actual produced count, and there was no earlier
capture/producer interruption. For a prepared source, all requested audio must
have been produced. Keep an early terminal
until the producer's actual final count is known. No terminal/ACK replaces that
count. H bounds frame lifetime; D bounds uplink tail admission. Neither expires
result messages: a terminal arriving later can confirm a still-pending operation.
A local waiting timeout is `unconfirmed`, not proof of server failure. Late
callbacks cannot revive a locally finished operation, capture, or an automatic
new transmission.

Keep at most one local send pending. Stop production on learned release or its
applicable grant/lease/B boundary; reconnect does not restart these bounds.
Producing new frames after resume requires the same still-open owned floor.

### Retention

Keep accepted live payload available until its expiry, including after handing
a copy to the transport, burst sealing or source departure. Retention is
independent of listener cursors and does not wait for receipts. A `listen`
registration neither authorizes early eviction nor extends H. Recovery still
requires membership eligibility under R; retaining bytes does not extend that
eligibility. Sending or enqueueing a copy never proves receiver custody.

Availability guarantees storage and service of eligible subscriptions under the
ordering rules, not completion of network delivery before expiry. A request
before expiry does not reserve audio beyond H or bypass an unresolved earlier
burst. The server determines which frames are still available; the receiver
maintains its own received state and initiates recovery.

Server payload expires at age>H in storage and every ZenPTT-owned output queue.
For this contract, dispatch begins at the invocation of the documented public
WebSocket send API, after all preceding application waits and a fresh age check.
Recheck before each message invocation, not only before a batch whose earlier
send can suspend. External WebSocket/library, proxy, TLS and operating-system
buffers are transport; the protocol requires neither their inspection nor
per-frame withdrawal/expiry inside them. A send completion is not proof of TCP
delivery, receiver custody or consumption. Transport may deliver a frame after
its sender/server retention deadline; the receiver accepts it under the normal
structure, identity, ordering and resource rules, without an H check. H does not
bound time spent in external buffers or the age at playback.

Use bounded application queues and one ordered writer. A failed, canceled or
timed-out send with uncertain completion ends that transport resumably; do not
assume its bytes were recalled or retry on the same transport. Recovery uses
the receiver's local cursor and idempotent replay. Control/result messages are
not audio payload and do not acquire the frame's H deadline.

Active receipt metadata stays until closure. At seal freeze E as defined above; later cleanup
cannot shorten that promise. Records for requests denied or canceled before a
grant live through their decision time+R; a canceled granted burst uses E.
Repeated lookups do not extend retention.

After result eviction retain the member's highest processed request number until
the member expires; old requests return `result_unavailable`, never a new grant.
An end for a forgotten burst association returns `unknown_burst`, which does not
prove it was never accepted. The request number can query the retained outcome.
Request-result lookup and `ptt_ended` are owner-only; eligible listeners receive
the source result in `burst_sealed`. Result retention does not extend R.

## Ordered delivery and receiver custody

For each subscribed eligible listener emit `burst_started`, then ordered media
and explicit gaps, then `burst_sealed`. A later burst cannot pass an earlier
burst whose ordered media/gaps and seal have not yet been dispatched. Advancing
the writer does not require receiver progress.
Release/floor notifications are independent of playback completion. At writer
dispatch, replace expired queued media with ordered gaps/reset information and
retain any live suffix. Never silently remove a message after advancing a send
cursor and then emit a seal over the hidden hole. If safe reconciliation is
impossible, close resumably. A server enqueue/send cursor is not client receipt.
Ordering applies to bursts in that listener's frozen recipient sets. The server
advances past excluded indices, including the listener's own bursts, without
waiting for a receiver cursor or a `burst_sealed` for those bursts. Exclusion is
not an audio gap; unavailable history of an eligible burst still requires the
gap/reset rules below.

`listen` selects the starting position of one continuing ordered subscription
on the current transport. It is a request to serve from that position, not a
receipt, progress report or playback position. One registration continues through
subsequent eligible bursts without per-frame or per-burst requests. The server
does not require receipt confirmations, track confirmed receiver custody or
retransmit merely because a receipt has not arrived.

The receiver alone maintains its local resolved cursor. Within eligible bursts,
every position below it has either entered receiver custody (and may already
have been consumed) or been resolved as missing by explicit server gap/reset
information. A received frame's age alone cannot resolve it as missing.
Server source results and the server's send cursor never substitute for this
local accounting. A gap does not certify audio receipt.

After a snapshot, register from the fresh eligibility boundary or the retained
local resolved cursor on resume, without waiting for clock sampling. Advance
that cursor locally during reception; do not send `listen` merely to report
progress. The receiver owns subscription
maintenance, transport recovery under the heartbeat rules and re-registration
from its local cursor. Ordinary playback backlog does not trigger recovery.

A repeated active registration with the same position is idempotent and must not
rewind the writer. A different valid position while a registration is active
requires a new transport: the server closes the old transport resumably instead
of installing a replacement behind potentially buffered output. The client
fences old-transport callbacks and registers its requested position on the new
transport after the snapshot. Pending ZenPTT-owned work is invalidated; no claim is made that external buffers were withdrawn. A new
transport needs a new registration even when the requested position is unchanged. Recovery may replay
audio already held locally; replay cannot duplicate consumption or revoke custody.

For an eligible burst with retained state, require `0 <= next_sequence <= P`,
using the server's current contiguous resolved endpoint even while open or
draining. This validates a possible starting position, not the receiver's custody;
the server does not record it as receipt. Registering at P waits for further
resolution or a seal, without skipping to a later burst. After resolving a
sealed burst through P, the next local cursor is `(burst_index + 1, 0)`; the
server advances across excluded indices as described above.

Before the member's eligibility start, reset there with `not_eligible`.
For unavailable history, reset with `expired` to sequence zero of the earliest
eligible retained burst at or after the requested index. Retained state counts
as available even without payload: an open or draining burst may still receive
frames, and retained metadata can supply explicit gaps and a seal. An empty
open burst therefore remains a waiting position at sequence zero. Only if no
such retained burst exists, reset to the channel's next burst at sequence zero.

For a retained eligible burst, a sequence beyond P uses `invalid_cursor` and
resets to that burst's sequence zero. An index beyond the channel's next burst,
or a nonzero sequence at that as-yet-unallocated next burst, uses `invalid_cursor`
and resets to the next burst at zero. Registration at that position waits for
future eligible bursts. A server reset
ends the current registration and is authoritative for subsequent requests.
Serialize it through the same ordered writer: no output from the ended
registration may follow that reset. Re-registering after this ordered reset is
not replacement of an active registration and needs no new transport;
re-register the returned cursor after reconciling local holdings, even if it
matches a pre-reset registration. Available gaps within retained metadata remain
explicit.

### Receiver intake and retained custody

Receiving a complete WebSocket message into a transport/application input buffer
is not yet receiver custody. Validate the complete envelope's structure,
identity and ordering, then reserve resources and store accepted audio. Do not
check H at this boundary. A valid delayed frame is usable speech, not an expiry
loss. Resource refusal, malformed data and stale-transport callbacks still follow
their existing rules; absence of receiver TTL does not bypass those checks.

For example, let `source_timestamp_ms=10000` and H=5000. The server invokes its
public send at 14900; transport delivers the complete valid frame at 15200. The
receiver accepts it and may play it at 17000. These times illustrate the sequence;
the receiver need not calculate the frame's age. The server cannot begin another
send/retry of that frame at 15200 and cannot extend its own payload retention.
An identical replay is a duplicate and cannot produce a second playback.

Receiver custody begins after the frame passes the downlink checks and its
encoded bytes or decoded samples are stored with resources reserved for remaining
decoding and ownership transfer. Successful decoding is not a prerequisite for
accepting stored encoded audio. Do not advance the resolved cursor over an audio
position before this custody transition. Validate the whole envelope's structure,
identity and ordering before storing a prefix; partial acceptance below applies
only to a storage/resource failure, not to malformed envelopes. Keep a separate
consumption cursor. Receiver custody lasts until playback/application consumption
or an explicitly reported exceptional loss. H does not expire accepted encoded,
decoded or playback-queued audio. Transferring to a device queue is not proof of
hearing.
Identical replay does not decode/play twice. Conflicting replay is a protocol
error; a server gap overlapping accepted audio cannot replace it with silence.
Preserve decoder continuity within a burst and reset at a consumed boundary.

`listen_reset` never clears accepted encoded/decoded audio or playback state.
Skip only missing positions below its boundary; preserve stored positions and
their original policy/incarnation context. A reset beyond a partially held burst
closes that retained local prefix as incomplete, with unknown total where needed,
before advancing. Already queued audio from an older incarnation drains before
newly accepted later audio. Do not synthesize an unbounded silence interval or
unknown tail. Explicit bounded gaps may use concealment, recorded as missing speech.

Ordinary backlog preserves accepted audio and continues receiving. Playback is
1x. On actual inability to store the next frame, stop intake, report resource
failure locally, and close resumably without `disconnect` or 1000. Preserve and
drain/transfer accepted audio. While capacity is unavailable, do not reconnect
merely because that close triggers a transport-loss callback. Start recovery
as soon as sufficient capacity for resumed intake can be reserved; the accepted
queue need not become empty. R/H continue to elapse without an extra grace
period. Accepting an envelope prefix is allowed; advance only over that stored
prefix, not its failed next frame. A fresh session after R still cannot erase
old receiver custody.

An application consumer must likewise retain/transfer accepted audio. If complete
burst assembly cannot continue, transfer a prefix with explicit identity, range,
incompleteness and nullable total, preserving ownership without requiring another
full-size copy. Later continuation has a disjoint range. This is an observable
custody requirement; no particular memory layout or application API is required.
Consumers retaining all buffers may prevent recovery, but cannot force silent
loss or unbounded growth. Process exit, explicit user discard or unrecoverable
rendering failure are exceptional losses, not successful playback. Protocol-state
cleanup alone does not authorize clearing accepted receiver audio.

Resource failures and exceptional losses are reported to the local consuming
application with the cause and known burst identity/range, distinguishing refused
intake from loss after custody. They are not client wire messages or playback
ACKs, and the server/source result remains unchanged. An unrecoverable decode
failure after custody is such a local loss; it cannot be reclassified as a frame
the receiver never accepted. Unexpected process loss may prevent reporting and
is covered by the process-loss exclusion.

## ECHO profile

`join_echo` creates a private channel incarnation displayed as `ECHO` and returns
its snapshot as soon as the caller's membership is established, without waiting
for the assigned bot. Participant count follows ordinary membership rules and
may initially be one. Later joins, resumes and departures use the same state
updates as in any other channel; no bot-readiness event or client state is added.

`join_echo_bot` requires a one-use assignment-bound 256-bit credential expiring
after five seconds; credential issuance is internal to the service, not a public
client command. Ordinary clients never request or persist those tickets. This
admission path only places the bot in its assigned private channel; after joining,
it is an ordinary member with the same floor, media, custody and recovery rules.
Bot absence is not a special PTT denial or cancellation condition. All releases
use the common release reasons; there is no ECHO-specific release reason.

Grant-time recipient eligibility applies unchanged. A bot that first joins after
a burst's grant is not a recipient of that burst, even if it joins before the
burst ends or while its payload is still retained. It cannot echo that missed
burst. A bot resuming the same membership within R keeps its original eligibility
and can recover under the normal H and cursor rules. A replacement with fresh
membership starts at its own eligibility boundary. The sender's source receipt
does not imply that a bot received the audio or will respond.

The bot MUST run on the shared headless client code. That common implementation
owns connection/session handling, ping/pong, clock sampling, floor requests,
encoding, transmission, reception, custody, decoding and recovery. ECHO MUST NOT
provide a separate implementation of those mechanisms or a server-side media
bypass. Its application handler supplies received audio as an outgoing source
through the same headless send path. Other participants handle its traffic as
ordinary peer traffic, without ECHO-specific PTT, receive or playback behavior.

Every response is a new shipment with a new grant, newly encoded/paced frames
and fresh enqueue labels, not copied source timestamps. Incomplete source/response
remains explicitly incomplete; an application may choose not to respond.
Private-channel provisioning and bot supervision are service concerns; their
implementation and the consumer API are outside this profile.

## Errors and close codes

Generic errors have exactly `{type: "error", code, message}`. No internal error
details or credentials are exposed. Malformed application messages normally
leave the connection open; admission/resource/security closure remains permitted.

| Code | Exact message |
|---|---|
| `invalid_message` | `Invalid message` |
| `invalid_channel` | `Invalid channel` |
| `channel_full` | `Channel is full` |
| `not_joined` | `Join a channel first` |
| `invalid_state` | `Action is not available` |
| `server_busy` | `Server is busy` |
| `internal_error` | `Server error` |

| Close code | Meaning |
|---|---|
| 1000 | Intentional leave and membership removal |
| 1001 | Transport loss/replacement/stall, including generation fencing |
| 1002 | Required v5 subprotocol was not offered |
| 1008 | Rate/resource-policy violation |
| 1009 | Message exceeds the transport size limit |
| 1013 | Connection admission limit reached |

Use `invalid_message` for malformed/unknown commands or duplicate join/resume,
`not_joined` when an authoritative member is required, and operation-specific
denial/rejection for well-formed refused work. Authentication, rate/admission
limits and memory bounds cannot be bypassed by recovery. Their concrete values
are deployment/resource policies, not additional audio-policy parameters.

## Conformance checklist

These stable IDs describe observable requirements, not a test framework. Use
independent literal wire vectors and controlled-time traces for boundaries,
identity/content/order observations for custody, and actual codec/consumption
evidence for rendering. ACK counts or two matching implementations alone are
insufficient. Apply each requirement to the relevant server, sender, receiver
or application-consumer role. No platform pairing matrix is required.

| ID | Required observation |
|---|---|
| V5-01 | Only v5 negotiation, envelope version and correct direction accepted |
| V5-02 | Complete strict catalog, types, nested fields and nullability |
| V5-03 | Independent binary vectors, canonical UUID byte order and exact timestamp integer/byte order |
| V5-04 | Message/count/packet/M boundaries; malformed input has no partial mutation |
| V5-05 | Explicit six-field policy; defaults H=5000, N=3, L0=3000, L=3000, B=60000, R=3000; constraints also allow R<H and B<N*delta |
| V5-06 | Policy preserved on resume; codec/frame constants remain distinct |
| V5-07 | Clock calculation/rounding and invalid or wrong-transport sender sample rejection; listen requires no clock sample or pong |
| V5-08 | Sender mapping remains frozen per burst through resume; new samples affect only future sender bursts |
| V5-09 | Enqueue-before-grouping labels independent of grant/sequence/retry timing |
| V5-10 | H-1/H/H+1 at sender/server retention and sending; no lifetime renewal, no receiver H check and no playback deadline |
| V5-11 | Envelope-wide timestamp ordering and changed-duplicate identity rejection precede per-frame time-bound admission; timestamp-order failure is invalid_message |
| V5-12 | N/W grouping, N=1, partial flush, immediate available recovery/forwarding |
| V5-13 | Atomic single floor, idempotent requests and cancellation fencing; request replay returns ptt_granted with the current lease while open, the current ptt_ended after release, or the retained ptt_denied |
| V5-14 | Unique new acceptance while open renews L; duplicate/draining traffic does not |
| V5-15 | B and M independently enforced without changing produced count |
| V5-16 | Mixed live/expired/invalid-time admission preserves eligible frames; whole-envelope validation failure or resource refusal commits no new burst facts |
| V5-17 | ACK resolves acceptance or loss; cannot prove complete receipt |
| V5-18 | Skip preserves accepted payload and is monotone/idempotent |
| V5-19 | Outstanding skip precedes newer audio and retries until acknowledged |
| V5-20 | Owner/range/F checks and no resurrection of finalized gaps |
| V5-21 | Missing timestamps never invented; rejected timestamps cannot bound later envelopes or prove neighboring expiry; resolution progresses without new audio |
| V5-22 | Logical T and immutable D survive delayed timers/retries/resume; elapsed deadlines run chronologically, with membership before burst deadlines and B before lease on ties |
| V5-23 | Tail at D versus after D; new timestamp>T is permanently missing without revoking accepted tail frames |
| V5-24 | Actual producer tail freezes F; identical ends and callback fencing |
| V5-25 | Missing end keeps F=null, P=A including zero; no late conversion |
| V5-26 | Early seal, historical acceptance and terminal-result precedence |
| V5-27 | Final ACK before terminal; exact F and no interrupted-send success |
| V5-28 | Late retained receipt versus local unconfirmed waiting outcome |
| V5-29 | Fixed result retention and explicit unavailable outcome; no retained payload at seal gives E=seal time+R |
| V5-30 | Request maximum survives cache eviction/resume; lookup precedes maximum |
| V5-31 | Inclusive membership deadline from last valid inbound activity; join/resume renew it, loss and failed attempts do not; presence uses the same deadline |
| V5-32 | Generation/operation fencing for sends and asynchronous callbacks |
| V5-33 | Ordered frames/bursts and independent release notification |
| V5-34 | Expiry rechecked after application waits before each public send invocation; expired queued media becomes explicit ordered gaps, never hidden holes |
| V5-35 | Valid delivery after H enters receiver custody once and remains through consumption; late replay never duplicates playback |
| V5-36 | Reservation/storage before acceptance cursor and safe ownership transfer; age alone never creates a local loss |
| V5-37 | Reset preserves held positions and advances only unavailable holes |
| V5-38 | Replay/gaps cannot replace or duplicate accepted audio |
| V5-39 | Ordinary backlog continues intake with playback at 1x |
| V5-40 | Hard resource failure preserves exact prefix; recovery waits for reserved intake capacity without requiring an empty queue or extending R/H |
| V5-41 | Application partial segments keep range, unknown total and ownership |
| V5-42 | Decoder continuity, consumed-boundary reset and final-tail consumption |
| V5-43 | New incarnation fences uplink but cannot collide with retained downlink |
| V5-44 | Grant-time eligibility, own-stream exclusion and private ECHO isolation |
| V5-45 | Response production uses fresh labels and honest incomplete outcomes |
| V5-46 | Correct ordered codec output; silence/reorder/truncation are detected |
| V5-47 | Progress, release, source receipt, custody and consumption stay distinct |
| V5-48 | Slow-listener isolation, safe errors and bounded resource accounting |
| V5-49 | Local failures/cancellation preserve protocol identities, custody and protection |
| V5-50 | Conformance claims identify tested implementation/requirements; missing evidence is not a pass |
| V5-51 | Sender owns codec conformance; server admits/preserves bytes; receiver validates structure/identity/order without H or uplink time admission |
| V5-52 | Live server payload stays available through H regardless of cursor/dispatch/closure; ZenPTT queues enforce expiry; external transport buffers need no per-frame expiry hook |
| V5-53 | One listen serves continuing bursts without receipts; repeated active registration does not rewind; a different active position requires new transport; ordered reset permits re-registration without old output after it |
| V5-54 | Excluded own-burst indices cannot block eligible delivery or require a listener seal |
| V5-55 | Stored encoded audio establishes custody before decoding; subsequent decode loss is locally reported without changing source receipt |
| V5-56 | One application ping/pong stream while sending/listening; interval ceil(R/6), with 1000 ms on Android at R=30000 ms; timeout ceil(R/3), one outstanding ping, matching transport/ID/send time and inclusive timeout boundary |
| V5-57 | Transport failure or pong timeout starts immediate recovery except during local intake exhaustion; no closure wait or extra grace; resume can replace a still-connected old generation and cannot renew L0/L/B |
| V5-58 | Stable membership token and a new generation reserved before every resume attempt; a lost successful snapshot cannot make the next attempt reuse its generation |
| V5-59 | Listen sequence is bounded by current P; reset preserves empty open/draining bursts as waiting positions and uses retained metadata even without payload |
| V5-60 | Cancellation and definitive membership loss seal immediately, resolve announced missing positions and preserve earlier release times, live payload and sealed results |
| V5-61 | Snapshot initializes channel state; no mandatory unchanged channel_state follows it |
| V5-62 | Late media for permanently missing positions is discarded with current ACK, including after seal; other valid positions follow normal rules and envelope-wide validation failures still reject the whole envelope |
| V5-63 | Downlink not_received means never accepted and permanently resolved; expired means previously accepted payload expired; pending positions are not gaps and reasons do not assign blame |
| V5-64 | Common floor admission permits an empty recipient set; listener joins/departures do not release another member's floor or cancel its burst, including in ECHO |
| V5-65 | ECHO snapshot is returned without waiting for a bot; participant changes use ordinary state updates; late joins and fresh replacements cannot receive earlier grants, while resume preserves eligibility |
| V5-66 | ECHO uses shared headless client protocol/media code and the normal send path; other clients use ordinary peer handling and all releases use common reasons |
| V5-67 | Per-frame time-bound refusal takes precedence over expiry, records A and permanent missing without acceptance/lease renewal, reports exact invalid_timestamp ranges and current ACK, never reopens, and preserves produced F and normal terminal-result precedence |

The intended limits remain explicit: clock accuracy is approximate, process loss
can lose RAM state, finite receiver storage can interrupt intake, R may end before
H, and waiting for an earlier tail may expire later server audio. Accelerated
playback, durable persistence and other transports are outside v5 as specified here.
