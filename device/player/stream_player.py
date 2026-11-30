#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.error import URLError
from urllib.request import Request, urlopen

from stream_agent.models import AudioSettings, PlaylistConfig, StreamItem
from stream_agent.health import check_playlist, deterministic_initial_delay


CONFIG_FILE = Path(
    os.environ.get("STREAM_HUB_PLAYLIST", "/etc/stream-hub/playlist.json")
)
RUNTIME_DIR = Path(os.environ.get("STREAM_HUB_RUNTIME_DIR", "/run/stream-hub"))
STATE_FILE = RUNTIME_DIR / "player-state.json"
MPV_SOCKET = RUNTIME_DIR / "mpv.sock"
SOURCE_CHECK_TIMEOUT = max(
    0.5,
    float(os.environ.get("STREAM_HUB_SOURCE_CHECK_TIMEOUT", "2")),
)
FFPROBE_STREAM_SCHEMES = (
    "rtmp://",
    "rtmps://",
    "rtsp://",
    "rtsps://",
    "udp://",
    "rtp://",
)
MULTICAST_STREAM_SCHEMES = ("udp://", "rtp://")
FFPROBE_SOURCE_CHECK_TIMEOUT = max(
    SOURCE_CHECK_TIMEOUT,
    float(
        os.environ.get(
            "STREAM_HUB_FFPROBE_SOURCE_CHECK_TIMEOUT",
            os.environ.get("STREAM_HUB_RTMP_SOURCE_CHECK_TIMEOUT", "8"),
        )
    ),
)
PLAYBACK_POLL_SECONDS = max(
    0.25,
    float(os.environ.get("STREAM_HUB_PLAYBACK_POLL_SECONDS", "1")),
)
PLAYBACK_STALL_SECONDS = max(
    3.0,
    float(os.environ.get("STREAM_HUB_PLAYBACK_STALL_SECONDS", "6")),
)
PLAYBACK_PROGRESS_EPSILON = 0.02
STOP_REQUESTED = threading.Event()
DEFAULT_BUFFER_SECONDS = max(
    0.25,
    float(os.environ.get("STREAM_HUB_DEFAULT_BUFFER_SECONDS", "2")),
)
MULTICAST_BUFFER_SECONDS = max(
    0.1,
    float(os.environ.get("STREAM_HUB_MULTICAST_BUFFER_SECONDS", "0.5")),
)


def mpv_seconds(value: float) -> str:
    return f"{value:g}"


def mpv_audio_options(audio: AudioSettings | None = None) -> list[str]:
    audio = audio or AudioSettings()
    if not audio.enabled:
        return ["--no-audio"]
    if audio.output == "auto":
        device = "alsa"
    else:
        cards = Path("/proc/asound/cards").read_text(encoding="utf-8")
        card_id = None
        for line in cards.splitlines():
            if "[" not in line or "]" not in line:
                continue
            if (audio.output == "usb" and "USB" in line) or (
                audio.output == "hdmi" and "HDMI" in line
            ):
                card_id = line.split("[", 1)[1].split("]", 1)[0].strip()
                break
        if not card_id:
            raise RuntimeError(f"requested audio output unavailable: {audio.output}")
        device = f"alsa/plughw:CARD={card_id},DEV=0"
    return ["--audio=auto", "--ao=alsa", f"--audio-device={device}",
            f"--volume={audio.volume}", "--volume-max=100"]


MPV_COMMAND = [
    "mpv",
    "--vo=sdl",
    "--fullscreen",
    "--fs",
    "--autofit-larger=1920x1080",
    "--keepaspect=yes",
    "--geometry=0:0",
    "--no-config",
    *mpv_audio_options(),
    "--stop-screensaver",
    "--cache=yes",
    f"--cache-secs={mpv_seconds(DEFAULT_BUFFER_SECONDS)}",
    f"--demuxer-readahead-secs={mpv_seconds(DEFAULT_BUFFER_SECONDS)}",
    "--network-timeout=5",
    "--hls-bitrate=max",
    "--demuxer-lavf-o=fflags=+genpts+igndts",
    "--video-sync=display-desync",
    "--no-terminal",
    "--input-terminal=no",
    "--idle=yes",
    "--keep-open=yes",
    "--force-window=yes",
    f"--input-ipc-server={MPV_SOCKET}",
]

