from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path

import httpx

from . import __version__
from .models import DeviceCommand, DeviceIdentity
from .settings import Settings
from .system import SystemController


LOGGER = logging.getLogger("stream-agent.update")
MAX_PACKAGE_BYTES = 32 * 1024 * 1024
# A request older than this has no updater behind it any more. Longer than the updater can take with its rollback and the cleanup after
# it, shorter than the Hub keeps the command.
STALE_REQUEST_SECONDS = 1500.0


class UpdateClient:
    """The unprivileged half of a remote update.

    Fetches the package the Hub named and asks the root updater to install it.
    Whether the new release stays is decided by that updater alone; this class
    only passes its verdict on to the Hub.
    """

    def __init__(self, settings: Settings, controller: SystemController):
        self.settings = settings
        self.controller = controller

    @property
    def request_file(self) -> Path:
        return self.settings.update_dir / "request.json"

    @property
    def package_file(self) -> Path:
        return self.settings.update_dir / "package.tar.gz"

    @staticmethod
    def _read(path: Path) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _clear(self) -> None:
        for path in (self.request_file, self.package_file, self.package_file.with_suffix(".part")):
            try:
                path.unlink()
            except OSError:
                pass

    def _finished(self, command_id: str) -> tuple[bool, str] | None:
        result = self._read(self.settings.update_result_file)
        if result.get("command_id") != command_id:
            return None
        return bool(result.get("ok")), str(result.get("message") or "update finished")

    async def _download(
        self, client: httpx.AsyncClient, hub_url: str, identity: DeviceIdentity, command: DeviceCommand
    ) -> None:
        spec = command.update
        assert spec is not None
        if spec.size > MAX_PACKAGE_BYTES:
            raise ValueError("package is too large")
        self.settings.update_dir.mkdir(parents=True, exist_ok=True)
        partial = self.package_file.with_suffix(".part")
        digest = hashlib.sha256()
        received = 0
        url = (
            f"{hub_url.rstrip('/')}/api/v1/devices/{identity.device_id}"
            f"/updates/{spec.version}/package"
        )
        async with client.stream(
            "GET", url, headers={"Authorization": f"Bearer {identity.token}"}
        ) as response:
            response.raise_for_status()
            with open(partial, "wb") as handle:
                async for chunk in response.aiter_bytes():
                    received += len(chunk)
                    if received > spec.size:
                        raise ValueError("package is larger than announced")
                    digest.update(chunk)
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
        if received != spec.size or digest.hexdigest() != spec.sha256:
            raise ValueError("package does not match the announced digest")
        os.replace(partial, self.package_file)

    async def handle(
        self,
        client: httpx.AsyncClient,
        hub_url: str,
        identity: DeviceIdentity,
        command: DeviceCommand,
    ) -> tuple[bool, str] | None:
        """Result to report, or None while the updater is still at work."""
        finished = self._finished(command.command_id)
        if finished:
            self._clear()
            return finished

        spec = command.update
        if spec is None:
            return False, "update command carries no package"

        request = self._read(self.request_file)
        if request.get("command_id") == command.command_id:
            try:
                age = time.time() - float(request.get("requested_at", 0))
            except (TypeError, ValueError):
                age = STALE_REQUEST_SECONDS
            if 0 <= age < STALE_REQUEST_SECONDS:
                return None
            self._clear()
            return False, "update did not finish on the device"

        if request and self._finished(str(request.get("command_id"))) is None:
            # The updater still works on another command. It would not see a
            # second request, and its files must not be replaced under it.
            try:
                age = time.time() - float(request.get("requested_at", 0))
            except (TypeError, ValueError):
                age = STALE_REQUEST_SECONDS
            if 0 <= age < STALE_REQUEST_SECONDS:
                return None

        if spec.version == __version__:
            return True, f"already on {spec.version}"

        try:
            await self._download(client, hub_url, identity, command)
        except Exception as exc:
            self._clear()
            detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            return False, f"package download failed: {detail}"

        self.request_file.write_text(
            json.dumps(
                {
                    "command_id": command.command_id,
                    "version": spec.version,
                    "sha256": spec.sha256,
                    "requested_at": time.time(),
                }
            ),
            encoding="utf-8",
        )
        started, message = self.controller.start_update()
        if not started:
            self._clear()
            return False, message
        LOGGER.info("update to %s handed to the device updater", spec.version)
        return None
