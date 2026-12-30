from __future__ import annotations

from datetime import datetime
from ipaddress import IPv4Address, ip_address

from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator


STREAM_URL_SCHEMES = {
    "http",
    "https",
    "rtmp",
    "rtmps",
    "rtsp",
    "rtsps",
    "udp",
    "rtp",
}
MULTICAST_STREAM_SCHEMES = {"udp", "rtp"}


def validate_stream_url(value: str) -> str:
    cleaned = value.strip()
    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in STREAM_URL_SCHEMES:
        raise ValueError(
            "stream URL must use http, https, rtmp, rtmps, rtsp, rtsps, udp or rtp"
        )
    if scheme not in MULTICAST_STREAM_SCHEMES:
        return cleaned

    if parts.password is not None or parts.username not in {None, ""}:
        raise ValueError("UDP/RTP multicast URL must not contain credentials")
    try:
        destination = ip_address(parts.hostname or "")
        port = parts.port
    except ValueError as exc:
        raise ValueError("UDP/RTP multicast URL must contain a valid address and port") from exc
    if not isinstance(destination, IPv4Address) or not destination.is_multicast:
        raise ValueError("UDP/RTP destination must be an IPv4 multicast address")
    if port is None:
        raise ValueError("UDP/RTP multicast URL must contain a port")
    if parts.path not in {"", "/"} or parts.query or parts.fragment:
        raise ValueError("UDP/RTP multicast URL must not contain a path, query or fragment")
    return f"{scheme}://{destination}:{port}"


class HubPlayerProgress(BaseModel):
    count: int = 0
    at: datetime
    position: float | None = None
    stalled_seconds: float = 0.0


class HubPlayerState(BaseModel):
    status: str = "unknown"
    stream_id: str | None = None
    url: str | None = None
    source_role: Literal["main", "fallback"] | None = None
    started_at: datetime | None = None
    updated_at: datetime
    progress: HubPlayerProgress | None = None


class HubDeviceStatus(BaseModel):
    device_id: str
    hostname: str
    ip_addresses: list[str]
    player_service: str
    player: HubPlayerState
    config_revision: int = Field(ge=0)
    cpu_percent: float | None = None
    memory_percent: float | None = None
    disk_percent: float
    disk_free_bytes: int
    log_usage_bytes: int
    uptime_seconds: int | None = None
    temperature_c: float | None = None
    timestamp: datetime


class HubHeartbeatPayload(BaseModel):
    device_id: str = Field(min_length=3, max_length=128)
    hostname: str = Field(min_length=1, max_length=255)
    agent_version: str = Field(min_length=1, max_length=40)
    agent_port: int = Field(ge=1, le=65535)
    status: HubDeviceStatus
    reported_config: "HubPlaylistConfig"
    stream_health: list["HubStreamHealth"] = Field(default_factory=list, max_length=50)


class HubHeartbeatResponse(BaseModel):
    ok: bool = True
    approved: bool
    heartbeat_interval_seconds: float
    desired_config: "HubPlaylistConfig | None" = None
    commands: list["HubCommand"] = Field(default_factory=list)


class HubStreamItem(BaseModel):
    id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_.-]+$")
    enabled: bool = True
    priority: bool = False
    fallback_enabled: bool = False
    fallback_url: str | None = Field(default=None, max_length=2_048)
    seconds: int = Field(default=20, ge=0, le=86_400)
    url: str = Field(min_length=8, max_length=2_048)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return validate_stream_url(value)

    @field_validator("fallback_url", mode="before")
    @classmethod
    def validate_fallback_url(cls, value: str | None) -> str | None:
        if value is not None and not isinstance(value, str):
            raise ValueError("fallback URL must be a string")
        return validate_stream_url(value) if value and value.strip() else None

    @model_validator(mode="after")
    def validate_fallback(self) -> "HubStreamItem":
        if self.fallback_enabled and not self.fallback_url:
            raise ValueError("fallback URL is required when fallback is enabled")
        if self.fallback_enabled and self.fallback_url == self.url:
            raise ValueError("fallback URL must differ from the main URL")
        return self


