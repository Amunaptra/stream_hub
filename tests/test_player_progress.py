"""v0.1.14: the player keeps saying how playback is moving, not just that it started."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from stream_agent.models import PlayerState, StreamItem

SPEC = importlib.util.spec_from_file_location(
    "progress_player",
    Path(__file__).resolve().parents[1] / "device" / "player" / "stream_player.py",
)
assert SPEC is not None and SPEC.loader is not None
P = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = P
SPEC.loader.exec_module(P)

ONE = StreamItem(id="one", url="rtmp://source/live/one", seconds=20)


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def monotonic(self):
        return self.now


@pytest.fixture
def player(monkeypatch, tmp_path):
    clock = Clock()
    monkeypatch.setattr(P, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(P, "STATE_FILE", tmp_path / "player-state.json")
    monkeypatch.setattr(P.time, "monotonic", clock.monotonic)
    P._LAST_STATE.clear()
    P._PROGRESS.update({"count": 0, "position": None, "reported": 0.0})
    P.STOP_REQUESTED.clear()
    yield clock
    P.STOP_REQUESTED.clear()


def state(tmp_path) -> dict:
    return json.loads((tmp_path / "player-state.json").read_text())


def test_every_state_carries_progress_the_agent_can_read(player, tmp_path) -> None:
    P.write_state("playing", ONE, message="playing", load_ms=40)

    written = state(tmp_path)

    assert written["progress"]["count"] == 0 and written["progress"]["position"] is None
    assert written["status"] == "playing" and written["transition"]["load_ms"] == 40
    assert PlayerState.model_validate(written).progress.count == 0


def test_moving_playback_advances_the_counter_every_few_seconds(player, tmp_path) -> None:
    P.write_state("playing", ONE)
    started = state(tmp_path)

    for second in range(1, 16):
        player.now += 1
        P.report_progress(float(second), 0.0)

    written = state(tmp_path)
    assert written["progress"]["count"] == 3, "one report per PROGRESS_REPORT_SECONDS"
    assert written["progress"]["position"] == 15.0
    assert written["updated_at"] == started["updated_at"], "a progress report is not a transition"
    assert written["stream_id"] == "one" and written["started_at"] == started["started_at"]


def test_frozen_picture_stops_the_counter_but_not_the_reports(player, tmp_path) -> None:
    P.write_state("playing", ONE)
    player.now += 5
    P.report_progress(12.0, 0.0)
    first = state(tmp_path)["progress"]

    player.now += 5
    P.report_progress(12.0, 5.0)
    second = state(tmp_path)["progress"]

    assert (first["count"], second["count"]) == (1, 1)
    assert second["stalled_seconds"] == 5.0
    assert second["at"] >= first["at"]


def test_unknown_position_is_not_counted_as_movement(player, tmp_path) -> None:
    P.write_state("playing", ONE)
    player.now += 5
    P.report_progress(None, 5.0)

    assert state(tmp_path)["progress"] == {**state(tmp_path)["progress"], "count": 0, "position": None}


def test_progress_report_can_never_break_playback(player, tmp_path, monkeypatch) -> None:
    P.write_state("playing", ONE)

    def broken(_payload):
        raise OSError("read-only file system")

    monkeypatch.setattr(P, "atomic_state", broken)
    player.now += 5

    P.report_progress(3.0, 0.0)  # must not raise


def test_nothing_is_reported_before_the_first_state(player, tmp_path) -> None:
    player.now += 60
    P.report_progress(3.0, 0.0)

    assert not (tmp_path / "player-state.json").exists()


def test_wait_loop_reports_while_a_source_plays(player, tmp_path, monkeypatch) -> None:
    P.write_state("playing", ONE)

    class Mpv:
        progress = None

        def __init__(self):
            self.position = 0.0

        def idle(self):
            return False

        def get_property(self, name):
            if name == "time-pos":
                self.position += 1.0
                return self.position
            return False

    def wait(seconds):
        player.now += max(seconds, 0.001)
        return False

    monkeypatch.setattr(P.STOP_REQUESTED, "wait", wait)

    assert P.wait_for_stream_duration(Mpv(), 12) == "duration"
    assert state(tmp_path)["progress"]["count"] >= 2
