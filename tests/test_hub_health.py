"""Device health as judged by the Hub, on the Hub clock."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from stream_hub_backend.health import age_now, classify_streams, evaluate_device

from test_hub_api import ADMIN, DEVICE_TOKEN, make_client, payload

NOW = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
# A device without a battery clock: four and a half years behind the Hub.
DEVICE_NOW = datetime(2022, 6, 14, 3, 0, 0, tzinfo=timezone.utc)

NORMAL = {"id": "salon-1", "priority": False}
SECOND = {"id": "salon-2", "priority": False}
LIVE = {"id": "canli", "priority": True}


def check(stream_id: str, ok: bool, *, ago: float = 30, enabled: bool = True) -> dict:
    return {
        "id": stream_id,
        "ok": ok,
        "enabled": enabled,
        "checked_at": (DEVICE_NOW - timedelta(seconds=ago)).isoformat(),
    }


def status(
    player: str = "playing", *, state_age: float = 40, role: str | None = "main"
) -> dict:
    return {
        "timestamp": DEVICE_NOW.isoformat(),
        "player": {
            "status": player,
            "stream_id": "salon-1",
            "source_role": role,
            "updated_at": (DEVICE_NOW - timedelta(seconds=state_age)).isoformat(),
        },
    }


def judge(**overrides) -> dict:
    arguments = dict(
        now=NOW,
        last_seen=NOW - timedelta(seconds=5),
        online=True,
        approved=True,
        player_service="active",
        status=status(),
        streams=[NORMAL, SECOND, LIVE],
        checks=[check("salon-1", True), check("salon-2", True)],
        disk_percent=25.0,
        temperature_c=55.0,
        log_usage_bytes=10_000_000,
    )
    arguments.update(overrides)
    return evaluate_device(**arguments)


def codes(result: dict, *, attention_only: bool = True) -> list[str]:
    return [
        issue["code"]
        for issue in result["issues"]
        if not attention_only or issue["level"] != "info"
    ]


def test_healthy_device_needs_no_attention() -> None:
    result = judge()

    assert result["level"] == "ok"
    assert codes(result) == []
    assert result["streams_ok"] == 2


def test_ages_do_not_depend_on_the_device_clock() -> None:
    """Device time minus device time, plus Hub time since the heartbeat."""
    result = judge(
        last_seen=NOW - timedelta(seconds=7),
        status=status(state_age=100),
        checks=[check("salon-1", True, ago=60)],
    )

    assert result["seconds_since_heartbeat"] == 7
    assert result["player_state_age_seconds"] == 107
    assert result["streams"][0]["age_seconds"] == 67
    # Reported for the operator, but never used to decide freshness.
    assert result["clock_offset_seconds"] < -4 * 365 * 86400
    assert codes(result) == []
    assert "clock" in codes(result, attention_only=False)


def test_value_stamped_after_the_report_is_not_given_a_negative_age() -> None:
    assert age_now(DEVICE_NOW, (DEVICE_NOW + timedelta(seconds=9)).isoformat(), 4) == 4
    assert age_now(DEVICE_NOW, None, 4) is None
    assert age_now(None, DEVICE_NOW.isoformat(), 4) is None


def test_silent_priority_source_is_standby_not_a_fault() -> None:
    result = judge(
        checks=[check("salon-1", True), check("salon-2", True), check("canli", False)]
    )

    assert result["level"] == "ok"
    assert result["streams_standby"] == 1
    assert result["streams_failing"] == 0
    assert codes(result) == []


def test_one_failing_normal_source_is_a_warning() -> None:
    result = judge(checks=[check("salon-1", True), check("salon-2", False)])

    assert result["level"] == "warn"
    issue = result["issues"][0]
    assert (issue["code"], issue["detail"]) == ("sources_failing", "salon-2")


def test_every_normal_source_failing_is_serious_whatever_priority_does() -> None:
    result = judge(
        checks=[check("salon-1", False), check("salon-2", False), check("canli", False)]
    )

    assert result["level"] == "bad"
    assert codes(result) == ["sources_failing"]
    assert result["streams_standby"] == 1


def test_dead_main_source_served_by_its_fallback_is_only_a_warning() -> None:
    result = judge(
        streams=[NORMAL], checks=[check("salon-1", False)], status=status(role="fallback")
    )

    assert result["level"] == "warn"
    assert codes(result) == ["on_fallback", "sources_failing"]


def test_stale_probe_result_is_neither_healthy_nor_failing() -> None:
    result = judge(checks=[check("salon-1", True), check("salon-2", False, ago=3600)])

    assert result["streams_stale"] == 1
    assert result["streams_failing"] == 0
    assert codes(result) == []


def test_disabled_stream_is_ignored() -> None:
    result = judge(
        checks=[check("salon-1", True), check("salon-2", False, enabled=False)]
    )

    assert codes(result) == []
    assert result["streams"][1]["state"] == "disabled"


def test_playing_from_the_fallback_is_flagged() -> None:
    result = judge(status=status(role="fallback"))

    assert result["level"] == "warn"
    assert codes(result) == ["on_fallback"]


@pytest.mark.parametrize(
    "player, state_age, expected_level",
    [
        ("reconnecting", 5, "ok"),  # passing through between two streams
        ("starting", 10, "ok"),
        ("reconnecting", 45, "bad"),
        ("stopped", 45, "bad"),
        ("idle", 45, "warn"),
        ("unknown", 45, "warn"),
    ],
)
def test_not_playing_counts_only_once_it_has_lasted(
    player: str, state_age: float, expected_level: str
) -> None:
    result = judge(status=status(player, state_age=state_age))

    assert result["level"] == expected_level
    assert codes(result) == ([] if expected_level == "ok" else ["not_playing"])


def test_long_lived_playing_state_is_not_a_fault() -> None:
    """One stream with no time limit legitimately keeps the same state for days."""
    result = judge(status=status(state_age=20 * 3600))

    assert result["level"] == "ok"
    assert result["player_state_age_seconds"] == 20 * 3600 + 5


def test_stopped_player_service_outranks_the_player_state() -> None:
    result = judge(player_service="failed", status=status("stopped"))

    assert result["level"] == "bad"
    assert codes(result) == ["player_service"]


def test_offline_device_reports_only_that() -> None:
    result = judge(
        online=False,
        last_seen=NOW - timedelta(hours=3),
        player_service="failed",
        checks=[check("salon-1", False)],
        disk_percent=99.0,
    )

    assert result["level"] == "bad"
    assert codes(result) == ["offline"]
    assert result["seconds_since_heartbeat"] == 3 * 3600


def test_unapproved_device_is_not_counted_as_a_problem() -> None:
    result = judge(approved=False, checks=[check("salon-1", False)])

    assert result["level"] == "ok"
    assert codes(result, attention_only=False) == ["pending_approval"]


@pytest.mark.parametrize(
    "overrides, detail",
    [
        ({"disk_percent": 93.0}, "disk"),
        ({"temperature_c": 84.0}, "temperature"),
        ({"log_usage_bytes": 950 * 1024 * 1024}, "logs"),
        ({"disk_percent": 93.0, "temperature_c": 84.0}, "disk, temperature"),
    ],
)
def test_resource_limits(overrides: dict, detail: str) -> None:
    result = judge(**overrides)

    assert result["level"] == "bad"
    attention = [i for i in result["issues"] if i["level"] != "info"]
    assert [(i["code"], i["detail"]) for i in attention] == [("resources", detail)]


@pytest.mark.parametrize(
    "sync, waited, expected",
    [
        ("pending", 10, []),  # goes out with the next heartbeat
        ("delivered", 20, []),
        ("pending", 300, ["config_waiting"]),
        ("delivered", 300, ["config_waiting"]),
        ("failed", 1, ["config_failed"]),
        ("applied", 9999, []),
    ],
)
def test_config_sync_is_given_time_to_arrive(sync: str, waited: float, expected: list) -> None:
    result = judge(
        config_sync_status=sync, config_updated_at=NOW - timedelta(seconds=waited)
    )

    assert codes(result) == expected


def test_unreadable_status_does_not_break_the_list() -> None:
    result = judge(status={"timestamp": "not-a-date", "player": None})

    assert result["player_status"] == "unknown"
    assert result["clock_offset_seconds"] is None
    assert result["player_state_age_seconds"] is None


def test_classification_without_any_playlist_knowledge() -> None:
    result = classify_streams(
        streams=[],
        checks=[check("canli", False)],
        reported_at=DEVICE_NOW,
        seconds_since_heartbeat=0,
    )

    assert result[0]["state"] == "failing"


# --- through the API ---------------------------------------------------------


def heartbeat_body(*, behind: timedelta, streams: list[dict], health: list[dict], player: dict) -> dict:
    body = payload()
    device_now = datetime.now(timezone.utc) - behind
    body["status"]["timestamp"] = device_now.isoformat()
    body["status"]["player"] = {
        "status": "playing",
        "stream_id": "salon-1",
        "url": "http://media/salon-1.m3u8",
        "started_at": device_now.isoformat(),
        "updated_at": (device_now - timedelta(seconds=90)).isoformat(),
        **player,
    }
    body["reported_config"]["streams"] = streams
    body["stream_health"] = [
        {
            "url": f"http://media/{item['id']}.m3u8",
            "enabled": True,
            "status_code": 200 if item["ok"] else None,
            "latency_ms": 20,
            "error": None if item["ok"] else "ConnectError",
            "checked_at": (device_now - timedelta(seconds=120)).isoformat(),
            **item,
        }
        for item in health
    ]
    return body


def stream(stream_id: str, **extra) -> dict:
    return {"id": stream_id, "enabled": True, "seconds": 60,
            "url": f"http://media/{stream_id}.m3u8", **extra}


def test_device_list_carries_health_judged_on_the_hub_clock(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    body = heartbeat_body(
        behind=timedelta(days=148),
        streams=[stream("salon-1"), stream("salon-2"), stream("canli", priority=True)],
        health=[{"id": "salon-1", "ok": True}, {"id": "salon-2", "ok": False},
                {"id": "canli", "ok": False}],
        player={},
    )
    with client:
        token = {"Authorization": f"Bearer {DEVICE_TOKEN}"}
        assert client.post("/api/v1/devices/heartbeat", headers=token, json=body).status_code == 200
        client.post(f"/api/v1/devices/{body['device_id']}/approve", headers=ADMIN)
        assert client.post("/api/v1/devices/heartbeat", headers=token, json=body).status_code == 200

        device = client.get("/api/v1/devices", headers=ADMIN).json()[0]
        single = client.get(f"/api/v1/devices/{body['device_id']}", headers=ADMIN).json()
        streams = client.get(
            f"/api/v1/devices/{body['device_id']}/stream-health", headers=ADMIN
        ).json()

    health = device["health"]
    assert health["level"] == "warn"
    assert [(i["code"], i["detail"]) for i in health["issues"] if i["level"] != "info"] == [
        ("sources_failing", "salon-2")
    ]
    assert (health["streams_ok"], health["streams_failing"], health["streams_standby"]) == (1, 1, 1)
    assert health["seconds_since_heartbeat"] < 5
    assert 90 <= health["player_state_age_seconds"] < 95
    assert health["clock_offset_seconds"] == pytest.approx(-148 * 86400, abs=5)
    assert single["health"]["level"] == "warn"

    by_id = {item["id"]: item for item in streams}
    assert {key: value["state"] for key, value in by_id.items()} == {
        "salon-1": "ok", "salon-2": "failing", "canli": "standby",
    }
    assert 120 <= by_id["salon-1"]["age_seconds"] < 125


def test_offline_device_shows_how_long_ago_the_hub_heard_from_it(tmp_path) -> None:
    client, app = make_client(tmp_path)
    body = payload()
    with client:
        client.post(
            "/api/v1/devices/heartbeat",
            headers={"Authorization": f"Bearer {DEVICE_TOKEN}"},
            json=body,
        )
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        with app.state.database.connect() as connection:
            connection.execute("UPDATE devices SET last_seen = ?", (old,))
        device = client.get("/api/v1/devices", headers=ADMIN).json()[0]

    assert device["online"] is False
    assert [i["code"] for i in device["health"]["issues"]] == ["pending_approval", "offline"]
    assert device["health"]["seconds_since_heartbeat"] == pytest.approx(7200, abs=5)
