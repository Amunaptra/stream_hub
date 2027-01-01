#!/usr/bin/env python3
"""Install a Stream Hub device release and undo it if the device does not come back.

Runs as root from stream-hub-update.service. The agent only downloads a package
and asks for this service to start; everything that needs privileges happens
here, and the decision to keep or undo a release is taken here too, without
asking the agent that was just replaced.

    apply              install the requested package, verify, commit or roll back
    recover            at boot: undo an update that never reached its commit
    recover --restart  after the update service stops: the same, and restart
                       the services if a release had to be put back

    seal SOURCE        after an install by hand: check it against SOURCE and
                       list the SHA-256 of its files for later updates
    check              print a line and exit; proves that a new updater starts

Standard library only. Must run on the device's system Python (3.10).
"""
from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UPDATER_VERSION = 1
CHECK_ANSWER = "stream-hub-update "
MIN_VERSION = (0, 1, 14)  # older releases have no progress counter to verify against
MAX_PACKAGE_BYTES = 32 * 1024 * 1024
MAX_UNPACKED_BYTES = 64 * 1024 * 1024
MAX_FILES = 2_000
VERSION_PATTERN = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
COMMAND_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PACKAGE_ROOTS = ("device/",)
PACKAGE_FILES = ("pyproject.toml", "requirements-device.txt")
AGENT_PACKAGE = "device/agent/stream_agent"
AGENT_ROOT = "device/agent"
PLAYER_FILE = "device/player/stream_player.py"
# What stream-agent.service loads: "stream_agent.main:APP".
AGENT_ENTRY = ("stream_agent.main", "APP")
# The SHA-256 of every file of the installed release. It lies inside the device
# program, so it is replaced and put back together with what it describes.
FILE_LIST = "device/installed-files.json"
UPDATER_IN_PACKAGE = "device/installer/update/stream_hub_update.py"
UNDO_PHASES = ("installing", "verifying", "rolling-back")
RESTART_PENDING = "restart-pending"
KNOWN_PHASES = (*UNDO_PHASES, RESTART_PENDING, "committed")
NOTHING_TO_PLAY = ("idle",)
# What a device is asked to show after a restart.
PLAYING = "playing"   # playback that moves
IDLE = "idle"         # nothing to play, and a player that keeps saying so
ALIVE = "alive"       # services and agent up; used when only a restart is being confirmed
OBSERVE_SECONDS = 30
RESTART_ATTEMPTS = 2
RECOVER_ATTEMPTS = 3
RECOVER_PAUSE_SECONDS = 2.0
RECOVER_VERIFY_SECONDS = 60
SERVICES = ("stream-agent.service", "stream-player.service")

SETTLE_SECONDS = 20.0
VERIFY_TIMEOUT_SECONDS = 150.0
ROLLBACK_VERIFY_SECONDS = 90.0
SAMPLE_SECONDS = 3.0
STATE_FRESH_SECONDS = 20.0
REQUIRED_PROGRESS = 2
# Room for both releases, the state files and the logs written meanwhile.
MIN_FREE_BYTES = 200 * 1024 * 1024


class UpdateError(Exception):
    """The update cannot go ahead or did not hold. The message reaches the panel."""


@dataclass(frozen=True)
class Paths:
    install_root: Path = Path("/opt/stream-hub-device")
    inbox: Path = Path("/etc/stream-hub/update")
    runtime: Path = Path("/run/stream-hub")
    updater: Path = Path("/usr/local/sbin/stream-hub-update")

    @property
    def work(self) -> Path:
        return self.install_root / "update"

    @property
    def state_file(self) -> Path:
        return self.work / "state.json"

    @property
    def result_file(self) -> Path:
        return self.work / "result.json"

    @property
    def staging(self) -> Path:
        return self.work / "staging"

    @property
    def previous(self) -> Path:
        return self.work / "previous"

    @property
    def venv_python(self) -> Path:
        return self.install_root / "venv" / "bin" / "python"


@dataclass(frozen=True)
class Request:
    command_id: str
    version: str
    sha256: str


@dataclass
class Sample:
    """One look at the device. `problem` is None when nothing is wrong."""

    problem: str | None
    restarts: int = 0
    progress: int | None = None
    status: str | None = None
    report: str | None = None  # time stamp of the player's report; tells two reports apart


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def state_age(state: dict[str, Any]) -> float:
    """Seconds since the player last wrote its state; infinite when that is unknown.

    A time in the future means the clock was set back since, so the report's
    age cannot be told. It must not count as fresh.
    """
    progress = state.get("progress") if isinstance(state.get("progress"), dict) else {}
    try:
        reported = aware(datetime.fromisoformat(str(progress.get("at") or state.get("updated_at"))))
    except (TypeError, ValueError):
        return float("inf")
    age = (datetime.now(timezone.utc) - reported).total_seconds()
    return age if age >= -2.0 else float("inf")


