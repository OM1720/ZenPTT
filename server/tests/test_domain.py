"""Domain protections; v5 lifecycle replacements are in test_protocol_v5_state.py."""

from copy import deepcopy

import pytest

from app.domain import (
    AudioRejected,
    ChannelFull,
    ChannelRegistry,
    InvalidChannel,
    NotJoined,
    Ranges,
    ServerBusy,
    normalize_channel_code,
)
from app.protocol import AudioPolicy
from tests.test_protocol_v5_state import Harness


@pytest.mark.asyncio
async def test_sparse_append_and_exact_duplicate_are_idempotent():
    h = Harness()
    await h.grant()
    assert len((await h.media(2, [10000], ["cc"])).added) == 1
    assert h.burst.resolved_next_sequence == 0
    assert len((await h.media(0, [10000, 10000], ["aa", "bb"])).added) == 2
    assert h.burst.resolved_next_sequence == 3
    assert (await h.media(0, [10000, 10000], ["aa", "bb"])).added == ()
    assert sorted(h.burst.frames) == [0, 1, 2]


@pytest.mark.asyncio
async def test_mixed_expired_envelope_remains_atomic_on_payload_conflict():
    h = Harness()
    await h.grant()
    await h.media(0, [10000])
    await h.ping(12000)
    await h.ping(14000)
    h.now = 16000
    await h.registry.advance_deadlines(h.now)
    before = deepcopy(h.burst)
    with pytest.raises(AudioRejected, match="payload_mismatch"):
        await h.media(0, [10000, 11001], ["bb", "cc"])
    assert h.burst == before


@pytest.mark.asyncio
async def test_normal_channel_capacity_is_checked_before_membership_mutation():
    h = Harness()
    await h.join()
    for index in range(11):
        await h.registry.fresh_join("ROOM", f"listener-{index}", h.now)
    members = list(h.channel.members)
    revision = h.channel.revision
    with pytest.raises(ChannelFull):
        await h.registry.fresh_join("ROOM", "excess", 10000)
    assert list(h.channel.members) == members and len(members) == 12
    assert h.channel.revision == revision and len(h.registry.members_by_token) == 12


@pytest.mark.asyncio
async def test_stored_frame_keeps_server_receive_timestamp():
    h = Harness()
    await h.grant()
    h.now = 10020
    result = await h.media(0, [10000])
    assert result.added[0].received_at_ms == 10020
    assert result.added[0].source_timestamp_ms == 10000


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["channel_audio_limit", "global_audio_limit"])
async def test_mixed_envelope_reservation_covers_both_limits(limit):
    h = Harness()
    await h.grant()
    before = deepcopy(h.burst)
    setattr(h.registry, limit, h.registry.global_retained_bytes)
    h.now = 10020
    with pytest.raises(AudioRejected, match="server_busy"):
        await h.media(0, [9988, 10000, 10032])
    assert h.burst == before
    assert h.member.last_valid_inbound_ms == 10020
    assert h.channel.retained_bytes == h.registry.global_retained_bytes


@pytest.mark.asyncio
async def test_heartbeat_expires_live_payload_and_settles_only_the_new_gap(monkeypatch):
    h = Harness()
    await h.grant()
    await h.media(0, [10000, 10000])
    h.now = 10020
    await h.media(3, [10020, 10020])
    await h.ping(12500)
    await h.ping(15000)
    burst = h.burst
    charged = h.channel.retained_bytes
    payload_bytes = sum(frame.accounted_bytes for frame in burst.frames.values())
    settled = []
    settle_to = burst.settle_to

    def record_settlement(end):
        settled.append(end)
        settle_to(end)

    monkeypatch.setattr(burst, "settle_to", record_settlement)
    await h.registry.record_pong(h.member, 1, 2, 15020, 15020, 15020)
    assert set(burst.frames) == {3, 4}  # Exactly H old, still available.
    await h.registry.record_pong(h.member, 1, 3, 15021, 15021, 15021)
    assert settled == [5]
    assert not burst.frames
    assert burst.resolved_next_sequence == 5
    assert 2 in burst.missing and 2 not in burst.accepted
    assert set(burst.identities) == {0, 1, 3, 4}
    assert h.channel.retained_bytes == h.registry.global_retained_bytes == charged - payload_bytes


