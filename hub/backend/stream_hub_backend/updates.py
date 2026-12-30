"""Device update packages as the Hub sees them.

The Hub only stores and hands out a package; the device's own updater decides
whether to keep it. The checks here refuse what that updater would refuse
anyway, so a bad upload fails in front of the operator instead of on a screen.
Keep the rules in step with device/installer/update/stream_hub_update.py.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
from typing import Any

MAX_PACKAGE_BYTES = 32 * 1024 * 1024
MAX_UNPACKED_BYTES = 64 * 1024 * 1024
MAX_FILES = 2_000
FIRST_UPDATABLE = (0, 1, 14)
VERSION_PATTERN = re.compile(r"^(\d+)\.(\d+)\.(\d+)")
REQUIRED = (
    "pyproject.toml",
    "requirements-device.txt",
    "device/agent/stream_agent/__init__.py",
    "device/player/stream_player.py",
    "device/installer/update/stream_hub_update.py",
)


def version_tuple(text: str | None) -> tuple[int, int, int] | None:
    match = VERSION_PATTERN.match(text or "")
    return tuple(int(part) for part in match.groups()) if match else None  # type: ignore[return-value]


def update_capable(agent_version: str | None) -> bool:
    """Only agents from 0.1.14 on know the update command and have the updater."""
    version = version_tuple(agent_version)
    return version is not None and version >= FIRST_UPDATABLE


def inspect_package(data: bytes) -> dict[str, Any]:
    """Describe a package, or raise ValueError saying what is wrong with it."""
    if not data:
        raise ValueError("package is empty")
    if len(data) > MAX_PACKAGE_BYTES:
        raise ValueError("package is larger than 32 MB")
    contents: dict[str, bytes] = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            members = archive.getmembers()
            if len(members) > MAX_FILES:
                raise ValueError("package has too many files")
            for member in members:
                if member.isdir():
                    continue
                name = member.name
                parts = name.split("/")
                if (
                    not member.isreg()
                    or name.startswith("/")
                    or "\\" in name
                    or ":" in name
                    or any(part in ("", ".", "..") for part in parts)
                    or name in contents
                ):
                    raise ValueError(f"package has an unsafe entry: {name!r}")
                if name not in ("manifest.json", "pyproject.toml", "requirements-device.txt") and not name.startswith("device/"):
                    raise ValueError(f"package has an unexpected file: {name!r}")
                total += member.size
                if total > MAX_UNPACKED_BYTES:
                    raise ValueError("package is too large when unpacked")
                contents[name] = archive.extractfile(member).read()  # type: ignore[union-attr]
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise ValueError("file is not a device update package") from exc

    try:
        manifest = json.loads(contents.pop("manifest.json").decode("utf-8"))
    except (KeyError, ValueError) as exc:
        raise ValueError("package has no usable manifest") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != 1 or not isinstance(manifest.get("files"), dict):
        raise ValueError("package manifest has an unknown format")
    if {name: hashlib.sha256(body).hexdigest() for name, body in contents.items()} != manifest["files"]:
        raise ValueError("package contents do not match its manifest")
    for required in REQUIRED:
        if required not in contents:
            raise ValueError(f"package is missing {required}")

    version = str(manifest.get("version") or "")
    declared = re.search(
        rb'^__version__\s*=\s*["\']([^"\']+)["\']',
        contents["device/agent/stream_agent/__init__.py"],
        re.MULTILINE,
    )
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or not declared or declared.group(1).decode() != version:
        raise ValueError("package version and the agent version inside it differ")
    if version_tuple(version) < FIRST_UPDATABLE:  # type: ignore[operator]
        raise ValueError("releases before 0.1.14 cannot be installed remotely")
    commit = manifest.get("commit")
    return {
        "version": version,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "file_count": len(contents),
        "commit": commit[:40] if isinstance(commit, str) else None,
    }
