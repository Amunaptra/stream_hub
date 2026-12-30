import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from stream_agent.models import PlaylistConfig, StreamItem
from stream_hub_backend.models import HubPlaylistDraft, HubStreamItem

spec = importlib.util.spec_from_file_location('fallback_player', Path(__file__).resolve().parents[1] / 'device/player/stream_player.py')
P = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = P
spec.loader.exec_module(P)

MAIN = 'rtmp://primary/live/channel'
BACKUP = 'rtmp://backup/live/channel'


@pytest.mark.parametrize('model', [StreamItem, HubStreamItem])
@pytest.mark.parametrize('data', [
    {'fallback_enabled': True},
    {'fallback_enabled': True, 'fallback_url': MAIN},
    {'fallback_enabled': True, 'fallback_url': 'file:///tmp/stream'},
    {'fallback_enabled': True, 'fallback_url': 'rrtmp://backup/live'},
    {'fallback_enabled': True, 'fallback_url': 17},
])
def test_invalid_fallback_rejected(model, data):
    with pytest.raises(ValueError):
        model(id='one', url=MAIN, **data)


def test_config_roundtrip_and_legacy_defaults():
    old = StreamItem(id='old', url=MAIN)
    assert not old.fallback_enabled and old.fallback_url is None
    draft = HubPlaylistDraft(streams=[dict(id='one', url=MAIN, fallback_enabled=True, fallback_url=BACKUP)])
    assert PlaylistConfig.model_validate_json(draft.model_dump_json()).streams[0].fallback_url == BACKUP
    assert HubStreamItem(id='one', url=MAIN, fallback_url='  ').fallback_url is None
    assert not HubStreamItem(id='one', url=MAIN, fallback_url=MAIN).fallback_enabled


