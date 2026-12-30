from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from stream_agent.models import PlaylistConfig, StreamItem
from stream_hub_backend.models import HubPlaylistDraft

SPEC = importlib.util.spec_from_file_location(
    "priority_player_test", Path(__file__).resolve().parents[1] / "device/player/stream_player.py"
)
assert SPEC and SPEC.loader
PLAYER = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = PLAYER
SPEC.loader.exec_module(PLAYER)


def stream(name="event", **kwargs):
    return StreamItem(id=name, url=f"rtsp://source/{name}", priority=True, **kwargs)


@pytest.mark.parametrize("model", [PlaylistConfig, HubPlaylistDraft])
def test_single_priority_is_enforced_even_when_disabled(model):
    with pytest.raises(ValueError, match="only one priority"):
        model(streams=[stream().model_dump(), stream("other", enabled=False).model_dump()])
    config = model(streams=[{"id": "legacy", "url": "http://source/live.m3u8"}])
    assert config.streams[0].priority is False
    assert model.model_validate_json(config.model_dump_json()) == config


def test_priority_round_trip_between_hub_and_device():
    draft = HubPlaylistDraft(streams=[stream().model_dump()])
    assert PlaylistConfig.model_validate(draft.model_dump()).streams[0].priority


def test_debounce_prevents_flapping():
    monitor = PLAYER.PriorityMonitor()
    event = stream()
    monitor.configure([event])
    monitor.observe(event, True)
    assert monitor.current() is None
    monitor.observe(event, False)
    monitor.observe(event, True)
    assert monitor.current() is None
    monitor.observe(event, True)
    assert monitor.current() == event
    monitor.observe(event, False)
    monitor.observe(event, False)
    assert monitor.current() == event
    monitor.observe(event, True)
    monitor.observe(event, False)
    monitor.observe(event, False)
    assert monitor.current() == event
    monitor.observe(event, False)
    assert monitor.current() is None


def test_disabled_replaced_and_removed_targets_cannot_take_over():
    monitor = PLAYER.PriorityMonitor()
    old = stream()
    monitor.configure([old])
    monitor.observe(old, True)
    monitor.observe(old, True)
    replacement = old.model_copy(update={"url": "rtsp://other/event"})
    monitor.configure([replacement])
    monitor.observe(old, True)
    monitor.observe(old, True)
    assert monitor.current() is None
    monitor.configure([replacement.model_copy(update={"enabled": False})])
    monitor.observe(replacement, True)
    monitor.observe(replacement, True)
    assert monitor.current() is None
    monitor.configure([])
    assert monitor.current() is None


