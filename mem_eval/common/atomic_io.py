"""Atomic file writes (flush + fsync + os.replace) and advisory file locks."""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any


def ensure_readable_dir(path: str | Path) -> Path:
    """Create ``path`` if needed and force ``0o755`` so readers survive strict service umasks."""
    target = Path(path)
    if not target.parent.exists():
        ensure_readable_dir(target.parent)
    target.mkdir(exist_ok=True)
    if target.stat().st_mode & 0o777 != 0o755:
        target.chmod(0o755)
    return target


@contextmanager
def file_lock(path: str | Path, *, non_blocking: bool = False) -> Iterator[None]:
    """Acquire an exclusive advisory lock on ``path`` using ``fcntl.flock``."""
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0)
    with lock_path.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), flags)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def atomic_write_bytes(path: str | Path, data: bytes, *, mode: int | None = None) -> None:
    """Atomically write ``data`` to ``path`` via a same-directory temp file and fsync."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with NamedTemporaryFile("wb", dir=target.parent, delete=False) as handle:
            tmp_name = handle.name
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    except BaseException:
        if tmp_name is not None:
            with suppress(OSError):
                os.unlink(tmp_name)
        raise


def atomic_write_text(
    path: str | Path,
    text: str,
    *,
    mode: int | None = None,
) -> None:
    """Atomically write UTF-8 ``text`` to ``path``."""
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def atomic_write_json(
    path: str | Path,
    payload: Any,
    *,
    indent: int | None = 2,
    sort_keys: bool = False,
    mode: int | None = None,
) -> None:
    """Atomically serialize ``payload`` as strict UTF-8 JSON with trailing newline."""
    rendered = json.dumps(
        payload,
        ensure_ascii=False,
        indent=indent,
        sort_keys=sort_keys,
        allow_nan=False,
    )
    atomic_write_text(path, f"{rendered}\n", mode=mode)
