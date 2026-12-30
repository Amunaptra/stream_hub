"""Command expiry, reason notes and the source-centred view."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from stream_hub_backend.health import summarize_sources
from stream_hub_backend.settings import HubSettings

from test_hub_api import ADMIN, DEVICE_TOKEN, make_client, payload

TOKEN = {"Authorization": f"Bearer {DEVICE_TOKEN}"}
DEVICE = "odroid-test-001"


def approved_client(tmp_path):
    client, app = make_client(tmp_path)
    client.__enter__()
    client.post("/api/v1/devices/heartbeat", headers=TOKEN, json=payload())
    client.post(f"/api/v1/devices/{DEVICE}/approve", headers=ADMIN)
    return client, app


def give(client, command="reboot", **extra):
    response = client.post(
        f"/api/v1/devices/{DEVICE}/commands", headers=ADMIN, json={"command": command, **extra}
    )
    assert response.status_code == 200, response.text
    return response.json()


def age_commands(app, seconds: float) -> None:
    """Pretend every command was given that long ago, on the Hub clock."""
    with app.state.database.connect() as connection:
        for row in connection.execute("SELECT command_id, created_at FROM commands").fetchall():
            moved = datetime.fromisoformat(row["created_at"]) - timedelta(seconds=seconds)
            connection.execute(
                "UPDATE commands SET created_at = ? WHERE command_id = ?",
                (moved.isoformat(), row["command_id"]),
            )


def heartbeat_commands(client) -> list[dict]:
    return client.post("/api/v1/devices/heartbeat", headers=TOKEN, json=payload()).json()["commands"]


def history(client) -> list[dict]:
    return client.get(f"/api/v1/devices/{DEVICE}/commands", headers=ADMIN).json()


def test_command_reaches_a_device_that_is_listening(tmp_path) -> None:
    client, _ = approved_client(tmp_path)
    given = give(client, reason="  Siyah ekran: kasa üstü  ")

    assert given["reason"] == "Siyah ekran: kasa üstü"
    assert [item["command"] for item in heartbeat_commands(client)] == ["reboot"]
    record = history(client)[0]
    assert (record["status"], record["reason"]) == ("delivered", "Siyah ekran: kasa üstü")
    assert record["age_seconds"] < 5
    client.__exit__(None, None, None)


def test_reason_never_travels_to_the_device(tmp_path) -> None:
    client, _ = approved_client(tmp_path)
    give(client, reason="Bakım")

    sent = heartbeat_commands(client)[0]
    assert set(sent) == {"command_id", "command", "hub_url", "update", "created_at"}
    assert "Bakım" not in str(sent)
    client.__exit__(None, None, None)


def test_reboot_given_to_a_silent_device_does_not_run_when_it_returns(tmp_path) -> None:
    client, app = approved_client(tmp_path)
    give(client)
    age_commands(app, 601)

    assert heartbeat_commands(client) == []
    record = history(client)[0]
    assert record["status"] == "expired"
    assert "did not collect" in record["result_message"]
    # And it stays gone on every later heartbeat.
    assert heartbeat_commands(client) == []
    client.__exit__(None, None, None)


def test_command_inside_its_window_is_still_delivered(tmp_path) -> None:
    client, app = approved_client(tmp_path)
    give(client)
    age_commands(app, 590)

    assert len(heartbeat_commands(client)) == 1
    client.__exit__(None, None, None)


def test_delivered_command_without_a_result_stops_being_resent(tmp_path) -> None:
    client, app = approved_client(tmp_path)
    give(client)
    assert len(heartbeat_commands(client)) == 1
    age_commands(app, 700)

    assert heartbeat_commands(client) == []
    record = history(client)[0]
    assert record["status"] == "expired"
    assert "never reported" in record["result_message"]
    client.__exit__(None, None, None)


def test_late_result_still_records_what_really_happened(tmp_path) -> None:
    client, app = approved_client(tmp_path)
    given = give(client)
    heartbeat_commands(client)
    age_commands(app, 700)
    assert history(client)[0]["status"] == "expired"

    reported = client.post(
        f"/api/v1/devices/{DEVICE}/commands/{given['command_id']}/result",
        headers=TOKEN, json={"ok": True, "message": "reboot scheduled"},
    )

    assert reported.status_code == 204
    assert history(client)[0]["status"] == "completed"
    client.__exit__(None, None, None)


def test_hub_address_change_waits_longer_than_a_restart(tmp_path) -> None:
    client, app = approved_client(tmp_path)
    give(client, "hub_url_change", hub_url="http://192.168.50.10:8788")
    give(client, "player_restart")
    age_commands(app, 3600)

    assert [item["command"] for item in heartbeat_commands(client)] == ["hub_url_change"]
    age_commands(app, 86_400)
    assert heartbeat_commands(client) == []
    client.__exit__(None, None, None)


def test_expiry_window_comes_from_settings(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("STREAM_HUB_ADMIN_PASSWORD", "secure-test-password")
    monkeypatch.setenv("STREAM_HUB_COMMAND_TTL", "5")  # too small: floor applies
    monkeypatch.setenv("STREAM_HUB_HUB_URL_COMMAND_TTL", "7200")
    settings = HubSettings.from_env()

    assert (settings.command_ttl_seconds, settings.hub_url_command_ttl_seconds) == (30, 7200)

    client, app = approved_client(tmp_path)
    app.state.database.command_ttl_seconds = 60
    give(client)
    age_commands(app, 61)
    assert heartbeat_commands(client) == []
    client.__exit__(None, None, None)


def test_reason_is_optional_and_bounded(tmp_path) -> None:
    client, _ = approved_client(tmp_path)

    assert give(client, reason="   ")["reason"] is None
    too_long = client.post(
        f"/api/v1/devices/{DEVICE}/commands", headers=ADMIN,
        json={"command": "reboot", "reason": "x" * 201},
    )
    assert too_long.status_code == 422
    client.__exit__(None, None, None)


def test_existing_database_gains_the_reason_column(tmp_path) -> None:
    client, app = approved_client(tmp_path)
    give(client)
    client.__exit__(None, None, None)
    path = tmp_path / "hub.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE commands DROP COLUMN reason")

    client, _ = make_client(tmp_path)
    with client:
        assert history(client)[0]["reason"] is None
        assert give(client, reason="Bakım")["reason"] == "Bakım"


# --- sources ----------------------------------------------------------------


def device(name: str, states: dict[str, str], *, online: bool = True, playing: str | None = None,
           role: str = "main", priority: tuple[str, ...] = ()) -> dict:
    return {
        "device_id": f"id-{name}", "name": name, "online": online,
        "player_status": "playing", "current_stream_id": playing, "source_role": role,
        "streams": [
            {"id": key, "url": f"rtmp://media/{key}", "enabled": True, "priority": key in priority}
            for key in states
        ],
        "states": [
            {"id": key, "state": value, "age_seconds": 30.0, "priority": key in priority}
            for key, value in states.items() if value != "none"
        ],
    }


def verdicts(devices: list[dict]) -> dict[str, str]:
    return {item["url"].rsplit("/", 1)[1]: item["verdict"] for item in summarize_sources(devices)}


def test_source_failing_everywhere_is_a_source_problem() -> None:
    result = summarize_sources([
        device("A", {"one": "failing", "two": "ok"}, playing="two"),
        device("B", {"one": "failing", "two": "ok"}),
        device("C", {"one": "failing"}, online=False),
    ])

    assert [(item["url"], item["verdict"]) for item in result] == [
        ("rtmp://media/one", "down"), ("rtmp://media/two", "ok"),
    ]
    one = result[0]
    assert (one["device_count"], one["counts"]["failing"], one["counts"]["offline"]) == (3, 2, 1)
    assert result[1]["playing_count"] == 1


def test_source_failing_on_some_devices_points_at_those_devices() -> None:
    result = summarize_sources([
        device("Zeta", {"one": "ok"}), device("Alfa", {"one": "failing"}), device("Beta", {"one": "ok"}),
    ])

    assert result[0]["verdict"] == "partial"
    assert [item["name"] for item in result[0]["devices"]] == ["Alfa", "Beta", "Zeta"]


def test_priority_source_off_air_is_standby_and_sorted_after_problems() -> None:
    assert verdicts([
        device("A", {"live": "standby", "one": "ok", "old": "stale", "new": "none"}, priority=("live",)),
        device("B", {"live": "standby", "bad": "failing"}, priority=("live",)),
    ]) == {"bad": "down", "new": "unknown", "old": "unknown", "live": "standby", "one": "ok"}


def test_offline_devices_say_nothing_about_a_source() -> None:
    assert verdicts([device("A", {"one": "failing"}, online=False)]) == {"one": "unknown"}


def test_device_showing_the_fallback_is_named() -> None:
    result = summarize_sources([device("A", {"one": "failing"}, playing="one", role="fallback")])

    assert result[0]["devices"][0]["on_fallback"] is True
    assert result[0]["playing_count"] == 1


def test_disabled_streams_and_same_address_under_two_names() -> None:
    first = device("A", {"one": "ok"})
    second = device("B", {"uno": "ok"})
    second["streams"][0]["url"] = "rtmp://media/one"
    second["streams"].append({"id": "off", "url": "rtmp://media/off", "enabled": False})

    result = summarize_sources([first, second])

    assert len(result) == 1
    assert (result[0]["ids"], result[0]["device_count"]) == (["one", "uno"], 2)


def test_sources_endpoint_lists_only_approved_devices(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    with client:
        client.post("/api/v1/devices/heartbeat", headers=TOKEN, json=payload())
        assert client.get("/api/v1/sources", headers=ADMIN).json() == []
        client.post(f"/api/v1/devices/{DEVICE}/approve", headers=ADMIN)
        sources = client.get("/api/v1/sources", headers=ADMIN).json()
        assert client.get("/api/v1/sources").status_code == 401

    assert [(item["url"], item["verdict"], item["playing_count"]) for item in sources] == [
        ("http://media/salon-1.m3u8", "ok", 1)
    ]
    assert sources[0]["devices"][0]["name"] == "stream-test-01"
