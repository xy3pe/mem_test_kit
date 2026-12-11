"""Release identity and runtime-policy revision contracts.

Release identity is intentionally fail-closed: formal callers must pass a clean tracked Git
worktree and explicit deployment contract paths.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from mem_eval.common.contracts.serialization import (
    ContractError,
    canonical_sha256,
    require_sha256,
)
from mem_eval.common.contracts.specs import DeploymentContract, ProviderPolicy
from mem_eval.common.hashing import sha256_file


class ReleaseIdentityError(ContractError):
    """A clean, tracked release identity cannot be established."""


def _validate_git_commit(value: str, name: str) -> None:
    if not isinstance(value, str) or not 40 <= len(value) <= 64:
        raise ReleaseIdentityError(f"{name} must be a full Git SHA")
    if value.lower() != value:
        raise ReleaseIdentityError(f"{name} must be lowercase")
    try:
        int(value, 16)
    except ValueError as exc:
        raise ReleaseIdentityError(f"{name} must be hexadecimal") from exc


@dataclass(frozen=True)
class ReleaseIdentity:
    commit_sha: str
    sut_commit_sha: str
    release_contract_sha256: str
    dirty: bool = False

    def __post_init__(self) -> None:
        _validate_git_commit(self.commit_sha, "release commit_sha")
        _validate_git_commit(self.sut_commit_sha, "release sut_commit_sha")
        require_sha256(self.release_contract_sha256, "release contract sha256")
        if self.dirty:
            raise ReleaseIdentityError("formal release identity cannot be dirty")


def _run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise ReleaseIdentityError(f"cannot execute git: {exc}") from exc


def _validated_contract_path(raw_path: str) -> Path:
    if not isinstance(raw_path, str) or not raw_path or "\\" in raw_path:
        raise ReleaseIdentityError(
            "deployment contract paths must be non-empty POSIX relative paths"
        )
    path = PurePosixPath(raw_path)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ReleaseIdentityError(f"invalid deployment contract path: {raw_path}")
    return Path(*path.parts)


def _resolve_head_commit(root: Path, expected_commit: str | None) -> str:
    head_result = _run_git(root, "rev-parse", "--verify", "HEAD^{commit}")
    if head_result.returncode != 0:
        raise ReleaseIdentityError("repository has no resolvable HEAD commit")
    commit_sha = head_result.stdout.strip()
    _validate_git_commit(commit_sha, "HEAD commit")
    if expected_commit is not None:
        _validate_git_commit(expected_commit, "expected commit")
        known = _run_git(root, "cat-file", "-e", f"{expected_commit}^{{commit}}")
        if known.returncode != 0:
            raise ReleaseIdentityError(f"expected commit is unknown: {expected_commit}")
        if expected_commit != commit_sha:
            raise ReleaseIdentityError("expected commit does not match HEAD")
    return commit_sha


def _verify_clean_worktree(root: Path) -> None:
    status = _run_git(root, "status", "--porcelain", "--untracked-files=all")
    if status.returncode != 0:
        raise ReleaseIdentityError(f"cannot inspect Git worktree: {status.stderr.strip()}")
    if status.stdout:
        raise ReleaseIdentityError("formal release requires a clean Git worktree")


def _hash_tracked_contracts(root: Path, contract_paths: Iterable[str]) -> dict[str, str]:
    normalized_paths = sorted(
        {_validated_contract_path(path).as_posix() for path in contract_paths}
    )
    if not normalized_paths:
        raise ReleaseIdentityError("at least one deployment contract path is required")
    contract_hashes: dict[str, str] = {}
    for raw_path in normalized_paths:
        candidate = root / Path(raw_path)
        if not candidate.is_file():
            raise ReleaseIdentityError(f"deployment contract does not exist: {raw_path}")
        tracked = _run_git(root, "ls-files", "--error-unmatch", "--", raw_path)
        if tracked.returncode != 0:
            raise ReleaseIdentityError(f"deployment contract is not tracked by Git: {raw_path}")
        contract_hashes[raw_path] = sha256_file(candidate)
    return contract_hashes


def resolve_release_identity(
    repo_root: str | Path,
    contract_paths: Iterable[str],
    expected_commit: str | None = None,
    sut_commit_sha: str | None = None,
) -> ReleaseIdentity:
    """Resolve a clean formal identity from the actual Git repository."""
    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise ReleaseIdentityError(f"repository root does not exist: {repo_root}")
    commit_sha = _resolve_head_commit(root, expected_commit)
    if sut_commit_sha is None:
        raise ReleaseIdentityError("upstream SUT commit is required")
    _validate_git_commit(sut_commit_sha, "SUT commit")
    _verify_clean_worktree(root)
    contract_hashes = _hash_tracked_contracts(root, contract_paths)
    return ReleaseIdentity(
        commit_sha=commit_sha,
        sut_commit_sha=sut_commit_sha,
        release_contract_sha256=canonical_sha256(contract_hashes),
        dirty=False,
    )


def runtime_deployment_id(
    release_identity: ReleaseIdentity, deployment_contract: DeploymentContract
) -> str:
    """Hash release code plus non-hot deployment schema, and nothing transient."""
    if not isinstance(release_identity, ReleaseIdentity):
        raise ReleaseIdentityError("release_identity must be ReleaseIdentity")
    if not isinstance(deployment_contract, DeploymentContract):
        raise ReleaseIdentityError("deployment_contract must be DeploymentContract")
    return canonical_sha256(
        {
            "release_identity": release_identity,
            "deployment_contract": deployment_contract,
        }
    )


def runtime_policy_revision(provider_policy: ProviderPolicy) -> str:
    """Return the canonical revision of one provider's hot-updatable policy."""
    if not isinstance(provider_policy, ProviderPolicy):
        raise ReleaseIdentityError("provider_policy must be ProviderPolicy")
    return canonical_sha256(provider_policy)


__all__ = [
    "ReleaseIdentity",
    "ReleaseIdentityError",
    "resolve_release_identity",
    "runtime_deployment_id",
    "runtime_policy_revision",
]