class HubAudioSettings(BaseModel):
    enabled: bool = False
    volume: int = Field(default=50, ge=0, le=100)
    output: Literal["auto", "hdmi", "usb"] = "auto"


class HubPlaylistDraft(BaseModel):
    default_seconds: int = Field(default=20, ge=0, le=86_400)
    streams: list[HubStreamItem] = Field(default_factory=list, max_length=50)
    audio: HubAudioSettings = Field(default_factory=HubAudioSettings)

    @model_validator(mode="after")
    def unique_stream_ids(self) -> "HubPlaylistDraft":
        ids = [stream.id for stream in self.streams]
        if len(ids) != len(set(ids)):
            raise ValueError("stream IDs must be unique")
        if sum(stream.priority for stream in self.streams) > 1:
            raise ValueError("only one priority stream is allowed per device")
        return self


class HubPlaylistConfig(HubPlaylistDraft):
    revision: int = Field(ge=0)


class StreamLibraryDraft(BaseModel):
    id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_.-]+$")
    seconds: int = Field(default=20, ge=0, le=86_400)
    url: str = Field(min_length=8, max_length=2_048)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return validate_stream_url(value)


class StreamLibraryItem(StreamLibraryDraft):
    created_at: datetime
    updated_at: datetime


class StreamLibraryImportRequest(BaseModel):
    items: list[dict[str, Any]] = Field(min_length=1, max_length=500)


class StreamLibraryImportError(BaseModel):
    index: int = Field(ge=0)
    id: str | None = None
    message: str


class StreamLibraryImportResult(BaseModel):
    imported: list[StreamLibraryItem] = Field(default_factory=list)
    errors: list[StreamLibraryImportError] = Field(default_factory=list)


class StreamLibraryDeleteRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)

    @field_validator("ids")
    @classmethod
    def clean_ids(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values if value.strip()]
        if not cleaned:
            raise ValueError("at least one stream ID is required")
        if len(cleaned) != len(set(cleaned)):
            raise ValueError("stream IDs must be unique")
        return cleaned


class StreamLibraryDeleteResult(BaseModel):
    deleted: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)


class HubStreamHealth(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=8, max_length=2_048)
    enabled: bool
    ok: bool
    status_code: int | None = None
    latency_ms: int = Field(ge=0)
    error: str | None = Field(default=None, max_length=500)
    checked_at: datetime


class HubStreamHealthView(HubStreamHealth):
    """A probe result as the panel should show it, judged on the Hub clock."""

    state: Literal["ok", "failing", "standby", "stale", "disabled"]
    age_seconds: float | None = None


class DeviceHealthIssue(BaseModel):
    code: str
    level: Literal["info", "warn", "bad"]
    detail: str | None = None


class DeviceStreamState(BaseModel):
    id: str | None = None
    state: Literal["ok", "failing", "standby", "stale", "disabled"]
    age_seconds: float | None = None
    priority: bool = False


class DeviceHealth(BaseModel):
    level: Literal["ok", "warn", "bad"] = "ok"
    issues: list[DeviceHealthIssue] = Field(default_factory=list)
    seconds_since_heartbeat: float = 0.0
    clock_offset_seconds: float | None = None
    player_status: str = "unknown"
    player_state_age_seconds: float | None = None
    streams_ok: int = 0
    streams_failing: int = 0
    streams_standby: int = 0
    streams_stale: int = 0
    streams: list[DeviceStreamState] = Field(default_factory=list)


class SourceDevice(BaseModel):
    device_id: str
    name: str
    stream_id: str | None = None
    priority: bool = False
    state: Literal["ok", "failing", "standby", "stale", "unknown", "offline"]
    age_seconds: float | None = None
    playing: bool = False
    on_fallback: bool = False


class SourceRecord(BaseModel):
    url: str
    ids: list[str]
    verdict: Literal["down", "partial", "unknown", "standby", "ok"]
    device_count: int
    playing_count: int
    counts: dict[str, int]
    devices: list[SourceDevice]


