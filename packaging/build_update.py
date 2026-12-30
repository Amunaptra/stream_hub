#!/usr/bin/env python3
"""Build the package the Hub hands to devices for a remote update.

    python packaging/build_update.py [--rev main] [--output-dir dist]

The package holds exactly what a git revision contains: device/, pyproject.toml
and requirements-device.txt, plus a manifest with every file's SHA-256. Building
the same revision twice gives the same bytes, so the digest identifies a release.
Uncommitted changes never reach a package.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_PATHS = ("device", "pyproject.toml", "requirements-device.txt")
VERSION_FILE = "device/agent/stream_agent/__init__.py"


def pack(files: dict[str, bytes], version: str, *, commit: str | None = None,
         executable: frozenset[str] = frozenset()) -> bytes:
    """Deterministic gzip tar of `files` with a manifest in front."""
    manifest = {
        "format": 1,
        "version": version,
        "commit": commit,
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in sorted(files.items())},
    }
    entries = {"manifest.json": (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")}
    entries.update(sorted(files.items()))
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name in executable else 0o644
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            archive.addfile(info, io.BytesIO(data))
    packed = io.BytesIO()
    with gzip.GzipFile(fileobj=packed, mode="wb", mtime=0, filename="") as stream:
        stream.write(raw.getvalue())
    return packed.getvalue()


def read_revision(rev: str, repo: Path = ROOT) -> tuple[dict[str, bytes], frozenset[str], str]:
    """Files of one git revision, the executable ones, and the commit id."""
    def git(*arguments: str) -> bytes:
        return subprocess.run(["git", "-C", str(repo), *arguments], check=True, capture_output=True).stdout

    commit = git("rev-parse", f"{rev}^{{commit}}").decode().strip()
    files: dict[str, bytes] = {}
    executable = set()
    # The package must hold the bytes git stores, whatever line-ending
    # conversion this machine applies to its own working copy.
    exact = ("-c", "core.autocrlf=false", "-c", "core.eol=lf")
    with tarfile.open(fileobj=io.BytesIO(git(*exact, "archive", "--format=tar", commit, *PACKAGE_PATHS))) as archive:
        for member in archive.getmembers():
            if not member.isreg():
                continue
            files[member.name] = archive.extractfile(member).read()  # type: ignore[union-attr]
            if member.mode & 0o111:
                executable.add(member.name)
    return files, frozenset(executable), commit


def release_version(files: dict[str, bytes]) -> str:
    match = re.search(rb'^__version__\s*=\s*["\'](\d+\.\d+\.\d+)["\']', files.get(VERSION_FILE, b""), re.MULTILINE)
    if not match:
        raise SystemExit(f"no release version in {VERSION_FILE}")
    return match.group(1).decode()


def build(rev: str, output_dir: Path, repo: Path = ROOT) -> tuple[Path, str, str]:
    files, executable, commit = read_revision(rev, repo)
    version = release_version(files)
    package = pack(files, version, commit=commit, executable=executable)
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"stream-hub-device-{version}.tar.gz"
    target.write_bytes(package)
    return target, version, hashlib.sha256(package).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rev", default="HEAD", help="git revision to package (default: HEAD)")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    arguments = parser.parse_args()
    target, version, digest = build(arguments.rev, arguments.output_dir)
    print(f"{target}\nversion {version}\nsha256  {digest}\nsize    {target.stat().st_size}")


if __name__ == "__main__":
    sys.exit(main())
