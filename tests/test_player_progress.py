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
    P._PROGRESS.update({"count": 0, "moved": False, "reported": clock.now})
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
        P.report_progress(float(second), 0.0, True)

    written = state(tmp_path)
    assert written["progress"]["count"] == 3, "one report per PROGRESS_REPORT_SECONDS"
    assert written["progress"]["position"] == 15.0
    assert written["updated_at"] == started["updated_at"], "a progress report is not a transition"
    assert written["stream_id"] == "one" and written["started_at"] == started["started_at"]


def test_frozen_picture_stops_the_counter_but_not_the_reports(player, tmp_path) -> None:
    P.write_state("playing", ONE)
    player.now += 5
    P.report_progress(12.0, 0.0, True)
    first = state(tmp_path)["progress"]

    player.now += 5
    P.report_progress(12.0, 5.0, False)
    second = state(tmp_path)["progress"]

    assert (first["count"], second["count"]) == (1, 1)
    assert second["stalled_seconds"] == 5.0
    assert second["at"] >= first["at"]


def test_a_position_alone_is_not_movement(player, tmp_path) -> None:
    """A first reading, or the first one after a change of source, proves nothing."""
    P.write_state("playing", ONE)
    for _ in range(4):
        player.now += 5
        P.report_progress(42.0, 0.0, False)
        P.write_state("playing", ONE)

    assert state(tmp_path)["progress"]["count"] == 0


def test_movement_seen_before_a_change_of_state_is_not_carried_over(player, tmp_path) -> None:
    P.write_state("playing", ONE)
    player.now += 1
    P.report_progress(3.0, 0.0, True)
    P.write_state("reconnecting", ONE)
    player.now += 5
    P.report_progress(None, 5.0, False)

    assert state(tmp_path)["progress"]["count"] == 0


def test_movement_between_two_reports_is_remembered(player, tmp_path) -> None:
    P.write_state("playing", ONE)
    player.now += 2
    P.report_progress(1.0, 0.0, True)
    player.now += 3
    P.report_progress(1.0, 3.0, False)

    assert state(tmp_path)["progress"]["count"] == 1


def test_progress_report_can_never_break_playback(player, tmp_path, monkeypatch) -> None:
    P.write_state("playing", ONE)
    player.now += 5

    def broken(_payload):
        raise OSError("read-only file system")

    monkeypatch.setattr(P, "atomic_state", broken)

    P.report_progress(3.0, 0.0, True)  # must not raise


def test_nothing_is_reported_before_the_first_state(player, tmp_path) -> None:
    player.now += 60
    P.report_progress(3.0, 0.0, True)

    assert not (tmp_path / "player-state.json").exists()


class Mpv:
    """An mpv whose position follows a script; the last value repeats."""

    progress = None

    def __init__(self, positions):
        self.positions = list(positions)

    def idle(self):
        return False

    def get_property(self, name):
        if name == "time-pos":
            return self.positions.pop(0) if len(self.positions) > 1 else self.positions[0]
        return False


@pytest.fixture
def fast_wait(player, monkeypatch):
    def wait(seconds):
        player.now += max(seconds, 0.001)
        return False

    monkeypatch.setattr(P.STOP_REQUESTED, "wait", wait)


def test_frozen_mpv_never_advances_the_counter(player, tmp_path, fast_wait) -> None:
    P.write_state("playing", ONE)

    P.wait_for_stream_duration(Mpv([7.0]), 14)

    progress = state(tmp_path)["progress"]
    assert progress["count"] == 0 and progress["position"] == 7.0 and progress["stalled_seconds"] >= 5


def test_frozen_mpv_does_not_count_even_when_sources_keep_changing(player, tmp_path, fast_wait) -> None:
    """Short slots rewrite the state often; that must not look like playback."""
    mpv = Mpv([7.0])
    for _ in range(6):
        P.write_state("playing", ONE)
        P.wait_for_stream_duration(mpv, 6)
        mpv.progress = None

    assert state(tmp_path)["progress"]["count"] == 0


def test_wait_loop_reports_while_a_source_plays(player, tmp_path, fast_wait) -> None:
    P.write_state("playing", ONE)

    assert P.wait_for_stream_duration(Mpv([float(n) for n in range(1, 200)]), 12) == "duration"
    assert state(tmp_path)["progress"]["count"] >= 2