class HubUpdateSpec(BaseModel):
    version: str
    sha256: str
    size: int


class HubCommand(BaseModel):
    command_id: str
    command: Literal["player_restart", "reboot", "hub_url_change", "update"]
    hub_url: str | None = None
    update: HubUpdateSpec | None = None
    created_at: datetime


class DeviceUpdateRecord(HubUpdateSpec):
    file_count: int
    commit: str | None = None
    uploaded_at: datetime
    devices_on_version: int = 0
    devices_total: int = 0


class UpdateRolloutRequest(BaseModel):
    device_ids: list[str] = Field(min_length=1, max_length=200)
    reason: str | None = Field(default=None, max_length=200)


class UpdateRolloutResult(BaseModel):
    device_id: str
    name: str
    ok: bool
    detail: str


class UpdateDeviceStatus(BaseModel):
    device_id: str
    name: str
    agent_version: str
    online: bool
    capable: bool
    on_version: bool
    command_status: str | None = None
    command_age_seconds: float | None = None
    command_message: str | None = None


class HubCommandRequest(BaseModel):
    command: Literal["player_restart", "reboot", "hub_url_change"]
    hub_url: str | None = None
    reason: str | None = Field(default=None, max_length=200)

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value: str | None) -> str | None:
        cleaned = (value or "").strip()
        return cleaned or None

    @model_validator(mode="after")
    def validate_command_payload(self) -> "HubCommandRequest":
        if self.command == "hub_url_change":
            self.hub_url = validate_hub_url(self.hub_url)
        elif self.hub_url is not None:
            raise ValueError("hub_url is only valid for hub_url_change")
        return self


def validate_hub_url(value: str | None) -> str:
    if not value:
        raise ValueError("hub_url is required")
    cleaned = value.strip().rstrip("/")
    parts = urlsplit(cleaned)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.path
        or parts.query
        or parts.fragment
    ):
        raise ValueError("hub_url must be an HTTP(S) origin without credentials or path")
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError("hub_url contains an invalid port") from exc
    return cleaned


class HubUrlMigrationRequest(BaseModel):
    hub_url: str

    @field_validator("hub_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return validate_hub_url(value)


class HubCommandResult(BaseModel):
    ok: bool
    message: str = Field(max_length=500)


class HubConfigResult(HubCommandResult):
    revision: int = Field(ge=1)


class DeviceRecord(BaseModel):
    device_id: str
    hostname: str
    display_name: str | None = None
    agent_version: str
    agent_port: int
    ip_addresses: list[str]
    player_service: str
    player_status: str
    current_stream_id: str | None = None
    current_stream_url: str | None = None
    current_source_role: Literal["main", "fallback"] | None = None
    config_revision: int
    desired_revision: int | None = None
    config_sync_status: str | None = None
    cpu_percent: float | None = None
    memory_percent: float | None = None
    disk_percent: float
    disk_free_bytes: int
    log_usage_bytes: int
    uptime_seconds: int | None = None
    temperature_c: float | None = None
    approved: bool
    online: bool
    first_seen: datetime
    last_seen: datetime
    health: DeviceHealth = Field(default_factory=DeviceHealth)


class ApprovalResult(BaseModel):
    ok: bool
    device_id: str
    approved: bool


class DeviceNameUpdate(BaseModel):
    display_name: str | None = Field(default=None, max_length=80)

    @field_validator("display_name")
    @classmethod
    def clean_display_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class HubCommandRecord(HubCommand):
    device_id: str
    status: str
    reason: str | None = None
    expires_at: datetime | None = None
    age_seconds: float | None = None
    delivered_at: datetime | None = None
    completed_at: datetime | None = None
    result_message: str | None = None


class AdminSessionRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=8, max_length=128)


class AdminSessionResponse(BaseModel):
    ok: bool = True


class AdminProfile(BaseModel):
    username: str


class AdminCredentialsUpdate(BaseModel):
    current_password: str = Field(min_length=8, max_length=128)
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    new_password: str = Field(min_length=8, max_length=128)
