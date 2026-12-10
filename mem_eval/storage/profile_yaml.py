"""Content-addressed YAML files and immutable per-task configuration snapshots."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import yaml

from mem_eval.common.hashing import sha256_bytes

DIGEST = re.compile(r"[a-f0-9]{64}")
SNAPSHOT_FILE = re.compile(r"config-\d{8}T\d{12}Z-[a-f0-9]{12}\.yml")


def dump(doc: Any) -> str:
    """Serialize ``doc`` as canonical sorted UTF-8 YAML text."""
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=True, width=4096)


def digest(data: bytes) -> str:
    """Return lowercase hexadecimal SHA-256 digest of ``data``."""
    return sha256_bytes(data)


def write_once(path: Path, data: bytes) -> None:
    """Atomically publish immutable bytes using hard-link exclusivity."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            try:
                os.link(tmp, path)
            except FileExistsError as exc:
                if path.is_symlink() or path.read_bytes() != data:
                    raise ValueError("immutable profile config content conflict") from exc
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            tmp.unlink(missing_ok=True)


def store(folder: Path, doc: Any) -> str:
    """Write ``doc`` as ``<sha256>.yml`` under ``folder`` and return its SHA-256."""
    data = dump(doc).encode("utf-8")
    sha = digest(data)
    write_once(folder / f"{sha}.yml", data)
    return sha


def load(folder: Path, sha: str) -> Any:
    """Validate and load a content-addressed ``<sha256>.yml`` file."""
    if not isinstance(sha, str) or not DIGEST.fullmatch(sha):
        raise ValueError("invalid profile config SHA-256")
    path = folder / f"{sha}.yml"
    if path.is_symlink():
        raise ValueError("profile config must not be a symlink")
    data = path.read_bytes()
    if digest(data) != sha:
        raise ValueError("profile config checksum mismatch")
    return yaml.safe_load(data)


def freeze(folder: Path, name: str, doc: Any) -> dict[str, str]:
    """Create a timestamped immutable task configuration snapshot under ``folder``."""
    data = dump(doc).encode("utf-8")
    sha = digest(data)
    now = datetime.now(UTC)
    filename = f"config-{now:%Y%m%dT%H%M%S%fZ}-{sha[:12]}.yml"
    write_once(folder / filename, data)
    return {"file": filename, "name": name, "time": now.isoformat(), "sha256": sha}


def read_snapshot(folder: Path, ref: Mapping[str, Any]) -> bytes:
    """Verify filename pattern, non-symlink, and SHA-256 before returning snapshot bytes."""
    filename = str(ref.get("file", ""))
    if not SNAPSHOT_FILE.fullmatch(filename):
        raise ValueError("invalid task snapshot filename")
    path = folder / filename
    if path.is_symlink():
        raise ValueError("task snapshot must not be a symlink")
    data = path.read_bytes()
    if digest(data) != ref.get("sha256"):
        raise ValueError("task config snapshot checksum mismatch")
    return data


__all__ = [
    "DIGEST",
    "SNAPSHOT_FILE",
    "digest",
    "dump",
    "freeze",
    "load",
    "read_snapshot",
    "store",
    "write_once",
]
