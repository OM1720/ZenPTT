"""Loads environment settings and enforces reviewed ceilings and cross-setting invariants."""

# Validates environment overrides and builds the audio policy shared by all sessions.

from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .protocol import (
    AudioPolicy,
    DEFAULT_AUDIO_LIFETIME_MS,
    DEFAULT_GROUP_FRAMES,
    DEFAULT_LEASE_AND_RESUME_MS,
    DEFAULT_MAX_BURST_MS,
)

from .security_constants import (
    DIAGNOSTICS_MAX_BODY_BYTES,
    DIAGNOSTICS_MAX_CONCURRENT_SAVES,
    DIAGNOSTICS_MAX_UPLOADS_PER_CLIENT_PER_MINUTE,
    DIAGNOSTICS_MAX_UPLOADS_PER_MINUTE,
    MAX_ACTIVE_SESSIONS,
    MAX_ACTIVE_SESSIONS_PER_CLIENT_IP,
    MAX_AUDIO_MESSAGES_PER_SECOND,
    MAX_CHANNEL_CODE_LENGTH,
    MAX_CHANNEL_PARTICIPANTS,
    MAX_CONTROL_MESSAGES_PER_SECOND,
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", extra="ignore")

    max_channel_code_length: int = Field(
        default=MAX_CHANNEL_CODE_LENGTH,
        ge=1,
        le=MAX_CHANNEL_CODE_LENGTH,
    )
    max_channel_participants: int = Field(
        default=MAX_CHANNEL_PARTICIPANTS,
        ge=1,
        le=MAX_CHANNEL_PARTICIPANTS,
    )
    audio_lifetime_ms: int = DEFAULT_AUDIO_LIFETIME_MS
    group_frames: int = DEFAULT_GROUP_FRAMES
    initial_lease_ms: int = DEFAULT_LEASE_AND_RESUME_MS
    active_lease_ms: int = DEFAULT_LEASE_AND_RESUME_MS
    max_burst_ms: int = DEFAULT_MAX_BURST_MS
    resume_window_ms: int = DEFAULT_LEASE_AND_RESUME_MS
    max_active_sessions: int = Field(
        default=MAX_ACTIVE_SESSIONS,
        ge=1,
        le=MAX_ACTIVE_SESSIONS,
    )
    max_active_sessions_per_client_ip: int = Field(
        default=MAX_ACTIVE_SESSIONS_PER_CLIENT_IP,
        ge=1,
        le=MAX_ACTIVE_SESSIONS_PER_CLIENT_IP,
    )
    max_control_messages_per_second: int = Field(
        default=MAX_CONTROL_MESSAGES_PER_SECOND,
        ge=1,
        le=MAX_CONTROL_MESSAGES_PER_SECOND,
    )
    max_audio_messages_per_second: int = Field(
        default=MAX_AUDIO_MESSAGES_PER_SECOND,
        ge=1,
        le=MAX_AUDIO_MESSAGES_PER_SECOND,
    )
    diagnostics_directory: Path = Path("/data/diagnostics")
    diagnostics_max_body_bytes: int = Field(
        default=DIAGNOSTICS_MAX_BODY_BYTES,
        ge=1,
        le=DIAGNOSTICS_MAX_BODY_BYTES,
    )
    diagnostics_max_storage_bytes: int = Field(default=1_073_741_824, ge=1)
    diagnostics_max_uploads_per_minute: int = Field(
        default=DIAGNOSTICS_MAX_UPLOADS_PER_MINUTE,
        ge=1,
        le=DIAGNOSTICS_MAX_UPLOADS_PER_MINUTE,
    )
    diagnostics_max_uploads_per_client_per_minute: int = Field(
        default=DIAGNOSTICS_MAX_UPLOADS_PER_CLIENT_PER_MINUTE,
        ge=1,
        le=DIAGNOSTICS_MAX_UPLOADS_PER_CLIENT_PER_MINUTE,
    )
    diagnostics_max_concurrent_saves: int = Field(
        default=DIAGNOSTICS_MAX_CONCURRENT_SAVES,
        ge=1,
        le=DIAGNOSTICS_MAX_CONCURRENT_SAVES,
    )
    releases_directory: Path = Path("/data/releases")
    log_level: str = "INFO"

    @model_validator(mode="after")
    def validate_security_limits(self) -> "Settings":
        self.audio_policy
        if self.max_active_sessions_per_client_ip > self.max_active_sessions:
            raise ValueError("per-client session limit exceeds global session limit")
        if (
            self.diagnostics_max_uploads_per_client_per_minute
            > self.diagnostics_max_uploads_per_minute
        ):
            raise ValueError("per-client diagnostics limit exceeds global diagnostics limit")
        return self

    @property
    def audio_policy(self) -> AudioPolicy:
        return AudioPolicy(self.audio_lifetime_ms, self.group_frames, self.initial_lease_ms,
                           self.active_lease_ms, self.max_burst_ms, self.resume_window_ms)
