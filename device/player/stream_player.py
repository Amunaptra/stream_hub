#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import itertools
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
from stream_agent.health import deterministic_initial_delay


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
PLAYBACK_END_CONFIRM_SECONDS = 0.25
PROGRESS_REPORT_SECONDS = 5.0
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


# What the last state said, and how far playback has moved since. The state
# file otherwise changes only on a transition, so a player that stopped moving
# would keep saying "playing" for ever.
_LAST_STATE: dict[str, Any] = {}
_PROGRESS: dict[str, Any] = {"count": 0, "moved": False, "reported": 0.0}


def progress_snapshot(position: float | None = None, stalled_for: float = 0.0) -> dict[str, Any]:
    return {
        "count": _PROGRESS["count"],
        "at": datetime.now(timezone.utc).isoformat(),
        "position": position,
        "stalled_seconds": round(max(0.0, stalled_for), 1),
    }


def report_progress(position: float | None, stalled_for: float, moved: bool) -> None:
    """Refresh the state file while a source plays. Never disturbs playback.

    `moved` is true only when the position changed against an earlier reading
    of the same source. The counter rises once per report in which that was
    seen, so a first reading or a change of source never counts as movement.
    """
    _PROGRESS["moved"] = _PROGRESS["moved"] or moved
    now = time.monotonic()
    if now - _PROGRESS["reported"] < PROGRESS_REPORT_SECONDS or not _LAST_STATE:
        return
    _PROGRESS["reported"] = now
    if _PROGRESS["moved"]:
        _PROGRESS["count"] += 1
        _PROGRESS["moved"] = False
    try:
        atomic_state({**_LAST_STATE, "progress": progress_snapshot(position, stalled_for)})
    except Exception as exc:
        LOGGER.debug("progress report skipped error=%s", type(exc).__name__)


