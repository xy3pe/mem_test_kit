"""Materialize and fingerprint the code and semantics that define a method."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path, PurePosixPath

from mem_eval.common.contracts.serialization import (
    ContractError,
    canonical_sha256,
    require_sha256,
)
from mem_eval.common.contracts.specs import MethodManifest
from mem_eval.common.hashing import sha256_file


class MethodManifestError(ContractError):
    """A method source allowlist cannot be resolved or materialized."""


def _validate_relative_path(raw_path: str, *, label: str) -> Path:
    if not isinstance(raw_path, str) or not raw_path:
        raise MethodManifestError(f"{label} must be a non-empty repository-relative path")
    if "\\" in raw_path:
        raise MethodManifestError(f"{label} must use POSIX separators: {raw_path}")
    path = PurePosixPath(raw_path)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise MethodManifestError(f"{label} must not be absolute or traverse parents: {raw_path}")
    return Path(*path.parts)


def _is_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def materialize_method_sources(
    repo_root: str | Path, allowlist_paths: Iterable[str]
) -> dict[str, str]:
    """Hash the current contents of an explicit method-source allowlist."""
    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise MethodManifestError(f"repository root does not exist: {repo_root}")
    hashes: dict[str, str] = {}
    for raw_path in sorted(allowlist_paths):
        relative = _validate_relative_path(raw_path, label="method source")
        candidate = (root / relative).resolve()
        if not _is_within(root, candidate):
            raise MethodManifestError(f"method source escapes repository root: {raw_path}")
        if not candidate.is_file():
            raise MethodManifestError(f"method source does not exist: {raw_path}")
        digest = sha256_file(candidate)
        hashes[PurePosixPath(*relative.parts).as_posix()] = f"sha256:{digest}"
    if not hashes:
        raise MethodManifestError("method source allowlist cannot be empty")
    return hashes


def _validated_code_allowlist(code_allowlist: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(code_allowlist, Mapping) or not code_allowlist:
        raise MethodManifestError("materialized method manifest requires code_allowlist")
    result: dict[str, str] = {}
    for raw_path, raw_hash in code_allowlist.items():
        _validate_relative_path(raw_path, label="method source")
        if not isinstance(raw_hash, str) or not raw_hash.startswith("sha256:"):
            raise MethodManifestError(f"invalid method source hash for {raw_path}")
        digest = raw_hash.removeprefix("sha256:")
        try:
            require_sha256(digest, f"method source hash for {raw_path}")
        except ContractError as exc:
            raise MethodManifestError(str(exc)) from exc
        result[raw_path] = raw_hash
    return result


def materialize_method_manifest(manifest: MethodManifest, repo_root: str | Path) -> MethodManifest:
    """Return a manifest whose allowlist hashes match the specified working tree."""
    if not isinstance(manifest, MethodManifest):
        raise MethodManifestError("manifest must be a MethodManifest")
    allowlist = _validated_code_allowlist(manifest.code_allowlist)
    return replace(
        manifest,
        code_allowlist=materialize_method_sources(repo_root, allowlist.keys()),
    )


def method_fingerprint(manifest: MethodManifest) -> str:
    """Hash only the fully materialized methodology manifest."""
    if not isinstance(manifest, MethodManifest):
        raise MethodManifestError("manifest must be a MethodManifest")
    _validated_code_allowlist(manifest.code_allowlist)
    return canonical_sha256(manifest)


__all__ = [
    "MethodManifestError",
    "materialize_method_manifest",
    "materialize_method_sources",
    "method_fingerprint",
]