@pytest.mark.asyncio
async def test_full_burst_storage_and_capacity_defaults():
    h = Harness()
    h.registry = ChannelRegistry(audio_policy=AudioPolicy(audio_lifetime_ms=60_000))
    await h.grant()
    assert h.registry.channel_audio_limit == 8 * 1024**2
    assert h.registry.global_audio_limit == 160 * 1024**2
    assert h.channel.retained_bytes == 6272
    # A long retention window permits a full burst to be retained at once.
    payload = "ab" * 1275
    for first in range(0, 3000, 3):
        await h.media(first, [10000] * 3, [payload] * 3)
    assert h.burst.resolved_next_sequence == 3000
    assert h.channel.retained_bytes == h.registry.global_retained_bytes == 6_327_272


@pytest.mark.asyncio
async def test_media_budget_refills_and_survives_resume_without_charging_replay():
    h = Harness()
    await h.grant()
    for first in range(0, 300, 50):
        assert len((await h.media(first, [h.now] * 50)).added) == 50
    before = deepcopy(h.burst)
    resumed = await h.registry.resume(
        token=h.token, generation=2, transport_id="resumed", now_ms=h.now
    )
    assert resumed.member is h.member
    assert (await h.media(0, [h.now])).added == ()
    with pytest.raises(AudioRejected, match="server_busy"):
        await h.media(300, [h.now])
    assert h.burst == before
    h.now += 20
    assert len((await h.media(300, [h.now])).added) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["channel_audio_limit", "global_audio_limit"])
async def test_capacity_retry_after_expiry_uses_same_identity(limit):
    h = Harness()
    await h.grant()
    await h.media(0, [10000], ["ab" * 1275])
    # Allow one later one-byte frame (512 + 2*128 + 64 + 1 bytes).
    setattr(h.registry, limit, h.registry.global_retained_bytes + 833)
    h.now = 12500
    await h.media(1, [12500])
    h.now = 14000
    before = deepcopy(h.burst)
    with pytest.raises(AudioRejected, match="server_busy"):
        await h.media(2, [14000])
    assert h.burst == before
    h.now = 15000
    with pytest.raises(AudioRejected, match="server_busy"):
        await h.media(2, [14000])
    h.now = 15001
    await h.registry.advance_deadlines(h.now)
    assert len((await h.media(2, [14000])).added) == 1
    assert h.burst.resolved_next_sequence == 3


@pytest.mark.asyncio
async def test_range_owner_and_final_extent_protection():
    h = Harness()
    await h.grant()
    _, stranger, _ = await h.registry.fresh_join("ROOM", "other", h.now)
    await h.end(3)
    before = deepcopy(h.burst)
    with pytest.raises(AudioRejected, match="unknown_burst"):
        await h.media(0, [10000], member=stranger)
    with pytest.raises(AudioRejected, match="invalid_range"):
        await h.media(2, [10000, 10000])
    with pytest.raises(AudioRejected, match="invalid_range"):
        await h.skip(4)
    with pytest.raises(AudioRejected, match="invalid_range"):
        await h.end(2)
    assert h.burst == before


@pytest.mark.asyncio
async def test_duplicate_and_eviction_accounting_never_erases_receipt():
    h = Harness()
    await h.grant()
    base = h.channel.retained_bytes
    await h.media(0, [10000])
    assert h.channel.retained_bytes > base
    after = h.channel.retained_bytes
    await h.media(0, [10000])
    assert h.channel.retained_bytes == after
    await h.ping(12000)
    await h.ping(14000)
    h.now = 15001
    await h.registry.advance_deadlines(h.now)
    assert h.burst.frames == {} and 0 in h.burst.accepted
    assert base < h.channel.retained_bytes < after
    assert h.registry.global_retained_bytes == h.channel.retained_bytes
    await h.end(1)
    await h.ping(17000)
    await h.registry.advance_deadlines(18002)
    assert h.channel.retained_bytes == h.registry.global_retained_bytes == 0
    assert h.member.last_request_seq == 1


