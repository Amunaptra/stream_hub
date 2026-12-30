"""Device update packages on the Hub: storing, handing out, and who may get one."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from stream_hub_backend.updates import inspect_package, update_capable

from test_hub_api import ADMIN, make_client, payload
from test_hub_commands_sources import age_commands
from test_hub_health import DEVICE_NOW, NOW, codes, judge, status

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("build_update_for_hub", ROOT / "packaging" / "build_update.py")
builder = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = builder
SPEC.loader.exec_module(builder)

BINARY = {**ADMIN, "Content-Type": "application/octet-stream"}


def release(version: str, **extra: bytes) -> dict[str, bytes]:
    files = {
        "pyproject.toml": b"[project]\n",
        "requirements-device.txt": b"fastapi==0.139.2\n",
        "device/agent/stream_agent/__init__.py": f'__version__ = "{version}"\n'.encode(),
        "device/player/stream_player.py": b"# player\n",
        "device/installer/update/stream_hub_update.py": b"# updater\n",
    }
    files.update(extra)
    return files


def package(version: str = "0.1.15", **extra: bytes) -> bytes:
    return builder.pack(release(version, **extra), version, commit="a" * 40)


def token(name: str) -> dict:
    return {"Authorization": f"Bearer token-for-{name}-with-at-least-thirty-two-chars"}


class Fleet:
    def __init__(self, tmp_path, devices: dict[str, str]):
        self.client, self.app = make_client(tmp_path)
        self.client.__enter__()
        self.versions = dict(devices)
        for name in devices:
            self.beat(name)
            assert self.client.post(f"/api/v1/devices/{name}/approve", headers=ADMIN).status_code in (200, 204)

    def beat(self, name: str) -> list[dict]:
        body = payload(name)
        body["agent_version"] = self.versions[name]
        response = self.client.post("/api/v1/devices/heartbeat", headers=token(name), json=body)
        assert response.status_code == 200, response.text
        return response.json()["commands"]

    def upload(self, data: bytes):
        return self.client.post("/api/v1/updates", headers=BINARY, content=data)

    def rollout(self, version: str, *names: str):
        return self.client.post(f"/api/v1/updates/{version}/rollout", headers=ADMIN, json={"device_ids": list(names)})

    def states(self, version: str) -> dict[str, dict]:
        rows = self.client.get(f"/api/v1/updates/{version}/devices", headers=ADMIN).json()
        return {row["device_id"]: row for row in rows}

    def finish(self, name: str, command: dict, ok: bool, message: str, new_version: str | None = None) -> None:
        response = self.client.post(
            f"/api/v1/devices/{name}/commands/{command['command_id']}/result",
            headers=token(name), json={"ok": ok, "message": message},
        )
        assert response.status_code == 204
        if new_version:
            self.versions[name] = new_version
            self.beat(name)

    def close(self) -> None:
        self.client.__exit__(None, None, None)


@pytest.fixture
def fleet(tmp_path):
    made = Fleet(tmp_path, {"pilot-device": "0.1.14", "second-device": "0.1.14", "legacy-device": "0.1.13"})
    yield made
    made.close()


# --- what counts as a package ------------------------------------------------


def test_good_package_is_described() -> None:
    data = package()

    info = inspect_package(data)

    assert info == {"version": "0.1.15", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
                    "file_count": 5, "commit": "a" * 40}


def repack(data: bytes, change) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as source, tarfile.open(fileobj=raw, mode="w:gz") as out:
        for member in source.getmembers():
            body = source.extractfile(member).read()
            member, body = change(member, body)
            if member is not None:
                member.size = len(body)
                out.addfile(member, io.BytesIO(body))
    return raw.getvalue()


def lone_entry(name: str, kind=tarfile.REGTYPE) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as out:
        entry = tarfile.TarInfo(name)
        entry.type = kind
        entry.linkname = "/etc/shadow"
        out.addfile(entry, io.BytesIO(b""))
    return raw.getvalue()


@pytest.mark.parametrize(
    ("data", "problem"),
    [
        (b"", "empty"),
        (b"plain text, not an archive", "not a device update package"),
        (lone_entry("../escape"), "unsafe entry"),
        (lone_entry("/etc/passwd"), "unsafe entry"),
        (lone_entry("device/x", tarfile.SYMTYPE), "unsafe entry"),
        (lone_entry("hub/backend/api.py"), "unexpected file"),
        (lone_entry("device/only.py"), "no usable manifest"),
        (repack(package(), lambda m, b: (m, b + b"#" if m.name.endswith("stream_player.py") else b)), "do not match its manifest"),
        (repack(package(), lambda m, b: (None if m.name.endswith("stream_hub_update.py") else m, b)), "do not match its manifest"),
        (builder.pack({k: v for k, v in release("0.1.15").items() if "update" not in k}, "0.1.15"), "missing device/installer/update"),
        (builder.pack(release("0.1.15"), "0.1.16"), "version and the agent version inside it differ"),
        (package("0.1.13"), "before 0.1.14"),
    ],
)
def test_unusable_package_is_refused_with_a_reason(data, problem) -> None:
    with pytest.raises(ValueError, match=problem):
        inspect_package(data)


@pytest.mark.parametrize(("version", "capable"), [("0.1.14", True), ("0.2.0", True), ("1.0.0", True),
                                                   ("0.1.13", False), ("0.1.9", False), ("dev", False), (None, False)])
def test_only_agents_from_0_1_14_can_update_remotely(version, capable) -> None:
    assert update_capable(version) is capable


# --- storing and handing out -------------------------------------------------


def test_uploaded_package_is_listed_with_how_far_it_has_spread(fleet) -> None:
    data = package()

    saved = fleet.upload(data)

    assert saved.status_code == 200, saved.text
    listed = fleet.client.get("/api/v1/updates", headers=ADMIN).json()
    assert [(item["version"], item["size"], item["devices_on_version"], item["devices_total"]) for item in listed] == [
        ("0.1.15", len(data), 0, 3)
    ]
    assert listed[0]["sha256"] == hashlib.sha256(data).hexdigest() and listed[0]["commit"] == "a" * 40


def test_upload_needs_an_administrator_and_a_real_package(fleet) -> None:
    assert fleet.client.post("/api/v1/updates", content=package()).status_code == 401
    refused = fleet.upload(b"not a package")
    assert refused.status_code == 422 and "Paket kabul edilmedi" in refused.json()["detail"]
    assert fleet.client.get("/api/v1/updates", headers=ADMIN).json() == []


def test_same_package_twice_is_fine_but_a_version_is_never_silently_replaced(fleet) -> None:
    first = package()
    assert fleet.upload(first).status_code == 200
    assert fleet.upload(first).status_code == 200

    other = fleet.upload(package(**{"device/player/stream_player.py": b"# different\n"}))

    assert other.status_code == 422 and "already stored" in other.json()["detail"]
    served = fleet.client.get("/api/v1/devices/pilot-device/updates/0.1.15/package", headers=token("pilot-device"))
    assert served.content == first


def test_newest_release_is_listed_first(fleet) -> None:
    for version in ("0.1.15", "0.1.100", "0.2.0"):
        assert fleet.upload(package(version)).status_code == 200

    assert [item["version"] for item in fleet.client.get("/api/v1/updates", headers=ADMIN).json()] == [
        "0.2.0", "0.1.100", "0.1.15"
    ]


def test_device_downloads_exactly_what_was_uploaded(fleet) -> None:
    data = package()
    fleet.upload(data)
    path = "/api/v1/devices/pilot-device/updates/0.1.15/package"

    assert fleet.client.get(path, headers=token("pilot-device")).content == data
    assert fleet.client.get(path, headers=token("second-device")).status_code == 401
    assert fleet.client.get(path).status_code == 401
    assert fleet.client.get(path, headers=ADMIN).status_code == 401
    assert fleet.client.get("/api/v1/devices/pilot-device/updates/0.1.99/package",
                            headers=token("pilot-device")).status_code == 404


def test_package_damaged_on_disk_is_not_handed_out(fleet) -> None:
    fleet.upload(package())
    stored = fleet.app.state.database.update_package_path("0.1.15")
    stored.write_bytes(stored.read_bytes()[:-10])

    response = fleet.client.get("/api/v1/devices/pilot-device/updates/0.1.15/package", headers=token("pilot-device"))

    assert response.status_code == 404


def test_deleted_package_is_gone_from_list_and_disk(fleet) -> None:
    fleet.upload(package())
    stored = fleet.app.state.database.update_package_path("0.1.15")
    assert stored.is_file()

    assert fleet.client.delete("/api/v1/updates/0.1.15", headers=ADMIN).status_code == 204

    assert not stored.exists()
    assert fleet.client.get("/api/v1/updates", headers=ADMIN).json() == []
    assert fleet.client.delete("/api/v1/updates/0.1.15", headers=ADMIN).status_code == 404
    assert fleet.rollout("0.1.15", "pilot-device").status_code == 404


# --- who may be given a release ----------------------------------------------


def test_update_reaches_the_device_as_a_command_describing_the_package(fleet) -> None:
    data = package()
    fleet.upload(data)

    sent = fleet.rollout("0.1.15", "pilot-device")

    assert sent.json() == [{"device_id": "pilot-device", "name": "stream-test-01", "ok": True, "detail": "queued"}]
    command = fleet.beat("pilot-device")[0]
    assert command["command"] == "update"
    assert command["update"] == {"version": "0.1.15", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    assert fleet.beat("second-device") == []
    assert fleet.states("0.1.15")["pilot-device"]["command_status"] == "delivered"


def test_release_goes_to_one_device_before_it_goes_to_the_rest(fleet) -> None:
    fleet.upload(package())

    together = fleet.rollout("0.1.15", "pilot-device", "second-device")

    assert together.status_code == 409 and "Önce tek cihazda deneyin" in together.json()["detail"]
    assert fleet.beat("pilot-device") == [] and fleet.beat("second-device") == []

    assert fleet.rollout("0.1.15", "pilot-device").status_code == 200
    while_trying = fleet.rollout("0.1.15", "second-device")
    assert while_trying.status_code == 409, "the first attempt has not reported yet"

    command = fleet.beat("pilot-device")[0]
    fleet.finish("pilot-device", command, True, "updated 0.1.14 -> 0.1.15; verified in 31s", new_version="0.1.15")

    after = fleet.rollout("0.1.15", "second-device")
    assert after.status_code == 200 and after.json()[0]["ok"] is True
    assert fleet.beat("second-device")[0]["update"]["version"] == "0.1.15"


def test_failed_first_attempt_does_not_open_the_fleet(fleet) -> None:
    fleet.upload(package())
    fleet.rollout("0.1.15", "pilot-device")
    command = fleet.beat("pilot-device")[0]
    fleet.finish("pilot-device", command, False, "update to 0.1.15 failed: player is not playing; back on 0.1.14")

    assert fleet.rollout("0.1.15", "pilot-device", "second-device").status_code == 409
    state = fleet.states("0.1.15")["pilot-device"]
    assert (state["command_status"], state["on_version"]) == ("failed", False)
    assert "back on 0.1.14" in state["command_message"]
    retry = fleet.rollout("0.1.15", "second-device")
    assert retry.status_code == 200, "another single device may be tried"


def test_device_that_cannot_update_remotely_is_skipped_with_a_reason(fleet) -> None:
    fleet.upload(package())

    result = fleet.rollout("0.1.15", "legacy-device", "unknown-device")

    assert [(item["device_id"], item["ok"]) for item in result.json()] == [
        ("legacy-device", False), ("unknown-device", False)
    ]
    assert "SSH" in result.json()[0]["detail"] and "unknown" in result.json()[1]["detail"]
    assert fleet.beat("legacy-device") == [], "an old agent must never be sent a command it does not know"
    assert fleet.states("0.1.15")["legacy-device"]["capable"] is False


def test_device_is_not_given_the_same_release_twice(fleet) -> None:
    fleet.upload(package())
    fleet.rollout("0.1.15", "pilot-device")
    command = fleet.beat("pilot-device")[0]
    fleet.finish("pilot-device", command, True, "updated", new_version="0.1.15")

    again = fleet.rollout("0.1.15", "pilot-device", "second-device", "second-device")

    assert [(item["device_id"], item["ok"], item["detail"]) for item in again.json()] == [
        ("pilot-device", False, "already on 0.1.15"), ("second-device", True, "queued"),
    ]
    assert fleet.rollout("0.1.15", "second-device").json()[0]["detail"] == "an update to this release is already under way"
    assert len(fleet.beat("second-device")) == 1


def test_generic_command_endpoint_cannot_start_an_update(fleet) -> None:
    response = fleet.client.post("/api/v1/devices/pilot-device/commands", headers=ADMIN, json={"command": "update"})

    assert response.status_code == 422


def test_update_waits_longer_than_a_restart_but_not_for_ever(fleet) -> None:
    fleet.upload(package())
    fleet.rollout("0.1.15", "pilot-device")

    age_commands(fleet.app, 1_700)
    assert len(fleet.beat("pilot-device")) == 1
    age_commands(fleet.app, 200)

    assert fleet.beat("pilot-device") == []
    assert fleet.states("0.1.15")["pilot-device"]["command_status"] == "expired"
    assert fleet.rollout("0.1.15", "pilot-device").status_code == 200, "an expired attempt can be repeated"


def test_update_shows_in_the_devices_command_history(fleet) -> None:
    fleet.upload(package())
    fleet.rollout("0.1.15", "pilot-device")

    history = fleet.client.get("/api/v1/devices/pilot-device/commands", headers=ADMIN).json()

    assert history[0]["command"] == "update" and history[0]["update"]["version"] == "0.1.15"


def test_update_list_needs_an_administrator(fleet) -> None:
    fleet.upload(package())

    for path in ("/api/v1/updates", "/api/v1/updates/0.1.15/devices"):
        assert fleet.client.get(path).status_code == 401
    assert fleet.client.post("/api/v1/updates/0.1.15/rollout", json={"device_ids": ["pilot-device"]}).status_code == 401
    assert fleet.client.delete("/api/v1/updates/0.1.15").status_code == 401
    assert fleet.client.get("/api/v1/updates/9.9.9/devices", headers=ADMIN).status_code == 404


# --- progress ---------------------------------------------------------------


def progress(*, silent: float = 2.0, stalled: float = 0.0) -> dict:
    return {"count": 40, "at": (DEVICE_NOW - timedelta(seconds=silent)).isoformat(),
            "position": 80.0, "stalled_seconds": stalled}


def judged_with(player_extra: dict, **overrides) -> dict:
    body = status()
    body["player"].update(player_extra)
    return judge(status=body, **overrides)


def test_player_that_reports_moving_playback_is_healthy() -> None:
    assert codes(judged_with({"progress": progress()})) == []


def test_player_that_stopped_reporting_is_frozen() -> None:
    result = judged_with({"progress": progress(silent=60)})

    assert codes(result) == ["player_frozen"]
    assert (result["issues"][0]["level"], result["issues"][0]["detail"]) == ("bad", "silent")


def test_playback_that_does_not_advance_is_flagged() -> None:
    result = judged_with({"progress": progress(stalled=20)})

    assert [(item["code"], item["level"], item["detail"]) for item in result["issues"]
            if item["level"] != "info"] == [("player_frozen", "warn", "stalled")]


def test_silence_is_measured_on_the_hub_clock() -> None:
    """The report was fresh when sent, but the device has said nothing since."""
    result = judged_with({"progress": progress(silent=5)}, last_seen=NOW - timedelta(seconds=50))

    assert codes(result) == ["player_frozen"]


def test_frozen_player_is_only_reported_while_it_claims_to_play() -> None:
    body = status("reconnecting")
    body["player"]["progress"] = progress(silent=300)

    assert codes(judge(status=body)) == ["not_playing"]


def test_device_without_progress_reports_is_not_judged_on_them() -> None:
    assert codes(judged_with({})) == []
    assert codes(judged_with({"progress": "nonsense"})) == []


def test_progress_survives_the_heartbeat(fleet) -> None:
    body = payload("pilot-device")
    body["agent_version"] = "0.1.14"
    body["status"]["player"]["progress"] = {
        "count": 9, "at": body["status"]["timestamp"], "position": 44.5, "stalled_seconds": 0.0,
    }

    assert fleet.client.post("/api/v1/devices/heartbeat", headers=token("pilot-device"), json=body).status_code == 200

    with fleet.app.state.database.connect() as connection:
        stored = connection.execute(
            "SELECT raw_status_json FROM devices WHERE device_id = 'pilot-device'"
        ).fetchone()[0]
    assert json.loads(stored)["player"]["progress"]["count"] == 9
    device = fleet.client.get("/api/v1/devices/pilot-device", headers=ADMIN).json()
    assert [item["code"] for item in device["health"]["issues"] if item["level"] != "info"] == []