logging.basicConfig(
    level=os.environ.get("STREAM_HUB_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
LOGGER = logging.getLogger("stream-player")


def atomic_state(payload: dict[str, Any]) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".player-state.", dir=RUNTIME_DIR)
    temporary = Path(name)
    try:
        os.fchmod(fd, 0o640)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, STATE_FILE)
    finally:
        temporary.unlink(missing_ok=True)


def write_state(
    status: str,
    stream: StreamItem | None = None,
    *,
    message: str | None = None,
    load_ms: int = 0,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "status": status,
        "stream_id": stream.id if stream else None,
        "url": stream.url if stream else None,
        "started_at": now if stream and status == "playing" else None,
        "updated_at": now,
    }
    if message is not None:
        payload["transition"] = {
            "success": status == "playing",
            "message": message,
            "load_ms": load_ms,
        }
    atomic_state(payload)


def parse_playlist(raw: str) -> PlaylistConfig:
    return PlaylistConfig.model_validate_json(raw)


def load_playlist() -> PlaylistConfig:
    return parse_playlist(CONFIG_FILE.read_text(encoding="utf-8"))


def source_is_reachable(url: str, timeout: float = SOURCE_CHECK_TIMEOUT) -> bool:
    lowered_url = url.lower()
    if lowered_url.startswith(FFPROBE_STREAM_SCHEMES):
        probe_timeout = max(timeout, FFPROBE_SOURCE_CHECK_TIMEOUT)
        input_options: list[str] = []
        if lowered_url.startswith(("rtsp://", "rtsps://")):
            input_options = ["-rtsp_transport", "tcp"]
        elif lowered_url.startswith(MULTICAST_STREAM_SCHEMES):
            input_options = [
                "-analyzeduration",
                "1000000",
                "-probesize",
                "1048576",
            ]
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    *input_options,
                    "-rw_timeout",
                    str(int(probe_timeout * 1_000_000)),
                    "-show_entries",
                    "stream=codec_type",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    url,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=probe_timeout + 1,
                check=False,
                text=True,
            )
            return result.returncode == 0 and bool(result.stdout.strip())
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired, ValueError):
            return False

    try:
        request = Request(url, headers={"User-Agent": "stream-hub-player/0.1"})
        with urlopen(request, timeout=timeout) as response:
            response.read(1)
        return True
    except (OSError, URLError, ValueError):
        return False


