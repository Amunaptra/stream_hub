"""v0.1.13 player fixes: dead mpv recovery, missing sound card, no self-reload."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from stream_agent.models import AudioSettings, PlaylistConfig, StreamItem

SPEC = importlib.util.spec_from_file_location(
    "resilience_player",
    Path(__file__).resolve().parents[1] / "device" / "player" / "stream_player.py",
)
assert SPEC is not None and SPEC.loader is not None
P = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = P
SPEC.loader.exec_module(P)

HDMI_ONLY = " 0 [ODROIDHDMI     ]: ODROID-HDMI - ODROID-HDMI"
WITH_USB = HDMI_ONLY + "\n 1 [Device         ]: USB-Audio - USB Audio Device"
ONE = StreamItem(id="one", url="rtmp://source/live/one", seconds=20)
TWO = StreamItem(id="two", url="rtmp://source/live/two", seconds=7)


@pytest.fixture(autouse=True)
def clean_stop_flag():
    P.STOP_REQUESTED.clear()
    yield
    P.STOP_REQUESTED.clear()


# --- Y2: a missing sound card must not take the picture down ----------------


@pytest.fixture
def mpv_launch(monkeypatch, tmp_path):
    """Run PersistentMpv.start() without a real mpv; expose the command lines."""
    commands: list[list[str]] = []
    cards = [HDMI_ONLY]

    def popen(command, **_kwargs):
        commands.append(command)
        return SimpleNamespace(poll=lambda: None, pid=4242)

    def read_cards(*_args, **_kwargs):
        if isinstance(cards[0], Exception):
            raise cards[0]
        return cards[0]

    monkeypatch.setattr(P.subprocess, "Popen", popen)
    monkeypatch.setattr(P, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(
        P,
        "MPV_SOCKET",
        SimpleNamespace(unlink=lambda missing_ok=False: None, is_socket=lambda: True),
    )
    monkeypatch.setattr(P.Path, "read_text", read_cards)
    monkeypatch.setattr(
        P,
        "load_playlist",
        lambda: PlaylistConfig(audio=AudioSettings(enabled=True, output="usb", volume=80)),
    )
    return SimpleNamespace(commands=commands, cards=cards)


def test_missing_sound_card_starts_muted_instead_of_failing(mpv_launch):
    player = P.PersistentMpv()

    player.start()

    command = mpv_launch.commands[-1]
    assert "--no-audio" in command
    # Silence, never another card: HDMI is present but was not requested.
    assert not any(item.startswith("--audio-device") for item in command)
    assert player.pending_audio is not None
    assert not player.audio_ready()


def test_unreadable_card_list_also_starts_muted(mpv_launch):
    mpv_launch.cards[0] = FileNotFoundError("/proc/asound/cards")
    player = P.PersistentMpv()

    player.start()

    assert "--no-audio" in mpv_launch.commands[-1]
    assert not player.audio_ready()


def test_card_that_appears_later_is_picked_up_on_the_next_start(mpv_launch):
    player = P.PersistentMpv()
    player.start()

    mpv_launch.cards[0] = WITH_USB
    assert player.audio_ready()
    player.start()

    command = mpv_launch.commands[-1]
    assert "--no-audio" not in command
    assert "--audio-device=alsa/plughw:CARD=Device,DEV=0" in command
    assert "--volume=80" in command
    assert player.pending_audio is None
    assert not player.audio_ready()


def test_available_card_never_reports_pending_audio(mpv_launch):
    mpv_launch.cards[0] = WITH_USB
    player = P.PersistentMpv()

    player.start()

    assert "--no-audio" not in mpv_launch.commands[-1]
    assert not player.audio_ready()


# --- main loop harness -------------------------------------------------------


class LoopPlayer:
    """Stand-in for PersistentMpv that records what the main loop asks of it."""

    def __init__(self) -> None:
        self.loads: list[str] = []
        self.restarts = 0
        self.alive = True
        self.card_arrived = False
        self.restart_error: Exception | None = None
        self.current: str | None = None
        self.keeps_playing = False

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def audio_ready(self) -> bool:
        # Like the real wrapper: stays true until mpv is restarted with audio.
        return self.card_arrived

    def is_playing(self, url: str) -> bool:
        return self.keeps_playing and self.current == url

    def get_property(self, name: str):
        if not self.alive:
            raise RuntimeError("mpv is not running")
        return False

    def load(self, item: StreamItem) -> int:
        if not self.alive:
            raise RuntimeError("mpv is not running")
        self.loads.append(item.id)
        self.current = item.url
        return 0

    def restart(self) -> None:
        self.restarts += 1
        if self.restart_error is not None:
            raise self.restart_error
        self.alive = True
        self.current = None
        self.card_arrived = False


@pytest.fixture
def loop(monkeypatch):
    player = LoopPlayer()
    states: list[tuple[str, str | None]] = []
    slots: list[int] = []
    probes: list[str] = []
    config = [PlaylistConfig(streams=[ONE, TWO])]
    monitor = P.PriorityMonitor()
    monkeypatch.setattr(monitor, "start", lambda: None)
    monkeypatch.setattr(monitor, "close", lambda: None)
    monkeypatch.setattr(P, "PriorityMonitor", lambda: monitor)
    monkeypatch.setattr(P, "PersistentMpv", lambda: player)
    monkeypatch.setattr(P, "load_playlist", lambda: config[0])
    monkeypatch.setattr(P.signal, "signal", lambda *a: None)
    monkeypatch.setattr(P.STOP_REQUESTED, "wait", lambda _timeout=None: False)
    monkeypatch.setattr(
        P,
        "write_state",
        lambda status, stream=None, **kw: states.append((status, kw.get("message"))),
    )

    def reachable(url):
        probes.append(url)
        return True

    monkeypatch.setattr(P, "source_is_reachable", reachable)
    rig = SimpleNamespace(
        player=player, states=states, slots=slots, probes=probes, config=config,
        stop_after=3, on_slot=lambda number, interrupt: "duration",
    )

    def wait(_player, seconds, interrupt):
        slots.append(seconds)
        result = rig.on_slot(len(slots), interrupt)
        if len(slots) >= rig.stop_after:
            P.STOP_REQUESTED.set()
        return result

    monkeypatch.setattr(P, "wait_for_stream_duration", wait)
    return rig


# --- Y3: mpv that died between two streams is restarted ----------------------


def test_dead_mpv_is_restarted_after_a_failed_load(loop):
    loop.player.alive = False
    loop.stop_after = 1

    assert P.main() == 0

    assert loop.player.restarts == 1
    # The failed stream is skipped; the next one plays in the new mpv.
    assert loop.player.loads == ["two"]
    assert ("reconnecting", "mpv load failed") in loop.states


def test_responsive_mpv_is_kept_when_a_single_load_fails(loop):
    real_load = loop.player.load
    failures = [RuntimeError("socket timeout")]

    def flaky_load(item):
        if failures:
            raise failures.pop()
        return real_load(item)

    loop.player.load = flaky_load
    loop.stop_after = 1

    assert P.main() == 0

    assert loop.player.restarts == 0
    assert loop.player.loads == ["two"]


def test_player_exits_for_systemd_when_mpv_cannot_be_restarted(loop):
    loop.player.alive = False
    loop.player.restart_error = RuntimeError("mpv exited during startup: 1")

    assert P.main() == 3

    assert loop.player.restarts == 1
    assert loop.player.loads == []
    assert loop.states[-1][0] == "stopped"


# --- Y2 in the loop: the card arrives while a stream is on screen ------------


def test_sound_card_arriving_mid_slot_restarts_mpv_once_and_keeps_the_stream(loop):
    def on_slot(number, interrupt):
        if number == 1:
            loop.player.card_arrived = True
            assert interrupt()
            return "priority-change"
        return "duration"

    loop.on_slot = on_slot
    loop.stop_after = 2

    assert P.main() == 0

    assert loop.player.restarts == 1
    # Same stream again after the restart: the slot was interrupted, not used up.
    assert loop.player.loads == ["one", "one"]


# --- O1: a slot that follows itself does not reload ---------------------------


def test_single_stream_is_loaded_once_across_slots(loop):
    loop.config[0] = PlaylistConfig(streams=[ONE])
    loop.player.keeps_playing = True

    assert P.main() == 0

    assert loop.player.loads == ["one"]
    assert loop.slots == [20, 20, 20]
    # No second connection to a source that is already on screen.
    assert loop.probes == [ONE.url]
    assert loop.states.count(("playing", "continuing without reload")) == 2


def test_single_stream_reloads_when_playback_has_ended(loop):
    loop.config[0] = PlaylistConfig(streams=[ONE])
    loop.player.keeps_playing = False

    assert P.main() == 0

    assert loop.player.loads == ["one", "one", "one"]
    assert loop.probes == [ONE.url] * 3


def test_rotation_between_different_streams_still_loads_each(loop):
    loop.player.keeps_playing = True
    loop.stop_after = 4

    assert P.main() == 0

    assert loop.player.loads == ["one", "two", "one", "two"]
    assert loop.slots == [20, 7, 20, 7]


def test_fallback_slot_keeps_the_running_source_without_probing(monkeypatch):
    item = StreamItem(
        id="one", url="rtmp://primary/live/one", seconds=30,
        fallback_enabled=True, fallback_url="rtmp://backup/live/one",
    )
    player = LoopPlayer()
    player.keeps_playing = True
    player.current = item.url
    probes: list[str] = []
    states: list[str | None] = []
    monkeypatch.setattr(P, "source_is_reachable", lambda url: probes.append(url) or True)
    monkeypatch.setattr(P, "write_state", lambda *a, **kw: states.append(kw.get("message")))
    monkeypatch.setattr(P, "wait_for_stream_duration", lambda *a: "duration")

    assert P.play_current_stream(player, item, 30, lambda: False) == "duration"

    assert player.loads == [] and probes == []
    assert states == ["continuing without reload"]


# --- O1: what "already playing" means for the real mpv wrapper ---------------


@pytest.mark.parametrize(
    "idle,eof,expected",
    [(False, False, True), (True, False, False), (False, True, False)],
)
def test_is_playing_requires_same_address_and_live_playback(idle, eof, expected):
    player = P.PersistentMpv()
    player.current_url = ONE.url
    answers = {"idle-active": idle, "eof-reached": eof}
    player.get_property = lambda name, timeout=3: answers[name]

    assert player.is_playing(ONE.url) is expected
    assert player.is_playing(TWO.url) is False


def test_is_playing_is_false_when_mpv_cannot_answer():
    player = P.PersistentMpv()
    player.current_url = ONE.url

    def unavailable(name, timeout=3):
        raise RuntimeError("mpv property failed: property unavailable")

    player.get_property = unavailable

    assert player.is_playing(ONE.url) is False


def test_current_address_follows_load_unload_and_failures(monkeypatch):
    player = P.PersistentMpv()
    sent: list[list] = []
    player.send = lambda command, timeout=3: sent.append(command)

    player.load(ONE)
    assert player.current_url == ONE.url

    player.unload()
    assert player.current_url is None and sent[-1] == ["stop"]

    player.load(ONE)

    def broken(command, timeout=3):
        raise RuntimeError("mpv is not running")

    player.send = broken
    with pytest.raises(RuntimeError):
        player.load(TWO)
    # After a failed switch nothing is assumed about what mpv shows.
    assert player.current_url is None


# --- reused slots keep the stall watchdog's history (found by Codex review) ---


@pytest.fixture
def frozen(monkeypatch):
    """Real wrapper and real watchdog on a fake clock; mpv shows one frozen frame."""
    clock = [0.0]
    monkeypatch.setattr(P.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        P.STOP_REQUESTED, "wait",
        lambda seconds=None: clock.__setitem__(0, clock[0] + (seconds or 0)) or False,
    )
    monkeypatch.setattr(P, "PLAYBACK_STALL_SECONDS", 6.0)
    monkeypatch.setattr(P, "PLAYBACK_POLL_SECONDS", 1.0)
    monkeypatch.setattr(P, "write_state", lambda *a, **k: None)
    monkeypatch.setattr(P, "source_is_reachable", lambda url: True)
    monkeypatch.setattr(
        P, "PriorityMonitor",
        lambda: SimpleNamespace(
            start=lambda: None, configure=lambda streams: None, defer=lambda: None,
            current=lambda: None, close=lambda: None,
        ),
    )
    player = P.PersistentMpv()
    loads: list[tuple[float, str]] = []
    answers = {"idle-active": False, "eof-reached": False, "time-pos": 12.0}

    def send(command, timeout=3):
        if command[0] == "loadfile":
            loads.append((round(clock[0], 1), command[1]))

    def get_property(name, timeout=3):
        value = answers[name]
        if isinstance(value, Exception):
            raise value
        return value(clock[0]) if callable(value) else value

    player.send = send
    player.get_property = get_property
    return SimpleNamespace(player=player, clock=clock, loads=loads, answers=answers)


@pytest.mark.parametrize("slot", [2, 5, 10])
def test_frozen_main_reaches_fallback_however_short_the_slot(frozen, slot):
    item = StreamItem(
        id="one", url="rtmp://primary/live/one", seconds=slot,
        fallback_enabled=True, fallback_url="rtmp://backup/live/one",
    )

    while frozen.clock[0] < 30 and len(frozen.loads) < 2:
        P.play_current_stream(frozen.player, item, slot, lambda: False)

    assert [url for _, url in frozen.loads] == [item.url, item.fallback_url]
    # One stall threshold after the first frame, not one per slot.
    assert frozen.loads[1][0] <= 7.0


def test_frozen_stream_without_fallback_is_reported_across_short_slots(frozen):
    item = ONE.model_copy(update={"seconds": 4})

    results = [P.play_current_stream(frozen.player, item, 4, lambda: False) for _ in range(2)]

    assert results == ["duration", "stalled"]
    assert frozen.clock[0] <= 7.0
    assert len(frozen.loads) == 1


def test_moving_stream_survives_any_number_of_short_reused_slots(frozen):
    frozen.answers["time-pos"] = lambda now: 100.0 + now
    item = ONE.model_copy(update={"seconds": 2})

    results = [P.play_current_stream(frozen.player, item, 2, lambda: False) for _ in range(20)]

    assert results == ["duration"] * 20
    assert len(frozen.loads) == 1


def test_a_new_load_starts_the_watchdog_from_scratch(frozen):
    assert P.wait_for_stream_duration(frozen.player, 4) == "duration"
    assert frozen.player.progress == (12.0, pytest.approx(4.0))

    frozen.player.load(TWO)

    assert frozen.player.progress is None
    assert P.wait_for_stream_duration(frozen.player, 4) == "duration"


def test_time_between_slots_is_not_counted_as_stalled(frozen):
    assert P.wait_for_stream_duration(frozen.player, 4) == "duration"
    frozen.clock[0] += 60  # e.g. a slow probe of another address between slots
    failures = [RuntimeError("mpv property failed: property unavailable")]

    def flaky_idle():
        if failures:
            raise failures.pop()
        return False

    frozen.player.idle = flaky_idle
    frozen.answers["time-pos"] = lambda now: 100.0 + now

    # One transient IPC error right after the gap must not abandon the slot.
    assert P.wait_for_stream_duration(frozen.player, 3) == "duration"


# --- a source that ended leaves mpv paused (found by Codex on the pilot) -----


def test_stream_after_an_ended_source_plays_instead_of_stalling(frozen):
    """Model of mpv --keep-open: EOF sets pause, and loadfile does not clear it."""
    state = {"pause": True, "loaded_at": None}  # the previous source just ended

    def send(command, timeout=3):
        if command[0] == "loadfile":
            state["loaded_at"] = frozen.clock[0]
        elif command[:2] == ["set_property", "pause"]:
            state["pause"] = command[2]

    def get_property(name, timeout=3):
        if name == "time-pos":
            return 0.0 if state["pause"] else frozen.clock[0] - state["loaded_at"]
        return {"idle-active": False, "eof-reached": False, "pause": state["pause"]}[name]

    frozen.player.send = send
    frozen.player.get_property = get_property

    frozen.player.load(ONE)

    assert state["pause"] is False
    assert P.wait_for_stream_duration(frozen.player, 20) == "duration"


# --- the end of a source is noticed directly, not by the stall watchdog ------


def clip_that_ends_at(frozen, end):
    frozen.answers["time-pos"] = lambda now: min(now, end)
    frozen.answers["eof-reached"] = lambda now: now >= end


def test_ended_source_is_reported_without_waiting_for_the_stall_watchdog(frozen):
    clip_that_ends_at(frozen, 7.0)

    assert P.wait_for_stream_duration(frozen.player, 0) == "idle"
    # One poll to see the end plus one short confirmation, not six seconds.
    assert frozen.clock[0] <= 7.0 + 1.0 + 0.25


def test_one_end_sample_alone_does_not_cut_the_slot(frozen):
    frozen.answers["time-pos"] = lambda now: now
    frozen.answers["eof-reached"] = lambda now: 3.0 <= now < 3.2

    assert P.wait_for_stream_duration(frozen.player, 20) == "duration"
    assert frozen.clock[0] >= 20


def test_mpv_that_cannot_answer_the_end_question_still_uses_the_watchdog(frozen):
    frozen.answers["eof-reached"] = RuntimeError("property unavailable")

    assert P.wait_for_stream_duration(frozen.player, 0) == "stalled"
    assert frozen.clock[0] == pytest.approx(6.0)


def test_non_boolean_answer_is_not_taken_as_the_end(frozen):
    frozen.answers["time-pos"] = lambda now: now
    frozen.answers["eof-reached"] = "yes"

    assert P.wait_for_stream_duration(frozen.player, 5) == "duration"


def test_ended_main_moves_to_fallback_at_once_in_the_same_mpv(frozen, monkeypatch):
    item = StreamItem(
        id="one", url="rtmp://primary/live/one", seconds=60,
        fallback_enabled=True, fallback_url="rtmp://backup/live/one",
    )
    restarts: list[float] = []
    monkeypatch.setattr(frozen.player, "restart", lambda: restarts.append(frozen.clock[0]))
    on_main = lambda: len(frozen.loads) == 1
    frozen.answers["time-pos"] = lambda now: min(now, 7.0) if on_main() else now
    frozen.answers["eof-reached"] = lambda now: on_main() and now >= 7.0

    assert P.play_current_stream(frozen.player, item, 60, lambda: False) == "duration"

    assert [url for _, url in frozen.loads] == [item.url, item.fallback_url]
    assert frozen.loads[1][0] <= 8.5
    assert restarts == []