def parse_version(text: str) -> tuple[int, int, int]:
    match = VERSION_PATTERN.match(text or "")
    if not match:
        raise UpdateError(f"not a release version: {text!r}")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def atomic_json(path: Path, payload: dict[str, Any], mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temporary, mode)
    os.replace(temporary, path)
    try:  # make the rename itself durable; not available on every platform
        directory = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(directory)
    except OSError:
        pass
    finally:
        os.close(directory)


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_untrusted(path: Path, limit: int) -> bytes:
    """Read a file the unprivileged agent wrote: a plain file, never a link."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise UpdateError(f"cannot read {path.name}: {type(exc).__name__}") from exc
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise UpdateError(f"{path.name} is not a regular file")
        if info.st_size > limit:
            raise UpdateError(f"{path.name} is too large")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise UpdateError(f"{path.name} is too large")
    return data


def installed_version(tree: Path) -> str:
    """Version of the release in a device tree, read without importing it."""
    try:
        return version_in(tree / AGENT_PACKAGE)
    except (OSError, ValueError):
        return "unknown"


def version_in(package: Path) -> str:
    text = (package / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    return match.group(1) if match else "unknown"


def places_on_disk(paths: Paths) -> list[Path]:
    """The three things an update replaces, found by looking rather than by being told."""
    agents = {
        path.with_name("stream_agent")
        for path in (paths.install_root / "venv").glob("lib/python*/site-packages/stream_agent*")
        if path.name in ("stream_agent", "stream_agent.update-old")
    }
    return [paths.install_root / "device", paths.install_root / "pyproject.toml", *sorted(agents)]


def module_file(root: Path, name: str) -> Path | None:
    base = root.joinpath(*name.split("."))
    for candidate in (base / "__init__.py", base.with_name(base.name + ".py")):
        if candidate.is_file():
            return candidate
    return None


def names_in(tree: ast.Module) -> set[str]:
    """What other modules can import from this one."""
    names: set[str] = set()
    for statement in tree.body:
        defined = isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        for node in [statement] if defined else ast.walk(statement):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.alias):
                names.add(node.asname or node.name.split(".")[0])
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                names.add(node.id)
    return names


def parse_program(tree: Path) -> dict[Path, ast.Module]:
    """The agent and the player of a device tree, parsed. Nothing in them is run."""
    root = tree / AGENT_ROOT
    parsed = {}
    for path in [*sorted((root / "stream_agent").rglob("*.py")), tree / PLAYER_FILE]:
        try:
            parsed[path] = ast.parse(path.read_bytes(), path.name)
        except OSError as exc:
            raise UpdateError(f"{path.name} cannot be read") from exc
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            raise UpdateError(f"{path.name} does not parse") from exc
    return parsed


def starts_itself(module: ast.Module, names: set[str]) -> bool:
    """Whether a script ends in the usual `if __name__ == "__main__":` that calls something it has."""
    for statement in module.body:
        if isinstance(statement, ast.If) and any(
                isinstance(node, ast.Name) and node.id == "__name__" for node in ast.walk(statement.test)):
            return any(
                isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in names
                for inner in statement.body for node in ast.walk(inner)
            )
    return False


def code_problem(tree: Path) -> str | None:
    """What keeps the services from loading the code in a device tree.

    Asked of a release before it is installed, when there is nothing yet to
    compare it with. It catches one that was put together wrongly; whether the
    code also works is for the watch after the restart to find out.

    Everything the two services load is followed from file to file: what
    they start with, and every module and name that one file takes from
    another. The code is only read; as root it must never be imported.
    """
    root = tree / AGENT_ROOT
    try:
        parsed = parse_program(tree)
    except UpdateError as exc:
        return str(exc)
    names = {path: names_in(module) for path, module in parsed.items()}
    entry = module_file(root, AGENT_ENTRY[0])
    if entry is None or AGENT_ENTRY[1] not in names.get(entry, ()):
        return f"{AGENT_ENTRY[0]} is missing or has no {AGENT_ENTRY[1]}"
    if not starts_itself(parsed[tree / PLAYER_FILE], names[tree / PLAYER_FILE]):
        return "stream_player.py does not start anything"
    for path, module in parsed.items():
        package = path.parent.relative_to(root).parts if root in path.parents else ()
        for node in ast.walk(module):
            if isinstance(node, ast.Import):
                wanted = [(item.name, None) for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = package[:len(package) - node.level + 1] if node.level else ()
                source = ".".join([*base, *([node.module] if node.module else [])])
                wanted = [(source, item.name) for item in node.names]
            else:
                continue
            for source, name in wanted:
                if source.split(".")[0] != "stream_agent":
                    continue
                found = module_file(root, source)
                if found is None:
                    return f"{path.name} needs {source}, which is missing"
                if name in (None, "*") or name in names.get(found, ()) or module_file(root, f"{source}.{name}"):
                    continue
                return f"{path.name} needs {name} from {source}, which does not have it"
    return None


def outside_modules(tree: Path) -> list[str]:
    """Modules from outside the release that the services cannot start without.

    Only plain imports at the top of a file: one inside try or a function is
    something the code can do without.
    """
    found = set()
    for module in parse_program(tree).values():
        for node in module.body:
            if isinstance(node, ast.Import):
                found.update(item.name.split(".")[0] for item in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
    return sorted(found - {"stream_agent", "__future__"})


def release_problem(paths: Paths) -> str | None:
    """What keeps the files on disk from being one whole release; None when they are.

    No run is over, whatever its record says, before this has been asked.
    """
    device, pyproject, *agents = places_on_disk(paths)
    version = installed_version(paths.install_root)
    if version == "unknown" or not (paths.install_root / PLAYER_FILE).is_file():
        return "the device program is missing or incomplete"
    if not pyproject.is_file():
        return "pyproject.toml is missing"
    if not agents:
        return "the agent package is missing"
    for agent in agents:
        try:
            found = version_in(agent)
        except (OSError, ValueError):
            return "the agent package is missing or incomplete"
        if found != version:
            return f"the agent package is {found} but the device program is {version}"
    listed = read_json(paths.install_root / FILE_LIST) or {}
    if listed.get("version") != version or not isinstance(listed.get("files"), dict):
        return "it has no list of its files; install_updater.sh makes one"
    return file_problem(paths, listed["files"], agents)


def file_problem(paths: Paths, files: dict[str, Any], agents: list[Path]) -> str | None:
    """The first installed file that is not, byte for byte, the one that was listed."""
    for needed in (f"{AGENT_PACKAGE}/main.py", PLAYER_FILE, *PACKAGE_FILES):
        if needed not in files:
            return f"the list of its files does not have {needed}"
    for name, digest in sorted(files.items()):
        places = [(paths.install_root / name, name)]
        if name.startswith(f"{AGENT_PACKAGE}/") and name.endswith(".py"):
            # The services load this copy, not the one in the device program.
            inside = name[len(AGENT_PACKAGE) + 1:]
            places += [(agent / inside, f"{inside} of the agent package") for agent in agents]
        for path, label in places:
            try:
                found = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                return f"{label} is missing"
            if found != digest:
                return f"{label} is damaged or was changed"
    return None


def file_digests(tree: Path) -> dict[str, str]:
    """The files of a release as they lie in a source tree, without what Python leaves there."""
    found = [tree / name for name in PACKAGE_FILES]
    for path in (tree / "device").rglob("*"):
        parts = path.relative_to(tree).parts
        if path.is_file() and not any(part == "__pycache__" or part.endswith(".egg-info") for part in parts):
            found.append(path)
    names = {path.relative_to(tree).as_posix(): path for path in found}
    names.pop(FILE_LIST, None)
    return {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in sorted(names.items())}


def write_file_list(tree: Path, files: dict[str, str], version: str) -> None:
    listed = {name: digest for name, digest in files.items() if name != FILE_LIST}
    atomic_json(tree / FILE_LIST, {"version": version, "files": listed}, 0o644)


def seal(paths: Paths, source: Path) -> str:
    """List the files of a release that was installed by hand, if it is the one in `source`."""
    version = installed_version(source)
    problem = code_problem(source)
    if problem or version == "unknown":
        raise UpdateError(f"{source} does not hold a complete release: {problem or 'no version'}")
    files = file_digests(source)
    agents = places_on_disk(paths)[2:]
    problem = file_problem(paths, files, agents) if agents else "the agent package is missing"
    if problem:
        raise UpdateError(f"what is installed is not the release in {source}: {problem}")
    write_file_list(paths.install_root, files, version)
    return f"{version} is installed completely; {len(files)} files listed"


def undo_problem(paths: Paths, from_version: Any) -> str | None:
    """What keeps an undo from being complete. One whole release is not enough,
    it has to be the one the device came from, as far as that is known."""
    problem = release_problem(paths)
    installed = installed_version(paths.install_root)
    if problem is None and VERSION_PATTERN.match(str(from_version)) and installed != from_version:
        problem = f"{installed} is on disk instead of {from_version}"
    return problem


def read_request(paths: Paths) -> Request:
    try:
        raw = json.loads(read_untrusted(paths.inbox / "request.json", 4_096).decode("utf-8"))
    except ValueError as exc:
        raise UpdateError("request.json is not valid JSON") from exc
    if not isinstance(raw, dict):
        raise UpdateError("request.json is not an object")
    command_id, version, digest = (str(raw.get(key, "")) for key in ("command_id", "version", "sha256"))
    if not COMMAND_ID_PATTERN.match(command_id):
        raise UpdateError("request has no usable command id")
    if parse_version(version) < MIN_VERSION:
        raise UpdateError(f"{version} is older than the first remotely updatable release")
    if not SHA256_PATTERN.match(digest):
        raise UpdateError("request has no usable package digest")
    return Request(command_id, version, digest)


def safe_member_name(name: str) -> str:
    cleaned = name.replace("\\", "/")
    parts = cleaned.split("/")
    if cleaned.startswith("/") or any(part in ("", ".", "..") for part in parts) or ":" in cleaned:
        raise UpdateError(f"package has an unsafe path: {name!r}")
    if cleaned != "manifest.json" and cleaned not in PACKAGE_FILES and not cleaned.startswith(PACKAGE_ROOTS):
        raise UpdateError(f"package has an unexpected file: {name!r}")
    return cleaned


def unpack(package: bytes, destination: Path) -> dict[str, Any]:
    """Extract a release into an empty directory and check it against its manifest."""
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    written: dict[str, str] = {}
    total = 0
    try:
        archive = tarfile.open(fileobj=io.BytesIO(package), mode="r:gz")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise UpdateError("package is not a gzip tar archive") from exc
    with archive:
        try:
            members = archive.getmembers()
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise UpdateError("package archive is damaged") from exc
        if len(members) > MAX_FILES:
            raise UpdateError("package has too many files")
        for member in members:
            if member.isdir():
                continue
            if not member.isreg():
                raise UpdateError(f"package has a link or device entry: {member.name!r}")
            name = safe_member_name(member.name)
            total += member.size
            if total > MAX_UNPACKED_BYTES:
                raise UpdateError("package is too large when unpacked")
            source = archive.extractfile(member)
            if source is None or name in written:
                raise UpdateError(f"package entry cannot be read: {member.name!r}")
            data = source.read()
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            os.chmod(target, 0o755 if member.mode & 0o111 else 0o644)
            written[name] = hashlib.sha256(data).hexdigest()

    manifest = read_json(destination / "manifest.json")
    if not manifest or manifest.get("format") != 1 or not isinstance(manifest.get("files"), dict):
        raise UpdateError("package has no usable manifest")
    written.pop("manifest.json", None)
    if written != manifest["files"]:
        raise UpdateError("package contents do not match its manifest")
    for required in (*PACKAGE_FILES, f"{AGENT_PACKAGE}/__init__.py", f"{AGENT_PACKAGE}/main.py", PLAYER_FILE):
        if required not in written:
            raise UpdateError(f"package is missing {required}")
    for directory in [destination, *(path for path in destination.rglob("*") if path.is_dir())]:
        os.chmod(directory, 0o755)
    return manifest


class System:
    """Everything that touches the running device. Replaced by a fake in tests."""

    def __init__(self, paths: Paths, agent_port: int = 8787):
        self.paths = paths
        self.agent_port = agent_port
        self.restarted_at: datetime | None = None

    @staticmethod
    def _run(command: list[str], timeout: float = 60) -> subprocess.CompletedProcess[str]:
        return subprocess.run(command, check=False, capture_output=True, text=True, timeout=timeout)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def clock(self) -> float:
        return time.monotonic()

    def agent_package_dir(self) -> Path:
        code = (
            "import importlib.util as u; s = u.find_spec('stream_agent'); "
            "print(list(s.submodule_search_locations)[0])"
        )
        result = self._run([str(self.paths.venv_python), "-I", "-c", code], timeout=30)
        location = Path(result.stdout.strip()) if result.returncode == 0 and result.stdout.strip() else None
        venv = (self.paths.install_root / "venv").resolve()
        if location is None or venv not in location.resolve().parents:
            raise UpdateError("installed agent package was not found in the device environment")
        return location

    def syntax_error(self, files: list[Path]) -> str | None:
        """Parse with the device's own interpreter; nothing from the package is run."""
        code = (
            "import ast, sys\n"
            "for name in sys.argv[1:]:\n"
            "    try:\n"
            "        ast.parse(open(name, encoding='utf-8').read(), name)\n"
            "    except SyntaxError as exc:\n"
            "        print(f'{name}:{exc.lineno}: {exc.msg}'); sys.exit(1)\n"
        )
        result = self._run([str(self.paths.venv_python), "-I", "-c", code, *map(str, files)], timeout=60)
        if result.returncode == 0:
            return None
        return (result.stdout or result.stderr or "syntax check failed").strip()[-200:]

    def missing_modules(self, names: list[str]) -> list[str]:
        """Which of these the device environment does not have. They are looked up, not imported."""
        code = (
            "import importlib.util as u, sys\n"
            "print(*[n for n in sys.argv[1:] if n not in sys.builtin_module_names and u.find_spec(n) is None])\n"
        )
        result = self._run([str(self.paths.venv_python), "-I", "-c", code, *names], timeout=30)
        if result.returncode != 0:
            raise UpdateError("the device environment could not be checked")
        return result.stdout.split()

    def restart_services(self) -> None:
        if self._run(["systemctl", "is-system-running"], timeout=15).stdout.strip() == "stopping":
            raise UpdateError("the device is shutting down")
        # A release that kept crashing may have used up the start limit,
        # and systemd would then refuse to start the good one too.
        self._run(["systemctl", "reset-failed", *SERVICES], timeout=15)
        self.restarted_at = datetime.now(timezone.utc)
        result = self._run(["systemctl", "restart", *SERVICES], timeout=90)
        if result.returncode:
            raise UpdateError(f"services did not restart: {(result.stderr or result.stdout).strip()[-200:]}")

    def service_problem(self) -> tuple[str | None, int]:
        # Always count both units: a sum that sometimes leaves one out would
        # look like a jump in restarts when that unit comes back.
        restarts = 0
        problem = None
        for unit in SERVICES:
            shown = self._run(["systemctl", "show", unit, "-p", "ActiveState", "-p", "NRestarts"], timeout=15)
            values = dict(line.split("=", 1) for line in shown.stdout.splitlines() if "=" in line)
            try:
                restarts += int(values.get("NRestarts", "0"))
            except ValueError:
                pass
            if problem is None and values.get("ActiveState") != "active":
                problem = f"{unit} is {values.get('ActiveState', 'unknown')}"
        return problem, restarts

    def updater_runs(self, candidate: Path) -> bool:
        """The next updater must at least start, or the device could never update or recover again."""
        checked = self._run([sys.executable, "-I", str(candidate), "check"], timeout=30)
        return checked.returncode == 0 and checked.stdout.startswith(CHECK_ANSWER)

    def flush(self) -> None:
        """Have everything written so far on disk before the record says it is there."""
        if hasattr(os, "sync"):
            os.sync()

    def agent_healthy(self) -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.agent_port}/healthz", timeout=3) as response:
                return json.loads(response.read().decode("utf-8")) == {"ok": True}
        except Exception:
            return False

    def mpv_responds(self) -> bool:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(3)
                connection.connect(str(self.paths.runtime / "mpv.sock"))
                connection.sendall(b'{"command": ["get_property", "idle-active"], "request_id": 7}\n')
                buffer = b""
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    chunk = connection.recv(4_096)
                    if not chunk:
                        return False
                    buffer += chunk
                    for line in buffer.split(b"\n")[:-1]:
                        try:
                            reply = json.loads(line)
                        except ValueError:
                            continue
                        if reply.get("request_id") == 7:
                            return reply.get("error") == "success"
        except Exception:
            return False
        return False

    def player_state(self) -> dict[str, Any]:
        return read_json(self.paths.runtime / "player-state.json") or {}

    def sample(self, expect: str) -> Sample:
        problem, restarts = self.service_problem()
        if problem:
            return Sample(problem, restarts)
        if not self.agent_healthy():
            return Sample("agent does not answer its health check", restarts)
        state = self.player_state()
        status = state.get("status")
        progress = state.get("progress") if isinstance(state.get("progress"), dict) else {}
        try:
            written = aware(datetime.fromisoformat(str(state.get("updated_at"))))
        except (TypeError, ValueError):
            return Sample("player wrote no usable state", restarts, status=status)
        age = state_age(state)
        # The state file outlives the service. What the replaced player left
        # behind says nothing about the one that was just started.
        if self.restarted_at is not None and written < self.restarted_at:
            return Sample("player has not reported since the restart", restarts, status=status)
        count = progress.get("count") if isinstance(progress.get("count"), int) else None
        report = str(progress.get("at") or state.get("updated_at"))
        if expect == PLAYING:
            if status != "playing":
                return Sample(f"player is not playing (status={status})", restarts, count, status)
            if age > STATE_FRESH_SECONDS:
                return Sample("player stopped reporting progress", restarts, count, status)
            if not self.mpv_responds():
                return Sample("mpv does not answer on its control socket", restarts, count, status)
        elif expect == IDLE:
            # An idle player rewrites its state every second. One that wrote
            # once after the restart and then hung must not pass.
            if status not in (*NOTHING_TO_PLAY, "playing"):
                return Sample(f"player is neither idle nor playing (status={status})", restarts, count, status)
            if age > STATE_FRESH_SECONDS:
                return Sample("player stopped reporting", restarts, count, status)
        return Sample(None, restarts, count, status, report)


