from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from . import __version__
from .database import (
    DeviceAuthenticationError,
    DeviceNotFoundError,
    HubDatabase,
    StreamLibraryConflictError,
)
from .discovery import HubAdvertiser
from .models import (
    ApprovalResult,
    AdminCredentialsUpdate,
    AdminProfile,
    AdminSessionRequest,
    AdminSessionResponse,
    DeviceRecord,
    DeviceNameUpdate,
    HubCommandRecord,
    HubCommandRequest,
    HubCommandResult,
    HubConfigResult,
    HubHeartbeatPayload,
    HubHeartbeatResponse,
    HubPlaylistConfig,
    HubPlaylistDraft,
    HubStreamHealthView,
    SourceRecord,
    DeviceUpdateRecord,
    UpdateDeviceStatus,
    UpdateRolloutRequest,
    UpdateRolloutResult,
    HubUrlMigrationRequest,
    StreamLibraryDraft,
    StreamLibraryDeleteRequest,
    StreamLibraryDeleteResult,
    StreamLibraryImportError,
    StreamLibraryImportRequest,
    StreamLibraryImportResult,
    StreamLibraryItem,
)
from .settings import HubSettings
from .updates import MAX_PACKAGE_BYTES


LOGGER = logging.getLogger("stream-hub")
SESSION_COOKIE = "stream_hub_session"
SESSION_SECONDS = 12 * 60 * 60


