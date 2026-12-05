"""Controlled-clock production domain traces, independent of transport timing."""

from dataclasses import asdict

import pytest

from app.domain import AudioRejected, ChannelRegistry, ClockSample, NotJoined, Ranges, ServerBusy
from app.protocol import AudioFrame, AudioPolicy, MediaEnvelope
from tests.test_protocol_v5_wire import reader


class Harness:
    def __init__(self):
        self.now = 10000
        self.registry = ChannelRegistry(now_ms=lambda: self.now)
        self.channel = self.member = self.burst = self.token = None

    async def join(self, at=10000):
        self.now = at
        self.channel, self.member, self.token = await self.registry.fresh_join("ROOM", "t1", at)

    async def sample(self, error=11):
        # Valid four-timestamp exchange; the minimum calculated error is 1 ms.
        assert error >= 1
        duration = 2 * (error - 1)
        await self.registry.record_pong(
            self.member, self.member.generation, 1, self.now, self.now, self.now
        )
        return {"id": 1, "client_receive_ms": self.now + duration}

    async def grant(self, at=10000, error=11):
        await self.join(at)
        sample = await self.sample(error)
        result = await self.registry.request_floor(
            member=self.member, generation=1, request_seq=1, clock_sample=sample, now_ms=self.now
        )
        self.burst = result.burst
        assert self.burst is not None

    async def media(self, first, labels, packets=None, member=None):
        packets = packets or ["aa"] * len(labels)
        return await self.registry.append_audio(
            member=member or self.member,
            generation=(member or self.member).generation,
            envelope=MediaEnvelope(
                1,
                self.burst.burst_id,
                first,
                tuple(
                    AudioFrame(label, bytes.fromhex(packet))
                    for label, packet in zip(labels, packets)
                ),
            ),
            now_ms=self.now,
        )

    async def ping(self, at):
        self.now = at
        await self.registry.valid_activity(self.member, self.member.generation, at)

    async def end(self, final):
        return await self.registry.end_burst(
            self.member, self.member.generation, self.burst.burst_id, final, self.now
        )

    async def skip(self, end):
        return await self.registry.skip_audio(
            self.member, self.member.generation, self.burst.burst_id, end, self.now
        )

    async def request(self, seq=1):
        return await self.registry.request_floor(
            member=self.member,
            generation=self.member.generation,
            request_seq=seq,
            clock_sample={"id": 999, "client_receive_ms": 0},
            now_ms=self.now,
        )

    async def setup(self, case):
        setup = case["setup"]
        accepted = setup.get("accepted_identity", setup.get("accepted", []))
        if accepted and not isinstance(accepted[0], list):
            accepted = [[seq, 10000, "aa"] for seq in accepted]
        if not accepted and setup.get("payload"):
            accepted = [[seq, 10000, "aa"] for seq in setup["payload"]]
        if setup.get("missing") and setup.get("state") == "sealed":
            accepted = [
                [seq, 10000, "aa"]
                for seq in range(setup["F"])
                if not any(a <= seq < b for a, b in setup["missing"])
            ]
        grant = setup.get("grant_ms", min([10000] + [x[1] for x in accepted]))
        await self.grant(grant, setup.get("clock_error_ms", 11))
        for seq, stamp, packet in accepted:
            self.now = max(self.now, stamp)
            await self.media(seq, [stamp], [packet])
        if case["id"] == "member_leave_seals":
            await self.media(2, [self.now + 12])  # Announce a permanent refusal beyond a hole.
        if "checkpoint_ms" in setup and setup["checkpoint_ms"] > 60000:
            times = setup.get("accepted_at_ms", list(range(grant + 2999, 70000, 2999)))
            for seq, at in enumerate(times):
                self.now = at
                await self.media(seq, [at])
            self.now = setup["checkpoint_ms"]
            if setup.get("P", 0) > self.burst.resolved_next_sequence:
                await self.skip(setup["P"])
        elif setup.get("P", 0) > self.burst.resolved_next_sequence:
            await self.skip(setup["P"])
        if setup.get("T") is not None:
            target = setup["T"]
            if setup.get("release_reason") == "released" or setup.get("F") is not None:
                self.now = target
                await self.end(setup.get("F", self.burst.announced_next_sequence))
            else:
                for at in range(grant + 2000, target + 1, 2000):
                    await self.ping(at)
                self.now = target + 1
                await self.registry.advance_deadlines(self.now)
        elif setup.get("F") is not None:
            await self.end(setup["F"])
        if setup.get("state") == "sealed" and not self.burst.sealed:
            await self.skip(setup.get("F", self.burst.announced_next_sequence))
            await self.end(setup.get("F", self.burst.announced_next_sequence))
        if setup.get("member_deadline_ms") and setup["member_deadline_ms"] - 3000 > self.now:
            target = setup["member_deadline_ms"] - 3000
            for at in range(self.now + 2000, target, 2000):
                await self.ping(at)
            await self.ping(target)
        if setup.get("checkpoint_ms", 0) > self.now:
            self.now = setup["checkpoint_ms"]
            await self.registry.advance_deadlines(self.now)
        if setup.get("payload_capacity") == 0:
            self.registry.channel_audio_limit = self.channel.retained_bytes
        if setup.get("sample_retained") is False:
            # Two newer genuine exchanges evict the grant's sample.
            for ping_id in (2, 3):
                await self.registry.record_pong(
                    self.member, 1, ping_id, self.now, self.now, self.now
                )