def read_record(paths: Paths) -> dict[str, Any] | None:
    """The record of an unfinished run. None only when there is no such file.

    The record says what was going on, the disk says how far it got, and where
    they disagree the disk is right. A record that is damaged or incomplete
    still means a run was cut short; taking it at its word, or for nothing,
    could leave half a release in place.
    """
    try:
        raw = paths.state_file.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UpdateError(f"record of the last run cannot be read: {type(exc).__name__}") from exc
    try:
        state = json.loads(raw.decode("utf-8"))
    except ValueError:
        state = None
    if not isinstance(state, dict):
        state = {}
    named = state.get("targets")
    named = [Path(item) for item in named if isinstance(item, str)] if isinstance(named, list) else []
    targets = list(dict.fromkeys([*named, *places_on_disk(paths)]))
    phase = state.get("phase")
    if phase not in KNOWN_PHASES:
        # Setting the old release aside only starts once the new one was
        # accepted, and apply() clears the place before it changes anything.
        phase = "committed" if collecting_name(paths).exists() else "rolling-back"
    if phase == "committed" and release_problem(paths):
        phase = "rolling-back"
    if phase == RESTART_PENDING and any(old_name(target).exists() for target in targets):
        phase = "rolling-back"
    state = {"from_version": "the previous release", "to_version": "a new release", **state}
    return {**state, "phase": phase, "targets": [str(target) for target in targets]}


