"""The agent's part in a remote update: fetch, hand over, report."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time

import httpx
import pytest
from pydantic import ValidationError

from stream_agent import __version__
from stream_agent.heartbeat import HeartbeatWorker
from stream_agent.models import DeviceCommand, PlayerState
from stream_agent.settings import Settings
from stream_agent.storage import DeviceStore

from test_heartbeat import HeartbeatController

PACKAGE = b"release bytes " * 400
DIGEST = hashlib.sha256(PACKAGE).hexdigest()
TARGET = "9.9.9"


class Controller(HeartbeatController):
    def __init__(self, start_ok: bool = True):
        super().__init__()
        self.start_ok = start_ok
        self.update_starts = 0

    def start_update(self):
        self.update_starts += 1
        return (True, "update started") if self.start_ok else (False, "sudo: a password is required")


class Rig:
    def __init__(self, tmp_path, *, start_ok=True, body=PACKAGE, status=200,
                 version=TARGET, sha256=DIGEST, size=len(PACKAGE)):
        self.settings = Settings(
            data_dir=tmp_path / "data", runtime_dir=tmp_path / "run",
            install_root=tmp_path / "opt", hub_url="http://hub.local:8788",
        )
        self.store = DeviceStore(self.settings)
        self.identity = self.store.load_or_create_identity()
        self.controller = Controller(start_ok)
        self.worker = HeartbeatWorker(self.settings, self.identity, self.store, self.controller)
        self.body, self.status = body, status
        self.command = {
            "command_id": "cmd-update", "command": "update", "created_at": "2026-12-30T12:00:00Z",
            "update": {"version": version, "sha256": sha256, "size": size},
        }
        self.downloads: list[httpx.Request] = []
        self.results: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/heartbeat"):
            return httpx.Response(200, json={
                "ok": True, "approved": True, "heartbeat_interval_seconds": 10, "commands": [self.command],
            })
        if path.endswith("/package"):
            self.downloads.append(request)
            return httpx.Response(self.status, content=self.body)
        if path.endswith("/result"):
            self.results.append(json.loads(request.content))
            return httpx.Response(204)
        return httpx.Response(404)

    def beat(self):
        async def execute():
            async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
                return await self.worker.send_once(client)

        return asyncio.run(execute())

    def updater_finishes(self, ok: bool, message: str, command_id: str = "cmd-update") -> None:
        path = self.settings.update_result_file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"command_id": command_id, "ok": ok, "message": message}))

    @property
    def inbox(self):
        return sorted(path.name for path in self.settings.update_dir.glob("*")) if self.settings.update_dir.exists() else []


def test_agent_fetches_the_package_and_hands_it_to_the_updater(tmp_path) -> None:
    rig = Rig(tmp_path)

    rig.beat()

    request = rig.downloads[0]
    assert request.url.path == f"/api/v1/devices/{rig.identity.device_id}/updates/{TARGET}/package"
    assert request.headers["authorization"] == f"Bearer {rig.identity.token}"
    assert rig.inbox == ["package.tar.gz", "request.json"]
    assert (rig.settings.update_dir / "package.tar.gz").read_bytes() == PACKAGE
    handed = json.loads((rig.settings.update_dir / "request.json").read_text())
    assert (handed["command_id"], handed["version"], handed["sha256"]) == ("cmd-update", TARGET, DIGEST)
    assert rig.controller.update_starts == 1
    assert rig.results == [], "nothing is reported until the updater has decided"


def test_repeated_command_does_not_start_a_second_update(tmp_path) -> None:
    rig = Rig(tmp_path)

    rig.beat()
    rig.beat()
    rig.beat()

    assert len(rig.downloads) == 1 and rig.controller.update_starts == 1 and rig.results == []


@pytest.mark.parametrize(("ok", "message"), [(True, "updated 0.1.14 -> 9.9.9; verified in 31s"),
                                              (False, "update to 9.9.9 failed: player is not playing; back on 0.1.14")])
def test_updaters_verdict_is_passed_on_and_remembered(tmp_path, ok, message) -> None:
    rig = Rig(tmp_path)
    rig.beat()
    rig.updater_finishes(ok, message)

    rig.beat()
    rig.beat()

    assert rig.results == [{"ok": ok, "message": message}] * 2
    assert rig.inbox == [], "the handed-over package is cleared away"
    assert rig.controller.update_starts == 1
    assert rig.store.command_result("cmd-update") == (ok, message)


def test_result_of_an_earlier_update_is_not_taken_for_this_one(tmp_path) -> None:
    rig = Rig(tmp_path)
    rig.updater_finishes(True, "updated", command_id="cmd-older")

    rig.beat()

    assert rig.results == [] and rig.controller.update_starts == 1


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"body": PACKAGE + b"x"}, "package download failed: package is larger than announced"),
        ({"body": PACKAGE[:-1]}, "package download failed: package does not match the announced digest"),
        ({"sha256": "0" * 64}, "package download failed: package does not match the announced digest"),
        ({"status": 404}, "package download failed: HTTPStatusError"),
        ({"size": 64 * 1024 * 1024}, "package download failed: package is too large"),
    ],
)
def test_bad_download_is_reported_and_never_reaches_the_updater(tmp_path, override, expected) -> None:
    rig = Rig(tmp_path, **override)

    rig.beat()

    assert rig.results == [{"ok": False, "message": expected}]
    assert rig.controller.update_starts == 0 and rig.inbox == []


def test_updater_that_cannot_be_started_is_reported(tmp_path) -> None:
    rig = Rig(tmp_path, start_ok=False)

    rig.beat()

    assert rig.results == [{"ok": False, "message": "sudo: a password is required"}]
    assert rig.inbox == []


def test_device_already_on_the_release_downloads_nothing(tmp_path) -> None:
    rig = Rig(tmp_path, version=__version__)

    rig.beat()

    assert rig.results == [{"ok": True, "message": f"already on {__version__}"}]
    assert rig.downloads == [] and rig.controller.update_starts == 0


def test_request_the_updater_never_answered_is_given_up(tmp_path) -> None:
    rig = Rig(tmp_path)
    rig.beat()
    request_file = rig.settings.update_dir / "request.json"
    request = json.loads(request_file.read_text())
    request["requested_at"] = time.time() - 2_000
    request_file.write_text(json.dumps(request))

    rig.beat()

    assert rig.results == [{"ok": False, "message": "update did not finish on the device"}]
    assert rig.inbox == []


def test_second_update_waits_for_the_one_under_way(tmp_path) -> None:
    rig = Rig(tmp_path)
    rig.beat()
    first = json.loads((rig.settings.update_dir / "request.json").read_text())
    rig.command = {**rig.command, "command_id": "cmd-second"}

    rig.beat()

    assert json.loads((rig.settings.update_dir / "request.json").read_text()) == first
    assert len(rig.downloads) == 1 and rig.controller.update_starts == 1 and rig.results == []

    rig.updater_finishes(True, "updated", command_id="cmd-update")
    rig.beat()

    assert json.loads((rig.settings.update_dir / "request.json").read_text())["command_id"] == "cmd-second"
    assert rig.controller.update_starts == 2


def test_other_commands_in_the_same_heartbeat_still_run(tmp_path) -> None:
    rig = Rig(tmp_path)
    update = rig.command
    restart = {"command_id": "cmd-restart", "command": "player_restart", "created_at": "2026-12-30T12:00:01Z"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/heartbeat"):
            return httpx.Response(200, json={"ok": True, "approved": True, "heartbeat_interval_seconds": 10,
                                             "commands": [update, restart]})
        return rig.handler(request)

    async def execute():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await rig.worker.send_once(client)

    asyncio.run(execute())

    assert rig.controller.restart_calls == 1 and rig.results == [{"ok": True, "message": "player restarted"}]


def test_update_command_must_describe_its_package() -> None:
    base = {"command_id": "c", "command": "update", "created_at": "2026-12-30T12:00:00Z"}

    with pytest.raises(ValidationError):
        DeviceCommand.model_validate(base)
    for bad in ({"version": "latest", "sha256": DIGEST, "size": 1}, {"version": "1.2.3", "sha256": "abc", "size": 1},
                {"version": "1.2.3", "sha256": DIGEST, "size": 0}):
        with pytest.raises(ValidationError):
            DeviceCommand.model_validate({**base, "update": bad})
    assert DeviceCommand.model_validate({**base, "update": {"version": "1.2.3", "sha256": DIGEST, "size": 1}}).update.size == 1
    restart = DeviceCommand.model_validate({"command_id": "c", "command": "reboot", "update": None,
                                            "created_at": "2026-12-30T12:00:00Z"})
    assert restart.update is None


def test_agent_passes_the_players_progress_on(tmp_path) -> None:
    from stream_agent.system import SystemController

    settings = Settings(data_dir=tmp_path / "data", runtime_dir=tmp_path / "run")
    settings.runtime_dir.mkdir(parents=True)
    settings.player_state_file.write_text(json.dumps({
        "status": "playing", "stream_id": "a", "url": "rtmp://x/a", "source_role": "main",
        "started_at": "2026-12-30T12:00:00+00:00", "updated_at": "2026-12-30T12:00:00+00:00",
        "progress": {"count": 12, "at": "2026-12-30T12:01:00+00:00", "position": 61.5, "stalled_seconds": 0.0},
    }))

    state = SystemController(settings).read_player_state()

    assert (state.progress.count, state.progress.position) == (12, 61.5)
    assert PlayerState.model_validate({"status": "playing"}).progress is None
    assert state.model_dump(mode="json")["progress"]["at"].startswith("2026-12-30T12:01:00")
