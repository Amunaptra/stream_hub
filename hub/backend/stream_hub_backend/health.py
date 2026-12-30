"""Device health as the Hub sees it.

Standard library only, so the same rules can be run against a database backup.

Two clocks are involved and they must not be mixed. Devices have no battery
clock and can be months behind, so:

* how long ago the Hub heard from a device is measured on the Hub clock;
* how old a value was when the device reported it is measured on the device
  clock (device time minus device time, so the error cancels out).

Adding the two gives an age that is right whatever the device believes the
date to be.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

# A status the player passes through while changing streams is not a fault.
# The player reports progress every 5 s while a source is on screen.
PLAYER_SILENT_SECONDS = 45.0
PLAYBACK_STALLED_SECONDS = 15.0
TRANSIENT_GRACE_SECONDS = 30.0
# The Hub hands a new playlist over on the next heartbeat; give it a few.
CONFIG_SYNC_GRACE_SECONDS = 60.0
# Devices probe their sources every five minutes. A result much older than
# that says nothing about the source any more.
STREAM_CHECK_STALE_SECONDS = 1200.0
CLOCK_OFFSET_NOTICE_SECONDS = 120.0

DISK_PERCENT_LIMIT = 90.0
TEMPERATURE_LIMIT_C = 80.0
LOG_USAGE_LIMIT_BYTES = 900 * 1024 * 1024

LEVEL_ORDER = {"ok": 0, "info": 0, "warn": 1, "bad": 2}


def parse_moment(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _seconds(later: datetime | None, earlier: datetime | None) -> float | None:
    if later is None or earlier is None:
        return None
    return (later - earlier).total_seconds()


def age_now(
    reported_at: datetime | None,
    value_at: Any,
    seconds_since_heartbeat: float,
) -> float | None:
    """Age of a device-stamped value, right now, immune to a wrong device clock."""
    on_device = _seconds(reported_at, parse_moment(value_at))
    if on_device is None:
        return None
    return max(0.0, on_device) + max(0.0, seconds_since_heartbeat)


def classify_streams(
    *,
    streams: list[dict[str, Any]],
    checks: list[dict[str, Any]],
    reported_at: datetime | None,
    seconds_since_heartbeat: float,
) -> list[dict[str, Any]]:
    """One entry per probe result: ok, failing, standby or stale.

    A priority source is normally only on air during a live event. When it does
    not answer it is waiting, not broken.
    """
    priority_ids = {
        stream.get("id") for stream in streams if stream.get("priority")
    }
    result = []
    for check in checks:
        age = age_now(reported_at, check.get("checked_at"), seconds_since_heartbeat)
        if not check.get("enabled", True):
            state = "disabled"
        elif age is not None and age > STREAM_CHECK_STALE_SECONDS:
            state = "stale"
        elif check.get("ok"):
            state = "ok"
        elif check.get("id") in priority_ids:
            state = "standby"
        else:
            state = "failing"
        result.append(
            {
                "id": check.get("id"),
                "state": state,
                "age_seconds": None if age is None else round(age, 1),
                "priority": check.get("id") in priority_ids,
            }
        )
    return result


def evaluate_device(
    *,
    now: datetime,
    last_seen: datetime,
    online: bool,
    approved: bool,
    player_service: str,
    status: dict[str, Any],
    streams: list[dict[str, Any]],
    checks: list[dict[str, Any]],
    config_sync_status: str | None = None,
    config_updated_at: datetime | None = None,
    disk_percent: float = 0.0,
    temperature_c: float | None = None,
    log_usage_bytes: int = 0,
) -> dict[str, Any]:
    since_heartbeat = max(0.0, (now - last_seen).total_seconds())
    reported_at = parse_moment(status.get("timestamp"))
    player = status.get("player") or {}
    player_status = str(player.get("status") or "unknown")
    state_age = age_now(reported_at, player.get("updated_at"), since_heartbeat)
    clock_offset = _seconds(reported_at, last_seen)

    classified = classify_streams(
        streams=streams,
        checks=checks,
        reported_at=reported_at,
        seconds_since_heartbeat=since_heartbeat,
    )
    counts = {"ok": 0, "failing": 0, "standby": 0, "stale": 0}
    for item in classified:
        if item["state"] in counts:
            counts[item["state"]] += 1

    issues: list[dict[str, Any]] = []

    def add(code: str, level: str, detail: str | None = None) -> None:
        issues.append({"code": code, "level": level, "detail": detail})

    if not approved:
        add("pending_approval", "info")
    if not online:
        # What an unreachable device last said is history, not a diagnosis.
        add("offline", "bad")
    elif approved:
        if player_service != "active":
            add("player_service", "bad", player_service)
        elif player_status != "playing":
            settled = state_age is None or state_age >= TRANSIENT_GRACE_SECONDS
            if settled:
                level = "bad" if player_status in {"reconnecting", "stopped"} else "warn"
                add("not_playing", level, player_status)
        else:
            # Devices from 0.1.14 on say how playback is moving. "playing" with
            # a silent or motionless player is a frozen picture.
            progress = player.get("progress") if isinstance(player.get("progress"), dict) else None
            if progress:
                silent_for = age_now(reported_at, progress.get("at"), since_heartbeat)
                stalled = progress.get("stalled_seconds")
                if silent_for is not None and silent_for >= PLAYER_SILENT_SECONDS:
                    add("player_frozen", "bad", "silent")
                elif isinstance(stalled, (int, float)) and stalled >= PLAYBACK_STALLED_SECONDS:
                    add("player_frozen", "warn", "stalled")
            if player.get("source_role") == "fallback":
                add("on_fallback", "warn", player.get("stream_id"))

        failing = [item["id"] for item in classified if item["state"] == "failing"]
        if failing:
            normal = [
                item
                for item in classified
                if not item["priority"] and item["state"] in {"ok", "failing"}
            ]
            # With every normal source gone nothing can be on screen, unless
            # the device is known to be showing a fallback right now.
            on_fallback = (
                player_status == "playing" and player.get("source_role") == "fallback"
            )
            everything = len(failing) == len(normal) and not on_fallback
            add(
                "sources_failing",
                "bad" if everything else "warn",
                ", ".join(str(item) for item in failing[:6]),
            )

        resources = []
        if disk_percent >= DISK_PERCENT_LIMIT:
            resources.append("disk")
        if temperature_c is not None and temperature_c >= TEMPERATURE_LIMIT_C:
            resources.append("temperature")
        if log_usage_bytes >= LOG_USAGE_LIMIT_BYTES:
            resources.append("logs")
        if resources:
            add("resources", "bad", ", ".join(resources))

        if config_sync_status == "failed":
            add("config_failed", "bad")
        elif config_sync_status in {"pending", "delivered"}:
            waited = _seconds(now, config_updated_at)
            if waited is None or waited >= CONFIG_SYNC_GRACE_SECONDS:
                add("config_waiting", "warn", config_sync_status)

        if clock_offset is not None and abs(clock_offset) >= CLOCK_OFFSET_NOTICE_SECONDS:
            add("clock", "info")

    level = "ok"
    for issue in issues:
        if LEVEL_ORDER[issue["level"]] > LEVEL_ORDER[level]:
            level = issue["level"]

    return {
        "level": level,
        "issues": issues,
        "seconds_since_heartbeat": round(since_heartbeat, 1),
        "clock_offset_seconds": None if clock_offset is None else round(clock_offset, 1),
        "player_status": player_status,
        "player_state_age_seconds": None if state_age is None else round(state_age, 1),
        "streams_ok": counts["ok"],
        "streams_failing": counts["failing"],
        "streams_standby": counts["standby"],
        "streams_stale": counts["stale"],
        "streams": classified,
    }


SOURCE_VERDICT_ORDER = {"down": 0, "partial": 1, "unknown": 2, "standby": 3, "ok": 4}


def summarize_sources(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The same probe results turned round: one entry per source address.

    A source that fails on every device that uses it is a source problem. One
    that fails on some devices and works on others points at those devices or
    their part of the network.
    """
    sources: dict[str, dict[str, Any]] = {}
    for device in devices:
        states = {item["id"]: item for item in device.get("states", [])}
        for stream in device.get("streams", []):
            url = stream.get("url")
            if not url or not stream.get("enabled", True):
                continue
            checked = states.get(stream.get("id"))
            if not device.get("online"):
                state = "offline"
            elif checked is None or checked["state"] == "disabled":
                state = "unknown"
            else:
                state = checked["state"]
            playing = bool(
                device.get("online")
                and device.get("player_status") == "playing"
                and device.get("current_stream_id") == stream.get("id")
            )
            entry = sources.setdefault(url, {"url": url, "ids": set(), "devices": []})
            entry["ids"].add(str(stream.get("id")))
            entry["devices"].append(
                {
                    "device_id": device.get("device_id"),
                    "name": device.get("name"),
                    "stream_id": stream.get("id"),
                    "priority": bool(stream.get("priority")),
                    "state": state,
                    "age_seconds": checked["age_seconds"] if checked else None,
                    "playing": playing,
                    "on_fallback": playing and device.get("source_role") == "fallback",
                }
            )

    result = []
    for entry in sources.values():
        counts = {name: 0 for name in ("ok", "failing", "standby", "stale", "unknown", "offline")}
        for item in entry["devices"]:
            counts[item["state"]] += 1
        if counts["failing"] and counts["ok"]:
            verdict = "partial"
        elif counts["failing"]:
            verdict = "down"
        elif counts["ok"]:
            verdict = "ok"
        elif counts["standby"]:
            verdict = "standby"
        else:
            verdict = "unknown"
        entry["devices"].sort(
            key=lambda item: (item["state"] != "failing", str(item["name"]).casefold())
        )
        result.append(
            {
                "url": entry["url"],
                "ids": sorted(entry["ids"], key=str.casefold),
                "verdict": verdict,
                "device_count": len(entry["devices"]),
                "playing_count": sum(1 for item in entry["devices"] if item["playing"]),
                "counts": counts,
                "devices": entry["devices"],
            }
        )
    result.sort(
        key=lambda item: (
            SOURCE_VERDICT_ORDER[item["verdict"]],
            -item["device_count"],
            item["url"],
        )
    )
    return result