def save_state(paths: Paths, phase: str, **details: Any) -> None:
    current = read_json(paths.state_file) or {}
    current.update(details)
    current.update({"phase": phase, "updated_at": utc_now(), "updater": UPDATER_VERSION})
    atomic_json(paths.state_file, current, 0o600)


def save_result(paths: Paths, command_id: str, ok: bool, message: str, **details: Any) -> None:
    atomic_json(
        paths.result_file,
        {"command_id": command_id, "ok": ok, "message": message[:480], "finished_at": utc_now(), **details},
        0o644,
    )


def old_name(path: Path) -> Path:
    return path.with_name(path.name + ".update-old")


def remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def swap_in(target: Path, replacement: Path) -> None:
    """Put `replacement` at `target`, keeping what was there under .update-old."""
    remove(old_name(target))
    if target.exists():
        os.rename(target, old_name(target))
    os.rename(replacement, target)


def restore(targets: list[Path]) -> list[str]:
    """Bring back every target whose previous content is still set aside."""
    restored = []
    for target in targets:
        kept = old_name(target)
        failed = target.with_name(target.name + ".update-failed")
        remove(failed)
        if not kept.exists():
            continue
        if target.exists():
            os.rename(target, failed)
        os.rename(kept, target)
        remove(failed)
        restored.append(target.name)
    return restored


