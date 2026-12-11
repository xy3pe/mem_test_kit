"""Immutable, content-addressed artifact files with atomic publication."""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Any

from mem_eval.common.contracts.serialization import ContractError, canonical_json_bytes
from mem_eval.common.contracts.specs import ArtifactRef
from mem_eval.common.hashing import sha256_bytes, sha256_file


class ArtifactError(ContractError):
    """Base error for artifact path or publication failures."""


class ArtifactIntegrityError(ArtifactError):
    """An artifact is missing or differs from its declared metadata."""


class ArtifactStore:
    """Store immutable artifacts beneath one fixed root directory."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        if not self.root.is_dir():
            raise ArtifactError(f"artifact root is not a directory: {root}")

    def _resolve_relative(self, relative_path: str) -> tuple[Path, str]:
        if not isinstance(relative_path, str) or not relative_path:
            raise ArtifactError("artifact path must be a non-empty relative path")
        if "\\" in relative_path:
            raise ArtifactError("artifact path must use POSIX separators")
        pure = PurePosixPath(relative_path)
        if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
            raise ArtifactError(f"artifact path escapes store root: {relative_path}")
        candidate = self.root.joinpath(*pure.parts)
        try:
            candidate.resolve().relative_to(self.root)
        except ValueError as exc:
            raise ArtifactError(f"artifact path escapes store root: {relative_path}") from exc
        return candidate, pure.as_posix()

    def put_bytes(
        self, relative_path: str, data: bytes, media_type: str = "application/octet-stream"
    ) -> ArtifactRef:
        """Publish bytes atomically and refuse to replace an existing artifact."""
        if not isinstance(data, bytes):
            raise ArtifactError("artifact bytes payload must be bytes")
        target, normalized = self._resolve_relative(relative_path)
        if target.exists():
            raise ArtifactIntegrityError(f"artifact already exists: {normalized}")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            descriptor, raw_temporary = tempfile.mkstemp(
                prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
            )
            temporary_path = Path(raw_temporary)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            digest = sha256_bytes(data)
            if target.exists():
                raise ArtifactIntegrityError(f"artifact already exists: {normalized}")
            os.replace(temporary_path, target)
            temporary_path = None
            directory_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception:
            if temporary_path is not None:
                with suppress(FileNotFoundError):
                    temporary_path.unlink()
            raise
        return ArtifactRef(path=normalized, sha256=digest, size=len(data), media_type=media_type)

    def put_json(self, relative_path: str, value: Any) -> ArtifactRef:
        return self.put_bytes(
            relative_path,
            canonical_json_bytes(value) + b"\n",
            media_type="application/json",
        )

    def validate(self, ref: ArtifactRef) -> None:
        if not isinstance(ref, ArtifactRef):
            raise ArtifactError("artifact ref must be ArtifactRef")
        target, _ = self._resolve_relative(ref.path)
        if not target.is_file():
            raise ArtifactIntegrityError(f"artifact is missing: {ref.path}")
        size = target.stat().st_size
        if size != ref.size:
            raise ArtifactIntegrityError(
                f"artifact size mismatch for {ref.path}: expected {ref.size}, got {size}"
            )
        digest = sha256_file(target)
        if digest != ref.sha256:
            raise ArtifactIntegrityError(f"artifact hash mismatch for {ref.path}")

    def read_json(self, ref: ArtifactRef) -> Any:
        """Validate and decode one immutable JSON artifact."""
        self.validate(ref)
        target, _ = self._resolve_relative(ref.path)
        try:
            return json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ArtifactIntegrityError(f"artifact is not valid JSON: {ref.path}") from exc

    # ArtifactStorePort compatibility helpers
    def write_artifact(self, key: str, data: bytes) -> str:
        return self.put_bytes(key, data).sha256

    def read_artifact(self, key: str) -> bytes:
        target, _ = self._resolve_relative(key)
        if not target.is_file():
            raise ArtifactIntegrityError(f"artifact is missing: {key}")
        return target.read_bytes()


__all__ = ["ArtifactError", "ArtifactIntegrityError", "ArtifactStore"]
