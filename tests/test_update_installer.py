"""What the device installer puts in place for remote updates."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "device" / "installer"
SETUP = (INSTALLER / "update" / "install_updater.sh").read_text(encoding="utf-8")


def test_agent_may_start_the_updater_and_nothing_else() -> None:
    rules = [line for line in SETUP.splitlines() if "NOPASSWD" in line]

    assert len(rules) == 1
    assert rules[0].strip().rstrip("\\").strip() == (
        "'stream-agent ALL=(root) NOPASSWD: /usr/bin/systemctl start --no-block stream-hub-update.service'"
    )
    assert 'visudo -cf "${candidate}"' in SETUP, "a broken rule must never be installed"


def test_agent_asks_for_exactly_the_command_it_is_allowed() -> None:
    from stream_agent.settings import Settings
    from stream_agent.system import SystemController

    calls = []

    class Recorder(SystemController):
        @staticmethod
        def _run(command, timeout=10):
            calls.append(command)

            class Done:
                returncode, stdout, stderr = 0, "", ""

            return Done()

    ok, _ = Recorder(Settings(data_dir=Path("data"), runtime_dir=Path("run"))).start_update()

    assert ok
    allowed = next(line for line in SETUP.splitlines() if "NOPASSWD" in line).split("NOPASSWD: ")[1].split("'")[0]
    assert " ".join(calls[0][2:]) == allowed.replace("/usr/bin/systemctl", "systemctl")
    assert calls[0][:2] == ["sudo", "-n"]


def test_package_inbox_is_writable_by_the_agent_but_the_work_area_is_not() -> None:
    assert 'install -d -o root -g "${SHARED_GROUP}" -m 2770 "${DATA_DIR}/update"' in SETUP
    assert 'install -d -o root -g root -m 0755 "${INSTALL_ROOT}/update"' in SETUP


def test_updater_is_installed_outside_the_tree_it_replaces() -> None:
    assert "/usr/local/sbin/stream-hub-update" in SETUP
    for unit in ("stream-hub-update.service", "stream-hub-update-recover.service"):
        assert f"/etc/systemd/system/{unit}" in SETUP
        assert "ExecStart=/usr/bin/python3 /usr/local/sbin/stream-hub-update" in (INSTALLER / "systemd" / unit).read_text()


def test_interrupted_update_is_undone_before_the_services_start() -> None:
    unit = (INSTALLER / "systemd" / "stream-hub-update-recover.service").read_text()

    assert "Before=stream-agent.service stream-player.service" in unit
    assert "ConditionPathExists=/opt/stream-hub-device/update/state.json" in unit
    assert "WantedBy=multi-user.target" in unit
    assert "systemctl enable stream-hub-update-recover.service" in SETUP


def test_update_service_runs_only_on_request_and_has_time_to_roll_back() -> None:
    unit = (INSTALLER / "systemd" / "stream-hub-update.service").read_text()

    assert "ConditionPathExists=/etc/stream-hub/update/request.json" in unit
    assert "[Install]" not in unit, "never started at boot"
    assert "ExecStopPost=/usr/bin/python3 /usr/local/sbin/stream-hub-update recover --restart" in unit
    timeout = int(next(line for line in unit.splitlines() if line.startswith("TimeoutStartSec=")).split("=")[1])
    import importlib.util

    spec = importlib.util.spec_from_file_location("upd_for_timeout", INSTALLER / "update" / "stream_hub_update.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    restart = 90  # the longest one `systemctl restart` of both services may take
    cleanup = module.RECOVER_VERIFY_SECONDS + module.RESTART_ATTEMPTS * (restart + module.RECOVER_VERIFY_SECONDS)
    assert timeout >= (cleanup + module.OBSERVE_SECONDS + restart + module.VERIFY_TIMEOUT_SECONDS
                       + restart + module.ROLLBACK_VERIFY_SECONDS + 150)
    stop = int(next(line for line in unit.splitlines() if line.startswith("TimeoutStopSec=")).split("=")[1])
    assert stop >= cleanup + 30, "the cleanup after a killed update must not be killed itself"
    from stream_agent.update import STALE_REQUEST_SECONDS

    assert timeout + stop < STALE_REQUEST_SECONDS < 1_800, "the agent must not give up on a working updater"


def test_full_install_sets_up_remote_update() -> None:
    install = (INSTALLER / "install.sh").read_text(encoding="utf-8")

    assert 'bash "${SOURCE_ROOT}/device/installer/update/install_updater.sh"' in install


def test_installer_scripts_keep_unix_line_endings() -> None:
    for path in (INSTALLER / "update" / "install_updater.sh", INSTALLER / "update" / "stream_hub_update.py",
                 INSTALLER / "install.sh"):
        assert b"\r\n" not in path.read_bytes(), path.name


@pytest.mark.skipif(os.name == "nt", reason="runs the installer's own shell code")
def test_full_install_forgets_an_interrupted_update_and_nothing_else(tmp_path) -> None:
    """Otherwise the next boot would put the old release back over the new one."""
    text = (INSTALLER / "install.sh").read_text(encoding="utf-8")
    start = text.index("forget_interrupted_update() {")
    function = text[start:text.index("\n}\n", start) + 3]
    packages = "venv/lib/python3.10/site-packages"
    keep = ["device/VERSION", "pyproject.toml", f"{packages}/stream_agent/__init__.py", "update/previous/0-device/x"]
    drop = [
        "update/state.json", "update/previous.new/0-device/x", "device.update-old/x", "pyproject.toml.update-old",
        f"{packages}/stream_agent.update-old/x", f"{packages}/stream_agent.update-new/x",
    ]
    for name in keep + drop:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")

    subprocess.run(["bash", "-euc", f"INSTALL_ROOT={tmp_path}\n{function}\nforget_interrupted_update"], check=True)

    assert all((tmp_path / name).exists() for name in keep)
    assert not any((tmp_path / name).exists() for name in drop)
    assert not list(tmp_path.rglob("*.update-*"))


def test_full_install_forgets_the_record_only_once_the_new_release_is_in_place() -> None:
    text = (INSTALLER / "install.sh").read_text(encoding="utf-8")

    assert text.index("\nforget_interrupted_update\n") > text.index("--force-reinstall")
    assert "A remote update is running" in text


def test_installer_lists_the_installed_files_and_stops_if_they_do_not_match() -> None:
    sealed = SETUP.index('/usr/bin/python3 /usr/local/sbin/stream-hub-update seal "${SOURCE_ROOT}"')

    assert sealed > SETUP.index('"${INSTALL_ROOT}/update"'), "the lock lives in the work area"
    assert SETUP[sealed:].splitlines()[1].strip().startswith("|| fail")
    full = (INSTALLER / "install.sh").read_text(encoding="utf-8")
    assert full.index("--force-reinstall") < full.index("install_updater.sh"), "files first, then their list"