def collecting_name(paths: Paths) -> Path:
    return paths.previous.with_name(paths.previous.name + ".new")


def keep_previous(paths: Paths, targets: list[Path]) -> None:
    """After a commit, the replaced release stays on disk for a manual return.

    Collected beside the old copy and swapped in at the end, so a run that is
    cut short can be finished later without losing either copy.
    """
    collecting = collecting_name(paths)
    for index, target in enumerate(targets):
        kept = old_name(target)
        if kept.exists():
            collecting.mkdir(parents=True, exist_ok=True)
            destination = collecting / f"{index}-{target.name}"
            remove(destination)
            os.rename(kept, destination)
    if collecting.exists():
        remove(paths.previous)
        os.rename(collecting, paths.previous)


def wait_until_healthy(system: System, expect: str, timeout: float) -> tuple[bool, str]:
    """Watch the device. True once it has shown what is expected for long enough.

    What counts is one unbroken stretch of SETTLE_SECONDS, measured from the
    first good sample, not from the restart. Within it the player has to keep
    proving itself: a playing one by a position that moves on, an idle one by
    writing new reports. Reading the same report twice proves nothing, so the
    release is only accepted at a moment when new proof has just come in. A
    player that dies after its first good reports therefore never passes.

    The stretch starts over after a problem, a restart, a change of status, a
    counter that went back, or a gap in the proof.
    """
    started = system.clock()
    first_restarts: int | None = None
    previous: Sample | None = None
    since = renewed_at = started
    renewals = 0
    reason = "no sample taken"
    while True:
        sample = system.sample(expect)
        now = system.clock()
        if first_restarts is None:
            first_restarts = sample.restarts
        if sample.restarts - first_restarts >= 2:
            return False, "a service keeps restarting"
        # An idle device that was given something to play must show it, too.
        moving = expect == PLAYING or (expect == IDLE and sample.status == "playing")
        if sample.problem is not None:
            previous = None
            reason = sample.problem
        else:
            renewed = False
            if previous is not None and expect != ALIVE:
                if moving:
                    renewed = (sample.progress is not None and previous.progress is not None
                               and sample.progress > previous.progress)
                else:
                    renewed = sample.report is not None and sample.report != previous.report
            broken = (
                previous is None
                or sample.restarts != previous.restarts
                or (expect != ALIVE and (
                    sample.status != previous.status
                    or (moving and (sample.progress or 0) < (previous.progress or 0))
                    or now - renewed_at > STATE_FRESH_SECONDS
                ))
            )
            if broken:
                since = renewed_at = now
                renewals = 0
                renewed = False
            elif renewed:
                renewed_at = now
                renewals += 1
            previous = sample
            settled = now - since >= SETTLE_SECONDS
            if settled and (expect == ALIVE or (renewed and renewals >= REQUIRED_PROGRESS)):
                return True, f"verified in {round(now - started)}s"
            if expect == ALIVE or (renewed and not settled):
                reason = "still settling"
            elif not renewed:
                reason = "playback position is not advancing" if moving else "player does not keep reporting"
        if now - started >= timeout:
            return False, reason
        system.sleep(SAMPLE_SECONDS)


def changed_system_files(previous_device: Path, new_device: Path) -> list[str]:
    """Installer files that differ. They travel in the tree but are not installed."""
    changed = []
    root = new_device / "installer"
    for path in sorted(root.rglob("*")) if root.exists() else []:
        if not path.is_file():
            continue
        relative = path.relative_to(new_device)
        if f"device/{relative.as_posix()}" == UPDATER_IN_PACKAGE:
            continue
        before = previous_device / relative
        if not before.exists() or before.read_bytes() != path.read_bytes():
            changed.append(relative.name)
    return changed