DOMAIN_CASES = {
    "order_atomic",
    "duplicate_conflict",
    "request_replay",
    "lease_unique_only",
    "duration_and_count",
    "reservation_atomic",
    "skip_preserves",
    "missing_time",
    "later_label_expiry",
    "deadline_ties",
    "duration_lease_tie",
    "tail_at",
    "tail_after",
    "tail_label_bound",
    "empty_missing_end",
    "receipt_after_eviction",
    "result_retention",
    "cancel_draining",
    "sealed_missing_lookup",
    "mixed_time_refusal",
    "time_before_expiry",
    "M_before_B",
    "B_before_M",
    "mixed_expiry",
    "replay_after_payload_eviction",
    "neighbor_order",
    "invalid_label_not_anchor",
    "sealed_cancel_immutable",
    "member_leave_seals",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [c for c in reader.load("traces.json") if c["id"] in DOMAIN_CASES],
    ids=lambda c: c["id"],
)
async def test_trace(case):
    h = Harness()
    await h.setup(case)
    initial_accepted = {seq for seq in h.burst.identities if seq in h.burst.accepted}
    seen = {"rejected": [], "errors": [], "replays": [], "ticks": {}}
    for step in case["steps"]:
        h.now = step["at_ms"]
        try:
            op = step["op"]
            if op == "media":
                result = await h.media(step.get("first", 0), step["labels"], step["packets"])
                seen["rejected"].append(list(map(list, result.rejections)))
            elif op == "valid_ping":
                await h.ping(h.now)
            elif op in {"tick", "evict_payload"}:
                await h.registry.advance_deadlines(h.now)
                seen["ticks"][h.now] = (h.burst.state, h.burst.resolved_next_sequence)
            elif op == "skip":
                await h.skip(step["K"])
            elif op == "end":
                await h.end(step["F"])
            elif op in {"request", "lookup"}:
                result = await h.request(step["request_seq"])
                seen["replays"].append(
                    (
                        h.now,
                        result.denial_reason,
                        result.burst.state if result.burst else None,
                        result.burst.lease_expires_at_ms if result.burst else None,
                    )
                )
            elif op == "cancel":
                await h.registry.cancel_request(h.member, h.member.generation, 1, h.now)
            elif op in {"member_leave", "disconnect"}:
                await h.registry.intentional_leave(h.member, h.now, h.member.generation)
            elif op == "attempt_next_frame":
                await h.media(3000, [h.now])
            else:
                raise AssertionError(op)
        except (AudioRejected, ServerBusy, ValueError) as error:
            seen["errors"].append(
                error.reason
                if isinstance(error, AudioRejected)
                else error.code
                if isinstance(error, ServerBusy)
                else "invalid_message"
            )
    b = h.burst
    all_rejected = [r for batch in seen["rejected"] for r in batch]
    accepted = [seq for seq in b.identities if seq in b.accepted]
    observed = {
        "A": b.announced_next_sequence,
        "P": b.resolved_next_sequence,
        "F": b.final_next_sequence,
        "M": h.registry.audio_policy.max_frames,
        "T": b.released_at_ms,
        "D": b.drain_until_ms,
        "E": b.result_expires_at_ms,
        "state": b.state,
        "result": b.result,
        "sealed_at_ms": b.sealed_at_ms,
        "release_reason": b.release_reason,
        "lease_ms": b.lease_expires_at_ms,
        "lease": None if b.released else b.lease_expires_at_ms,
        "accepted": sorted(accepted),
        "missing": list(map(list, b.missing.items)),
        "identities": sorted(b.identities),
        "payload": sorted(b.frames),
        "live_payload": sorted(b.frames),
        "rejected": all_rejected,
        "invalid_timestamp_ranges": [r[:2] for r in all_rejected if r[2] == "invalid_timestamp"],
        "ack": b.resolved_next_sequence,
        "rejections": all_rejected,
        "accepted_new": sorted(set(accepted) - initial_accepted),
        "stored": [
            [seq, f.source_timestamp_ms, f.payload.hex()] for seq, f in sorted(b.frames.items())
        ],
        "unresolved": [
            [a, z]
            for a, z in Ranges(((0, b.announced_next_sequence),))
            .excluding(b.accepted.union(b.missing))
            .items
        ],
        "member_deadline_ms": h.member.last_valid_inbound_ms + 3000,
        "last_request_seq": h.member.last_request_seq,
        "grant_count": h.channel.next_burst_index,
        "produced": case["setup"].get("produced"),
        "B_not_elapsed": h.now <= b.burst_deadline_ms,
        "refused": bool(seen["errors"]),
    }
    if seen["errors"]:
        observed.update(error=seen["errors"][-1], rejection=seen["errors"][-1])
    if seen["replays"]:
        observed.update(
            replayed_lease=seen["replays"][0][3], last_replay_state=seen["replays"][-1][2]
        )
        available = [t for t, denial, _, _ in seen["replays"] if denial is None]
        unavailable = [t for t, denial, _, _ in seen["replays"] if denial == "result_unavailable"]
        if available:
            observed["available_at"] = available[-1]
        if unavailable:
            observed["unavailable_at"] = unavailable[-1]
    for at, (state, endpoint) in seen["ticks"].items():
        observed[f"P_at_{at}"] = endpoint
        if state == "open":
            observed["open_at"] = at
    if seen["rejected"] and seen["rejected"][0]:
        observed["first_rejection"] = seen["rejected"][0][0][2]
    if len(seen["rejected"]) > 1:
        observed["second_rejections"] = seen["rejected"][1]
    reader.assert_observation(case["expect"], {k: observed[k] for k in case["expect"]}, case["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id",
    [
        "membership_at",
        "membership_after",
        "cancel_before_request",
        "request_capacity",
        "floor_arbitration",
        "eligibility",
        "fenced_callbacks",
    ],
)
async def test_membership_request_trace(case_id):
    case = reader.case("traces.json", case_id)
    h = Harness()
    await h.join()
    if case_id.startswith("membership_"):
        await h.registry.transport_lost(h.member, "t1", 12000)
        result = await h.registry.resume(
            token=h.token, generation=2, transport_id="t2", now_ms=case["steps"][-1]["at_ms"]
        )
        observed = {
            "resumed": result.accepted,
            "deadline_after": h.member.last_valid_inbound_ms + 3000,
        }
    elif case_id == "cancel_before_request":
        await h.registry.cancel_request(h.member, 1, 7, 10000)
        h.now = 10001
        result = await h.request(7)
        await h.registry.cancel_request(h.member, 1, 2, 10002)
        observed = {
            "last_request_seq": h.member.last_request_seq,
            "denial": result.denial_reason,
            "grant_count": h.channel.next_burst_index,
        }
    elif case_id == "request_capacity":
        h.registry.channel_audio_limit = 0
        with pytest.raises(ServerBusy) as error:
            await h.request()
        observed = {
            "last_request_seq": h.member.last_request_seq,
            "grant_count": h.channel.next_burst_index,
            "error": error.value.code,
        }
    elif case_id == "fenced_callbacks":
        token = h.token
        for generation in (2, 3):
            result = await h.registry.resume(
                token=token,
                generation=generation,
                transport_id=f"t{generation}",
                now_ms=10000 + generation - 2,
            )
            assert result.accepted
        await h.registry.transport_lost(h.member, "t1", 10003)
        with pytest.raises(NotJoined):
            await h.registry.intentional_leave(h.member, 10003, 1)
        assert h.token == token and h.member.transport_id == "t3"
        observed = {
            "attempt_generations": [2, 3],
            "token": "opaque",
            "active_generation": h.member.generation,
        }
    else:
        _, other, _ = await h.registry.fresh_join("ROOM", "t2", 10000)
        sample = await h.sample()
        result = await h.registry.request_floor(
            member=h.member, generation=1, request_seq=1, clock_sample=sample, now_ms=10000
        )
        if case_id == "floor_arbitration":
            await h.registry.record_pong(other, 1, 1, 10000, 10000, 10000)
            refused = await h.registry.request_floor(
                member=other, generation=1, request_seq=1, clock_sample=sample, now_ms=10000
            )
            observed = {
                "grants": int(result.created),
                "denials": [refused.denial_reason],
                "next_burst_index": h.channel.next_burst_index,
            }
        else:
            _, late, _ = await h.registry.fresh_join("ROOM", "t3", 10001)
            await h.registry.intentional_leave(other, 10002, 1)
            assert result.burst.eligible_member_ids == {other.member_id}
            assert h.channel.current_burst.owner_member_id == h.member.member_id
            observed = {
                "recipients": ["listener"],
                "floor_owner": "owner",
                "late_eligible": late.member_id in result.burst.eligible_member_ids,
            }
    reader.assert_observation(case["expect"], observed, case_id)


@pytest.mark.parametrize(
    "case_id",
    [
        "clock_even",
        "clock_odd",
        "clock_reject_order",
        "clock_reject_negative_rtt",
        "clock_reject_duration",
    ],
)
def test_clock_trace(case_id):
    case = reader.case("traces.json", case_id)
    values = case["setup"].get("sample", case["steps"][0].get("sample") if case["steps"] else None)
    sample = ClockSample("t1", 1, *values)
    if "reject" in case_id:
        with pytest.raises(ValueError):
            sample.mapping(AudioPolicy())
    else:
        mapping = sample.mapping(AudioPolicy())
        assert mapping.offset_ms == case["expect"]["offset_ms"]
        assert mapping.error_ms == case["expect"]["error_ms"]


@pytest.mark.asyncio
async def test_policy_resume_and_wrong_transport_sample():
    h = Harness()
    await h.grant()
    original_mapping = h.burst.mapping
    result = await h.registry.resume(token=h.token, generation=7, transport_id="new", now_ms=11000)
    assert result.accepted and result.member.generation == 7 and result.fenced_transport_id == "t1"
    assert asdict(h.registry.audio_policy) == reader.load("policy.json")
    h.now = 11001
    assert (await h.request()).burst is h.burst
    assert (await h.request(2)).denial_reason == "clock_sync_required"
    assert h.burst.mapping is original_mapping and h.burst.lease_expires_at_ms == 13000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id",
    [
        "clock_reject_order",
        "clock_reject_negative_rtt",
        "clock_reject_duration",
        "clock_reject_transport",
    ],
)
async def test_clock_request_trace(case_id):
    case = reader.case("traces.json", case_id)
    h = Harness()
    await h.join(4000)
    step = case["steps"][0]
    # A recorded pong is input to this operation; malformed clock-order records
    # exercise the domain's defensive validation, not a clock implementation.
    sample = ClockSample(step["sample_transport"], 1, *step["sample"])
    h.member.pongs.append(sample)
    result = await h.registry.request_floor(
        member=h.member,
        generation=1,
        request_seq=1,
        clock_sample={"id": 1, "client_receive_ms": sample.c4},
        now_ms=4000,
    )
    assert {"denial": result.denial_reason} == case["expect"]