@pytest.mark.asyncio
async def test_cancel_and_departure_seal_all_owned_bursts_without_deleting_payload():
    h = Harness()
    await h.grant()
    await h.media(0, [10000])
    await h.end(3)
    first = h.burst
    result = await h.registry.request_floor(
        member=h.member,
        generation=1,
        request_seq=2,
        clock_sample={"id": 1, "client_receive_ms": 10020},
        now_ms=10000,
    )
    h.burst = result.burst
    await h.media(0, [10000])
    await h.registry.intentional_leave(h.member, 11000, 1)
    for burst in (first, h.burst):
        assert burst.result == "session_lost" and list(burst.frames) == [0]
        assert burst.resolved_next_sequence == burst.announced_next_sequence
    assert first.released_at_ms == 10000 and h.burst.released_at_ms == 11000
    assert first.release_reason == "released" and h.burst.release_reason == "member_left"


@pytest.mark.asyncio
async def test_outcome_reservation_and_denial_cache_do_not_evict_promises():
    h = Harness()
    await h.join()
    h.registry.channel_audio_limit = 2048
    sample = await h.sample()
    result = await h.registry.request_floor(
        member=h.member, generation=1, request_seq=1, clock_sample=sample, now_ms=10000
    )
    assert result.denial_reason == "server_busy" and h.member.last_request_seq == 1
    assert (await h.request()).denial_reason == "server_busy"
    with pytest.raises(ServerBusy):
        await h.request(2)
    assert h.member.last_request_seq == 1 and len(h.channel.outcomes) == 1


@pytest.mark.asyncio
async def test_compact_skip_and_timer_ranges_stay_inside_reserved_nodes():
    h = Harness()
    await h.grant()
    for seq in range(1, 50, 2):
        await h.media(seq, [10000])
    budget = h.channel.retained_bytes
    await h.skip(3000)
    assert len(h.burst.missing.items) == 26
    assert h.burst.resolved_next_sequence == 3000
    assert h.channel.retained_bytes == budget
    assert (
        len(h.burst.accepted.items) + len(h.burst.missing.items) <= 2 * len(h.burst.identities) + 1
    )
    assert Ranges().add(0, 0xFFFFFFFF).items == ((0, 0xFFFFFFFF),)


@pytest.mark.asyncio
async def test_denied_request_and_invalid_sample_replay_are_stable():
    h = Harness()
    await h.grant()
    denied = await h.request(2)
    assert denied.denial_reason == "clock_sync_required"
    h.member.pongs.clear()
    assert (await h.request(2)) == denied
    assert (await h.request(1)).burst is h.burst


@pytest.mark.asyncio
async def test_expired_on_arrival_and_missing_replay_never_renew_or_resurrect():
    h = Harness()
    await h.grant()
    await h.ping(12000)
    await h.ping(14000)
    h.now = 16000
    result = await h.media(1, [10000])
    assert result.rejections == ((1, 2, "expired"),)
    assert h.burst.missing.items == ((0, 2),) and h.burst.frames == {}
    assert (await h.media(1, [10000])).rejections == ()
    await h.end(2)
    assert h.burst.result == "partial"
    snapshot = deepcopy(h.burst)
    assert (await h.media(0, [9999])).rejections == ()
    assert h.burst == snapshot


@pytest.mark.asyncio
async def test_lifetime_boundaries_without_nominal_sequence_age():
    h = Harness()
    await h.grant()
    await h.media(0, [10000])
    await h.ping(12000)
    await h.ping(14000)
    for at in (14999, 15000):
        await h.registry.advance_deadlines(at)
        assert h.burst.frames[0].payload == b"\xaa"
    await h.registry.advance_deadlines(15001)
    assert h.burst.frames == {} and 0 in h.burst.accepted


@pytest.mark.asyncio
async def test_role_validation_preserves_opaque_source_bytes():
    h = Harness()
    await h.grant()
    result = await h.media(0, [10000], ["ff"])
    assert result.added[0].payload == b"\xff"
    await h.end(1)
    assert h.burst.result == "complete"