def install_updater(paths: Paths, system: System) -> str:
    """Take the updater that came with the committed release. Returns a note for the result."""
    shipped = paths.install_root / UPDATER_IN_PACKAGE
    temporary = paths.updater.with_name(f".{paths.updater.name}.new")
    try:
        new = shipped.read_bytes()
        if paths.updater.exists() and paths.updater.read_bytes() == new:
            return ""
        with open(temporary, "wb") as handle:
            handle.write(new)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o755)
        if not system.updater_runs(temporary):
            remove(temporary)
            return "; updater NOT replaced: the new one does not start"
        os.replace(temporary, paths.updater)
        return "; updater replaced"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"; updater NOT replaced: {type(exc).__name__}"


def finish_commit(paths: Paths, state: dict[str, Any]) -> str:
    """Close a run whose release was already found good. Never undoes it."""
    problem = ""
    try:
        keep_previous(paths, [Path(item) for item in state.get("targets", [])])
    except OSError as exc:
        # Only the spare copy is affected; what runs is the verified release.
        # What is left of it is cleared before the next update begins.
        problem = f"; previous release was not kept: {type(exc).__name__}"
    return problem


def undo(paths: Paths, state: dict[str, Any], ending: str) -> tuple[bool, str]:
    """Put the previous release back on disk and say so. Services are not touched.

    Returns whether any file had to be put back, and what was done. Raises
    when what is on disk afterwards is not one whole release: the record must
    then stay, and nobody may be told that the old release is back.
    """
    targets = [Path(item) for item in state["targets"]]
    for index, target in enumerate(targets):
        collected = collecting_name(paths) / f"{index}-{target.name}"
        if collected.exists() and not old_name(target).exists():
            os.rename(collected, old_name(target))
    restored = restore(targets)
    for target in targets:
        remove(target.with_name(target.name + ".update-new"))
    failure = f"update to {state['to_version']} was interrupted"
    if not restored and state["phase"] == "installing":
        ending = "was not touched"
    problem = undo_problem(paths, state["from_version"])
    if state.get("command_id"):
        save_result(
            paths, str(state["command_id"]), False,
            f"{failure} and could not be undone: {problem}" if problem
            else f"{failure}; {state['from_version']} {ending}",
            from_version=state["from_version"], to_version=state["to_version"],
        )
    if problem:
        raise UpdateError(f"the interrupted update could not be undone: {problem}")
    remove(collecting_name(paths))
    remove(paths.staging)
    return bool(restored), f"interrupted update undone ({', '.join(restored) or 'nothing was replaced yet'})"


def recover(paths: Paths) -> str:
    """At boot, before the services start: finish or undo an interrupted run.

    The record of the run is removed last, so a recovery that is itself cut
    short is repeated the next time.
    """
    state = read_record(paths)
    if state is None:
        return "nothing to recover"
    phase = state.get("phase")
    if phase == "committed":
        problem = finish_commit(paths, state)
        reported = (read_json(paths.result_file) or {}).get("command_id") == state.get("command_id")
        if state.get("command_id") and not reported:
            # The run was cut short after its decision; the panel still waits.
            save_result(
                paths, str(state["command_id"]), True,
                f"{state.get('success') or 'updated'}{problem}; interrupted while finishing, updater not checked",
                from_version=state.get("from_version"), to_version=state.get("to_version"),
            )
        outcome = f"commit completed{problem}"
    elif phase in UNDO_PHASES:
        _, outcome = undo(paths, state, "was put back before the services started")
    else:  # restart-pending
        problem = undo_problem(paths, state["from_version"])
        if problem:
            raise UpdateError(f"the previous release is not back: {problem}")
        outcome = "previous release was already back; this boot starts it"
        if state.get("command_id"):
            save_result(
                paths, str(state["command_id"]), False,
                f"{state.get('failure') or 'update failed'}; {state.get('from_version')} is back, "
                "the device was restarted",
                from_version=state.get("from_version"), to_version=state.get("to_version"),
            )
    remove(paths.staging)
    remove(paths.state_file)
    return outcome


def recover_running(paths: Paths, system: System) -> tuple[bool, str]:
    """Finish or undo an interrupted run while the device stays up.

    Putting files back is not enough here: the services still run whatever
    they loaded. The record of the run is kept until the services have been
    seen running the release that is on disk, so a rollback that did not come
    up is tried again by the next run instead of being forgotten.
    """
    state = read_record(paths)
    if state is None or state["phase"] == "committed":
        return True, recover(paths)
    phase = state["phase"]
    outcome = "an earlier rollback was not confirmed"
    restart_done = bool(state.get("restart_done"))
    if phase in UNDO_PHASES:
        put_back, outcome = undo(paths, state, "is back on disk; its services are being restarted")
        if phase == "installing" and not put_back:
            # No file changed, so the running services are still the right ones.
            remove(paths.state_file)
            return True, outcome
        restart_done = False
        save_state(paths, RESTART_PENDING, restart_done=False, targets=state["targets"],
                   failure=f"update to {state['to_version']} was interrupted", note=None)
        state = read_record(paths) or state
    else:
        problem = undo_problem(paths, state["from_version"])
        if problem:
            raise UpdateError(f"the previous release is not back: {problem}")

    def answer(ending: str) -> None:
        if state.get("command_id"):
            save_result(
                paths, str(state["command_id"]), False,
                f"{state.get('failure') or 'update failed'}; {state.get('from_version')} {ending}",
                from_version=state.get("from_version"), to_version=state.get("to_version"),
            )

    # A restart that was already made is checked first; restarting again
    # would only darken the screen once more. Only a report the player wrote
    # after that restart counts, as it would straight after a restart.
    if restart_done:
        try:
            system.restarted_at = aware(datetime.fromisoformat(str(state.get("restarted_at"))))
        except (TypeError, ValueError):
            restart_done = False
    detail = "not checked"
    for restart in ([] if not restart_done else [False]) + [True] * RESTART_ATTEMPTS:
        try:
            if restart:
                system.restart_services()
            running, detail = wait_until_healthy(system, ALIVE, RECOVER_VERIFY_SECONDS)
        except (UpdateError, OSError, subprocess.SubprocessError) as exc:
            running, detail = False, str(exc) or type(exc).__name__
        if running:
            note = f" ({state['note']})" if state.get("note") else ""
            answer(f"is back and its services run{note}")
            remove(paths.state_file)
            return True, f"{outcome}; services run"
    answer(f"is back on disk but its services are not running: {detail}")
    return False, f"{outcome}; services are not back: {detail}"