def create_app(settings: HubSettings) -> FastAPI:
    database = HubDatabase(settings.database_file)
    advertiser: HubAdvertiser | None = None

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal advertiser
        database.initialize(settings.admin_username, settings.admin_password)
        if settings.advertise_mdns:
            try:
                advertiser = HubAdvertiser(settings.port)
                advertiser.start()
            except Exception as exc:
                LOGGER.warning("mDNS advertisement unavailable: %s", type(exc).__name__)
                if advertiser:
                    advertiser.close()
                advertiser = None
        try:
            yield
        finally:
            if advertiser:
                advertiser.close()

    app = FastAPI(title="Stream Hub", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.database = database
    database.command_ttl_seconds = settings.command_ttl_seconds
    database.update_command_ttl_seconds = settings.update_command_ttl_seconds
    database.hub_url_command_ttl_seconds = settings.hub_url_command_ttl_seconds

    def make_session(username: str) -> str:
        _, session_secret = database.admin_session_identity()
        payload = f"{username}|{int(time.time()) + SESSION_SECONDS}".encode("ascii")
        encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
        signature = hmac.new(
            session_secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256
        ).hexdigest()
        return f"{encoded}.{signature}"

    def verify_session(value: str) -> bool:
        try:
            encoded, signature = value.split(".", 1)
            current_username, session_secret = database.admin_session_identity()
            expected = hmac.new(
                session_secret.encode("utf-8"),
                encoded.encode("ascii"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(signature, expected):
                return False
            padding = "=" * ((4 - len(encoded) % 4) % 4)
            username, expires = base64.urlsafe_b64decode(encoded + padding).decode("ascii").split("|", 1)
            return secrets.compare_digest(username, current_username) and int(expires) > int(time.time())
        except (ValueError, TypeError):
            return False

    def require_admin_session(
        request: Request,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        basic_valid = False
        scheme, _, value = (authorization or "").partition(" ")
        if scheme.lower() == "basic":
            try:
                decoded = base64.b64decode(value, validate=True).decode("utf-8")
                username, password = decoded.split(":", 1)
                basic_valid = database.authenticate_admin(username, password)
            except (ValueError, UnicodeDecodeError):
                basic_valid = False
        cookie_valid = verify_session(request.cookies.get(SESSION_COOKIE, ""))
        if not (basic_valid or cookie_valid):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="valid Hub administrator session required",
            )

    admin = [Depends(require_admin_session)]

    def device_token(authorization: str | None) -> str:
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or len(token) < 32:
            raise HTTPException(status_code=401, detail="valid device token required")
        return token

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/api/v1/session", response_model=AdminSessionResponse)
    def login(body: AdminSessionRequest, response: Response) -> AdminSessionResponse:
        if not database.authenticate_admin(body.username, body.password):
            raise HTTPException(status_code=401, detail="invalid username or password")
        response.set_cookie(
            SESSION_COOKIE,
            make_session(body.username),
            max_age=SESSION_SECONDS,
            httponly=True,
            samesite="strict",
            secure=settings.secure_cookie,
        )
        return AdminSessionResponse()

    @app.delete("/api/v1/session", response_model=AdminSessionResponse)
    def logout(response: Response) -> AdminSessionResponse:
        response.delete_cookie(SESSION_COOKIE)
        return AdminSessionResponse()

    @app.get(
        "/api/v1/admin/profile",
        response_model=AdminProfile,
        dependencies=admin,
    )
    def admin_profile() -> AdminProfile:
        username, _ = database.admin_session_identity()
        return AdminProfile(username=username)

    @app.put(
        "/api/v1/admin/credentials",
        response_model=AdminSessionResponse,
        dependencies=admin,
    )
    def update_admin_credentials(
        body: AdminCredentialsUpdate, response: Response
    ) -> AdminSessionResponse:
        try:
            database.update_admin_credentials(
                body.current_password, body.username, body.new_password
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        response.delete_cookie(SESSION_COOKIE)
        return AdminSessionResponse()

    @app.get(
        "/api/v1/stream-library",
        response_model=list[StreamLibraryItem],
        dependencies=admin,
    )
    def stream_library() -> list[StreamLibraryItem]:
        return database.list_library_streams()

    @app.post(
        "/api/v1/stream-library/import",
        response_model=StreamLibraryImportResult,
        dependencies=admin,
    )
    def import_stream_library(
        request: StreamLibraryImportRequest,
    ) -> StreamLibraryImportResult:
        imported: list[StreamLibraryItem] = []
        errors: list[StreamLibraryImportError] = []
        for index, raw in enumerate(request.items):
            item_id = raw.get("id") if isinstance(raw.get("id"), str) else None
            try:
                draft = StreamLibraryDraft.model_validate(raw)
                imported.append(database.upsert_library_stream(draft))
            except ValidationError as exc:
                message = "; ".join(error["msg"] for error in exc.errors())
                errors.append(
                    StreamLibraryImportError(index=index, id=item_id, message=message)
                )
            except StreamLibraryConflictError as exc:
                errors.append(
                    StreamLibraryImportError(index=index, id=item_id, message=str(exc))
                )
        return StreamLibraryImportResult(imported=imported, errors=errors)

    @app.post(
        "/api/v1/stream-library/bulk-delete",
        response_model=StreamLibraryDeleteResult,
        dependencies=admin,
    )
    def bulk_delete_stream_library(
        request: StreamLibraryDeleteRequest,
    ) -> StreamLibraryDeleteResult:
        deleted, missing = database.delete_library_streams(request.ids)
        return StreamLibraryDeleteResult(deleted=deleted, missing=missing)

    @app.delete(
        "/api/v1/stream-library/{stream_id}",
        status_code=204,
        dependencies=admin,
    )
    def delete_stream_library_item(stream_id: str) -> None:
        if not database.delete_library_stream(stream_id):
            raise HTTPException(status_code=404, detail="library stream not found")

    @app.post(
        "/api/v1/devices/heartbeat",
        response_model=HubHeartbeatResponse,
    )
    def heartbeat(
        payload: HubHeartbeatPayload,
        authorization: Annotated[str | None, Header()] = None,
    ) -> HubHeartbeatResponse:
        if payload.device_id != payload.status.device_id:
            raise HTTPException(status_code=400, detail="device ID mismatch")
        if payload.reported_config.revision != payload.status.config_revision:
            raise HTTPException(status_code=400, detail="config revision mismatch")
        token = device_token(authorization)
        try:
            approved = database.upsert_heartbeat(payload, token)
        except DeviceAuthenticationError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        desired_config = None
        commands = []
        if approved:
            desired_config = database.desired_config_for(
                payload.device_id, payload.status.config_revision
            )
            commands = database.deliver_commands(payload.device_id)
        return HubHeartbeatResponse(
            approved=approved,
            heartbeat_interval_seconds=settings.heartbeat_interval_seconds,
            desired_config=desired_config,
            commands=commands,
        )

    @app.get(
        "/api/v1/devices",
        response_model=list[DeviceRecord],
        dependencies=admin,
    )
    def devices() -> list[DeviceRecord]:
        return database.list(settings.offline_after_seconds)

    @app.get(
        "/api/v1/sources",
        response_model=list[SourceRecord],
        dependencies=admin,
    )
    def sources() -> list[SourceRecord]:
        return database.sources(settings.offline_after_seconds)

    @app.get(
        "/api/v1/devices/{device_id}",
        response_model=DeviceRecord,
        dependencies=admin,
    )
    def device(device_id: str) -> DeviceRecord:
        try:
            return database.get(device_id, settings.offline_after_seconds)
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="device not found") from exc

    @app.get(
        "/api/v1/devices/{device_id}/stream-health",
        response_model=list[HubStreamHealthView],
        dependencies=admin,
    )
    def stream_health(device_id: str) -> list[HubStreamHealthView]:
        try:
            return database.stream_health(device_id)
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="device not found") from exc

    @app.post(
        "/api/v1/devices/{device_id}/approve",
        response_model=ApprovalResult,
        dependencies=admin,
    )
    def approve(device_id: str) -> ApprovalResult:
        try:
            database.approve(device_id)
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="device not found") from exc
        return ApprovalResult(ok=True, device_id=device_id, approved=True)

    @app.put(
        "/api/v1/devices/{device_id}/name",
        response_model=DeviceRecord,
        dependencies=admin,
    )
    def set_device_name(device_id: str, body: DeviceNameUpdate) -> DeviceRecord:
        try:
            database.set_display_name(device_id, body.display_name)
            return database.get(device_id, settings.offline_after_seconds)
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="device not found") from exc

    @app.put(
        "/api/v1/devices/{device_id}/config",
        response_model=HubPlaylistConfig,
        dependencies=admin,
    )
    def set_config(device_id: str, draft: HubPlaylistDraft) -> HubPlaylistConfig:
        try:
            if any(stream.fallback_enabled for stream in draft.streams):
                device = database.get(device_id, settings.offline_after_seconds)
                version = re.match(r"^(\d+)\.(\d+)\.(\d+)", device.agent_version)
                if not version or tuple(map(int, version.groups())) < (0, 1, 11):
                    raise HTTPException(status_code=409, detail="Fallback için önce cihazı v0.1.11 veya üstüne güncelleyin")
            return database.set_desired_config(device_id, draft)
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="device not found") from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.get(
        "/api/v1/devices/{device_id}/config",
        response_model=HubPlaylistConfig,
        dependencies=admin,
    )
    def get_config(device_id: str) -> HubPlaylistConfig:
        try:
            return database.effective_config(device_id)
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="device not found") from exc

    @app.post(
        "/api/v1/devices/{device_id}/config-result",
        status_code=204,
    )
    def config_result(
        device_id: str,
        result: HubConfigResult,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        token = device_token(authorization)
        try:
            database.authenticate_device(device_id, token)
            database.complete_config(device_id, result.revision, result.ok, result.message)
        except DeviceAuthenticationError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="config not found") from exc

    @app.post(
        "/api/v1/devices/{device_id}/commands",
        response_model=HubCommandRecord,
        dependencies=admin,
    )
    def enqueue_command(
        device_id: str, request: HubCommandRequest
    ) -> HubCommandRecord:
        try:
            return database.enqueue_command(
                device_id, request.command, request.hub_url, request.reason
            )
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="device not found") from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.get(
        "/api/v1/devices/{device_id}/commands",
        response_model=list[HubCommandRecord],
        dependencies=admin,
    )
    def commands(device_id: str) -> list[HubCommandRecord]:
        try:
            return database.list_commands(device_id)
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="device not found") from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.get(
        "/api/v1/updates",
        response_model=list[DeviceUpdateRecord],
        dependencies=admin,
    )
    def list_updates() -> list[DeviceUpdateRecord]:
        return database.list_updates()

    @app.post(
        "/api/v1/updates",
        response_model=DeviceUpdateRecord,
        dependencies=admin,
    )
    async def upload_update(request: Request) -> DeviceUpdateRecord:
        """The package file itself is the request body."""
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_PACKAGE_BYTES:
            raise HTTPException(status_code=413, detail="Paket 32 MB sınırını aşıyor")
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > MAX_PACKAGE_BYTES:
                raise HTTPException(status_code=413, detail="Paket 32 MB sınırını aşıyor")
        try:
            return database.add_update(bytes(data))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"Paket kabul edilmedi: {exc}") from exc

    @app.delete("/api/v1/updates/{version}", status_code=204, dependencies=admin)
    def delete_update(version: str) -> None:
        try:
            database.delete_update(version)
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="update not found") from exc

    @app.get(
        "/api/v1/updates/{version}/devices",
        response_model=list[UpdateDeviceStatus],
        dependencies=admin,
    )
    def update_devices(version: str) -> list[UpdateDeviceStatus]:
        try:
            return database.update_devices(version, settings.offline_after_seconds)
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="update not found") from exc

    @app.post(
        "/api/v1/updates/{version}/rollout",
        response_model=list[UpdateRolloutResult],
        dependencies=admin,
    )
    def rollout_update(version: str, request: UpdateRolloutRequest) -> list[UpdateRolloutResult]:
        try:
            return database.rollout_update(
                version, request.device_ids, request.reason, settings.offline_after_seconds
            )
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="update not found") from exc
        except PermissionError as exc:
            raise HTTPException(
                status_code=409,
                detail=f"Önce tek cihazda deneyin: henüz hiçbir cihaz {version} çalıştırmıyor "
                "ya da ilk deneme sürüyor.",
            ) from exc

    @app.get("/api/v1/devices/{device_id}/updates/{version}/package")
    def update_package(
        device_id: str,
        version: str,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Response:
        token = device_token(authorization)
        try:
            database.authenticate_device(device_id, token)
            data = database.read_update_package(version)
        except DeviceAuthenticationError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="update not found") from exc
        return Response(content=data, media_type="application/gzip")

    @app.post(
        "/api/v1/fleet/hub-url",
        response_model=list[HubCommandRecord],
        dependencies=admin,
    )
    def migrate_hub_url(request: HubUrlMigrationRequest) -> list[HubCommandRecord]:
        return database.enqueue_hub_url_change_all(request.hub_url)

    @app.post(
        "/api/v1/devices/{device_id}/commands/{command_id}/result",
        status_code=204,
    )
    def command_result(
        device_id: str,
        command_id: str,
        result: HubCommandResult,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        token = device_token(authorization)
        try:
            database.authenticate_device(device_id, token)
            database.complete_command(
                device_id, command_id, result.ok, result.message
            )
        except DeviceAuthenticationError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except DeviceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="command not found") from exc

    if settings.ui_dir and settings.ui_dir.is_dir():
        app.mount("/ui", StaticFiles(directory=settings.ui_dir, html=True), name="ui")

        @app.get("/", include_in_schema=False)
        def root() -> RedirectResponse:
            return RedirectResponse("/ui/")

    return app