def test_playback_failure_cools_down_before_retry(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(PLAYER.time, "monotonic", lambda: now[0])
    monitor = PLAYER.PriorityMonitor()
    event = stream()
    monitor.configure([event])
    monitor.observe(event, True)
    monitor.observe(event, True)
    monitor.defer()
    for _ in range(4):
        monitor.observe(event, True)
    assert monitor.current() is None
    now[0] = 16
    monitor.observe(event, True)
    assert monitor.current() is None
    monitor.observe(event, True)
    assert monitor.current() == event


@pytest.mark.parametrize("seconds", [0, 30])
def test_priority_interrupts_finite_and_infinite_playback(seconds):
    PLAYER.STOP_REQUESTED.clear()
    # Interruption must happen before any blocking MPV call.
    assert PLAYER.wait_for_stream_duration(object(), seconds, lambda: True) == "priority-change"


@pytest.mark.parametrize("priority_result", ["probe-drop", "idle", "stalled", "unavailable"])
def test_main_takes_over_ignores_priority_duration_and_resumes_normal(monkeypatch, priority_result):
    PLAYER.STOP_REQUESTED.clear()
    normal = stream("normal", seconds=11).model_copy(update={"priority": False})
    event = stream(seconds=2)
    config = PlaylistConfig(streams=[normal, event])
    original = config.model_dump_json()
    monitor = PLAYER.PriorityMonitor()
    monkeypatch.setattr(monitor, "start", lambda: None)
    monkeypatch.setattr(monitor, "close", lambda: None)
    monkeypatch.setattr(PLAYER, "PriorityMonitor", lambda: monitor)
    monkeypatch.setattr(PLAYER, "load_playlist", lambda: config)
    monkeypatch.setattr(PLAYER, "write_state", lambda *a, **k: None)
    monkeypatch.setattr(PLAYER.signal, "signal", lambda *a: None)
    monkeypatch.setattr(PLAYER, "source_is_reachable", lambda url: True)
    loads = []

    class FakePlayer:
        def start(self): pass
        def stop(self): pass
        def audio_ready(self): return False
        def is_playing(self, url): return False
        def get_property(self, name):
            assert name == "idle-active"
            return False
        def restart(self):
            raise AssertionError("responsive MPV must survive priority source failure")
        def load(self, item):
            loads.append(item.id)
            return 0

    monkeypatch.setattr(PLAYER, "PersistentMpv", FakePlayer)
    durations = []

    def wait(player, seconds, interrupt):
        durations.append(seconds)
        if len(durations) == 1:
            monitor.observe(event, True)
            monitor.observe(event, True)
            assert interrupt()
            return "priority-change"
        if len(durations) == 2:
            if priority_result == "probe-drop":
                for _ in range(3):
                    monitor.observe(event, False)
                assert not interrupt(), "side probe failure must not stop healthy priority playback"
                PLAYER.STOP_REQUESTED.set()
                return "stopped"
            return priority_result
        PLAYER.STOP_REQUESTED.set()
        return "stopped"

    monkeypatch.setattr(PLAYER, "wait_for_stream_duration", wait)
    try:
        assert PLAYER.main() == 0
        assert loads == (["normal", "event"] if priority_result == "probe-drop" else ["normal", "event", "normal"])
        assert durations == ([11, 0] if priority_result == "probe-drop" else [11, 0, 11])
        assert config.model_dump_json() == original
    finally:
        PLAYER.STOP_REQUESTED.clear()


@pytest.mark.parametrize("result", ["stalled", "unavailable"])
@pytest.mark.parametrize("responsive", [True, False])
def test_priority_failure_only_restarts_unresponsive_mpv(result, responsive):
    class Player:
        def get_property(self, name):
            if not responsive:
                raise RuntimeError("IPC unavailable")
            return True
    assert PLAYER.should_restart_after_failure(
        Player(), result, priority_playback=True
    ) is (not responsive)
    assert PLAYER.should_restart_after_failure(
        Player(), result, priority_playback=False
    ) is True


@pytest.mark.parametrize("result", ["duration", "idle", "priority-change", "stopped"])
def test_non_failure_results_never_trigger_restart(result):
    assert not PLAYER.should_restart_after_failure(object(), result, priority_playback=True)


def test_offline_priority_does_not_interrupt_or_reset_normal_rotation(monkeypatch):
    PLAYER.STOP_REQUESTED.clear()
    one=stream('one',seconds=11).model_copy(update={'priority':False})
    two=stream('two',seconds=7).model_copy(update={'priority':False})
    off=stream('offline-event')
    config=PlaylistConfig(streams=[one,two,off])
    original=config.model_dump_json()
    monitor=PLAYER.PriorityMonitor()
    monkeypatch.setattr(monitor,'start',lambda:None)
    monkeypatch.setattr(monitor,'close',lambda:None)
    monkeypatch.setattr(PLAYER,'PriorityMonitor',lambda:monitor)
    monkeypatch.setattr(PLAYER,'load_playlist',lambda:config)
    monkeypatch.setattr(PLAYER,'write_state',lambda *a,**k:None)
    monkeypatch.setattr(PLAYER.signal,'signal',lambda *a:None)
    loads=[];durations=[];probes=[]
    class Player:
        def start(self):pass
        def stop(self):pass
        def audio_ready(self):return False
        def is_playing(self,url):return False
        def load(self,item):loads.append(item.id);return 0
        def restart(self):raise AssertionError('normal rotation must keep the same MPV')
    monkeypatch.setattr(PLAYER,'PersistentMpv',Player)
    def available(url):
        probes.append(url)
        assert url!=off.url
        return True
    monkeypatch.setattr(PLAYER,'source_is_reachable',available)
    def wait(player,seconds,interrupt):
        for _ in range(3):monitor.observe(off,False)
        assert not interrupt()
        durations.append(seconds)
        if len(durations)==4:PLAYER.STOP_REQUESTED.set()
        return 'duration'
    monkeypatch.setattr(PLAYER,'wait_for_stream_duration',wait)
    try:
        assert PLAYER.main()==0
        assert loads==['one','two','one','two']
        assert durations==[11,7,11,7]
        assert probes==[one.url,two.url,one.url,two.url]
        assert config.model_dump_json()==original
    finally:PLAYER.STOP_REQUESTED.clear()