@pytest.mark.asyncio
async def test_echo_resume_eligibility_uses_ordinary_membership_identity():
    h = Harness()
    await h.join()
    _, listener, token = await h.registry.fresh_join("ROOM", "fixed-peer", 10000)
    sample = await h.sample()
    burst = (
        await h.registry.request_floor(
            member=h.member, generation=1, request_seq=1, clock_sample=sample, now_ms=10000
        )
    ).burst
    await h.registry.transport_lost(listener, "fixed-peer", 11000)
    resumed = await h.registry.resume(
        token=token, generation=2, transport_id="resumed", now_ms=12000
    )
    assert resumed.accepted and resumed.member is listener
    await h.registry.intentional_leave(listener, 12001, 2)
    _, replacement, _ = await h.registry.fresh_join("ROOM", "replacement", 12001)
    assert burst.eligible_member_ids == {listener.member_id}
    assert replacement.member_id not in burst.eligible_member_ids
    assert h.channel.current_burst is burst


@pytest.mark.asyncio
async def test_disconnected_expired_member_is_excluded_from_new_grant():
    h = Harness()
    await h.grant()
    _, peer, _ = await h.registry.fresh_join("ROOM", "peer", 10000)
    await h.registry.transport_lost(peer, "peer", 11000)
    await h.ping(12000)
    await h.registry.record_pong(h.member, 1, 2, 13001, 13001, 13001)
    result = await h.registry.request_floor(
        member=h.member,
        generation=1,
        request_seq=2,
        clock_sample={"id": 2, "client_receive_ms": 13001},
        now_ms=13001,
    )
    assert result.created and result.burst.eligible_member_ids == frozenset()
    assert peer.member_id not in h.channel.members


def test_channel_code_validation_is_strict() -> None:
    assert normalize_channel_code("room1") == "ROOM1"
    assert normalize_channel_code("446.00625") == "446.00625"
    assert normalize_channel_code("room.1") == "ROOM.1"
    assert normalize_channel_code("a.b.c") == "A.B.C"
    for invalid in (
        "",
        ".",
        "...",
        ".ROOM",
        "ROOM.",
        "ROOM..1",
        "WITH-DASH",
        "WITH SPACE",
        "WITH,COMMA",
    ):
        with pytest.raises(InvalidChannel):
            normalize_channel_code(invalid)
    with pytest.raises(InvalidChannel):
        normalize_channel_code("TOOLONG", max_length=4)


@pytest.mark.asyncio
async def test_dotted_channel_codes_share_one_channel() -> None:
    registry = ChannelRegistry(now_ms=lambda: 0)
    first, _, _ = await registry.fresh_join("room.1", "first")
    second, _, _ = await registry.fresh_join("ROOM.1", "second")

    assert first is second
    assert first.code == "ROOM.1"
    assert len(first.members) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("missing_channel", NotJoined),
        ("regular_channel", NotJoined),
        ("duplicate_bot", ChannelFull),
        ("full_channel", ChannelFull),
    ],
)
async def test_rejected_echo_join_preserves_membership(case: str, error: type[Exception]) -> None:
    registry = ChannelRegistry(now_ms=lambda: 0)
    code = "ROOM" if case == "regular_channel" else "ECHO"
    channel, owner, _ = await registry.fresh_join(code, "owner")
    channel_key = owner.channel_key
    if case in {"duplicate_bot", "full_channel"}:
        _, bot, _ = await registry.join_existing_echo(channel_key, "bot")
        if case == "duplicate_bot":
            await registry.remove_member(owner, now_ms=0)
        else:
            # Exercise capacity rejection independently of the duplicate-bot guard.
            bot.role = "client"
    if case == "missing_channel":
        channel_key = "missing"
    channels_before = registry.channels.copy()
    members_before, tokens_before = deepcopy((channel.members, registry.members_by_token))
    revision_before = channel.revision

    with pytest.raises(error):
        await registry.join_existing_echo(channel_key, "rejected")

    assert registry.channels == channels_before
    assert channel.members == members_before
    assert registry.members_by_token == tokens_before
    assert channel.revision == revision_before