def write_state(
    status: str,
    stream: StreamItem | None = None,
    *,
    message: str | None = None,
    load_ms: int = 0,
    source_role: str = "main",
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "status": status,
        "stream_id": stream.id if stream else None,
        "url": stream.url if stream else None,
        "source_role": source_role if stream else None,
        "started_at": now if stream and status == "playing" else None,
        "updated_at": now,
    }
    if message is not None:
        payload["transition"] = {
            "success": status == "playing",
            "message": message,
            "load_ms": load_ms,
        }
    _LAST_STATE.clear()
    _LAST_STATE.update(payload)
    # Movement seen under the previous state says nothing about this one.
    _PROGRESS["moved"] = False
    atomic_state({**payload, "progress": progress_snapshot()})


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
        self._request_ids = itertools.count(1)
        # Address handed to the last successful loadfile, None when unknown.
        self.current_url: str | None = None
        # Watchdog memory of that playback: (last position, seconds it has been
        # observed without moving). It outlives a slot so that a reused slot
        # cannot reset the stall timer.
        self.progress: tuple[float | None, float] | None = None
        # Audio settings that could not be honoured at startup, None otherwise.
        self.pending_audio: AudioSettings | None = None

    def start(self) -> None:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        MPV_SOCKET.unlink(missing_ok=True)
        self.current_url = None
        self.progress = None
        audio = load_playlist().audio
        command = [item for item in MPV_COMMAND if item != "--no-audio"]
        try:
            audio_options = mpv_audio_options(audio)
            self.pending_audio = None
        except (OSError, RuntimeError):
            # A missing sound card must not take the picture down with it.
            # Never substitute another card: the screen stays silent instead.
            LOGGER.warning(
                "audio output unavailable output=%s; starting without audio",
                audio.output,
            )
            audio_options = ["--no-audio"]
            self.pending_audio = audio
        command.extend(audio_options)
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
        self.current_url = None
        self.progress = None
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

    def audio_ready(self) -> bool:
        """True once the sound card that was missing at startup has appeared."""
        if self.pending_audio is None:
            return False
        try:
            mpv_audio_options(self.pending_audio)
        except (OSError, RuntimeError):
            return False
        return True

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
        request_id = next(self._request_ids)
        payload = json.dumps(
            {"command": ["get_property", name], "request_id": request_id},
            separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(str(MPV_SOCKET))
            client.sendall(payload)
            buffered = b""
            deadline = time.monotonic() + timeout
            while True:
                while b"\n" in buffered:
                    line, buffered = buffered.split(b"\n", 1)
                    response = json.loads(line.decode("utf-8"))
                    # MPV can emit asynchronous events before the actual reply.
                    # An event is not a failed property query or a dead stream.
                    if not isinstance(response, dict) or response.get("request_id") != request_id:
                        continue
                    if response.get("error") != "success":
                        raise RuntimeError(f"mpv property failed: {response.get('error')}")
                    return response.get("data")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("mpv property response timed out")
                client.settimeout(remaining)
                chunk = client.recv(4096)
                if not chunk:
                    raise RuntimeError("mpv IPC closed without a response")
                buffered += chunk
                if len(buffered) > 1_048_576:
                    raise RuntimeError("mpv IPC response exceeds limit")

    def load(self, stream: StreamItem) -> int:
        started = time.monotonic()
        buffer_seconds = (
            MULTICAST_BUFFER_SECONDS
            if stream.url.lower().startswith(MULTICAST_STREAM_SCHEMES)
            else DEFAULT_BUFFER_SECONDS
        )
        self.current_url = None
        self.progress = None
        self.send(["set_property", "cache-secs", buffer_seconds])
        self.send(["set_property", "demuxer-readahead-secs", buffer_seconds])
        self.send(["loadfile", stream.url, "replace"])
        # --keep-open pauses mpv when a source ends, and the pause outlives
        # loadfile: without this the next stream sits on its first frame until
        # the stall watchdog restarts mpv.
        self.send(["set_property", "pause", False])
        self.current_url = stream.url
        STOP_REQUESTED.wait(0.3)
        return int((time.monotonic() - started) * 1000)

    def unload(self) -> None:
        self.current_url = None
        self.progress = None
        self.send(["stop"])

    def idle(self) -> bool:
        return bool(self.get_property("idle-active"))

    def is_playing(self, url: str) -> bool:
        """True while mpv still shows this exact address and has not ended it."""
        if self.current_url != url:
            return False
        try:
            return not self.idle() and not bool(self.get_property("eof-reached"))
        except Exception:
            return False


async def probe_media_frames(stream: StreamItem) -> bool:
    """Require decoded media, not just an RTMP/HLS stream header, for takeover."""
    options: list[str] = []
    if stream.url.lower().startswith(("rtsp://", "rtsps://")):
        options = ["-rtsp_transport", "tcp"]
    elif stream.url.lower().startswith(MULTICAST_STREAM_SCHEMES):
        options = ["-analyzeduration", "1000000", "-probesize", "1048576"]
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", *options, "-rw_timeout", "8000000",
            "-read_intervals", "%+0.5", "-show_entries", "frame=media_type",
            "-of", "csv=p=0", stream.url,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=9.0)
        return process.returncode == 0 and any(
            line.split(b",", 1)[0].strip() in {b"video", b"audio"}
            for line in stdout.splitlines()
        )
    except (OSError, asyncio.TimeoutError):
        return False
    finally:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


async def check_logical_source(stream: StreamItem) -> bool:
    if await probe_media_frames(stream):
        return True
    if stream.fallback_enabled and stream.fallback_url:
        backup = stream.model_copy(update={"url": stream.fallback_url, "fallback_enabled": False, "fallback_url": None})
        return await probe_media_frames(backup)
    return False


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
    def key(stream: StreamItem | None) -> tuple[Any, ...] | None:
        return (stream.id, stream.url, stream.fallback_enabled, stream.fallback_url) if stream else None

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
                try:
                    healthy = asyncio.run(check_logical_source(target))
                except Exception:
                    healthy = False
                self.observe(target, healthy)
            self._stop.wait(5.0)