def expectation(system: System) -> str:
    """Decide, before anything is touched, what the device must show again.

    A device is only updated when the result can be checked afterwards: its
    picture is moving now, or it has nothing to play and its player keeps
    saying so. The evidence must be fresh, a state file outlives a dead
    player, and it must be movement, not the word "playing": a device whose
    picture stands still would fail the check after the update for a reason
    the update did not cause.

    The watch ends as soon as movement is seen. It lasts up to OBSERVE_SECONDS
    so that a player caught between two sources is not turned away.
    """
    started = system.clock()
    first_count: int | None = None
    claimed = False
    last_idle: Any = None
    idle_renewed = False
    while True:
        state = system.player_state()
        status = state.get("status")
        fresh = state_age(state) <= STATE_FRESH_SECONDS
        progress = state.get("progress") if isinstance(state.get("progress"), dict) else {}
        count = progress.get("count") if isinstance(progress.get("count"), int) else None
        if status == "playing" and fresh and count is not None:
            claimed = True
            if first_count is None or count < first_count:
                first_count = count
            elif count > first_count:
                return PLAYING
        idle = state.get("updated_at") if status in NOTHING_TO_PLAY else None
        idle_renewed = idle is not None and last_idle is not None and idle != last_idle
        last_idle = idle
        if system.clock() - started >= OBSERVE_SECONDS:
            break
        system.sleep(SAMPLE_SECONDS)
    # An idle player rewrites its state every second. Seeing that happen, up to
    # the last look, is better evidence than the age of a time stamp.
    if idle_renewed and fresh:
        return IDLE
    if claimed and status == "playing" and fresh:
        said = "it reports playing but the position does not move"
    elif fresh and status in NOTHING_TO_PLAY:
        said = f"status={status}, but its player stopped reporting"
    elif fresh:
        said = f"status={status}"
    else:
        said = f"its last report, status={status}, is old"
    raise UpdateError(
        f"device is not playing ({said}), so the update could not be verified; "
        "send it again when the device plays"
    )