@pytest.fixture
def rig(monkeypatch):
    P.STOP_REQUESTED.clear()
    clock = [0.0]
    states = []
    monkeypatch.setattr(P.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(P, 'write_state', lambda status, stream, **kw: states.append((stream.url, kw['source_role'])))

    class Monitor:
        instances = []
        def __init__(self):
            self.ready = False
            self.targets = []
            self.closed = False
            self.instances.append(self)
        def start(self): pass
        def configure(self, streams): self.targets.append(streams)
        def defer(self): self.ready = False
        def current(self): return object() if self.ready else None
        def close(self): self.closed = True

    class Player:
        def __init__(self): self.loads = []; self.restarts = 0
        def load(self, stream): self.loads.append(stream); return 1
        def is_playing(self, url): return False
        def get_property(self, name): return False
        def restart(self): self.restarts += 1

    monkeypatch.setattr(P, 'PriorityMonitor', Monitor)
    item = StreamItem(id='one', url=MAIN, seconds=30, fallback_enabled=True, fallback_url=BACKUP)
    yield SimpleNamespace(player=Player(), item=item, states=states, monitor=Monitor, clock=clock)
    P.STOP_REQUESTED.clear()


def test_main_offline_uses_backup_without_mutating_config(rig, monkeypatch):
    original = rig.item.model_dump()
    monkeypatch.setattr(P, 'source_is_reachable', lambda url: url == BACKUP)
    monkeypatch.setattr(P, 'wait_for_stream_duration', lambda *args: 'duration')
    assert P.play_current_stream(rig.player, rig.item, 30, lambda: False) == 'duration'
    assert rig.states == [(BACKUP, 'fallback')]
    assert rig.item.model_dump() == original
    target = rig.monitor.instances[0].targets[0][0]
    assert target.url == MAIN and not target.fallback_enabled
    assert rig.monitor.instances[0].closed


@pytest.mark.parametrize('failure', ['idle', 'stalled', 'unavailable'])
def test_failed_playback_switches_in_same_mpv(rig, monkeypatch, failure):
    monkeypatch.setattr(P, 'source_is_reachable', lambda url: True)
    outcomes = iter([failure, 'duration'])
    monkeypatch.setattr(P, 'wait_for_stream_duration', lambda *args: next(outcomes))
    assert P.play_current_stream(rig.player, rig.item, 30, lambda: False) == 'duration'
    assert rig.states == [(MAIN, 'main'), (BACKUP, 'fallback')]
    assert rig.player.restarts == 0


def test_failback_preserves_logical_deadline(rig, monkeypatch):
    monkeypatch.setattr(P, 'source_is_reachable', lambda url: url == BACKUP)
    durations = []
    def wait(player, seconds, interrupt):
        durations.append(seconds)
        if len(durations) == 1:
            rig.clock[0] += 7
            rig.monitor.instances[0].ready = True
            assert interrupt()
            return 'priority-change'
        return 'duration'
    monkeypatch.setattr(P, 'wait_for_stream_duration', wait)
    assert P.play_current_stream(rig.player, rig.item, 30, lambda: False) == 'duration'
    assert rig.states == [(BACKUP, 'fallback'), (MAIN, 'main')]
    assert durations == [30, 23]
    assert rig.player.restarts == 0


def test_both_offline_does_not_load_or_loop(rig, monkeypatch):
    monkeypatch.setattr(P, 'source_is_reachable', lambda url: False)
    assert P.play_current_stream(rig.player, rig.item, 0, lambda: False) == 'idle'
    assert not rig.player.loads


def test_priority_on_backup_is_indefinite_and_can_be_preempted(rig, monkeypatch):
    monkeypatch.setattr(P, 'source_is_reachable', lambda url: url == BACKUP)
    stop = [False]
    def wait(player, seconds, interrupt):
        assert seconds == 0
        assert player.loads[-1].id == rig.item.id
        assert player.loads[-1].priority
        stop[0] = True
        assert interrupt()
        return 'priority-change'
    monkeypatch.setattr(P, 'wait_for_stream_duration', wait)
    item = rig.item.model_copy(update={'priority': True})
    assert P.play_current_stream(rig.player, item, 0, lambda: stop[0]) == 'priority-change'
    assert rig.monitor.instances[0].closed


def test_dead_player_restarts_before_backup(rig, monkeypatch):
    monkeypatch.setattr(P, 'source_is_reachable', lambda url: True)
    def dead(name): raise RuntimeError('dead IPC')
    rig.player.get_property = dead
    outcomes = iter(['unavailable', 'duration'])
    monkeypatch.setattr(P, 'wait_for_stream_duration', lambda *args: next(outcomes))
    assert P.play_current_stream(rig.player, rig.item, 30, lambda: False) == 'duration'
    assert rig.player.restarts == 1
    assert rig.states[-1] == (BACKUP, 'fallback')


def test_load_failure_recovers_dead_mpv_before_backup(rig, monkeypatch):
    monkeypatch.setattr(P, 'source_is_reachable', lambda url: True)
    load = rig.player.load
    def broken_main(item):
        if item.url == MAIN:
            raise RuntimeError('dead IPC')
        return load(item)
    rig.player.load = broken_main
    rig.player.get_property = lambda name: (_ for _ in ()).throw(RuntimeError('dead IPC'))
    monkeypatch.setattr(P, 'wait_for_stream_duration', lambda *args: 'duration')
    assert P.play_current_stream(rig.player, rig.item, 30, lambda: False) == 'duration'
    assert rig.player.restarts == 1
    assert rig.states == [(BACKUP, 'fallback')]


def test_preemption_during_probe_does_not_load_stale_normal(rig, monkeypatch):
    interrupted = [False]
    def probe(url):
        interrupted[0] = True
        return True
    monkeypatch.setattr(P, 'source_is_reachable', probe)
    assert P.play_current_stream(rig.player, rig.item, 30, lambda: interrupted[0]) == 'priority-change'
    assert not rig.player.loads


@pytest.mark.parametrize('main_ok,backup_ok,enabled,expected,calls', [
    (True, False, True, True, 1),
    (False, True, True, True, 2),
    (False, False, True, False, 2),
    (False, True, False, False, 1),
])
def test_priority_health_includes_enabled_backup(monkeypatch, main_ok, backup_ok, enabled, expected, calls):
    seen = []
    async def probe(stream):
        url = stream.url
        seen.append(url)
        return main_ok if url == MAIN else backup_ok
    monkeypatch.setattr(P, 'probe_media_frames', probe)
    item = StreamItem(id='one', url=MAIN, fallback_enabled=enabled, fallback_url=BACKUP)
    assert asyncio.run(P.check_logical_source(item)) is expected
    assert len(seen) == calls