def wait_for_stream_duration(
    player: PersistentMpv, seconds: int, interrupt: Callable[[], bool] | None = None
) -> str:
    started_at = time.monotonic()
    deadline = started_at + seconds if seconds > 0 else None
    # A slot that continues the same playback inherits its watchdog history.
    # Starting fresh every slot would let a frozen stream survive forever when
    # the slot is shorter than the stall threshold. Only time spent watching
    # counts: the gap between two slots is not held against the stream.
    last_position, stalled_before = getattr(player, "progress", None) or (None, 0.0)
    last_progress_at = started_at - stalled_before
    idle_samples = 0
    ended_samples = 0
    moved = False

    while not STOP_REQUESTED.is_set():
        if interrupt is not None and interrupt():
            return "priority-change"
        now = time.monotonic()
        player.progress = (last_position, now - last_progress_at)
        report_progress(last_position, now - last_progress_at, moved)
        moved = False
        if deadline is not None and now >= deadline:
            return "duration"

        try:
            if player.idle():
                idle_samples += 1
                if idle_samples >= 2 and (last_position is not None or now - started_at >= 3.0):
                    return "idle"
                wait_seconds = PLAYBACK_POLL_SECONDS
                if deadline is not None:
                    wait_seconds = min(wait_seconds, max(0.0, deadline - now))
                STOP_REQUESTED.wait(wait_seconds)
                continue
            idle_samples = 0
        except Exception as exc:
            idle_samples = 0
            # One transient IPC/property error must not abandon the current slot.
            if time.monotonic() - last_progress_at >= PLAYBACK_STALL_SECONDS:
                LOGGER.warning("mpv playback check persistently unavailable error=%s", type(exc).__name__)
                return "unavailable"
            wait_seconds = PLAYBACK_POLL_SECONDS
            if deadline is not None:
                wait_seconds = min(wait_seconds, max(0.0, deadline - time.monotonic()))
            STOP_REQUESTED.wait(wait_seconds)
            continue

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
            moved = last_position is not None and (
                position > last_position + PLAYBACK_PROGRESS_EPSILON
                or position < last_position - 1.0
            )
            if moved or last_position is None:
                last_position = position
                last_progress_at = now

        # --keep-open holds the last frame of a finished source, so mpv never
        # goes idle. Ask for the end directly: waiting for the stall watchdog
        # leaves that frame on screen for the whole stall threshold.
        try:
            ended = player.get_property("eof-reached") is True
        except Exception:
            ended = False
        ended_samples = ended_samples + 1 if ended else 0
        if ended_samples >= 2:
            LOGGER.info("mpv reached the end of the source position=%s", position)
            return "idle"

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
        if ended_samples:
            # Confirm the end quickly; one sample alone is not trusted.
            wait_seconds = min(wait_seconds, PLAYBACK_END_CONFIRM_SECONDS)
        if deadline is not None:
            wait_seconds = min(wait_seconds, max(0.0, deadline - now))
        STOP_REQUESTED.wait(wait_seconds)

    return "stopped"


def play_current_stream(
    player: PersistentMpv,
    stream: StreamItem,
    seconds: int,
    interrupt: Callable[[], bool],
) -> str:
    """Keep one logical playlist slot across main/fallback/failback transitions."""
    role = "main"
    failed: set[str] = set()
    recovery: PriorityMonitor | None = None
    deadline: float | None = None
    main_recovered = False
    try:
        while not STOP_REQUESTED.is_set():
            if interrupt():
                return "priority-change"
            if deadline is not None and time.monotonic() >= deadline:
                return "duration"
            url = stream.url if role == "main" else stream.fallback_url
            if not url:
                return "idle"
            actual = stream.model_copy(update={"url": url, "fallback_enabled": False, "fallback_url": None})
            # A slot that follows itself (one-stream list, repeated address) keeps
            # the running playback: no second probe connection and no reload.
            reused = player.is_playing(url)
            if stream.fallback_enabled and not main_recovered and not reused and not source_is_reachable(url):
                failed.add(role)
                if role == "main" and "fallback" not in failed:
                    role = "fallback"
                    continue
                return "idle"
            main_recovered = False
            if STOP_REQUESTED.is_set():
                return "stopped"
            if interrupt():
                return "priority-change"
            if deadline is not None and time.monotonic() >= deadline:
                return "duration"
            try:
                load_ms = 0 if reused else player.load(actual)
            except Exception:
                if role == "main" and stream.fallback_enabled and "fallback" not in failed:
                    if should_restart_after_failure(player, "unavailable", priority_playback=True):
                        player.restart()
                    failed.add(role)
                    role = "fallback"
                    continue
                if stream.fallback_enabled:
                    return "unavailable"
                raise
            if deadline is None and seconds > 0:
                deadline = time.monotonic() + seconds
            if role == "fallback":
                if recovery is None:
                    recovery = PriorityMonitor()
                    recovery.start()
                # Recovery probes must test ONLY the main address, never its fallback.
                recovery.configure([stream.model_copy(update={"priority": True, "fallback_enabled": False, "fallback_url": None})])
                recovery.defer()
            write_state("playing", actual, source_role=role, load_ms=load_ms,
                        message="continuing without reload" if reused else "fallback playback" if role == "fallback" else "priority takeover" if stream.priority else "persistent mpv loadfile")
            if reused:
                LOGGER.info("continuing stream=%s source=%s seconds=%s without reload", stream.id, role, seconds)
            else:
                LOGGER.info("playing stream=%s source=%s seconds=%s load_ms=%s", stream.id, role, seconds, load_ms)

            def source_changed() -> bool:
                return interrupt() or bool(role == "fallback" and recovery and recovery.current())

            remaining = max(0.0, deadline - time.monotonic()) if deadline is not None else 0
            if deadline is not None and remaining <= 0:
                return "duration"
            # Preserve the old call shape and exact seconds for non-fallback streams.
            duration = remaining if stream.fallback_enabled else seconds
            result = wait_for_stream_duration(player, duration, source_changed)
            if result == "priority-change" and not interrupt() and role == "fallback" and recovery and recovery.current():
                role = "main"
                main_recovered = True
                failed.clear()
                recovery.configure([])
                LOGGER.info("main source recovered stream=%s", stream.id)
                continue
            if result in {"idle", "stalled", "unavailable"} and role == "main" and stream.fallback_enabled and "fallback" not in failed:
                failed.add(role)
                # Recover a genuinely dead MPV before trying the backup; a stopped
                # source with a responsive MPV does not require a process restart.
                if should_restart_after_failure(player, result, priority_playback=True):
                    player.restart()
                role = "fallback"
                continue
            return result
        return "stopped"
    finally:
        if recovery is not None:
            recovery.close()