def apply(paths: Paths, system: System) -> tuple[bool, str]:
    recorded = True
    try:
        clean, leftover = recover_running(paths, system)
    except (UpdateError, OSError) as exc:
        # The record stays exactly as it is; the next run tries again.
        clean, leftover, recorded = False, str(exc) or type(exc).__name__, False
    request = read_request(paths)
    from_version = installed_version(paths.install_root)

    def answer(ok: bool, message: str) -> tuple[bool, str]:
        save_result(paths, request.command_id, ok, message, from_version=from_version, to_version=request.version)
        remove(paths.staging)
        return ok, message

    def finish(ok: bool, message: str) -> tuple[bool, str]:
        answer(ok, message)
        remove(paths.state_file)
        return ok, message

    if not clean and recorded:
        # The cleanup that runs after this one reports under the record's
        # command. That must be the one the panel is waiting for now.
        save_state(
            paths, RESTART_PENDING, command_id=request.command_id, to_version=request.version,
            failure=f"update to {request.version} refused: an earlier update is not cleaned up",
        )
    if not clean:
        return answer(False, f"update to {request.version} refused: an earlier update is not cleaned up ({leftover})")

    try:
        package = read_untrusted(paths.inbox / "package.tar.gz", MAX_PACKAGE_BYTES)
        if hashlib.sha256(package).hexdigest() != request.sha256:
            raise UpdateError("package does not match the digest the Hub announced")
        manifest = unpack(package, paths.staging)
        if manifest.get("version") != request.version or installed_version(paths.staging) != request.version:
            raise UpdateError("package is not the requested version")
        if from_version == request.version:
            return finish(True, f"already on {request.version}")
        installed_requirements = paths.install_root / "requirements-device.txt"
        if not installed_requirements.is_file():
            raise UpdateError("device has no requirements-device.txt to compare the release with")
        if (paths.staging / "requirements-device.txt").read_bytes() != installed_requirements.read_bytes():
            raise UpdateError("release changes Python dependencies; it needs a full install, not a remote update")
        # Every Python file, the next updater included: one that does not
        # parse here would leave the device unable to update again.
        problem = system.syntax_error(sorted((paths.staging / "device").rglob("*.py")))
        if problem:
            raise UpdateError(f"release does not parse on this device: {problem}")
        problem = code_problem(paths.staging)
        if problem:
            raise UpdateError(f"release is not complete: {problem}")
        write_file_list(paths.staging, manifest["files"], request.version)
        agent_dir = system.agent_package_dir()
        targets = [paths.install_root / "device", paths.install_root / "pyproject.toml", agent_dir]
        for target in targets:
            # Left by a commit that could not set it aside. With no record of
            # a run it is not a way back, and an undo must never bring it in.
            remove(old_name(target))
            if old_name(target).exists():
                raise UpdateError(f"{old_name(target).name} cannot be removed")
        # The same goes for a half-filled place for the previous release: a
        # later recovery would take it for a sign that this run was accepted.
        remove(collecting_name(paths))
        if collecting_name(paths).exists():
            raise UpdateError(f"{collecting_name(paths).name} cannot be removed")
        problem = release_problem(paths)
        if problem:
            raise UpdateError(f"installed release is not whole, an update could not be undone: {problem}")
        for tree, which in ((paths.install_root, "installed release"), (paths.staging, "release")):
            absent = system.missing_modules(outside_modules(tree))
            if absent:
                raise UpdateError(f"{which} needs {', '.join(absent)}, which this device does not have")
        if shutil.disk_usage(paths.install_root).free < MIN_FREE_BYTES:
            raise UpdateError("not enough free disk space for an update that can be undone")
        expect = expectation(system)
    except UpdateError as exc:
        return finish(False, f"update to {request.version} refused: {exc}")
    except Exception as exc:  # nothing was touched yet; the panel must get an answer
        return finish(False, f"update to {request.version} refused: {type(exc).__name__}")

    agent_new = agent_dir.with_name(agent_dir.name + ".update-new")
    replacements = list(zip(targets, (paths.staging / "device", paths.staging / "pyproject.toml", agent_new)))
    restarted = False
    try:
        remove(agent_new)
        shutil.copytree(paths.staging / AGENT_PACKAGE, agent_new)
        save_state(
            paths, "installing", command_id=request.command_id, from_version=from_version,
            to_version=request.version, targets=[str(target) for target in targets], started_at=utc_now(),
        )
        system.flush()
        for target, replacement in replacements:
            swap_in(target, replacement)
        problem = release_problem(paths)
        if problem or installed_version(paths.install_root) != request.version:
            raise UpdateError(f"new release is not whole on disk: {problem or 'wrong version'}")
        save_state(paths, "verifying")
        restarted = True
        system.restart_services()
        healthy, detail = wait_until_healthy(system, expect, VERIFY_TIMEOUT_SECONDS)
    except Exception as exc:
        healthy, detail = False, str(exc) or type(exc).__name__

    if healthy:
        success = f"updated {from_version} -> {request.version}; {detail}"
        try:
            changed = changed_system_files(old_name(targets[0]), targets[0])
            success += f"; system files not installed: {', '.join(changed[:6])}" if changed else ""
        except OSError as exc:
            success += f"; system files were not compared: {type(exc).__name__}"
        system.flush()
        save_state(paths, "committed", success=success)
        success += finish_commit(paths, {"targets": targets})
        return finish(True, success + install_updater(paths, system))

    if not restarted:
        # The services were never restarted, so they still run the release
        # that is being put back. Restarting them would only darken the screen.
        restore(targets)
        remove(agent_new)
        problem = undo_problem(paths, from_version)
        if problem:
            return answer(False, f"update to {request.version} failed: {detail}; it could not be undone: {problem}")
        return finish(False, f"update to {request.version} failed before any restart: {detail}; still on {from_version}")

    failure = f"update to {request.version} failed: {detail}"
    save_state(paths, "rolling-back")
    restore(targets)
    remove(agent_new)
    problem = undo_problem(paths, from_version)
    if problem:
        # The record stays on "rolling-back": the next run tries to undo again.
        return answer(False, f"{failure}; it could not be undone: {problem}")
    # From here the record is only removed once the old release has been
    # seen running. Until then the run that follows this one takes over.
    save_state(paths, RESTART_PENDING, restart_done=False, failure=failure, note=None)
    rollback_restart = utc_now()
    try:
        system.restart_services()
    except (UpdateError, OSError, subprocess.SubprocessError) as exc:
        return answer(
            False,
            f"{failure}; {from_version} is back on disk, the service restart is being repeated "
            f"({str(exc) or type(exc).__name__})",
        )
    try:
        back, back_detail = wait_until_healthy(system, expect, ROLLBACK_VERIFY_SECONDS)
    except (UpdateError, OSError, subprocess.SubprocessError) as exc:
        back, back_detail = False, str(exc) or type(exc).__name__
    if back:
        return finish(False, f"{failure}; back on {from_version}")
    save_state(paths, RESTART_PENDING, restart_done=True, restarted_at=rollback_restart,
               note=f"not seen healthy: {back_detail}")
    return answer(False, f"{failure}; restored {from_version} but it is not healthy: {back_detail}")


def locked(paths: Paths):
    """One run at a time. Returns the open lock file, or None if another run holds it."""
    paths.work.mkdir(parents=True, exist_ok=True)
    handle = open(paths.work / "lock", "w")
    try:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:
        pass
    except OSError:
        handle.close()
        return None
    return handle


def main(arguments: list[str]) -> int:
    action = arguments[1] if len(arguments) > 1 else "apply"
    paths = Paths(
        install_root=Path(os.environ.get("STREAM_HUB_INSTALL_ROOT", "/opt/stream-hub-device")),
        inbox=Path(os.environ.get("STREAM_HUB_DATA_DIR", "/etc/stream-hub")) / "update",
        runtime=Path(os.environ.get("STREAM_HUB_RUNTIME_DIR", "/run/stream-hub")),
    )
    if action == "check":
        print(f"{CHECK_ANSWER}{UPDATER_VERSION}")
        return 0
    lock = locked(paths)
    if lock is None:
        print("another update is running")
        return 1 if action == "seal" else 0
    with lock:
        if action == "seal" and len(arguments) == 3:
            try:
                print(seal(paths, Path(arguments[2])))
                return 0
            except (UpdateError, OSError) as exc:
                print(f"not ready for remote updates: {exc}")
                return 1
        if action == "recover":
            if "--restart" in arguments[2:]:
                try:
                    done, outcome = recover_running(paths, System(paths))
                except (UpdateError, OSError) as exc:
                    done, outcome = False, f"recovery failed, the record is kept: {exc or type(exc).__name__}"
                print(outcome)
                return 0 if done else 1
            # At boot. The services start afterwards whatever comes of this: a
            # device that may play is worth more than one that is kept dark.
            for attempt in range(RECOVER_ATTEMPTS):
                try:
                    print(recover(paths))
                    return 0
                except (UpdateError, OSError) as exc:
                    print(f"recovery failed, the record is kept: {exc or type(exc).__name__}")
                    if attempt + 1 < RECOVER_ATTEMPTS:
                        time.sleep(RECOVER_PAUSE_SECONDS)
            return 1
        if action != "apply":
            print(f"unknown action: {action}")
            return 2
        try:
            ok, message = apply(paths, System(paths))
        except UpdateError as exc:
            # No usable request: there is no command to answer.
            print(f"update not started: {exc}")
            return 1
        print(message)
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
