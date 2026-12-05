# Checks valid defaults and rejection of unsafe session-capacity settings.
import pytest
from pydantic import ValidationError

from app.settings import Settings


def test_defaults_are_valid() -> None:
    settings = Settings()
    assert settings.max_channel_participants == 12
    assert settings.max_active_sessions == 180
    policy = settings.audio_policy
    assert (
        policy.audio_lifetime_ms, policy.group_frames, policy.initial_lease_ms,
        policy.active_lease_ms, policy.max_burst_ms, policy.resume_window_ms,
    ) == (5000, 3, 3000, 3000, 60000, 3000)
    assert (policy.max_frames, policy.group_wait_ms, policy.heartbeat_interval_ms,
            policy.pong_timeout_ms) == (3000, 40, 500, 1000)


def test_diagnostics_storage_default_can_be_increased_by_environment(monkeypatch) -> None:
    monkeypatch.delenv("DIAGNOSTICS_MAX_STORAGE_BYTES", raising=False)
    assert Settings().diagnostics_max_storage_bytes == 1_073_741_824

    monkeypatch.setenv("DIAGNOSTICS_MAX_STORAGE_BYTES", "2147483648")
    assert Settings().diagnostics_max_storage_bytes == 2_147_483_648


def test_environment_can_override_each_v5_field(monkeypatch) -> None:
    for name, value in {
        "AUDIO_LIFETIME_MS": "4500", "GROUP_FRAMES": "4", "INITIAL_LEASE_MS": "2200",
        "ACTIVE_LEASE_MS": "3400", "MAX_BURST_MS": "64000", "RESUME_WINDOW_MS": "2501",
    }.items():
        monkeypatch.setenv(name, value)
    policy = Settings().audio_policy
    assert (
        policy.audio_lifetime_ms, policy.group_frames, policy.initial_lease_ms,
        policy.active_lease_ms, policy.max_burst_ms, policy.resume_window_ms,
    ) == (4500, 4, 2200, 3400, 64000, 2501)
    assert (policy.max_frames, policy.group_wait_ms, policy.heartbeat_interval_ms,
            policy.pong_timeout_ms) == (3200, 60, 417, 834)


@pytest.mark.parametrize("value", [0, -1])
def test_session_limits_reject_unsafe_values(value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(max_active_sessions=value)