def should_restart_after_failure(
    player: PersistentMpv, result: str, *, priority_playback: bool
) -> bool:
    if result not in {"stalled", "unavailable"}:
        return False
    if not priority_playback:
        return True
    # A source ending is not an MPV failure. Preserve the window/last frame
    # and let the next loadfile replace it with the normal playlist item.
    return not mpv_is_responsive(player)


def mpv_is_responsive(player: PersistentMpv) -> bool:
    try:
        player.get_property("idle-active")
    except Exception:
        return False
    return True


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
            if player.audio_ready():
                LOGGER.info("audio output became available; restarting mpv with audio")
                try:
                    player.restart()
                except Exception as exc:
                    LOGGER.error("mpv restart failed error=%s", type(exc).__name__)
                    return 3
                continue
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
                    player.unload()
                    idle_stopped = True
                write_state("idle")
                STOP_REQUESTED.wait(1)
                continue

            if enabled and playlist_index >= len(enabled):
                playlist_index = 0
            stream = override or enabled[playlist_index]
            idle_stopped = False

            if (
                override is None
                and not stream.fallback_enabled
                and not player.is_playing(stream.url)
                and not source_is_reachable(stream.url)
            ):
                LOGGER.warning("stream skipped offline stream=%s", stream.id)
                playlist_index = (playlist_index + 1) % len(enabled)
                STOP_REQUESTED.wait(1)
                continue

            def priority_changed() -> bool:
                active = priority.current()
                # Once priority is playing, its actual playback watchdog is the
                # authority. A failed side probe must not cut healthy playback.
                return (active is not None and priority.key(active) != priority.key(stream)) if override else active is not None

            def interrupted() -> bool:
                # A sound card that appears mid-slot ends the slot the same way a
                # priority change does; the loop then restarts mpv with audio.
                return priority_changed() or player.audio_ready()

            try:
                playback_result = play_current_stream(
                    player, stream, 0 if override else stream.seconds, interrupted
                )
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
                if not mpv_is_responsive(player):
                    # Every later load would fail the same way; without this the
                    # screen stays black until someone restarts the service.
                    write_state("reconnecting", stream, message="mpv load failed")
                    LOGGER.warning("restarting mpv after load failure stream=%s", stream.id)
                    try:
                        player.restart()
                    except Exception as restart_exc:
                        LOGGER.error("mpv restart failed error=%s", type(restart_exc).__name__)
                        return 3
                STOP_REQUESTED.wait(1)
                continue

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