class PersistentMpv:
    def __init__(self) -> None:
        self.process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        MPV_SOCKET.unlink(missing_ok=True)
        audio = load_playlist().audio
        command = [item for item in MPV_COMMAND if item != "--no-audio"]
        command.extend(mpv_audio_options(audio))
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 8
        while not STOP_REQUESTED.is_set() and time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"mpv exited during startup: {self.process.returncode}")
            if MPV_SOCKET.is_socket():
                LOGGER.info("persistent mpv started pid=%s", self.process.pid)
                return
            STOP_REQUESTED.wait(0.1)
        raise RuntimeError("mpv IPC socket was not created")

    def stop(self) -> None:
        process = self.process
        self.process = None
        if process is None or process.poll() is not None:
            MPV_SOCKET.unlink(missing_ok=True)
            return
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
        MPV_SOCKET.unlink(missing_ok=True)

    def restart(self) -> None:
        self.stop()
        if not STOP_REQUESTED.is_set():
            self.start()

    def send(self, command: list[Any], timeout: float = 3) -> None:
        process = self.process
        if process is None or process.poll() is not None:
            raise RuntimeError("mpv is not running")
        payload = json.dumps(
            {"command": command},
            separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(str(MPV_SOCKET))
            client.sendall(payload)

    def get_property(self, name: str, timeout: float = 3) -> Any:
        process = self.process
        if process is None or process.poll() is not None:
            raise RuntimeError("mpv is not running")
        payload = json.dumps(
            {"command": ["get_property", name]},
            separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(str(MPV_SOCKET))
            client.sendall(payload)
            buffered = b""
            while b"\n" not in buffered:
                chunk = client.recv(4096)
                if not chunk:
                    raise RuntimeError("mpv IPC closed without a response")
                buffered += chunk
        line = buffered.split(b"\n", 1)[0]
        response = json.loads(line.decode("utf-8"))
        if response.get("error") != "success":
            raise RuntimeError(f"mpv property failed: {response.get('error')}")
        return response.get("data")

    def load(self, stream: StreamItem) -> int:
        started = time.monotonic()
        buffer_seconds = (
            MULTICAST_BUFFER_SECONDS
            if stream.url.lower().startswith(MULTICAST_STREAM_SCHEMES)
            else DEFAULT_BUFFER_SECONDS
        )
        self.send(["set_property", "cache-secs", buffer_seconds])
        self.send(["set_property", "demuxer-readahead-secs", buffer_seconds])
        self.send(["loadfile", stream.url, "replace"])
        STOP_REQUESTED.wait(0.3)
        return int((time.monotonic() - started) * 1000)

    def idle(self) -> bool:
        return bool(self.get_property("idle-active"))


class PriorityMonitor:
    """Probe only the nominated source, off the playback thread.

    Two positive samples enter priority mode; three negative samples leave it.
    Source identity includes the URL so stale results cannot enable a new target.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._target: StreamItem | None = None
        self._active = False
        self._successes = 0
        self._failures = 0
        self._retry_at = 0.0
        self._thread = threading.Thread(target=self._run, daemon=True, name="priority-health")

    @staticmethod
    def key(stream: StreamItem | None) -> tuple[str, str] | None:
        return (stream.id, stream.url) if stream else None

    def configure(self, streams: list[StreamItem]) -> None:
        target = next((s for s in streams if s.enabled and s.priority), None)
        with self._lock:
            if self.key(target) != self.key(self._target):
                self._active = False
                self._successes = self._failures = 0
                self._retry_at = 0.0
            self._target = target

    def observe(self, stream: StreamItem, healthy: bool) -> None:
        with self._lock:
            if self.key(stream) != self.key(self._target):
                return
            if time.monotonic() < self._retry_at:
                return
            if healthy:
                self._successes += 1
                self._failures = 0
                if self._successes >= 2:
                    self._active = True
            else:
                self._failures += 1
                self._successes = 0
                if self._failures >= 3:
                    self._active = False

    def current(self) -> StreamItem | None:
        with self._lock:
            return self._target if self._active else None

    def defer(self) -> None:
        # A source that probes well but cannot play must not starve normal rotation.
        with self._lock:
            self._active = False
            self._successes = self._failures = 0
            self._retry_at = time.monotonic() + 15.0

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1)

    def _run(self) -> None:
        try:
            phase_key = Path("/etc/machine-id").read_text(encoding="ascii").strip()
        except OSError:
            phase_key = ""
        self._stop.wait(deterministic_initial_delay(phase_key or socket.gethostname(), 5.0))
        while not self._stop.is_set():
            with self._lock:
                target = self._target
            if target is not None:
                async def probe() -> bool:
                    result = await asyncio.wait_for(
                        check_playlist(PlaylistConfig(streams=[target])), timeout=12.0
                    )
                    return bool(result and result[0].ok)
                try:
                    healthy = asyncio.run(probe())
                except Exception:
                    healthy = False
                self.observe(target, healthy)
            self._stop.wait(5.0)


def wait_for_stream_duration(
    player: PersistentMpv, seconds: int, interrupt: Callable[[], bool] | None = None
) -> str:
    started_at = time.monotonic()
    deadline = started_at + seconds if seconds > 0 else None
    last_progress_at = started_at
    last_position: float | None = None

    while not STOP_REQUESTED.is_set():
        if interrupt is not None and interrupt():
            return "priority-change"
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            return "duration"

        try:
            if player.idle():
                return "idle"
        except Exception as exc:
            LOGGER.warning("mpv playback check failed error=%s", type(exc).__name__)
            return "unavailable"

        position_error: Exception | None = None
        try:
            raw_position = player.get_property("time-pos")
            position = (
                float(raw_position)
                if isinstance(raw_position, (int, float))
                else None
            )
        except Exception as exc:
            position = None
            position_error = exc

        now = time.monotonic()
        if position is not None:
            progressed = (
                last_position is None
                or position > last_position + PLAYBACK_PROGRESS_EPSILON
                or position < last_position - 1.0
            )
            if progressed:
                last_position = position
                last_progress_at = now

        stalled_for = now - last_progress_at
        if stalled_for >= PLAYBACK_STALL_SECONDS:
            if position_error is not None:
                LOGGER.warning(
                    "mpv playback position unavailable error=%s stalled_seconds=%.1f",
                    type(position_error).__name__,
                    stalled_for,
                )
                return "unavailable"
            LOGGER.warning(
                "mpv playback stalled position=%s stalled_seconds=%.1f",
                position,
                stalled_for,
            )
            return "stalled"

        wait_seconds = PLAYBACK_POLL_SECONDS
        if deadline is not None:
            wait_seconds = min(wait_seconds, max(0.0, deadline - now))
        STOP_REQUESTED.wait(wait_seconds)

    return "stopped"


def should_restart_after_failure(
    player: PersistentMpv, result: str, *, priority_playback: bool
) -> bool:
    if result not in {"stalled", "unavailable"}:
        return False
    if not priority_playback:
        return True
    try:
        # A source ending is not an MPV failure. Preserve the window/last frame
        # and let the next loadfile replace it with the normal playlist item.
        player.get_property("idle-active")
    except Exception:
        return True
    return False


def request_stop(_signum: int, _frame: object) -> None:
    STOP_REQUESTED.set()


def main() -> int:
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    write_state("starting")

    player = PersistentMpv()
    try:
        player.start()
    except FileNotFoundError:
        LOGGER.critical("mpv executable not found")
        write_state("player-missing")
        return 2
    except Exception as exc:
        LOGGER.critical("persistent mpv startup failed error=%s", type(exc).__name__)
        write_state("player-missing")
        return 2

    playlist_index = 0
    priority = PriorityMonitor()
    priority.start()
    idle_stopped = False
    try:
        while not STOP_REQUESTED.is_set():
            try:
                playlist = load_playlist()
                priority.configure(playlist.streams)
                enabled = [stream for stream in playlist.streams if stream.enabled and not stream.priority]
            except Exception as exc:
                LOGGER.error("playlist load failed: %s", type(exc).__name__)
                write_state("config-error")
                STOP_REQUESTED.wait(3)
                continue

            override = priority.current()
            if not enabled and override is None:
                if not idle_stopped:
                    player.send(["stop"])
                    idle_stopped = True
                write_state("idle")
                STOP_REQUESTED.wait(1)
                continue

            if enabled and playlist_index >= len(enabled):
                playlist_index = 0
            stream = override or enabled[playlist_index]
            idle_stopped = False

            if override is None and not source_is_reachable(stream.url):
                LOGGER.warning("stream skipped offline stream=%s", stream.id)
                playlist_index = (playlist_index + 1) % len(enabled)
                STOP_REQUESTED.wait(1)
                continue

            try:
                load_ms = player.load(stream)
            except Exception as exc:
                LOGGER.error(
                    "mpv load failed stream=%s error=%s",
                    stream.id,
                    type(exc).__name__,
                )
                if override is not None:
                    priority.defer()
                elif enabled:
                    playlist_index = (playlist_index + 1) % len(enabled)
                STOP_REQUESTED.wait(1)
                continue

            write_state(
                "playing",
                stream,
                message="priority takeover" if override else "persistent mpv loadfile",
                load_ms=load_ms,
            )
            LOGGER.info(
                "playing stream=%s seconds=%s load_ms=%s",
                stream.id,
                stream.seconds,
                load_ms,
            )
            def priority_changed() -> bool:
                active = priority.current()
                return (priority.key(active) != priority.key(stream)) if override else active is not None

            playback_result = wait_for_stream_duration(
                player, 0 if override else stream.seconds, priority_changed
            )
            if override is None and playback_result != "priority-change" and enabled:
                playlist_index = (playlist_index + 1) % len(enabled)
            if override is not None and playback_result in {"idle", "stalled", "unavailable"}:
                priority.defer()
            restart_needed = should_restart_after_failure(
                player, playback_result, priority_playback=override is not None
            )
            if override is not None and playback_result in {"idle", "stalled", "unavailable"} and not restart_needed:
                LOGGER.info(
                    "priority source ended; resuming normal playlist in existing mpv stream=%s reason=%s",
                    stream.id,
                    playback_result,
                )
            if restart_needed:
                write_state(
                    "reconnecting",
                    stream,
                    message=f"playback {playback_result}",
                )
                LOGGER.warning(
                    "restarting mpv after playback failure stream=%s reason=%s",
                    stream.id,
                    playback_result,
                )
                try:
                    player.restart()
                except Exception as exc:
                    LOGGER.error("mpv restart failed error=%s", type(exc).__name__)
                    return 3
    finally:
        priority.close()
        player.stop()
        write_state("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
