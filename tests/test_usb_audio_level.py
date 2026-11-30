import importlib.util
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'device/installer/audio/usb_audio_level.py'
spec = importlib.util.spec_from_file_location('usb_audio_level', SCRIPT)
audio = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audio)


def test_only_usb_playback_controls_are_changed(tmp_path, monkeypatch):
    (tmp_path / 'card0').mkdir()  # HDMI must remain untouched.
    usb = tmp_path / 'card1'
    usb.mkdir()
    (usb / 'usbid').write_text('1b3f:2008')
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "Simple mixer control 'Speaker',0\nSimple mixer control 'Mic',0")

    monkeypatch.setattr(audio.subprocess, 'run', run)
    assert audio.apply_levels(proc_root=tmp_path) == 0
    assert calls == [['amixer', '-c', '1', 'scontrols'],
                     ['amixer', '-c', '1', 'sset', 'Speaker', '100%', 'unmute'],
                     ['alsactl', 'store', '1']]


def test_no_usb_is_safe(tmp_path):
    assert audio.apply_levels(proc_root=tmp_path) == 0


def test_card_index_is_validated():
    with pytest.raises(ValueError):
        audio.apply_levels('1; reboot')


def test_hardware_failure_is_reported(tmp_path, monkeypatch):
    (tmp_path / 'card1').mkdir()
    (tmp_path / 'card1/usbid').write_text('usb')
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, args[0])
    monkeypatch.setattr(audio.subprocess, 'run', fail)
    assert audio.apply_levels('1', tmp_path) == 1
