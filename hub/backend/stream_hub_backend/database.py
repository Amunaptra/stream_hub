from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .health import classify_streams, evaluate_device, parse_moment, summarize_sources
from .updates import inspect_package, update_capable, version_tuple
from .models import (
    DeviceHealth,
    DeviceRecord,
    HubCommand,
    HubCommandRecord,
    HubHeartbeatPayload,
    HubPlaylistConfig,
    HubPlaylistDraft,
    HubStreamHealthView,
    HubUpdateSpec,
    DeviceUpdateRecord,
    UpdateDeviceStatus,
    UpdateRolloutResult,
    SourceRecord,
    StreamLibraryDraft,
    StreamLibraryItem,
)


class DeviceAuthenticationError(ValueError):
    pass


class DeviceNotFoundError(KeyError):
    pass


class StreamLibraryConflictError(ValueError):
    pass


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _password_hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32
    ).hex()


def _streams_of(config_json: str | None) -> list[dict[str, object]]:
    if not config_json:
        return []
    try:
        streams = json.loads(config_json).get("streams", [])
    except (ValueError, AttributeError):
        return []
    return [item for item in streams if isinstance(item, dict)]


class HubDatabase:
    command_ttl_seconds = 600
    hub_url_command_ttl_seconds = 86_400
    update_command_ttl_seconds = 1_800

    def __init__(self, path: Path):
        self.path = path
        self.updates_dir = path.parent / "updates"

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def initialize(self, admin_username: str, admin_password: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS devices (
                    device_id TEXT PRIMARY KEY,
                    token_hash TEXT NOT NULL,
                    hostname TEXT NOT NULL,
                    display_name TEXT,
                    agent_version TEXT NOT NULL,
                    agent_port INTEGER NOT NULL,
                    ip_addresses_json TEXT NOT NULL,
                    player_service TEXT NOT NULL,
                    player_status TEXT NOT NULL,
                    current_stream_id TEXT,
                    current_stream_url TEXT,
                    config_revision INTEGER NOT NULL,
                    cpu_percent REAL,
                    memory_percent REAL,
                    disk_percent REAL NOT NULL,
                    disk_free_bytes INTEGER NOT NULL,
                    log_usage_bytes INTEGER NOT NULL,
                    uptime_seconds INTEGER,
                    temperature_c REAL,
                    approved INTEGER NOT NULL DEFAULT 0,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    raw_status_json TEXT NOT NULL
                )
                """
            )
            device_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(devices)").fetchall()
            }
            if "display_name" not in device_columns:
                connection.execute("ALTER TABLE devices ADD COLUMN display_name TEXT")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS desired_configs (
                    device_id TEXT PRIMARY KEY REFERENCES devices(device_id) ON DELETE CASCADE,
                    revision INTEGER NOT NULL,
                    config_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_message TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS reported_configs (
                    device_id TEXT PRIMARY KEY REFERENCES devices(device_id) ON DELETE CASCADE,
                    revision INTEGER NOT NULL,
                    config_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS commands (
                    command_id TEXT PRIMARY KEY,
                    device_id TEXT NOT NULL REFERENCES devices(device_id) ON DELETE CASCADE,
                    command TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    delivered_at TEXT,
                    completed_at TEXT,
                    result_message TEXT
                )
                """
            )
            command_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(commands)").fetchall()
            }
            if "command_payload" not in command_columns:
                connection.execute("ALTER TABLE commands ADD COLUMN command_payload TEXT")
            if "reason" not in command_columns:
                connection.execute("ALTER TABLE commands ADD COLUMN reason TEXT")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS device_updates (
                    version TEXT PRIMARY KEY,
                    sha256 TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    file_count INTEGER NOT NULL,
                    commit_id TEXT,
                    uploaded_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS stream_health (
                    device_id TEXT NOT NULL REFERENCES devices(device_id) ON DELETE CASCADE,
                    stream_id TEXT NOT NULL,
                    url TEXT NOT NULL,
                    enabled INTEGER NOT NULL,
                    ok INTEGER NOT NULL,
                    status_code INTEGER,
                    latency_ms INTEGER NOT NULL,
                    error TEXT,
                    checked_at TEXT NOT NULL,
                    PRIMARY KEY (device_id, stream_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS admin_credentials (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    username TEXT NOT NULL UNIQUE,
                    password_salt TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    session_secret TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS stream_library (
                    id TEXT PRIMARY KEY,
                    url TEXT NOT NULL UNIQUE,
                    seconds INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            existing = connection.execute(
                "SELECT 1 FROM admin_credentials WHERE singleton = 1"
            ).fetchone()
            if not existing:
                salt = secrets.token_bytes(16)
                connection.execute(
                    """
                    INSERT INTO admin_credentials (
                        singleton, username, password_salt, password_hash,
                        session_secret, updated_at
                    ) VALUES (1, ?, ?, ?, ?, ?)
                    """,
                    (
                        admin_username,
                        salt.hex(),
                        _password_hash(admin_password, salt),
                        secrets.token_hex(32),
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )

    def authenticate_admin(self, username: str, password: str) -> bool:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT username, password_salt, password_hash
                FROM admin_credentials WHERE singleton = 1
                """
            ).fetchone()
        if not row or not secrets.compare_digest(username, row["username"]):
            return False
        supplied = _password_hash(password, bytes.fromhex(row["password_salt"]))
        return secrets.compare_digest(supplied, row["password_hash"])

    def admin_session_identity(self) -> tuple[str, str]:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT username, session_secret
                FROM admin_credentials WHERE singleton = 1
                """
            ).fetchone()
        if not row:
            raise RuntimeError("administrator credentials are not initialized")
        return row["username"], row["session_secret"]

    def update_admin_credentials(
        self, current_password: str, username: str, new_password: str
    ) -> None:
        current_username, _ = self.admin_session_identity()
        if not self.authenticate_admin(current_username, current_password):
            raise PermissionError("current password is incorrect")
        salt = secrets.token_bytes(16)
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE admin_credentials
                SET username = ?, password_salt = ?, password_hash = ?,
                    session_secret = ?, updated_at = ?
                WHERE singleton = 1
                """,
                (
                    username,
                    salt.hex(),
                    _password_hash(new_password, salt),
                    secrets.token_hex(32),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def list_library_streams(self) -> list[StreamLibraryItem]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, url, seconds, created_at, updated_at
                FROM stream_library ORDER BY id COLLATE NOCASE
                """
            ).fetchall()
        return [StreamLibraryItem.model_validate(dict(row)) for row in rows]

    def upsert_library_stream(self, draft: StreamLibraryDraft) -> StreamLibraryItem:
        now = datetime.now(timezone.utc).isoformat()
        with self.connect() as connection:
            conflicting = connection.execute(
                "SELECT id FROM stream_library WHERE url = ? AND id <> ?",
                (draft.url, draft.id),
            ).fetchone()
            if conflicting:
                raise StreamLibraryConflictError(
                    f"URL is already registered as {conflicting['id']}"
                )
            connection.execute(
                """
                INSERT INTO stream_library (id, url, seconds, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    url=excluded.url,
                    seconds=excluded.seconds,
                    updated_at=excluded.updated_at
                """,
                (draft.id, draft.url, draft.seconds, now, now),
            )
            row = connection.execute(
                """
                SELECT id, url, seconds, created_at, updated_at
                FROM stream_library WHERE id = ?
                """,
                (draft.id,),
            ).fetchone()
        if not row:
            raise RuntimeError("stream library upsert failed")
        return StreamLibraryItem.model_validate(dict(row))

    def delete_library_stream(self, stream_id: str) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                "DELETE FROM stream_library WHERE id = ?", (stream_id,)
            )
        return cursor.rowcount > 0

    def delete_library_streams(self, stream_ids: list[str]) -> tuple[list[str], list[str]]:
        deleted: list[str] = []
        missing: list[str] = []
        with self.connect() as connection:
            for stream_id in stream_ids:
                cursor = connection.execute(
                    "DELETE FROM stream_library WHERE id = ?", (stream_id,)
                )
                (deleted if cursor.rowcount else missing).append(stream_id)
        return deleted, missing

    def upsert_heartbeat(self, payload: HubHeartbeatPayload, token: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        supplied_hash = _token_hash(token)
        status = payload.status
        with self.connect() as connection:
            existing = connection.execute(
                "SELECT token_hash, approved FROM devices WHERE device_id = ?",
                (payload.device_id,),
            ).fetchone()
            if existing and not secrets.compare_digest(existing["token_hash"], supplied_hash):
                raise DeviceAuthenticationError("device token mismatch")

            values = (
                payload.device_id,
                supplied_hash,
                payload.hostname,
                payload.agent_version,
                payload.agent_port,
                json.dumps(status.ip_addresses),
                status.player_service,
                status.player.status,
                status.player.stream_id,
                status.player.url,
                status.config_revision,
                status.cpu_percent,
                status.memory_percent,
                status.disk_percent,
                status.disk_free_bytes,
                status.log_usage_bytes,
                status.uptime_seconds,
                status.temperature_c,
                now,
                now,
                status.model_dump_json(),
            )
            connection.execute(
                """
                INSERT INTO devices (
                    device_id, token_hash, hostname, agent_version, agent_port,
                    ip_addresses_json, player_service, player_status,
                    current_stream_id, current_stream_url, config_revision,
                    cpu_percent, memory_percent, disk_percent, disk_free_bytes,
                    log_usage_bytes, uptime_seconds, temperature_c,
                    first_seen, last_seen, raw_status_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    hostname=excluded.hostname,
                    agent_version=excluded.agent_version,
                    agent_port=excluded.agent_port,
                    ip_addresses_json=excluded.ip_addresses_json,
                    player_service=excluded.player_service,
                    player_status=excluded.player_status,
                    current_stream_id=excluded.current_stream_id,
                    current_stream_url=excluded.current_stream_url,
                    config_revision=excluded.config_revision,
                    cpu_percent=excluded.cpu_percent,
                    memory_percent=excluded.memory_percent,
                    disk_percent=excluded.disk_percent,
                    disk_free_bytes=excluded.disk_free_bytes,
                    log_usage_bytes=excluded.log_usage_bytes,
                    uptime_seconds=excluded.uptime_seconds,
                    temperature_c=excluded.temperature_c,
                    last_seen=excluded.last_seen,
                    raw_status_json=excluded.raw_status_json
                """,
                values,
            )
            row = connection.execute(
                "SELECT approved FROM devices WHERE device_id = ?", (payload.device_id,)
            ).fetchone()
            connection.execute(
                """
                INSERT INTO reported_configs (device_id, revision, config_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    revision=excluded.revision,
                    config_json=excluded.config_json,
                    updated_at=excluded.updated_at
                """,
                (
                    payload.device_id,
                    payload.reported_config.revision,
                    payload.reported_config.model_dump_json(),
                    now,
                ),
            )
            connection.execute(
                "DELETE FROM stream_health WHERE device_id = ?", (payload.device_id,)
            )
            if payload.stream_health:
                connection.executemany(
                    """
                    INSERT INTO stream_health (
                        device_id, stream_id, url, enabled, ok, status_code,
                        latency_ms, error, checked_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            payload.device_id,
                            item.id,
                            item.url,
                            int(item.enabled),
                            int(item.ok),
                            item.status_code,
                            item.latency_ms,
                            item.error,
                            item.checked_at.isoformat(),
                        )
                        for item in payload.stream_health
                    ],
                )
            return bool(row["approved"])

    def stream_health(self, device_id: str) -> list[HubStreamHealthView]:
        with self.connect() as connection:
            device = connection.execute(
                "SELECT last_seen, raw_status_json FROM devices WHERE device_id = ?",
                (device_id,),
            ).fetchone()
            if not device:
                raise DeviceNotFoundError(device_id)
            reported = connection.execute(
                "SELECT config_json FROM reported_configs WHERE device_id = ?",
                (device_id,),
            ).fetchone()
            rows = connection.execute(
                """
                SELECT stream_id, url, enabled, ok, status_code, latency_ms,
                       error, checked_at
                FROM stream_health
                WHERE device_id = ?
                ORDER BY stream_id COLLATE NOCASE
                """,
                (device_id,),
            ).fetchall()
        last_seen = datetime.fromisoformat(device["last_seen"])
        status = json.loads(device["raw_status_json"])
        classified = classify_streams(
            streams=_streams_of(reported["config_json"] if reported else None),
            checks=[
                {
                    "id": row["stream_id"],
                    "enabled": bool(row["enabled"]),
                    "ok": bool(row["ok"]),
                    "checked_at": row["checked_at"],
                }
                for row in rows
            ],
            reported_at=parse_moment(status.get("timestamp")),
            seconds_since_heartbeat=(
                datetime.now(timezone.utc) - last_seen
            ).total_seconds(),
        )
        return [
            HubStreamHealthView(
                id=row["stream_id"],
                url=row["url"],
                enabled=bool(row["enabled"]),
                ok=bool(row["ok"]),
                status_code=row["status_code"],
                latency_ms=row["latency_ms"],
                error=row["error"],
                checked_at=datetime.fromisoformat(row["checked_at"]),
                state=item["state"],
                age_seconds=item["age_seconds"],
            )
            for row, item in zip(rows, classified)
        ]

    def authenticate_device(self, device_id: str, token: str) -> None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT token_hash FROM devices WHERE device_id = ?", (device_id,)
            ).fetchone()
        if not row or not secrets.compare_digest(row["token_hash"], _token_hash(token)):
            raise DeviceAuthenticationError("device token mismatch")

    def require_approved(self, device_id: str, connection: sqlite3.Connection) -> sqlite3.Row:
        row = connection.execute(
            "SELECT approved, config_revision FROM devices WHERE device_id = ?",
            (device_id,),
        ).fetchone()
        if not row:
            raise DeviceNotFoundError(device_id)
        if not row["approved"]:
            raise PermissionError("device approval required")
        return row

    def set_desired_config(
        self, device_id: str, draft: HubPlaylistDraft
    ) -> HubPlaylistConfig:
        now = datetime.now(timezone.utc).isoformat()
        with self.connect() as connection:
            device = self.require_approved(device_id, connection)
            previous = connection.execute(
                "SELECT revision FROM desired_configs WHERE device_id = ?", (device_id,)
            ).fetchone()
            revision = max(
                int(device["config_revision"]),
                int(previous["revision"]) if previous else 0,
            ) + 1
            config = HubPlaylistConfig(revision=revision, **draft.model_dump())
            connection.execute(
                """
                INSERT INTO desired_configs (
                    device_id, revision, config_json, status, result_message, updated_at
                ) VALUES (?, ?, ?, 'pending', NULL, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    revision=excluded.revision,
                    config_json=excluded.config_json,
                    status='pending',
                    result_message=NULL,
                    updated_at=excluded.updated_at
                """,
                (device_id, revision, config.model_dump_json(), now),
            )
        return config

    def desired_config_for(self, device_id: str, reported_revision: int) -> HubPlaylistConfig | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT revision, config_json, status FROM desired_configs WHERE device_id = ?",
                (device_id,),
            ).fetchone()
            if not row or row["status"] in {"applied", "failed"}:
                return None
            if int(row["revision"]) <= reported_revision:
                connection.execute(
                    "UPDATE desired_configs SET status = 'applied' WHERE device_id = ?",
                    (device_id,),
                )
                return None
            connection.execute(
                "UPDATE desired_configs SET status = 'delivered' WHERE device_id = ?",
                (device_id,),
            )
        return HubPlaylistConfig.model_validate_json(row["config_json"])

    def effective_config(self, device_id: str) -> HubPlaylistConfig:
        with self.connect() as connection:
            exists = connection.execute(
                "SELECT 1 FROM devices WHERE device_id = ?", (device_id,)
            ).fetchone()
            if not exists:
                raise DeviceNotFoundError(device_id)
            desired = connection.execute(
                "SELECT config_json FROM desired_configs WHERE device_id = ?",
                (device_id,),
            ).fetchone()
            if desired:
                return HubPlaylistConfig.model_validate_json(desired["config_json"])
            reported = connection.execute(
                "SELECT config_json FROM reported_configs WHERE device_id = ?",
                (device_id,),
            ).fetchone()
        if not reported:
            return HubPlaylistConfig(revision=0)
        return HubPlaylistConfig.model_validate_json(reported["config_json"])

    def complete_config(self, device_id: str, revision: int, ok: bool, message: str) -> None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT revision FROM desired_configs WHERE device_id = ?", (device_id,)
            ).fetchone()
            if not row or int(row["revision"]) != revision:
                raise DeviceNotFoundError(f"config revision {revision}")
            connection.execute(
                """
                UPDATE desired_configs
                SET status = ?, result_message = ?, updated_at = ?
                WHERE device_id = ?
                """,
                (
                    "applied" if ok else "failed",
                    message[:500],
                    datetime.now(timezone.utc).isoformat(),
                    device_id,
                ),
            )

    def _command_ttl(self, command: str) -> timedelta:
        seconds = {
            "hub_url_change": self.hub_url_command_ttl_seconds,
            "update": self.update_command_ttl_seconds,
        }.get(command, self.command_ttl_seconds)
        return timedelta(seconds=seconds)

    @staticmethod
    def _payload(row: sqlite3.Row) -> dict[str, object]:
        try:
            payload = json.loads(row["command_payload"]) if row["command_payload"] else {}
        except ValueError:
            payload = {}
        return payload if isinstance(payload, dict) else {}

    def _expire_commands(self, connection: sqlite3.Connection, device_id: str) -> None:
        """Drop commands the device did not act on in time.

        Measured on the Hub clock from the moment the operator gave the command.
        Without this a reboot given to a switched-off device would run whenever
        it is next powered on, weeks later.
        """
        now = datetime.now(timezone.utc)
        rows = connection.execute(
            """
            SELECT command_id, command, status, created_at
            FROM commands
            WHERE device_id = ? AND status IN ('queued', 'delivered')
            """,
            (device_id,),
        ).fetchall()
        for row in rows:
            created_at = datetime.fromisoformat(row["created_at"])
            if now < created_at + self._command_ttl(row["command"]):
                continue
            message = (
                "expired: the device never reported a result"
                if row["status"] == "delivered"
                else "expired: the device did not collect the command in time"
            )
            connection.execute(
                """
                UPDATE commands
                SET status = 'expired', completed_at = ?, result_message = ?
                WHERE command_id = ? AND status IN ('queued', 'delivered')
                """,
                (now.isoformat(), message, row["command_id"]),
            )

    def enqueue_command(
        self,
        device_id: str,
        command: str,
        hub_url: str | None = None,
        reason: str | None = None,
        update: HubUpdateSpec | None = None,
    ) -> HubCommandRecord:
        now = datetime.now(timezone.utc)
        command_id = uuid.uuid4().hex
        payload: dict[str, object] = {}
        if hub_url:
            payload["hub_url"] = hub_url
        if update:
            payload["update"] = update.model_dump()
        with self.connect() as connection:
            self.require_approved(device_id, connection)
            connection.execute(
                """
                INSERT INTO commands (
                    command_id, device_id, command, command_payload, status,
                    created_at, reason
                ) VALUES (?, ?, ?, ?, 'queued', ?, ?)
                """,
                (
                    command_id,
                    device_id,
                    command,
                    json.dumps(payload) if payload else None,
                    now.isoformat(),
                    reason,
                ),
            )
        return HubCommandRecord(
            command_id=command_id,
            device_id=device_id,
            command=command,
            hub_url=hub_url,
            update=update,
            status="queued",
            created_at=now,
            reason=reason,
            expires_at=now + self._command_ttl(command),
            age_seconds=0.0,
        )

    def deliver_commands(self, device_id: str) -> list[HubCommand]:
        delivered_at = datetime.now(timezone.utc).isoformat()
        with self.connect() as connection:
            self._expire_commands(connection, device_id)
            rows = connection.execute(
                """
                SELECT command_id, command, command_payload, created_at
                FROM commands
                WHERE device_id = ? AND status IN ('queued', 'delivered')
                ORDER BY created_at
                LIMIT 10
                """,
                (device_id,),
            ).fetchall()
            if rows:
                connection.executemany(
                    "UPDATE commands SET status = 'delivered', delivered_at = ? WHERE command_id = ?",
                    [(delivered_at, row["command_id"]) for row in rows],
                )
        return [
            HubCommand(
                command_id=row["command_id"],
                command=row["command"],
                hub_url=self._payload(row).get("hub_url"),
                update=self._payload(row).get("update"),
                created_at=datetime.fromisoformat(row["created_at"]),
            )
            for row in rows
        ]

    def complete_command(
        self, device_id: str, command_id: str, ok: bool, message: str
    ) -> None:
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE commands
                SET status = ?, completed_at = ?, result_message = ?
                WHERE command_id = ? AND device_id = ?
                """,
                (
                    "completed" if ok else "failed",
                    datetime.now(timezone.utc).isoformat(),
                    message[:500],
                    command_id,
                    device_id,
                ),
            )
            if cursor.rowcount == 0:
                raise DeviceNotFoundError(command_id)

    def list_commands(self, device_id: str, limit: int = 200) -> list[HubCommandRecord]:
        with self.connect() as connection:
            self.require_approved(device_id, connection)
            self._expire_commands(connection, device_id)
            rows = connection.execute(
                "SELECT * FROM commands WHERE device_id = ? ORDER BY created_at DESC LIMIT ?",
                (device_id, limit),
            ).fetchall()
        now = datetime.now(timezone.utc)
        return [
            HubCommandRecord(
                command_id=row["command_id"],
                device_id=row["device_id"],
                command=row["command"],
                hub_url=self._payload(row).get("hub_url"),
                update=self._payload(row).get("update"),
                status=row["status"],
                reason=row["reason"],
                expires_at=datetime.fromisoformat(row["created_at"])
                + self._command_ttl(row["command"]),
                age_seconds=round(
                    (now - datetime.fromisoformat(row["created_at"])).total_seconds(), 1
                ),
                created_at=datetime.fromisoformat(row["created_at"]),
                delivered_at=datetime.fromisoformat(row["delivered_at"])
                if row["delivered_at"]
                else None,
                completed_at=datetime.fromisoformat(row["completed_at"])
                if row["completed_at"]
                else None,
                result_message=row["result_message"],
            )
            for row in rows
        ]

    # --- device updates ----------------------------------------------------

    def update_package_path(self, version: str) -> Path:
        return self.updates_dir / f"stream-hub-device-{version}.tar.gz"

    def _update_record(self, row: sqlite3.Row, versions: list[str]) -> DeviceUpdateRecord:
        return DeviceUpdateRecord(
            version=row["version"],
            sha256=row["sha256"],
            size=row["size"],
            file_count=row["file_count"],
            commit=row["commit_id"],
            uploaded_at=datetime.fromisoformat(row["uploaded_at"]),
            devices_on_version=sum(1 for version in versions if version == row["version"]),
            devices_total=len(versions),
        )

    def add_update(self, data: bytes) -> DeviceUpdateRecord:
        """Store a package. Raises ValueError when it is not a usable one."""
        info = inspect_package(data)
        self.updates_dir.mkdir(parents=True, exist_ok=True)
        target = self.update_package_path(info["version"])
        temporary = target.with_suffix(".part")
        temporary.write_bytes(data)
        with self.connect() as connection:
            existing = connection.execute(
                "SELECT sha256 FROM device_updates WHERE version = ?", (info["version"],)
            ).fetchone()
            if existing and existing["sha256"] != info["sha256"]:
                temporary.unlink(missing_ok=True)
                raise ValueError(
                    f"a different package is already stored as {info['version']}; delete it first"
                )
            os.replace(temporary, target)
            connection.execute(
                """
                INSERT INTO device_updates (version, sha256, size, file_count, commit_id, uploaded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(version) DO NOTHING
                """,
                (
                    info["version"], info["sha256"], info["size"], info["file_count"],
                    info["commit"], datetime.now(timezone.utc).isoformat(),
                ),
            )
        return self.get_update(info["version"])

    def list_updates(self) -> list[DeviceUpdateRecord]:
        with self.connect() as connection:
            rows = connection.execute("SELECT * FROM device_updates").fetchall()
            versions = [
                row["agent_version"]
                for row in connection.execute("SELECT agent_version FROM devices WHERE approved = 1")
            ]
        records = [self._update_record(row, versions) for row in rows]
        return sorted(records, key=lambda item: version_tuple(item.version) or (0, 0, 0), reverse=True)

    def get_update(self, version: str) -> DeviceUpdateRecord:
        for record in self.list_updates():
            if record.version == version:
                return record
        raise DeviceNotFoundError(version)

    def delete_update(self, version: str) -> None:
        with self.connect() as connection:
            cursor = connection.execute("DELETE FROM device_updates WHERE version = ?", (version,))
        if cursor.rowcount == 0:
            raise DeviceNotFoundError(version)
        self.update_package_path(version).unlink(missing_ok=True)

    def read_update_package(self, version: str) -> bytes:
        """Package bytes, checked against the digest recorded at upload."""
        record = self.get_update(version)
        try:
            data = self.update_package_path(version).read_bytes()
        except OSError as exc:
            raise DeviceNotFoundError(version) from exc
        if hashlib.sha256(data).hexdigest() != record.sha256:
            raise DeviceNotFoundError(version)
        return data

    def _update_commands(
        self, connection: sqlite3.Connection, version: str
    ) -> dict[str, sqlite3.Row]:
        """Latest update command for this version, per device."""
        latest: dict[str, sqlite3.Row] = {}
        rows = connection.execute(
            "SELECT * FROM commands WHERE command = 'update' ORDER BY created_at"
        ).fetchall()
        for row in rows:
            spec = self._payload(row).get("update")
            if isinstance(spec, dict) and spec.get("version") == version:
                latest[row["device_id"]] = row
        return latest

    def update_devices(self, version: str, offline_after_seconds: int) -> list[UpdateDeviceStatus]:
        self.get_update(version)
        now = datetime.now(timezone.utc)
        with self.connect() as connection:
            devices = connection.execute(
                "SELECT device_id, hostname, display_name, agent_version, last_seen "
                "FROM devices WHERE approved = 1"
            ).fetchall()
            for device in devices:
                self._expire_commands(connection, device["device_id"])
            commands = self._update_commands(connection, version)
        result = []
        for device in devices:
            command = commands.get(device["device_id"])
            result.append(
                UpdateDeviceStatus(
                    device_id=device["device_id"],
                    name=device["display_name"] or device["hostname"],
                    agent_version=device["agent_version"],
                    online=(now - datetime.fromisoformat(device["last_seen"])).total_seconds()
                    <= offline_after_seconds,
                    capable=update_capable(device["agent_version"]),
                    on_version=device["agent_version"] == version,
                    command_status=command["status"] if command else None,
                    command_age_seconds=round(
                        (now - datetime.fromisoformat(command["created_at"])).total_seconds(), 1
                    )
                    if command
                    else None,
                    command_message=command["result_message"] if command else None,
                )
            )
        return sorted(result, key=lambda item: item.name.casefold())

    def rollout_update(
        self, version: str, device_ids: list[str], reason: str | None, offline_after_seconds: int
    ) -> list[UpdateRolloutResult]:
        """Queue the update for the chosen devices.

        Until one device runs the release, only one device may be given it: a
        release is tried on a single screen before it reaches the rest.
        """
        record = self.get_update(version)
        states = {item.device_id: item for item in self.update_devices(version, offline_after_seconds)}
        chosen = list(dict.fromkeys(device_ids))
        refused: dict[str, str] = {}
        for device_id in chosen:
            state = states.get(device_id)
            if state is None:
                refused[device_id] = "device is unknown or not approved"
            elif state.on_version:
                refused[device_id] = f"already on {version}"
            elif not state.capable:
                refused[device_id] = "needs 0.1.14 installed over SSH before it can update remotely"
            elif state.command_status in ("queued", "delivered"):
                refused[device_id] = "an update to this release is already under way"
        eligible = [device_id for device_id in chosen if device_id not in refused]
        proven = any(item.on_version for item in states.values())
        trying = any(item.command_status in ("queued", "delivered") for item in states.values())
        if not proven and (len(eligible) > 1 or (eligible and trying)):
            raise PermissionError(
                f"no device runs {version} yet: send it to one device and wait for the result first"
            )
        spec = HubUpdateSpec(version=record.version, sha256=record.sha256, size=record.size)
        results = []
        for device_id in chosen:
            name = states[device_id].name if device_id in states else device_id
            if device_id in refused:
                results.append(UpdateRolloutResult(device_id=device_id, name=name, ok=False, detail=refused[device_id]))
                continue
            self.enqueue_command(device_id, "update", None, reason, update=spec)
            results.append(UpdateRolloutResult(device_id=device_id, name=name, ok=True, detail="queued"))
        return results

    def enqueue_hub_url_change_all(self, hub_url: str) -> list[HubCommandRecord]:
        with self.connect() as connection:
            device_ids = [
                row["device_id"]
                for row in connection.execute(
                    "SELECT device_id FROM devices WHERE approved = 1 ORDER BY device_id"
                ).fetchall()
            ]
        return [
            self.enqueue_command(device_id, "hub_url_change", hub_url)
            for device_id in device_ids
        ]

    def approve(self, device_id: str) -> None:
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE devices SET approved = 1 WHERE device_id = ?", (device_id,)
            )
            if cursor.rowcount == 0:
                raise DeviceNotFoundError(device_id)

    def set_display_name(self, device_id: str, display_name: str | None) -> None:
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE devices SET display_name = ? WHERE device_id = ?",
                (display_name, device_id),
            )
            if cursor.rowcount == 0:
                raise DeviceNotFoundError(device_id)

    _DEVICE_QUERY = """
        SELECT d.*, c.revision AS desired_revision, c.status AS config_sync_status,
               c.updated_at AS config_updated_at, r.config_json AS reported_config_json
        FROM devices d
        LEFT JOIN desired_configs c ON c.device_id = d.device_id
        LEFT JOIN reported_configs r ON r.device_id = d.device_id
    """

    @staticmethod
    def _checks(
        connection: sqlite3.Connection, device_id: str | None = None
    ) -> dict[str, list[dict[str, object]]]:
        query = "SELECT device_id, stream_id, enabled, ok, checked_at FROM stream_health"
        rows = connection.execute(
            query + (" WHERE device_id = ?" if device_id else ""),
            (device_id,) if device_id else (),
        ).fetchall()
        checks: dict[str, list[dict[str, object]]] = {}
        for row in rows:
            checks.setdefault(row["device_id"], []).append(
                {
                    "id": row["stream_id"],
                    "enabled": bool(row["enabled"]),
                    "ok": bool(row["ok"]),
                    "checked_at": row["checked_at"],
                }
            )
        return checks

    def get(self, device_id: str, offline_after_seconds: int) -> DeviceRecord:
        with self.connect() as connection:
            row = connection.execute(
                self._DEVICE_QUERY + " WHERE d.device_id = ?", (device_id,)
            ).fetchone()
            checks = self._checks(connection, device_id) if row else {}
        if not row:
            raise DeviceNotFoundError(device_id)
        return self._record(row, offline_after_seconds, checks.get(device_id, []))

    def list(self, offline_after_seconds: int) -> list[DeviceRecord]:
        with self.connect() as connection:
            rows = connection.execute(
                self._DEVICE_QUERY
                + """
                ORDER BY COALESCE(NULLIF(d.display_name, ''), d.hostname) COLLATE NOCASE,
                         d.device_id
                """
            ).fetchall()
            checks = self._checks(connection)
        return [
            self._record(row, offline_after_seconds, checks.get(row["device_id"], []))
            for row in rows
        ]

    def sources(self, offline_after_seconds: int) -> list[SourceRecord]:
        with self.connect() as connection:
            rows = connection.execute(
                self._DEVICE_QUERY + " WHERE d.approved = 1"
            ).fetchall()
            checks = self._checks(connection)
        now = datetime.now(timezone.utc)
        devices = []
        for row in rows:
            since = (now - datetime.fromisoformat(row["last_seen"])).total_seconds()
            status = json.loads(row["raw_status_json"])
            player = status.get("player") or {}
            streams = _streams_of(row["reported_config_json"])
            devices.append(
                {
                    "device_id": row["device_id"],
                    "name": row["display_name"] or row["hostname"],
                    "online": since <= offline_after_seconds,
                    "player_status": row["player_status"],
                    "current_stream_id": row["current_stream_id"],
                    "source_role": player.get("source_role"),
                    "streams": streams,
                    "states": classify_streams(
                        streams=streams,
                        checks=checks.get(row["device_id"], []),
                        reported_at=parse_moment(status.get("timestamp")),
                        seconds_since_heartbeat=since,
                    ),
                }
            )
        return [SourceRecord.model_validate(item) for item in summarize_sources(devices)]

    @staticmethod
    def _record(
        row: sqlite3.Row,
        offline_after_seconds: int,
        checks: list[dict[str, object]] | None = None,
    ) -> DeviceRecord:
        last_seen = datetime.fromisoformat(row["last_seen"])
        now = datetime.now(timezone.utc)
        age = (now - last_seen).total_seconds()
        online = age <= offline_after_seconds
        config_updated_at = row["config_updated_at"]
        health = evaluate_device(
            now=now,
            last_seen=last_seen,
            online=online,
            approved=bool(row["approved"]),
            player_service=row["player_service"],
            status=json.loads(row["raw_status_json"]),
            streams=_streams_of(row["reported_config_json"]),
            checks=checks or [],
            config_sync_status=row["config_sync_status"],
            config_updated_at=(
                datetime.fromisoformat(config_updated_at) if config_updated_at else None
            ),
            disk_percent=row["disk_percent"],
            temperature_c=row["temperature_c"],
            log_usage_bytes=row["log_usage_bytes"],
        )
        return DeviceRecord(
            device_id=row["device_id"],
            hostname=row["hostname"],
            display_name=row["display_name"],
            agent_version=row["agent_version"],
            agent_port=row["agent_port"],
            ip_addresses=json.loads(row["ip_addresses_json"]),
            player_service=row["player_service"],
            player_status=row["player_status"],
            current_stream_id=row["current_stream_id"],
            current_stream_url=row["current_stream_url"],
            current_source_role=json.loads(row["raw_status_json"]).get("player", {}).get("source_role"),
            config_revision=row["config_revision"],
            desired_revision=row["desired_revision"],
            config_sync_status=row["config_sync_status"],
            cpu_percent=row["cpu_percent"],
            memory_percent=row["memory_percent"],
            disk_percent=row["disk_percent"],
            disk_free_bytes=row["disk_free_bytes"],
            log_usage_bytes=row["log_usage_bytes"],
            uptime_seconds=row["uptime_seconds"],
            temperature_c=row["temperature_c"],
            approved=bool(row["approved"]),
            online=online,
            first_seen=datetime.fromisoformat(row["first_seen"]),
            last_seen=last_seen,
            health=DeviceHealth.model_validate(health),
        )
