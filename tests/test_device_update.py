"""The root updater: install, verify, keep or undo."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


updater = load("stream_hub_update", ROOT / "device" / "installer" / "update" / "stream_hub_update.py")
builder = load("build_update", ROOT / "packaging" / "build_update.py")

REQUIREMENTS = b"fastapi==0.139.2\n"
UPDATER_FILE = "device/installer/update/stream_hub_update.py"


def player(version: str) -> bytes:
    return (f'from stream_agent import __version__\n\n\ndef main():\n    return "{version}"\n\n\n'
            'if __name__ == "__main__":\n    raise SystemExit(main())\n').encode()


def release(version: str, **extra: bytes) -> dict[str, bytes]:
    files = {
        "pyproject.toml": f'version = "{version}"\n'.encode(),
        "requirements-device.txt": REQUIREMENTS,
        "device/agent/stream_agent/__init__.py": f'__version__ = "{version}"\n'.encode(),
        "device/agent/stream_agent/main.py": b"from .heartbeat import beat\n\nAPP = beat\n",
        "device/agent/stream_agent/heartbeat.py": f'def beat():\n    return "{version}"\n'.encode(),
        "device/player/stream_player.py": player(version),
        "device/installer/install.sh": b"#!/usr/bin/env bash\n",
        UPDATER_FILE: b"# updater 1\n",
    }
    files.update({name: body for name, body in extra.items()})
    return files


def snapshot(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and "update" not in path.relative_to(root).parts[:1]
    }


class Device:
    """A device as the updater sees it, in a temporary directory."""

    def __init__(self, tmp_path: Path, version: str = "0.1.14"):
        self.paths = updater.Paths(
            install_root=tmp_path / "opt",
            inbox=tmp_path / "etc" / "update",
            runtime=tmp_path / "run",
            updater=tmp_path / "sbin" / "stream-hub-update",
        )
        self.agent_dir = self.paths.install_root / "venv" / "lib" / "python3.10" / "site-packages" / "stream_agent"
        for name, body in release(version).items():
            target = self.paths.install_root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        self.agent_dir.mkdir(parents=True)
        for source in (self.paths.install_root / "device/agent/stream_agent").iterdir():
            (self.agent_dir / source.name).write_bytes(source.read_bytes())
        self.paths.inbox.mkdir(parents=True)
        self.paths.runtime.mkdir(parents=True)
        self.paths.updater.parent.mkdir(parents=True)
        self.paths.updater.write_bytes(b"# updater 1\n")
        self.seal()

    def seal(self) -> None:
        """What install_updater.sh does once the files are in place."""
        root = self.paths.install_root
        updater.write_file_list(root, updater.file_digests(root), updater.installed_version(root))

    def request(self, files: dict[str, bytes], version: str, *, command_id: str = "cmd-1",
                digest: str | None = None, package: bytes | None = None) -> bytes:
        package = package if package is not None else builder.pack(files, version)
        (self.paths.inbox / "package.tar.gz").write_bytes(package)
        (self.paths.inbox / "request.json").write_text(json.dumps({
            "command_id": command_id, "version": version,
            "sha256": digest or hashlib.sha256(package).hexdigest(),
        }))
        return package

    def version(self) -> str:
        return updater.installed_version(self.paths.install_root)

    def agent_version(self) -> str:
        return (self.agent_dir / "__init__.py").read_text()

    def result(self) -> dict:
        return json.loads(self.paths.result_file.read_text())


class FakeSystem:
    """Scripted device behaviour, keyed by the release that is installed."""

    def __init__(self, device: Device, behaviour: dict[str, str] | None = None, before="playing",
                 restart_failures: int = 0):
        self.device = device
        self.behaviour = behaviour or {}
        # What the old player reports while it is watched: one status, or a
        # list that is walked through sample by sample (the last one repeats).
        self.before = list(before) if isinstance(before, list) else [before]
        self.restart_failures = restart_failures
        self.restart_attempts = 0
        self.updater_ok = True
        self.flushes: list[str | None] = []
        self.before_count = 40
        self.restarted_at = None
        self.checked: list[Path] = []
        self.restarts = 0
        self.now = 0.0
        self.progress = 500
        self.crashes = 0
        self.syntax: str | None = None
        self.absent: set[str] = set()
        self.needs: list[str] = []

    def agent_package_dir(self) -> Path:
        return self.device.agent_dir

    def syntax_error(self, files):
        assert files and all(path.suffix == ".py" for path in files)
        self.checked = list(files)
        return self.syntax

    def missing_modules(self, names):
        return [name for name in names if name in self.absent]

    def player_state(self):
        status = self.before.pop(0) if len(self.before) > 1 else self.before[0]
        now = datetime.now(timezone.utc).isoformat()
        if status in ("stale-playing", "stale-idle"):
            return {"status": status.split("-")[1], "updated_at": "2020-01-01T00:00:00+00:00",
                    "progress": {"count": 3, "at": "2020-01-01T00:00:00+00:00"}}
        if status == "still-playing":  # says playing, picture stands still
            return {"status": "playing", "updated_at": now, "progress": {"count": 41, "at": now}}
        if status == "playing":
            self.before_count += 1
            return {"status": status, "updated_at": now, "progress": {"count": self.before_count, "at": now}}
        return {"status": status, "updated_at": now}

    def updater_runs(self, candidate):
        assert candidate.is_file()
        return self.updater_ok

    def flush(self):
        self.flushes.append((updater.read_json(self.device.paths.state_file) or {}).get("phase"))

    def restart_services(self):
        self.restart_attempts += 1
        if self.restart_attempts <= self.restart_failures:
            raise updater.UpdateError("services did not restart: simulated")
        self.restarts += 1
        self.progress = 0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def sample(self, need_playback):
        self.needs.append(need_playback)
        mode = self.behaviour.get(self.device.version(), "ok")
        if mode == "ok":
            self.progress += 1
            return updater.Sample(None, 0, self.progress, "playing")
        if mode == "frozen":
            return updater.Sample(None, 0, self.progress, "playing")
        if mode == "crashing":
            self.crashes += 1
            return updater.Sample("stream-player.service is activating", self.crashes, None, None)
        if mode == "agent-down":
            return updater.Sample("agent does not answer its health check", 0)
        return updater.Sample("player is not playing (status=reconnecting)", 0, None, "reconnecting")


def test_good_release_is_installed_and_kept(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)

    ok, message = updater.apply(device.paths, system)

    assert ok and "updated 0.1.14 -> 0.1.15" in message
    assert device.version() == "0.1.15"
    assert '"0.1.15"' in device.agent_version()
    assert (device.paths.install_root / "device/player/stream_player.py").read_bytes() == player("0.1.15")
    assert (device.paths.install_root / "pyproject.toml").read_bytes() == b'version = "0.1.15"\n'
    assert system.restarts == 1 and system.needs[0] == "playing"
    assert device.result() | {"finished_at": 0} == {
        "command_id": "cmd-1", "ok": True, "message": message, "finished_at": 0,
        "from_version": "0.1.14", "to_version": "0.1.15",
    }
    assert not device.paths.state_file.exists() and not device.paths.staging.exists()
    leftovers = [path.name for path in device.paths.install_root.rglob("*.update-*")]
    assert leftovers == []
    kept = sorted(path.name for path in device.paths.previous.iterdir())
    assert kept == ["0-device", "1-pyproject.toml", "2-stream_agent"]
    assert b'"0.1.14"' in (device.paths.previous / "0-device/agent/stream_agent/__init__.py").read_bytes()


def test_release_is_watched_before_it_is_kept(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)

    updater.apply(device.paths, system)

    assert system.now >= updater.SETTLE_SECONDS


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("down", "player is not playing"),
        ("frozen", "playback position is not advancing"),
        ("agent-down", "agent does not answer"),
        ("crashing", "a service keeps restarting"),
    ],
)
def test_release_that_does_not_hold_is_undone(tmp_path, mode, reason) -> None:
    device = Device(tmp_path)
    before = snapshot(device.paths.install_root)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device, {"0.1.15": mode})

    ok, message = updater.apply(device.paths, system)

    assert not ok
    assert reason in message and "back on 0.1.14" in message
    assert snapshot(device.paths.install_root) == before
    assert system.restarts == 2
    assert device.result()["ok"] is False
    assert not device.paths.state_file.exists()
    assert [path.name for path in device.paths.install_root.rglob("*.update-*")] == []


def test_crash_loop_is_not_waited_out(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device, {"0.1.15": "crashing"})

    updater.apply(device.paths, system)

    assert system.now < 60


def test_rollback_that_does_not_come_up_keeps_its_record(tmp_path) -> None:
    """The restart command worked, but the old release was never seen running."""
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device, {"0.1.15": "crashing", "0.1.14": "agent-down"})

    ok, message = updater.apply(device.paths, system)

    assert not ok and device.version() == "0.1.14"
    assert "restored 0.1.14 but it is not healthy: agent does not answer" in message
    state = json.loads(device.paths.state_file.read_text())
    assert (state["phase"], state["restart_done"]) == ("restart-pending", True)

    # What systemd runs next (ExecStopPost): look again, then restart, twice.
    attempts = system.restart_attempts
    done, outcome = updater.recover_running(device.paths, system)

    assert not done and "services are not back" in outcome
    assert system.restart_attempts == attempts + updater.RESTART_ATTEMPTS
    assert device.paths.state_file.exists()
    assert "0.1.14 is back on disk but its services are not running" in device.result()["message"]
    assert "update to 0.1.15 failed: a service keeps restarting" in device.result()["message"]

    system.behaviour = {}
    done, outcome = updater.recover_running(device.paths, system)

    assert done and not device.paths.state_file.exists()
    assert "0.1.14 is back and its services run" in device.result()["message"]
    assert device.result()["ok"] is False


def test_rollback_that_runs_but_does_not_play_costs_no_second_blackout(tmp_path) -> None:
    """Sources can fail on their own. Live services are all the cleanup asks for."""
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device, {"0.1.15": "down", "0.1.14": "down"})

    ok, message = updater.apply(device.paths, system)

    assert not ok and "restored 0.1.14 but it is not healthy: player is not playing" in message
    restarts = system.restart_attempts

    class Alive(FakeSystem):
        def sample(self, expect):
            assert expect == "alive"
            return updater.Sample(None, 0, None, "reconnecting")

    after = Alive(device)
    done, outcome = updater.recover_running(device.paths, after)

    assert done and after.restart_attempts == 0 and restarts == 2
    assert not device.paths.state_file.exists()
    assert "is back and its services run (not seen healthy: player is not playing" in device.result()["message"]


def test_earlier_restart_is_only_confirmed_by_a_report_written_after_it(tmp_path) -> None:
    """A state file the dead player left behind must not close the record."""
    device = Device(tmp_path)
    restarted = datetime.now(timezone.utc) - timedelta(seconds=30)
    updater.save_state(device.paths, "restart-pending", command_id="cmd-1", from_version="0.1.14",
                       to_version="0.1.15", targets=[], restart_done=True, restarted_at=restarted.isoformat(),
                       failure="update to 0.1.15 failed: player is not playing")
    write_state(device.paths, "playing", written_ago=300.0, age=300.0)

    class Stuck(Probe):
        restarts_made = 0

        def restart_services(self):
            self.restarts_made += 1  # and the player still writes nothing

        def sleep(self, seconds):
            self.elapsed = getattr(self, "elapsed", 0.0) + seconds

        def clock(self):
            return getattr(self, "elapsed", 0.0)

    system = Stuck(device.paths)

    done, outcome = updater.recover_running(device.paths, system)

    assert not done and "player has not reported since the restart" in outcome
    assert system.restarts_made == updater.RESTART_ATTEMPTS
    assert device.paths.state_file.exists()


def test_restart_recorded_without_a_time_is_made_again(tmp_path) -> None:
    device = Device(tmp_path)
    updater.save_state(device.paths, "restart-pending", command_id="cmd-1", targets=[], restart_done=True)
    system = FakeSystem(device)

    done, _ = updater.recover_running(device.paths, system)

    assert done and system.restarts == 1


def test_result_after_a_reboot_says_what_is_true_then(tmp_path) -> None:
    device = Device(tmp_path)
    updater.save_state(device.paths, "restart-pending", command_id="cmd-1", from_version="0.1.14",
                       to_version="0.1.15", targets=[], failure="update to 0.1.15 failed: player is not playing")
    updater.save_result(device.paths, "cmd-1", False, "0.1.14 is back on disk but its services are not running")

    updater.recover(device.paths)

    assert device.result()["message"] == (
        "update to 0.1.15 failed: player is not playing; 0.1.14 is back, the device was restarted"
    )


def test_refusal_says_why_the_device_does_not_count_as_playing(tmp_path) -> None:
    said = {}
    for status in ("still-playing", "stale-idle", "reconnecting"):
        device = Device(tmp_path / status)
        device.request(release("0.1.15"), "0.1.15")
        said[status] = updater.apply(device.paths, FakeSystem(device, before=status))[1]

    assert "it reports playing but the position does not move" in said["still-playing"]
    assert "its last report, status=idle, is old" in said["stale-idle"]
    assert "(status=reconnecting)" in said["reconnecting"]


def test_device_with_nothing_to_play_is_judged_on_liveness(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device, before="idle")

    ok, _ = updater.apply(device.paths, system)

    assert ok and set(system.needs) == {"idle"}


@pytest.mark.parametrize("status", ["reconnecting", "starting", "config-error", "player-missing", "stopped",
                                    "stale-playing", "stale-idle", "still-playing", None])
def test_device_that_is_not_playing_is_not_updated_at_all(tmp_path, status) -> None:
    """Otherwise a release that never plays would pass: nothing could be asked of it."""
    device = Device(tmp_path)
    before = snapshot(device.paths.install_root)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device, {"0.1.15": "frozen"}, before=status)

    ok, message = updater.apply(device.paths, system)

    assert not ok and "refused: device is not playing" in message and "send it again" in message
    assert system.restarts == 0 and system.needs == []
    assert device.version() == "0.1.14"
    assert {k: v for k, v in snapshot(device.paths.install_root).items() if not k.startswith("update/")} == \
        {k: v for k, v in before.items() if not k.startswith("update/")}
    assert not device.paths.state_file.exists()


def test_player_between_two_sources_is_still_a_playing_device(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device, {"0.1.15": "frozen"}, before=["reconnecting", "starting", "playing"])

    ok, message = updater.apply(device.paths, system)

    assert set(system.needs) == {"playing"}, "a moment of not playing must not switch the playback check off"
    assert not ok and "playback position is not advancing" in message and device.version() == "0.1.14"


def test_every_python_file_of_the_release_is_parsed_first_the_next_updater_too(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)

    updater.apply(device.paths, system)

    assert any(path.as_posix().endswith(UPDATER_FILE) for path in system.checked)
    assert any(path.name == "stream_player.py" for path in system.checked)


def test_failure_before_anything_was_replaced_does_not_darken_the_screen(tmp_path, monkeypatch) -> None:
    device = Device(tmp_path)
    before = snapshot(device.paths.install_root)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)

    def no_space(*_args, **_kwargs):
        raise OSError("No space left on device")

    monkeypatch.setattr(updater.shutil, "copytree", no_space)

    ok, message = updater.apply(device.paths, system)

    assert not ok and "failed before any restart" in message and "still on 0.1.14" in message
    assert system.restarts == 0 and system.restart_attempts == 0
    assert {k: v for k, v in snapshot(device.paths.install_root).items() if not k.startswith("update/")} == \
        {k: v for k, v in before.items() if not k.startswith("update/")}
    assert not device.paths.state_file.exists()


def test_failure_half_way_through_the_swap_is_put_back_without_a_restart(tmp_path, monkeypatch) -> None:
    device = Device(tmp_path)
    before = snapshot(device.paths.install_root)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)
    real_swap = updater.swap_in
    calls = []

    def failing_swap(target, replacement):
        calls.append(target)
        if len(calls) == 2:
            raise OSError("Input/output error")
        real_swap(target, replacement)

    monkeypatch.setattr(updater, "swap_in", failing_swap)

    ok, message = updater.apply(device.paths, system)

    assert not ok and "failed before any restart" in message
    assert system.restart_attempts == 0 and device.version() == "0.1.14"
    after = {k: v for k, v in snapshot(device.paths.install_root).items() if not k.startswith("update/")}
    assert after == {k: v for k, v in before.items() if not k.startswith("update/")}
    assert not list(tmp_path.rglob("*.update-*"))


def test_rollback_whose_restart_fails_is_not_forgotten(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    # Restart 1 brings the new release up, it does not play; restart 2 (rollback) fails.
    system = FakeSystem(device, {"0.1.15": "down"}, restart_failures=0)
    real_restart = system.restart_services

    def restart():
        if system.restart_attempts == 1:
            system.restart_attempts += 1
            raise updater.UpdateError("services did not restart: simulated")
        real_restart()

    system.restart_services = restart

    ok, message = updater.apply(device.paths, system)

    assert not ok and "0.1.14 is back on disk" in message and "restart is being repeated" in message
    assert device.version() == "0.1.14"
    assert json.loads(device.paths.state_file.read_text())["phase"] == "restart-pending"

    done, outcome = updater.recover_running(device.paths, system)

    assert done and "services run" in outcome
    assert not device.paths.state_file.exists()
    assert device.result()["ok"] is False and "0.1.15 failed" in device.result()["message"]
    assert "0.1.14 is back and its services run" in device.result()["message"]


def test_new_update_is_not_started_on_top_of_an_unfinished_cleanup(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    updater.save_state(device.paths, "restart-pending", command_id="cmd-old", from_version="0.1.14",
                       to_version="0.1.15", targets=[])
    system = FakeSystem(device, restart_failures=99)

    ok, message = updater.apply(device.paths, system)

    assert not ok and "an earlier update is not cleaned up" in message
    assert device.version() == "0.1.14" and system.restarts == 0
    assert device.paths.state_file.exists(), "the owed restart is still on record"


def test_stale_counter_from_the_replaced_player_is_not_mistaken_for_a_freeze() -> None:
    class Scripted:
        def __init__(self):
            self.now = 0.0
            self.counts = iter([500, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9])

        def clock(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

        def sample(self, _need):
            return updater.Sample(None, 0, next(self.counts), "playing")

    ok, detail = updater.wait_until_healthy(Scripted(), "playing", 150)

    assert ok and "verified" in detail


def test_hiccup_restarts_the_count_of_good_playback() -> None:
    class Scripted:
        def __init__(self):
            self.now = 0.0
            self.samples = iter(
                [updater.Sample(None, 0, n, "playing") for n in (0, 1)]
                + [updater.Sample("player is not playing (status=reconnecting)", 0)]
                + [updater.Sample(None, 0, n, "playing") for n in (2, 3)]
            )

        def clock(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

        def sample(self, _need):
            return next(self.samples, updater.Sample(None, 0, 3, "playing"))

    ok, detail = updater.wait_until_healthy(Scripted(), "playing", 60)

    assert not ok and detail == "playback position is not advancing"


def refused(tmp_path, files=None, version="0.1.15", **request) -> tuple[Device, FakeSystem, str]:
    device = Device(tmp_path)
    before = snapshot(device.paths.install_root)
    device.request(files or release(version), version, **request)
    system = FakeSystem(device)
    ok, message = updater.apply(device.paths, system)
    assert not ok and "refused" in message
    assert snapshot(device.paths.install_root) == before
    assert system.restarts == 0, "a refused package must not touch the running player"
    assert device.result()["ok"] is False
    return device, system, message


def test_package_that_differs_from_the_announced_digest_is_refused(tmp_path) -> None:
    _, _, message = refused(tmp_path, digest="0" * 64)
    assert "digest" in message


def test_tampered_file_is_refused(tmp_path) -> None:
    good = builder.pack(release("0.1.15"), "0.1.15")
    raw = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(good), mode="r:gz") as source, tarfile.open(fileobj=raw, mode="w:gz") as out:
        for member in source.getmembers():
            body = source.extractfile(member).read()
            if member.name == "device/player/stream_player.py":
                body = b"# something else\n"
                member.size = len(body)
            out.addfile(member, io.BytesIO(body))
    _, _, message = refused(tmp_path, package=raw.getvalue())
    assert "manifest" in message


def tar_with(entry: tarfile.TarInfo, body: bytes = b"") -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as out:
        out.addfile(entry, io.BytesIO(body))
    return raw.getvalue()


@pytest.mark.parametrize("name", ["../escape.py", "/etc/cron.d/x", "device/../../x", "etc/passwd", "device\\..\\x"])
def test_package_cannot_write_outside_the_release(tmp_path, name) -> None:
    entry = tarfile.TarInfo(name)
    entry.size = 1
    _, _, message = refused(tmp_path, package=tar_with(entry, b"x"))
    assert "unsafe path" in message or "unexpected file" in message
    assert not (tmp_path / "escape.py").exists()


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE])
def test_package_cannot_carry_links_or_devices(tmp_path, kind) -> None:
    entry = tarfile.TarInfo("device/player/stream_player.py")
    entry.type = kind
    entry.linkname = "/etc/shadow"
    _, _, message = refused(tmp_path, package=tar_with(entry))
    assert "link or device" in message


def test_garbage_is_refused(tmp_path) -> None:
    _, _, message = refused(tmp_path, package=b"not a package")
    assert "gzip tar" in message


def test_release_needing_new_dependencies_is_refused(tmp_path) -> None:
    files = release("0.1.15", **{"requirements-device.txt": b"fastapi==0.140.0\n"})
    _, _, message = refused(tmp_path, files=files)
    assert "dependencies" in message


def test_release_that_does_not_parse_on_the_device_is_refused(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)
    system.syntax = "stream_player.py:12: invalid syntax"

    ok, message = updater.apply(device.paths, system)

    assert not ok and "does not parse" in message and system.restarts == 0
    assert device.version() == "0.1.14"


def test_package_must_be_the_version_that_was_asked_for(tmp_path) -> None:
    device = Device(tmp_path)
    package = builder.pack(release("0.1.16"), "0.1.16")
    device.request({}, "0.1.15", package=package)

    ok, message = updater.apply(device.paths, FakeSystem(device))

    assert not ok and "not the requested version" in message


@pytest.mark.parametrize(
    "request_body",
    [
        {"command_id": "c", "version": "0.1.13", "sha256": "a" * 64},
        {"command_id": "c", "version": "latest", "sha256": "a" * 64},
        {"command_id": "c", "version": "0.1.15", "sha256": "short"},
        {"command_id": "../x", "version": "0.1.15", "sha256": "a" * 64},
        ["not", "an", "object"],
    ],
)
def test_unusable_request_starts_nothing(tmp_path, request_body) -> None:
    device = Device(tmp_path)
    (device.paths.inbox / "request.json").write_text(json.dumps(request_body))

    with pytest.raises(updater.UpdateError):
        updater.apply(device.paths, FakeSystem(device))

    assert not device.paths.result_file.exists()


def test_same_release_again_changes_nothing(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.14"), "0.1.14")
    system = FakeSystem(device)

    ok, message = updater.apply(device.paths, system)

    assert ok and message == "already on 0.1.14" and system.restarts == 0


def test_power_cut_during_verification_is_undone_at_boot(tmp_path) -> None:
    device = Device(tmp_path)
    before = snapshot(device.paths.install_root)
    device.request(release("0.1.15"), "0.1.15")

    class PowerCut(FakeSystem):
        def restart_services(self):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        updater.apply(device.paths, PowerCut(device))
    assert device.version() == "0.1.15", "the new release was already in place"
    assert json.loads(device.paths.state_file.read_text())["phase"] == "verifying"

    outcome = updater.recover(device.paths)

    assert "undone" in outcome
    assert snapshot(device.paths.install_root) == before
    result = device.result()
    assert result["ok"] is False and "interrupted" in result["message"] and result["command_id"] == "cmd-1"
    assert not device.paths.state_file.exists()
    assert updater.recover(device.paths) == "nothing to recover"


def test_update_that_died_while_the_device_stayed_up_is_undone_at_once(tmp_path) -> None:
    device = Device(tmp_path)
    before = snapshot(device.paths.install_root)
    device.request(release("0.1.15"), "0.1.15")

    class Killed(FakeSystem):
        def sample(self, need_playback):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        updater.apply(device.paths, Killed(device))
    assert device.version() == "0.1.15"
    system = FakeSystem(device)

    done, outcome = updater.recover_running(device.paths, system)

    assert done and "undone" in outcome and "services run" in outcome and system.restarts == 1
    assert snapshot(device.paths.install_root) == before
    assert device.result()["ok"] is False


def test_recovery_whose_restart_fails_keeps_its_record_and_is_repeated(tmp_path) -> None:
    """Putting the files back is half the job: the services still run the undone release."""
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")

    class Killed(FakeSystem):
        def sample(self, need_playback):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        updater.apply(device.paths, Killed(device))
    failing = FakeSystem(device, restart_failures=99)

    done, outcome = updater.recover_running(device.paths, failing)

    assert not done and "services are not back" in outcome
    assert failing.restart_attempts == updater.RESTART_ATTEMPTS
    assert device.version() == "0.1.14", "the files are back all the same"
    assert json.loads(device.paths.state_file.read_text())["phase"] == "restart-pending"
    assert device.result()["ok"] is False

    working = FakeSystem(device)
    done, outcome = updater.recover_running(device.paths, working)

    assert done and "services run" in outcome and working.restarts == 1
    assert not device.paths.state_file.exists()
    assert updater.recover_running(device.paths, working) == (True, "nothing to recover")
    assert working.restarts == 1


def test_restart_that_succeeds_but_leaves_the_services_down_is_repeated(tmp_path) -> None:
    device = Device(tmp_path)
    updater.save_state(device.paths, "restart-pending", command_id="cmd-1", targets=[])
    system = FakeSystem(device, {"0.1.14": "crashing"})

    done, outcome = updater.recover_running(device.paths, system)

    assert not done and system.restarts == updater.RESTART_ATTEMPTS
    assert device.paths.state_file.exists()


def test_owed_restart_is_settled_by_a_reboot(tmp_path) -> None:
    device = Device(tmp_path)
    updater.save_state(device.paths, "restart-pending", command_id="cmd-1", targets=[])

    assert "boot starts it" in updater.recover(device.paths)
    assert not device.paths.state_file.exists()


def test_update_stopped_before_any_file_changed_needs_no_restart(tmp_path) -> None:
    device = Device(tmp_path)
    before = snapshot(device.paths.install_root)
    targets = [str(device.paths.install_root / "device")]
    updater.save_state(device.paths, "installing", command_id="cmd-1", from_version="0.1.14",
                       to_version="0.1.15", targets=targets)
    system = FakeSystem(device)

    done, outcome = updater.recover_running(device.paths, system)

    assert done and "nothing was replaced yet" in outcome and system.restart_attempts == 0
    assert not device.paths.state_file.exists()
    assert {k: v for k, v in snapshot(device.paths.install_root).items() if not k.startswith("update/")} == \
        {k: v for k, v in before.items() if not k.startswith("update/")}


def test_cleanup_after_a_finished_update_restarts_nothing(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    updater.apply(device.paths, FakeSystem(device))
    system = FakeSystem(device)

    done, outcome = updater.recover_running(device.paths, system)

    assert done and outcome == "nothing to recover" and system.restarts == 0
    assert device.version() == "0.1.15" and device.result()["ok"] is True


def test_power_cut_between_the_two_renames_is_undone(tmp_path) -> None:
    device = Device(tmp_path)
    before = snapshot(device.paths.install_root)
    target = device.paths.install_root / "device"
    updater.save_state(device.paths, "installing", command_id="cmd-9", from_version="0.1.14",
                       to_version="0.1.15", targets=[str(target), str(device.agent_dir)])
    os.rename(target, updater.old_name(target))  # old set aside, new not yet in place

    updater.recover(device.paths)

    assert snapshot(device.paths.install_root) == before


def test_power_cut_after_the_decision_to_keep_finishes_the_commit(tmp_path) -> None:
    device = Device(tmp_path)
    target = device.paths.install_root / "pyproject.toml"
    updater.save_state(device.paths, "committed", command_id="cmd-9", targets=[str(target)])
    os.rename(target, updater.old_name(target))
    target.write_bytes(b'version = "0.1.15"\n')
    device.seal()

    outcome = updater.recover(device.paths)

    assert outcome == "commit completed"
    assert target.read_bytes() == b'version = "0.1.15"\n'
    assert not updater.old_name(target).exists()
    assert device.result()["ok"] is True, "the panel still waits for an answer"


def test_result_that_was_already_written_is_not_rewritten_by_the_commit(tmp_path) -> None:
    device = Device(tmp_path)
    updater.save_result(device.paths, "cmd-9", True, "updated; updater replaced")
    updater.save_state(device.paths, "committed", command_id="cmd-9", targets=[], success="updated")

    updater.recover(device.paths)

    assert device.result()["message"] == "updated; updater replaced"


def test_power_cut_while_setting_the_old_release_aside_loses_no_part_of_it(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    moves = []
    real_rename = os.rename

    def cut_after_first_move(source, destination):
        if ".new" in str(destination) and "previous" in str(destination):
            moves.append(destination)
            if len(moves) == 2:
                raise KeyboardInterrupt
        real_rename(source, destination)

    updater.os.rename = cut_after_first_move
    try:
        with pytest.raises(KeyboardInterrupt):
            updater.apply(device.paths, FakeSystem(device))
    finally:
        updater.os.rename = real_rename
    assert not device.paths.previous.exists(), "nothing half-made is shown as the previous release"

    assert updater.recover(device.paths) == "commit completed"

    kept = sorted(path.name for path in device.paths.previous.iterdir())
    assert kept == ["0-device", "1-pyproject.toml", "2-stream_agent"]
    assert device.version() == "0.1.15"
    assert not list(device.paths.install_root.rglob("*.update-old"))


def test_previous_release_is_left_alone_when_there_is_nothing_newer_to_keep(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    updater.apply(device.paths, FakeSystem(device))
    before = snapshot(device.paths.previous)

    updater.keep_previous(device.paths, [device.paths.install_root / "device"])

    assert snapshot(device.paths.previous) == before


def test_installation_without_a_dependency_list_is_not_updated_blind(tmp_path) -> None:
    device = Device(tmp_path)
    (device.paths.install_root / "requirements-device.txt").unlink()
    before = snapshot(device.paths.install_root)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)

    ok, message = updater.apply(device.paths, system)

    assert not ok and "no requirements-device.txt" in message and system.restarts == 0
    assert {k: v for k, v in snapshot(device.paths.install_root).items() if not k.startswith("update/")} == \
        {k: v for k, v in before.items() if not k.startswith("update/")}


def test_updater_that_ships_with_a_kept_release_replaces_the_old_one(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15", **{UPDATER_FILE: b"# updater 2\n"}), "0.1.15")

    ok, message = updater.apply(device.paths, FakeSystem(device))

    assert ok and "updater replaced" in message
    assert device.paths.updater.read_bytes() == b"# updater 2\n"


def test_updater_of_a_rejected_release_is_never_installed(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15", **{UPDATER_FILE: b"# updater 2\n"}), "0.1.15")

    updater.apply(device.paths, FakeSystem(device, {"0.1.15": "down"}))

    assert device.paths.updater.read_bytes() == b"# updater 1\n"


def test_result_names_system_files_it_did_not_install(tmp_path) -> None:
    device = Device(tmp_path)
    files = release("0.1.15", **{
        "device/installer/install.sh": b"#!/usr/bin/env bash\n# changed\n",
        "device/installer/systemd/stream-player.service": b"[Unit]\n",
    })
    device.request(files, "0.1.15")

    ok, message = updater.apply(device.paths, FakeSystem(device))

    assert ok and "system files not installed: install.sh, stream-player.service" in message


def test_second_update_replaces_the_kept_previous_release(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    updater.apply(device.paths, FakeSystem(device))
    device.request(release("0.1.16"), "0.1.16", command_id="cmd-2")

    ok, _ = updater.apply(device.paths, FakeSystem(device))

    assert ok and device.version() == "0.1.16"
    assert b'"0.1.15"' in (device.paths.previous / "0-device/agent/stream_agent/__init__.py").read_bytes()
    assert device.result()["command_id"] == "cmd-2"


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="needs POSIX symlink semantics")
def test_request_that_is_a_link_is_not_followed(tmp_path) -> None:
    device = Device(tmp_path)
    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps({"command_id": "c", "version": "0.1.15", "sha256": "a" * 64}))
    (device.paths.inbox / "request.json").symlink_to(secret)

    with pytest.raises(updater.UpdateError, match="cannot read"):
        updater.read_request(device.paths)


def test_oversized_package_is_refused_without_reading_it_all(tmp_path) -> None:
    device = Device(tmp_path)
    path = device.paths.inbox / "package.tar.gz"
    path.write_bytes(b"x" * 2_000)

    with pytest.raises(updater.UpdateError, match="too large"):
        updater.read_untrusted(path, 1_000)


class Probe(updater.System):
    """The real sampling logic with the system calls stubbed out."""

    def __init__(self, paths, *, service=None, agent=True, mpv=True):
        super().__init__(paths)
        self._service, self._agent, self._mpv = service, agent, mpv

    def service_problem(self):
        return self._service, 3

    def agent_healthy(self):
        return self._agent

    def mpv_responds(self):
        return self._mpv


def write_state(paths, status="playing", *, age=1.0, written_ago=5.0, count=7, progress=True) -> None:
    now = datetime.now(timezone.utc)
    state = {"status": status, "updated_at": (now - timedelta(seconds=written_ago)).isoformat()}
    if progress:
        state["progress"] = {"count": count, "at": (now - timedelta(seconds=age)).isoformat()}
    (paths.runtime / "player-state.json").write_text(json.dumps(state))


def test_sample_passes_a_player_that_reports_moving_playback(tmp_path) -> None:
    device = Device(tmp_path)
    write_state(device.paths)

    sample = Probe(device.paths).sample("playing")

    assert (sample.problem, sample.restarts, sample.progress, sample.status) == (None, 3, 7, "playing")


@pytest.mark.parametrize(
    ("setup", "probe", "problem"),
    [
        ({}, {"service": "stream-player.service is failed"}, "stream-player.service is failed"),
        ({}, {"agent": False}, "agent does not answer"),
        ({"status": "reconnecting"}, {}, "player is not playing (status=reconnecting)"),
        ({"age": 60.0}, {}, "player stopped reporting progress"),
        ({}, {"mpv": False}, "mpv does not answer"),
    ],
)
def test_sample_names_what_is_wrong(tmp_path, setup, probe, problem) -> None:
    device = Device(tmp_path)
    write_state(device.paths, **setup)

    assert problem in Probe(device.paths, **probe).sample("playing").problem


def test_state_left_by_the_replaced_player_does_not_count(tmp_path) -> None:
    device = Device(tmp_path)
    write_state(device.paths, written_ago=30.0)
    probe = Probe(device.paths)
    probe.restarted_at = datetime.now(timezone.utc) - timedelta(seconds=10)

    assert probe.sample("playing").problem == "player has not reported since the restart"
    write_state(device.paths, written_ago=5.0)
    assert probe.sample("playing").problem is None


def test_confirming_a_restart_asks_only_for_live_services(tmp_path) -> None:
    device = Device(tmp_path)
    write_state(device.paths, "reconnecting", progress=False)

    assert Probe(device.paths, mpv=False).sample("alive").problem is None
    assert Probe(device.paths, agent=False).sample("alive").problem == "agent does not answer its health check"
    (device.paths.runtime / "player-state.json").unlink()
    assert Probe(device.paths).sample("alive").problem == "player wrote no usable state"


def test_idle_device_must_keep_saying_that_it_is_idle(tmp_path) -> None:
    """Idle players rewrite their state every second; one report after the restart is not enough."""
    device = Device(tmp_path)
    probe = Probe(device.paths, mpv=False)
    probe.restarted_at = datetime.now(timezone.utc) - timedelta(seconds=120)

    write_state(device.paths, "idle", written_ago=2.0, progress=False)
    assert probe.sample("idle").problem is None
    write_state(device.paths, "playing", written_ago=40.0, age=2.0)
    assert probe.sample("idle").problem is None, "a stream that was added meanwhile is fine too"

    write_state(device.paths, "idle", written_ago=60.0, progress=False)
    assert probe.sample("idle").problem == "player stopped reporting"
    write_state(device.paths, "starting", written_ago=2.0, progress=False)
    assert probe.sample("idle").problem == "player is neither idle nor playing (status=starting)"


def test_release_that_hangs_on_an_idle_device_is_undone(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")

    class Hangs(FakeSystem):
        def sample(self, expect):
            self.needs.append(expect)
            if self.device.version() == "0.1.15":
                return updater.Sample("player stopped reporting", 0, None, "idle")
            return updater.Sample(None, 0, None, "idle", report=str(self.now))

    ok, message = updater.apply(device.paths, Hangs(device, before="idle"))

    assert not ok and "player stopped reporting" in message and "back on 0.1.14" in message
    assert device.version() == "0.1.14"


def test_package_built_from_the_working_tree_is_accepted_by_the_updater(tmp_path) -> None:
    files = {
        path.relative_to(ROOT).as_posix(): path.read_bytes()
        for path in (ROOT / "device").rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and ".egg-info" not in path.as_posix()
    }
    for name in ("pyproject.toml", "requirements-device.txt"):
        files[name] = (ROOT / name).read_bytes()
    version = builder.release_version(files)

    manifest = updater.unpack(builder.pack(files, version), tmp_path / "staging")

    assert manifest["version"] == version == updater.installed_version(tmp_path / "staging")
    assert updater.parse_version(version) >= updater.MIN_VERSION
    assert (tmp_path / "staging" / UPDATER_FILE).read_bytes() == (ROOT / UPDATER_FILE).read_bytes()


def test_same_input_gives_the_same_package() -> None:
    files = release("0.1.15")

    assert builder.pack(files, "0.1.15") == builder.pack(dict(reversed(list(files.items()))), "0.1.15")
    assert builder.pack(files, "0.1.15") != builder.pack(release("0.1.16"), "0.1.16")


def test_package_holds_the_bytes_git_stores_on_any_machine(tmp_path) -> None:
    """A Windows checkout converts line endings; the package must not."""
    import shutil
    import subprocess

    if shutil.which("git") is None:
        pytest.skip("needs git")
    repo = tmp_path / "repo"
    (repo / "device" / "installer").mkdir(parents=True)

    def git(*arguments: str) -> None:
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "-c", "core.autocrlf=true", *arguments], check=True, capture_output=True)

    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    (repo / ".gitattributes").write_bytes(b"* text=auto\n")
    (repo / "device" / "installer" / "a.rules").write_bytes(b"one\ntwo\n")
    (repo / "pyproject.toml").write_bytes(b"[project]\n")
    (repo / "requirements-device.txt").write_bytes(b"x==1\n")
    git("config", "core.autocrlf", "true")
    git("add", "-A")
    git("commit", "-q", "-m", "one")

    files, _, commit = builder.read_revision("HEAD", repo)

    assert files["device/installer/a.rules"] == b"one\ntwo\n"
    assert len(commit) == 40


# --- interrupted at every step ----------------------------------------------


class Cut(BaseException):
    """The process is gone: SIGKILL or a power cut."""


def run_cut_at(device, system, monkeypatch, step: int | None) -> int:
    """Run apply() and cut it before or after its n-th change on disk. Returns the steps seen."""
    seen = 0

    def cutting(real):
        def call(*args, **kwargs):
            nonlocal seen
            for before in (True, False):
                if not before:
                    value = real(*args, **kwargs)
                if seen == step:
                    seen += 1
                    raise Cut
                seen += 1
            return value

        return call

    with monkeypatch.context() as patch:
        patch.setattr(updater.os, "rename", cutting(os.rename))
        patch.setattr(updater.os, "replace", cutting(os.replace))
        patch.setattr(updater.shutil, "copytree", cutting(updater.shutil.copytree))
        patch.setattr(updater, "remove", cutting(updater.remove))
        system.restart_services = cutting(system.restart_services)
        try:
            updater.apply(device.paths, system)
        except Cut:
            pass
        finally:
            del system.restart_services
    return seen


def installed_everywhere(device) -> set[str]:
    root = device.paths.install_root
    found = {device.version()}
    found.update(re.findall(r'"([0-9.]+)"', device.agent_version()))
    found.update(re.findall(r'"([0-9.]+)"', (root / "pyproject.toml").read_text()))
    return found


@pytest.mark.parametrize("behaviour", [{}, {"0.1.15": "frozen"}], ids=["kept", "rolled-back"])
@pytest.mark.parametrize("comeback", ["running", "boot"])
def test_update_cut_at_any_step_ends_on_one_whole_release(tmp_path, monkeypatch, behaviour, comeback) -> None:
    def fresh(name):
        device = Device(tmp_path / name)
        device.request(release("0.1.15"), "0.1.15")
        return device, FakeSystem(device, behaviour)

    steps = run_cut_at(*fresh("whole"), monkeypatch, None)
    assert steps > 20
    for step in range(steps):
        device, system = fresh(f"cut{step}")
        run_cut_at(device, system, monkeypatch, step)
        recorded = device.paths.state_file.exists()

        if comeback == "boot":
            updater.recover(device.paths)
        else:
            done, outcome = updater.recover_running(device.paths, FakeSystem(device))
            assert done, (step, outcome)

        versions = installed_everywhere(device)
        assert len(versions) == 1, (step, versions)
        assert not device.paths.state_file.exists(), step
        if behaviour:
            assert versions == {"0.1.14"}, step
        if recorded:
            assert device.result()["ok"] is (versions == {"0.1.15"}), (step, device.result())
        # The way is free for the next attempt, whatever was left lying around.
        ok, message = updater.apply(device.paths, FakeSystem(device))
        assert ok and installed_everywhere(device) == {"0.1.15"}, (step, message)
        assert not [p for p in device.paths.install_root.rglob("*.update-*")], step


# --- findings of the review before the pilot ---------------------------------


def test_refusal_over_an_unfinished_cleanup_keeps_answering_the_new_command(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    updater.save_state(device.paths, "restart-pending", command_id="cmd-old", from_version="0.1.14",
                       to_version="0.1.15", targets=[])
    system = FakeSystem(device, restart_failures=99)

    updater.apply(device.paths, system)
    waiting_for = device.result()["command_id"]
    assert waiting_for != "cmd-old"
    updater.recover_running(device.paths, system)

    assert device.result()["command_id"] == waiting_for


def test_any_failure_before_the_swap_is_answered(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)

    def slow(_files):
        raise updater.subprocess.TimeoutExpired("python", 60)

    system.syntax_error = slow

    ok, message = updater.apply(device.paths, system)

    assert not ok and "refused: TimeoutExpired" in message and device.result()["ok"] is False
    assert system.restart_attempts == 0


def test_report_from_the_future_is_not_fresh() -> None:
    ahead = (datetime.now(timezone.utc) + timedelta(days=90)).isoformat()

    assert updater.state_age({"updated_at": ahead}) == float("inf")


def test_idle_must_be_seen_happening_not_read_from_one_stamp(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)
    stamp = datetime.now(timezone.utc).isoformat()
    system.player_state = lambda: {"status": "idle", "updated_at": stamp}

    ok, message = updater.apply(device.paths, system)

    assert not ok and "refused: device is not playing" in message and system.restarts == 0


def test_idle_device_that_got_a_stream_meanwhile_must_play_it() -> None:
    class Scripted:
        now = 0.0

        def clock(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

        def sample(self, _expect):
            return updater.Sample(None, 0, 5, "playing")

    ok, detail = updater.wait_until_healthy(Scripted(), "idle", 60)

    assert not ok and detail == "playback position is not advancing"


def test_restarts_are_counted_over_both_services_every_time(tmp_path) -> None:
    states = {"stream-agent.service": "activating", "stream-player.service": "active"}

    class Units(updater.System):
        def _run(self, command, timeout=60):
            count = 6 if command[2] == "stream-player.service" else 0
            return updater.subprocess.CompletedProcess(
                command, 0, f"ActiveState={states[command[2]]}\nNRestarts={count}\n", "")

    units = Units(updater.Paths(install_root=tmp_path))
    assert units.service_problem() == ("stream-agent.service is activating", 6)
    states["stream-agent.service"] = "active"
    assert units.service_problem() == (None, 6), "no jump that looks like a crash loop"


def test_services_are_not_restarted_while_the_device_shuts_down(tmp_path) -> None:
    commands = []

    class Stopping(updater.System):
        def _run(self, command, timeout=60):
            commands.append(command)
            return updater.subprocess.CompletedProcess(command, 1, "stopping\n", "")

    with pytest.raises(updater.UpdateError, match="shutting down"):
        Stopping(updater.Paths(install_root=tmp_path)).restart_services()
    assert not any("restart" in command for command in commands)


def test_untouched_device_is_not_reported_as_restarted(tmp_path) -> None:
    device = Device(tmp_path)
    updater.save_state(device.paths, "installing", command_id="cmd-1", from_version="0.1.14",
                       to_version="0.1.15", targets=[str(device.paths.install_root / "device")])

    updater.recover_running(device.paths, FakeSystem(device))

    assert device.result()["message"] == "update to 0.1.15 was interrupted; 0.1.14 was not touched"


def test_updater_that_does_not_start_is_not_installed(tmp_path) -> None:
    device = Device(tmp_path)
    before = device.paths.updater.read_bytes()
    device.request(release("0.1.15", **{UPDATER_FILE: b"import nothing_like_this\n"}), "0.1.15")
    system = FakeSystem(device)
    system.updater_ok = False

    ok, message = updater.apply(device.paths, system)

    assert ok and "updater NOT replaced" in message
    assert device.paths.updater.read_bytes() == before
    assert not list(device.paths.updater.parent.glob(".*.new"))


def test_shipped_updater_passes_its_own_start_check(tmp_path) -> None:
    system = updater.System(updater.Paths(install_root=tmp_path))
    broken = tmp_path / "broken.py"
    broken.write_text("import nothing_like_this\n")
    silent = tmp_path / "silent.py"
    silent.write_text("pass\n")

    assert system.updater_runs(ROOT / UPDATER_FILE)
    assert not system.updater_runs(broken) and not system.updater_runs(silent)


def test_release_is_flushed_before_the_record_relies_on_it(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)

    updater.apply(device.paths, system)

    assert system.flushes == ["installing", "verifying"], "once before the swap, once before the commit"


def test_full_disk_is_noticed_before_anything_is_touched(tmp_path, monkeypatch) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)
    monkeypatch.setattr(updater.shutil, "disk_usage", lambda _path: type("Usage", (), {"free": 1_000_000})())

    ok, message = updater.apply(device.paths, system)

    assert not ok and "not enough free disk space" in message
    assert device.version() == "0.1.14" and system.restart_attempts == 0


# --- the proof has to keep coming (review of 3c53027, B1 and B2) --------------


class Timeline(FakeSystem):
    """The real sampling logic on a simulated clock.

    `reports` maps seconds after the restart to what the new player writes
    then: (status, count). Whatever is not written stays as it was, as a state
    file does. The old release always comes back healthy.
    """

    def __init__(self, device: Device, reports: dict[int, tuple[str, int]], before: str):
        super().__init__(device, before=before)
        self.reports = reports
        self.old = {t: (before, t // 5) for t in range(0, 400, 1 if before == "idle" else 5)}

    def restart_services(self):
        super().restart_services()
        self.base = datetime.now(timezone.utc)
        self.started = self.now
        self.probe = Probe(self.device.paths)
        self.probe.restarted_at = self.base

    def sample(self, expect):
        elapsed = self.now - self.started
        reports = self.reports if self.device.version() == "0.1.15" else self.old
        written = [t for t in reports if t <= elapsed]
        state_file = self.device.paths.runtime / "player-state.json"
        state_file.unlink(missing_ok=True)
        if written:
            status, count = reports[max(written)]
            since = max([t for t in written if reports[t][0] != status], default=-1)
            stamp = (self.base + timedelta(seconds=max(written))).isoformat()
            entered = (self.base + timedelta(seconds=min(t for t in written if t > since))).isoformat()
            state_file.write_text(json.dumps({
                "status": status, "updated_at": stamp if status == "idle" else entered,
                "progress": {"count": count, "at": stamp},
            }))
        base = self.base

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return base + timedelta(seconds=elapsed)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(updater, "datetime", Clock)
            return self.probe.sample(expect)


def idle(*times) -> dict:
    return {t: ("idle", 0) for t in times}


def playing(*times) -> dict:
    return {t: ("playing", n) for n, t in enumerate(times)}


@pytest.mark.parametrize(
    ("before", "reports"),
    [
        ("idle", idle(6)),
        ("idle", idle(*range(0, 18))),
        ("playing", playing(0, 6, 12)),
        ("playing", playing(0, 5, 10, 15)),
        ("playing", {**playing(0, 5, 10), **{t: ("playing", 2) for t in range(15, 400, 5)}}),
        ("idle", {**idle(*range(0, 10)), 10: ("playing", 0), 15: ("playing", 1)}),
    ],
    ids=["B1-one-idle-report", "idle-dies-after-17s", "B2-two-steps-then-silence", "dies-before-settling",
         "picture-freezes-reports-go-on", "idle-gets-a-stream-and-dies"],
)
def test_release_whose_player_dies_after_good_first_reports_is_undone(tmp_path, before, reports) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")

    ok, message = updater.apply(device.paths, Timeline(device, reports, before))

    assert not ok and message.endswith("; back on 0.1.14"), message
    assert installed_everywhere(device) == {"0.1.14"}
    assert not device.paths.state_file.exists()


@pytest.mark.parametrize(
    ("before", "reports", "seconds"),
    [
        ("idle", idle(*range(0, 400)), 21),
        ("playing", playing(*range(0, 400, 5)), 21),
        ("idle", idle(*range(40, 400)), 63),
        ("playing", playing(*range(40, 400, 5)), 63),
        ("playing", playing(*range(0, 400, 17)), 36),
        ("playing", {**playing(0, 5, 10), **{t: ("playing", t // 5) for t in range(60, 400, 5)}}, 81),
        ("idle", {**idle(*range(0, 12)), **{t: ("playing", t // 5) for t in range(12, 400, 5)}}, 33),
    ],
    ids=["idle", "playing", "idle-late", "playing-late", "playing-slow-changes", "playing-after-a-gap",
         "idle-gets-a-stream"],
)
def test_healthy_release_is_kept_once_it_has_proved_itself_long_enough(tmp_path, before, reports, seconds) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")

    ok, message = updater.apply(device.paths, Timeline(device, reports, before))

    assert ok and installed_everywhere(device) == {"0.1.15"}, message
    took = int(re.search(r"verified in (\d+)s", message).group(1))
    assert seconds <= took <= seconds + 6, "a late start or a gap starts the watch over"


def test_idle_player_that_dies_during_the_watch_before_the_update_is_refused(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)
    stamps = [(datetime.now(timezone.utc) + timedelta(milliseconds=n)).isoformat() for n in range(4)]
    system.player_state = lambda: {"status": "idle", "updated_at": stamps.pop(0) if len(stamps) > 1 else stamps[0]}

    ok, message = updater.apply(device.paths, system)

    assert not ok and "its player stopped reporting" in message and system.restart_attempts == 0


def test_confirmed_restart_needs_live_services_for_the_whole_stretch() -> None:
    class Scripted:
        def __init__(self, samples):
            self.now, self.samples = 0.0, iter(samples)

        def clock(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

        def sample(self, _expect):
            return next(self.samples, updater.Sample(None, 0, None, "reconnecting"))

    down = updater.Sample("agent does not answer its health check", 0)

    ok, detail = updater.wait_until_healthy(Scripted([down] * 6), "alive", 60)

    assert ok and detail == "verified in 39s", "20 seconds after the services came up, not after the restart"


# --- a record that cannot be read (B4) ---------------------------------------


@pytest.mark.parametrize("damage", [b"", b'{"phase": "verif', b"\xff\x00\x00", b"[]", b'{"phase": "?"}'])
@pytest.mark.parametrize("swapped", [1, 2, 3])
def test_unreadable_record_still_undoes_what_was_left_half_done(tmp_path, damage, swapped) -> None:
    device = Device(tmp_path)
    root = device.paths.install_root
    before = snapshot(root)
    targets = [root / "device", root / "pyproject.toml", device.agent_dir]
    for target in targets[:swapped]:  # the last one set aside, its successor not yet in place
        os.rename(target, updater.old_name(target))
    for target in targets[: swapped - 1]:
        target.mkdir() if target.suffix == "" else target.write_bytes(b"new")
    device.paths.work.mkdir(exist_ok=True)
    device.paths.state_file.write_bytes(damage)

    outcome = updater.recover(device.paths)

    assert "undone" in outcome
    assert snapshot(root) == before
    assert not device.paths.state_file.exists()


def test_unreadable_record_of_an_accepted_release_does_not_mix_two_releases(tmp_path, monkeypatch) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    real = os.rename
    moved = []

    def cut(source, destination):
        real(source, destination)
        if "previous.new" in str(destination):
            moved.append(destination)
            raise Cut

    with monkeypatch.context() as patch:
        patch.setattr(updater.os, "rename", cut)
        with pytest.raises(Cut):
            updater.apply(device.paths, FakeSystem(device))
    assert moved
    device.paths.state_file.write_bytes(b"")

    updater.recover(device.paths)

    assert installed_everywhere(device) == {"0.1.15"}


def test_record_that_cannot_be_opened_is_kept_and_the_update_answered(tmp_path, monkeypatch) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    updater.save_state(device.paths, "verifying", command_id="cmd-old", targets=[])
    record = device.paths.state_file.read_bytes()
    system = FakeSystem(device)

    def broken(_paths):
        raise updater.UpdateError("record of the last run cannot be read: OSError")

    with monkeypatch.context() as patch:
        patch.setattr(updater, "read_record", broken)
        ok, message = updater.apply(device.paths, system)

    assert not ok and "cannot be read" in message and device.result()["command_id"] == "cmd-1"
    assert device.paths.state_file.read_bytes() == record and system.restart_attempts == 0


@pytest.mark.parametrize(("failures", "code"), [(0, 0), (2, 0), (3, 1)])
def test_recovery_at_boot_is_tried_again_before_giving_up(tmp_path, monkeypatch, capsys, failures, code) -> None:
    device = Device(tmp_path)
    updater.save_state(device.paths, "verifying", targets=[])
    monkeypatch.setenv("STREAM_HUB_INSTALL_ROOT", str(device.paths.install_root))
    monkeypatch.setattr(updater.time, "sleep", lambda _seconds: None)
    real, tries = updater.recover, []

    def flaky(paths):
        tries.append(paths)
        if len(tries) <= failures:
            raise OSError("Input/output error")
        return real(paths)

    monkeypatch.setattr(updater, "recover", flaky)

    assert updater.main(["x", "recover"]) == code
    assert device.paths.state_file.exists() is (code == 1), "a failed recovery keeps its record"
    assert capsys.readouterr().out.count("the record is kept") == failures


# --- the disk decides, not the record (review of 4c64cf5) ---------------------


def damaged(record: dict) -> dict[str, bytes]:
    """Ways a record can lose what it said without lying about the phase."""
    return {
        "empty": b"",
        "torn": json.dumps(record).encode()[:-9],
        "phase-only": json.dumps({"phase": record["phase"]}).encode(),
        "no-targets": json.dumps({**record, "targets": []}).encode(),
        "one-target": json.dumps({**record, "targets": record["targets"][:1]}).encode(),
    }


@pytest.mark.parametrize("behaviour", [{}, {"0.1.15": "frozen"}], ids=["kept", "rolled-back"])
@pytest.mark.parametrize("leftover", [False, True], ids=["clean", "leftover-of-an-earlier-commit"])
def test_damaged_record_at_any_step_still_ends_on_one_whole_release(
        tmp_path, monkeypatch, behaviour, leftover) -> None:
    def fresh(name):
        device = Device(tmp_path / name)
        if leftover:
            stale = updater.collecting_name(device.paths) / "1-pyproject.toml"
            stale.parent.mkdir(parents=True)
            stale.write_bytes(b'version = "0.0.9"\n')
        device.request(release("0.1.15"), "0.1.15")
        return device, FakeSystem(device, behaviour)

    checked = 0
    for step in range(run_cut_at(*fresh("whole"), monkeypatch, None)):
        device, system = fresh(f"cut{step}")
        run_cut_at(device, system, monkeypatch, step)
        if not device.paths.state_file.exists():
            continue
        record = json.loads(device.paths.state_file.read_text())
        for kind, body in damaged(record).items():
            copy = Device.__new__(Device)
            home = tmp_path / f"{kind}{step}"
            shutil.copytree(tmp_path / f"cut{step}", home)
            copy.paths = updater.Paths(home / "opt", home / "etc" / "update", home / "run", home / "sbin" / "u")
            copy.agent_dir = home / device.agent_dir.relative_to(tmp_path / f"cut{step}")
            # Absolute paths in the record belong to the copy as well.
            here, there = (json.dumps(str(tmp_path / name))[1:-1].encode() for name in (f"cut{step}", home.name))
            copy.paths.state_file.write_bytes(body.replace(here, there))

            updater.recover(copy.paths)

            versions = installed_everywhere(copy)
            assert len(versions) == 1, (step, kind, versions)
            assert updater.release_problem(copy.paths) is None, (step, kind)
            assert not copy.paths.state_file.exists(), (step, kind)
            assert not [p for p in copy.paths.install_root.rglob("*.update-*")], (step, kind)
            if record["phase"] != "committed":
                assert versions == {"0.1.14"}, (step, kind, "nobody accepted the new release")
            checked += 1
    assert checked > 50


@pytest.mark.parametrize("record", [
    {"phase": "installing"}, {"phase": "installing", "targets": []}, {"phase": "verifying", "targets": [1]},
    {"phase": "verifying", "targets": "device"}, {"phase": "restart-pending"}, {"phase": "committed"},
], ids=str)
@pytest.mark.parametrize("comeback", ["boot", "running"])
def test_device_program_that_was_set_aside_is_found_without_the_records_help(tmp_path, record, comeback) -> None:
    device = Device(tmp_path)
    program = device.paths.install_root / "device"
    before = snapshot(device.paths.install_root)
    os.rename(program, updater.old_name(program))
    device.paths.work.mkdir(exist_ok=True)
    device.paths.state_file.write_text(json.dumps(record))

    if comeback == "boot":
        updater.recover(device.paths)
    else:
        assert updater.recover_running(device.paths, FakeSystem(device))[0]

    assert snapshot(device.paths.install_root) == before


def test_failed_spare_copy_does_not_decide_the_next_update(tmp_path, monkeypatch) -> None:
    """Codex, finding 2: previous.new of one run was read as the approval of the next."""
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    real = os.rename

    def no_spare(source, destination):
        if Path(destination).parent == updater.collecting_name(device.paths):
            raise OSError("Input/output error")
        real(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(updater.os, "rename", no_spare)
        ok, message = updater.apply(device.paths, FakeSystem(device))
    assert ok and "previous release was not kept" in message
    device.request(release("0.1.16"), "0.1.16")

    def cut(source, destination):
        real(source, destination)
        if Path(destination) == updater.old_name(device.paths.install_root / "device"):
            raise Cut

    with monkeypatch.context() as patch:
        patch.setattr(updater.os, "rename", cut)
        with pytest.raises(Cut):
            updater.apply(device.paths, FakeSystem(device))
    device.paths.state_file.write_bytes(b"")

    updater.recover(device.paths)

    assert installed_everywhere(device) == {"0.1.15"}


def lose(device, what: str) -> None:
    root = device.paths.install_root
    if what == "program":
        shutil.rmtree(root / "device")
    elif what == "player":
        (root / "device/player/stream_player.py").unlink()
    elif what == "pyproject":
        (root / "pyproject.toml").unlink()
    elif what == "agent":
        shutil.rmtree(device.agent_dir)
    elif what == "agent-other-version":
        (device.agent_dir / "__init__.py").write_text('__version__ = "0.1.9"\n')
    elif what == "player-empty":
        (root / "device/player/stream_player.py").write_bytes(b"")
    elif what == "agent-entry":
        (device.agent_dir / "main.py").unlink()
    elif what == "agent-module-empty":
        (device.agent_dir / "heartbeat.py").write_bytes(b"")
    elif what == "source-entry":
        (root / "device/agent/stream_agent/main.py").unlink()
    elif what == "module-gone-everywhere":
        (device.agent_dir / "heartbeat.py").unlink()
        (root / "device/agent/stream_agent/heartbeat.py").unlink()


LOSSES = ["program", "player", "pyproject", "agent", "agent-other-version", "player-empty", "agent-entry",
          "agent-module-empty", "source-entry", "module-gone-everywhere"]


@pytest.mark.parametrize("what", LOSSES)
@pytest.mark.parametrize("phase", ["verifying", "restart-pending", "committed"])
def test_record_stays_when_no_whole_release_can_be_put_back(tmp_path, what, phase) -> None:
    device = Device(tmp_path)
    updater.save_state(device.paths, phase, command_id="cmd-1", from_version="0.1.14", to_version="0.1.15", targets=[])
    lose(device, what)
    system = FakeSystem(device)

    with pytest.raises(updater.UpdateError):
        updater.recover(device.paths)
    with pytest.raises(updater.UpdateError):
        updater.recover_running(device.paths, system)

    assert device.paths.state_file.exists() and system.restart_attempts == 0
    if device.paths.result_file.exists():
        assert device.result()["ok"] is False and "could not be undone" in device.result()["message"]


@pytest.mark.parametrize("what", LOSSES)
def test_installation_that_is_not_whole_is_not_updated(tmp_path, what) -> None:
    """Its undo could never be confirmed. It needs a full install."""
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    lose(device, what)
    system = FakeSystem(device)

    ok, message = updater.apply(device.paths, system)

    assert not ok and "installed release is not whole" in message and system.restart_attempts == 0


def test_whole_release_of_the_wrong_version_is_no_undo(tmp_path) -> None:
    device = Device(tmp_path, version="0.1.15")
    updater.save_state(device.paths, "verifying", command_id="cmd-1", from_version="0.1.14", to_version="0.1.15")

    with pytest.raises(updater.UpdateError, match="0.1.15 is on disk instead of 0.1.14"):
        updater.recover(device.paths)

    assert device.paths.state_file.exists() and "could not be undone" in device.result()["message"]


def test_rollback_that_cannot_be_completed_says_so_and_is_tried_again(tmp_path, monkeypatch) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device, {"0.1.15": "frozen"})

    with monkeypatch.context() as patch:
        patch.setattr(updater, "restore", lambda _targets: [])
        ok, message = updater.apply(device.paths, system)

    assert not ok and "could not be undone" in message and "back on" not in message
    assert system.restarts == 1 and device.paths.state_file.exists()

    done, _ = updater.recover_running(device.paths, FakeSystem(device))

    assert done and installed_everywhere(device) == {"0.1.14"}


def test_cleanup_command_reports_a_failed_recovery_instead_of_crashing(tmp_path, monkeypatch, capsys) -> None:
    device = Device(tmp_path)
    updater.save_state(device.paths, "verifying", targets=[])
    lose(device, "program")
    monkeypatch.setenv("STREAM_HUB_INSTALL_ROOT", str(device.paths.install_root))

    assert updater.main(["x", "recover", "--restart"]) == 1
    assert "the record is kept" in capsys.readouterr().out and device.paths.state_file.exists()


@pytest.mark.parametrize("status", ["idle", "playing"])
def test_late_proof_does_not_bridge_a_gap(tmp_path, status) -> None:
    """Codex, finding 3: reports at 0, 3 and 24 s passed because the last one had just come in."""
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")

    ok, _ = updater.apply(device.paths, Timeline(device, {t: (status, n) for n, t in enumerate((0, 3, 24))}, status))

    assert not ok and installed_everywhere(device) == {"0.1.14"}


def test_late_proof_starts_a_new_watch_that_can_still_succeed(tmp_path) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15"), "0.1.15")
    reports = playing(0, 3, *range(24, 400, 5))

    ok, message = updater.apply(device.paths, Timeline(device, reports, "playing"))

    assert ok and int(re.search(r"verified in (\d+)s", message).group(1)) >= 44


# --- a release is its code, not its version number (review of 794c964) --------

AGENT_SOURCES = sorted((ROOT / "device/agent/stream_agent").glob("*.py"))


def real_release(version: str) -> dict[str, bytes]:
    """The code of this repository under another version number."""
    files = release(version)
    for path in [*AGENT_SOURCES, ROOT / "device/player/stream_player.py"]:
        files[path.relative_to(ROOT).as_posix()] = path.read_bytes()
    files["device/agent/stream_agent/__init__.py"] = f'__version__ = "{version}"\n'.encode()
    return files


def real_device(tmp_path) -> Device:
    device = Device(tmp_path)
    for name, body in real_release("0.1.14").items():
        (device.paths.install_root / name).write_bytes(body)
        if name.startswith(updater.AGENT_PACKAGE):
            (device.agent_dir / Path(name).name).write_bytes(body)
    device.seal()
    return device


def test_code_of_this_repository_passes_its_own_check(tmp_path) -> None:
    """If this fails, devices would refuse the release that is being written."""
    assert updater.code_problem(ROOT) is None
    assert updater.release_problem(real_device(tmp_path).paths) is None


def test_entry_that_is_checked_is_the_one_the_service_starts() -> None:
    unit = (ROOT / "device/installer/systemd/stream-agent.service").read_text()
    assert f"uvicorn {':'.join(updater.AGENT_ENTRY)} " in unit
    unit = (ROOT / "device/installer/systemd/stream-player.service").read_text()
    assert f"/opt/stream-hub-device/{updater.PLAYER_FILE}\n" in unit


@pytest.mark.parametrize("how", ["gone", "empty", "half"])
@pytest.mark.parametrize("name", [path.name for path in AGENT_SOURCES])
def test_any_damaged_agent_file_is_seen(tmp_path, name, how) -> None:
    def damage(path: Path) -> None:
        if how == "gone":
            path.unlink()
        else:
            path.write_bytes(b"" if how == "empty" else path.read_bytes()[:path.stat().st_size // 2])

    device = real_device(tmp_path)
    installed = device.agent_dir / name
    whole = installed.read_bytes()
    damage(installed)
    assert updater.release_problem(device.paths), "installed copy"
    installed.write_bytes(whole)
    assert updater.release_problem(device.paths) is None
    damage(device.paths.install_root / updater.AGENT_PACKAGE / name)
    assert updater.release_problem(device.paths), "device program"
    if how != "half":  # cut between two statements it can still be valid code
        assert updater.code_problem(device.paths.install_root), "as a new release"


@pytest.mark.parametrize("name", [path.name for path in AGENT_SOURCES])
def test_release_without_one_of_its_files_never_reaches_a_restart(tmp_path, name) -> None:
    """Codex, case 2: a candidate without main.py restarted both services before it was undone."""
    device = real_device(tmp_path)
    before = snapshot(device.paths.install_root)
    files = real_release("0.1.15")
    del files[f"{updater.AGENT_PACKAGE}/{name}"]
    device.request(files, "0.1.15")
    system = FakeSystem(device)

    ok, message = updater.apply(device.paths, system)

    assert not ok and "refused" in message
    assert system.restart_attempts == 0 and snapshot(device.paths.install_root) == before
    assert not device.paths.state_file.exists()


def test_agent_file_lost_while_the_agent_runs_stops_the_update(tmp_path) -> None:
    """Codex, case 1, before the update: the old release could not be started again."""
    device = real_device(tmp_path)
    (device.agent_dir / "main.py").unlink()
    device.request(real_release("0.1.15"), "0.1.15")
    system = FakeSystem(device)

    ok, message = updater.apply(device.paths, system)

    assert not ok and "installed release is not whole" in message and "main.py" in message
    assert system.restart_attempts == 0 and device.version() == "0.1.14"


@pytest.mark.parametrize("comeback", ["boot", "running"])
def test_agent_file_lost_during_the_update_is_not_reported_as_undone(tmp_path, monkeypatch, comeback) -> None:
    """Codex, case 1, during the update: the record was dropped and 0.1.14 called back."""
    device = real_device(tmp_path)
    device.request(real_release("0.1.15"), "0.1.15")
    system = FakeSystem(device)

    def cut():
        raise Cut

    with monkeypatch.context() as patch:
        patch.setattr(system, "restart_services", cut)
        with pytest.raises(Cut):
            updater.apply(device.paths, system)
    (updater.old_name(device.agent_dir) / "main.py").unlink()

    with pytest.raises(updater.UpdateError, match="main.py"):
        if comeback == "boot":
            updater.recover(device.paths)
        else:
            updater.recover_running(device.paths, system)

    assert device.paths.state_file.exists()
    assert device.result()["ok"] is False and "could not be undone" in device.result()["message"]


@pytest.mark.parametrize(("body", "needs"), [
    (b"from .heartbeat import missing\nAPP = 1\n", "missing from stream_agent.heartbeat"),
    (b"import stream_agent.absent\nAPP = 1\n", "stream_agent.absent"),
    (b"from . import absent\nAPP = 1\n", "absent from stream_agent"),
    (b"def start():\n    from .absent import x\nAPP = 1\n", "stream_agent.absent"),
    (b"from .heartbeat import beat\n", "has no APP"),
])
def test_release_whose_files_do_not_fit_together_is_refused(tmp_path, body, needs) -> None:
    device = Device(tmp_path)
    device.request(release("0.1.15", **{f"{updater.AGENT_PACKAGE}/main.py": body}), "0.1.15")
    system = FakeSystem(device)

    ok, message = updater.apply(device.paths, system)

    assert not ok and "release is not complete" in message and needs in message
    assert system.restart_attempts == 0


def test_ways_of_importing_that_are_fine_are_not_refused(tmp_path) -> None:
    package = updater.AGENT_PACKAGE
    extra = {
        f"{package}/main.py": b"import stream_agent.sub.deep as deep\nfrom .sub import deep as d, VALUE\n"
                              b"from .heartbeat import *\nfrom . import __version__, heartbeat\n"
                              b"try:\n    import fast\nexcept ImportError:\n    fast = None\n"
                              b"if fast:\n    APP = fast\nelse:\n    APP = deep\n",
        f"{package}/sub/__init__.py": b"VALUE: int = 1\n",
        f"{package}/sub/deep.py": b"from ..heartbeat import beat\nfrom . import VALUE\n",
    }
    device = Device(tmp_path)
    device.request(release("0.1.15", **extra), "0.1.15")
    system = FakeSystem(device)
    system.absent = {"fast"}

    ok, message = updater.apply(device.paths, system)

    assert ok, message


@pytest.mark.parametrize("which", ["release", "installed release"])
def test_library_the_device_does_not_have_stops_the_update(tmp_path, which) -> None:
    device = Device(tmp_path)
    main = f"{updater.AGENT_PACKAGE}/main.py"
    needy = b"import uvicorn.config\nAPP = uvicorn\n"
    if which == "release":
        device.request(release("0.1.15", **{main: needy}), "0.1.15")
    else:
        (device.paths.install_root / main).write_bytes(needy)
        (device.agent_dir / "main.py").write_bytes(needy)
        device.seal()
        device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)
    system.absent = {"uvicorn"}

    ok, message = updater.apply(device.paths, system)

    assert not ok and f"{which} needs uvicorn, which this device does not have" in message
    assert system.restart_attempts == 0


def test_libraries_are_looked_up_in_the_device_environment(tmp_path) -> None:
    class ThisPython(updater.System):
        @staticmethod
        def _run(command, timeout=60):
            return updater.subprocess.run([sys.executable, *command[1:]], capture_output=True, text=True,
                                          timeout=timeout)

    system = ThisPython(Device(tmp_path).paths)

    assert system.missing_modules(updater.outside_modules(ROOT)) == []
    assert system.missing_modules(["sys", "json", "no_such_library"]) == ["no_such_library"]


# --- damage is found by comparing, not by guessing (review of e46f0ef) --------


def cut_player() -> bytes:
    """The piece Codex used: it compiles, but main() is gone."""
    whole = (ROOT / updater.PLAYER_FILE).read_bytes()
    piece = whole[:whole.index(b"\ndef main(") + 1]
    compile(piece, "cut", "exec")
    return piece


def test_any_change_to_the_installed_player_is_seen(tmp_path) -> None:
    device = real_device(tmp_path)
    player_file = device.paths.install_root / updater.PLAYER_FILE
    whole = player_file.read_bytes()
    lines = whole.splitlines(True)
    for step in range(1, 41):
        player_file.write_bytes(b"".join(lines[:len(lines) * step // 41]))
        assert updater.release_problem(device.paths) == f"{updater.PLAYER_FILE} is damaged or was changed"
        at = len(whole) * step // 41
        player_file.write_bytes(whole[:at] + bytes([whole[at] ^ 1]) + whole[at + 1:])
        assert updater.release_problem(device.paths) == f"{updater.PLAYER_FILE} is damaged or was changed"
    player_file.write_bytes(whole)
    assert updater.release_problem(device.paths) is None


@pytest.mark.parametrize("which", ["installed", "new"])
def test_player_without_its_end_never_reaches_a_restart(tmp_path, which) -> None:
    device = real_device(tmp_path)
    files = real_release("0.1.15")
    if which == "new":
        files[updater.PLAYER_FILE] = cut_player()
    else:
        (device.paths.install_root / updater.PLAYER_FILE).write_bytes(cut_player())
    device.request(files, "0.1.15")
    system = FakeSystem(device)

    ok, message = updater.apply(device.paths, system)

    assert not ok and "stream_player.py" in message and "refused" in message
    assert system.restart_attempts == 0 and device.version() == "0.1.14"


@pytest.mark.parametrize("comeback", ["boot", "running"])
def test_old_player_damaged_during_the_update_is_not_reported_as_undone(tmp_path, monkeypatch, comeback) -> None:
    device = real_device(tmp_path)
    device.request(real_release("0.1.15"), "0.1.15")
    system = FakeSystem(device)

    def cut():
        raise Cut

    with monkeypatch.context() as patch:
        patch.setattr(system, "restart_services", cut)
        with pytest.raises(Cut):
            updater.apply(device.paths, system)
    (updater.old_name(device.paths.install_root / "device") / "player/stream_player.py").write_bytes(cut_player())

    with pytest.raises(updater.UpdateError, match="stream_player.py is damaged"):
        if comeback == "boot":
            updater.recover(device.paths)
        else:
            updater.recover_running(device.paths, system)

    assert device.paths.state_file.exists() and "could not be undone" in device.result()["message"]


@pytest.mark.parametrize("content", [
    None, b"", b"{", b"[]", b"{}", b'{"version": "0.1.14"}', b'{"version": "0.1.14", "files": []}',
    b'{"version": "0.1.14", "files": {}}', b'{"version": "0.1.9", "files": {"pyproject.toml": "x"}}',
])
def test_release_without_a_usable_list_of_its_files_is_not_updated(tmp_path, content) -> None:
    device = Device(tmp_path)
    listed = device.paths.install_root / updater.FILE_LIST
    listed.unlink()
    if content is not None:
        listed.write_bytes(content)
    device.request(release("0.1.15"), "0.1.15")
    system = FakeSystem(device)

    ok, message = updater.apply(device.paths, system)

    assert not ok and "installed release is not whole" in message and "list of its files" in message
    assert system.restart_attempts == 0


def test_every_update_brings_its_own_list_so_the_next_one_works(tmp_path) -> None:
    device = Device(tmp_path)
    for version in ("0.1.15", "0.1.16", "0.1.14"):
        # A list that came in the package is not taken at its word.
        device.request(release(version, **{updater.FILE_LIST: b'{"files": {}}'}), version)
        ok, message = updater.apply(device.paths, FakeSystem(device))
        assert ok, message
        assert updater.release_problem(device.paths) is None
        assert json.loads((device.paths.install_root / updater.FILE_LIST).read_text())["version"] == version


def run_seal(device, source, monkeypatch) -> int:
    monkeypatch.setenv("STREAM_HUB_INSTALL_ROOT", str(device.paths.install_root))
    return updater.main(["x", "seal", str(source)])


def test_install_by_hand_is_sealed_against_its_source(tmp_path, monkeypatch, capsys) -> None:
    device = real_device(tmp_path)
    listed = device.paths.install_root / updater.FILE_LIST
    listed.unlink()
    source = tmp_path / "source"
    for name, body in real_release("0.1.14").items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes(body)
    (source / "device/agent/stream_agent/__pycache__").mkdir()
    (source / "device/agent/stream_agent/__pycache__/main.pyc").write_bytes(b"x")

    assert run_seal(device, source, monkeypatch) == 0
    assert "0.1.14 is installed completely" in capsys.readouterr().out
    assert updater.release_problem(device.paths) is None
    # The same from the installed tree itself, as when the script is run again there.
    assert run_seal(device, device.paths.install_root, monkeypatch) == 0

    listed.unlink()
    (device.agent_dir / "api.py").write_bytes(b"old = 1\n")
    assert run_seal(device, source, monkeypatch) == 1
    assert "api.py of the agent package is damaged or was changed" in capsys.readouterr().out
    assert not listed.exists()

    (source / updater.PLAYER_FILE).write_bytes(cut_player())
    assert run_seal(device, source, monkeypatch) == 1
    assert "does not hold a complete release" in capsys.readouterr().out
