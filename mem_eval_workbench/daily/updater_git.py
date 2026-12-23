"""Git fetch/checkout and virtualenv reinstall primitives for ``updater.py``."""

from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SUT_SAFETY_PINS = (
    "setuptools<81",
    "pymilvus==2.4.13",
    "marshmallow<4",
    "redis>=5,<6",
    "elasticsearch>=8,<9",
)

_DETERMINISTIC_FETCH_ERROR_PATTERNS = (
    "couldn't find remote ref",
    "could not find remote ref",
    "authentication failed",
    "permission denied",
    "repository not found",
    "not a git repository",
    "does not appear to be a git repository",
    "could not read username",
    "invalid username or password",
    "terminal prompts disabled",
    "the requested url returned error: 401",
    "the requested url returned error: 403",
    "the requested url returned error: 404",
)

_TRANSIENT_FETCH_ERROR_PATTERNS = (
    "failed to connect",
    "couldn't connect to server",
    "could not connect to server",
    "timed out",
    "timeout",
    "could not resolve host",
    "temporary failure in name resolution",
    "connection reset",
    "connection refused",
    "connection closed",
    "network is unreachable",
    "no route to host",
    "low speed",
    "less than",
    "early eof",
    "unexpected eof",
    "expected flush",
    "remote end hung up",
    "invalid packet line",
    "bad line length",
    "empty reply from server",
    "unexpected disconnect",
    "rpc failed",
    "recv failure",
    "send failure",
    "broken pipe",
    "http/2",
    "http2 framing layer",
    "ssl",
    "tls",
    "gnutls",
    "the requested url returned error: 500",
    "the requested url returned error: 502",
    "the requested url returned error: 503",
    "the requested url returned error: 504",
)

_PYPI_TRANSIENT_TOKENS = (
    "failed to fetch",
    "connection",
    "timed out",
    "timeout",
    "dns",
    "network",
    "502",
    "503",
    "504",
)


class RemoteFetchError(RuntimeError):
    """Raised when remote git fetch fails due to a transient network/timeout error."""


@dataclass(frozen=True)
class RepoUpdateSpec:
    """Parameters for updating one detached git repository."""

    label: str
    repo_url: str
    branch: str
    apply: bool
    allow_stale_on_fetch_error: bool = False


def default_run_cmd(
    cmd: Sequence[str], *, cwd: Path | None = None, timeout: float = 180.0
) -> subprocess.CompletedProcess[str]:
    """Run an external command capturing output and returning exit 124 on timeout."""
    try:
        return subprocess.run(
            list(cmd),
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            list(cmd),
            124,
            stdout=(exc.stdout or "") if isinstance(exc.stdout, str) else "",
            stderr=f"Command timed out after {timeout:.0f}s: {' '.join(cmd)}",
        )


def _git(
    repo: Path,
    *args: str,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
) -> subprocess.CompletedProcess[str]:
    return run_cmd(["git", "-C", str(repo), *args])


def _is_transient_fetch_error(proc: subprocess.CompletedProcess[str]) -> bool:
    if proc.returncode == 124:
        return True
    detail = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
    if any(pat in detail for pat in _DETERMINISTIC_FETCH_ERROR_PATTERNS):
        return False
    return any(pat in detail for pat in _TRANSIENT_FETCH_ERROR_PATTERNS)


def _git_fetch_with_retry(
    repo: Path,
    *fetch_args: str,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
    attempts: int = 3,
) -> subprocess.CompletedProcess[str]:
    last: subprocess.CompletedProcess[str] | None = None
    total = max(1, attempts)
    for idx in range(1, total + 1):
        http_opts = [
            "-c",
            "http.connectTimeout=20",
            "-c",
            "http.lowSpeedLimit=100",
            "-c",
            "http.lowSpeedTime=45",
        ]
        if idx > 1:
            http_opts += ["-c", "http.version=HTTP/1.1"]
        proc = run_cmd(["git", "-C", str(repo), *http_opts, "fetch", *fetch_args])
        if proc.returncode == 0:
            return proc
        last = proc
        if not _is_transient_fetch_error(proc):
            return proc
        if idx < total:
            time.sleep(min(5, idx * 2))
    if last is None:
        raise RuntimeError("git fetch did not execute")
    return last


def _require_ok(proc: subprocess.CompletedProcess[str], label: str) -> str:
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise RuntimeError(f"{label} failed: {detail}")
    return (proc.stdout or "").strip()


def _require_fetch_ok(proc: subprocess.CompletedProcess[str], label: str) -> str:
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        if _is_transient_fetch_error(proc):
            raise RemoteFetchError(f"{label} failed: {detail}")
        raise RuntimeError(f"{label} failed: {detail}")
    return (proc.stdout or "").strip()


def _check_clean_tracked(
    repo: Path,
    *,
    label: str,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    out = _require_ok(
        _git(repo, "status", "--porcelain", "--untracked-files=no", run_cmd=run_cmd),
        f"{label} git status",
    )
    if out.strip():
        first_line = out.strip().splitlines()[0]
        raise RuntimeError(
            f"{label} has uncommitted tracked changes ({first_line}); refusing to overwrite"
        )


def _git_head_sha(repo: Path, *, run_cmd: Callable[..., subprocess.CompletedProcess[str]]) -> str:
    return _require_ok(_git(repo, "rev-parse", "HEAD", run_cmd=run_cmd), "git rev-parse HEAD")


def _resolve_remote_default_ref(
    repo: Path,
    *,
    explicit_branch: str,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[str, str]:
    if explicit_branch:
        ref = f"origin/{explicit_branch}"
        _require_fetch_ok(
            _git_fetch_with_retry(repo, "origin", explicit_branch, run_cmd=run_cmd),
            f"git fetch origin {explicit_branch}",
        )
        _require_ok(
            _git(repo, "rev-parse", "--verify", ref, run_cmd=run_cmd), f"git rev-parse {ref}"
        )
        return explicit_branch, ref

    _require_fetch_ok(_git_fetch_with_retry(repo, "origin", run_cmd=run_cmd), "git fetch origin")
    sym = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", run_cmd=run_cmd)
    if sym.returncode == 0 and (sym.stdout or "").strip():
        ref = sym.stdout.strip()
        return ref.removeprefix("origin/"), ref

    for candidate in ("main", "master"):
        ref = f"origin/{candidate}"
        if _git(repo, "rev-parse", "--verify", ref, run_cmd=run_cmd).returncode == 0:
            return candidate, ref

    raise RuntimeError(
        f"Unable to determine default remote branch for {repo} "
        "(no origin/HEAD, origin/main, or origin/master)"
    )


def update_kit_repo(
    kit_dir: Path,
    *,
    branch: str,
    apply: bool,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
    allow_stale_on_fetch_error: bool = False,
) -> dict[str, Any]:
    """Fast-forward a clean ``mem_test_kit`` checkout to the latest remote commit."""
    info: dict[str, Any] = {
        "repo": str(kit_dir),
        "branch": branch,
        "old_sha": "",
        "new_sha": "",
        "updated": False,
        "status": "skipped",
    }
    if not (kit_dir / ".git").exists():
        raise RuntimeError(f"mem_test_kit is not a git repository: {kit_dir}")
    _check_clean_tracked(kit_dir, label="mem_test_kit", run_cmd=run_cmd)
    old_sha = _git_head_sha(kit_dir, run_cmd=run_cmd)
    info["old_sha"] = old_sha

    sym = _git(kit_dir, "symbolic-ref", "--short", "HEAD", run_cmd=run_cmd)
    current_branch = sym.stdout.strip() if sym.returncode == 0 else ""
    target_branch = branch or current_branch
    try:
        resolved_branch, target_ref = _resolve_remote_default_ref(
            kit_dir, explicit_branch=target_branch, run_cmd=run_cmd
        )
    except RemoteFetchError as exc:
        if not allow_stale_on_fetch_error:
            raise
        info.update(
            branch=target_branch, new_sha=old_sha, status="stale_fetch_failed", warning=str(exc)
        )
        return info

    info["branch"] = resolved_branch
    target_sha = _require_ok(
        _git(kit_dir, "rev-parse", target_ref, run_cmd=run_cmd),
        f"mem_test_kit rev-parse {target_ref}",
    )
    info["new_sha"] = target_sha
    if old_sha == target_sha:
        info["status"] = "up_to_date"
        return info
    if not apply:
        info["updated"] = True
        info["status"] = "would_update"
        return info

    if current_branch and current_branch == resolved_branch:
        merge_proc = _git(kit_dir, "merge", "--ff-only", target_ref, run_cmd=run_cmd)
        if merge_proc.returncode != 0:
            shallow = _git(kit_dir, "rev-parse", "--is-shallow-repository", run_cmd=run_cmd)
            if shallow.returncode == 0 and (shallow.stdout or "").strip() == "true":
                _require_ok(
                    _git(kit_dir, "reset", "--hard", target_ref, run_cmd=run_cmd),
                    f"mem_test_kit reset --hard {target_ref}",
                )
            else:
                _require_ok(merge_proc, f"mem_test_kit merge --ff-only {target_ref}")
    else:
        _require_ok(
            _git(kit_dir, "checkout", "--detach", target_ref, run_cmd=run_cmd),
            f"mem_test_kit checkout --detach {target_ref}",
        )
    info["updated"] = True
    info["status"] = "updated"
    return info


def _clone_detached_repo(
    repo_dir: Path,
    spec: RepoUpdateSpec,
    info: dict[str, Any],
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
) -> dict[str, Any]:
    if not spec.repo_url:
        raise RuntimeError(f"{spec.label} repository missing and no URL configured: {repo_dir}")
    if not spec.apply:
        info["updated"] = True
        info["status"] = "would_clone"
        return info
    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    clone_cmd = ["git", "clone"]
    if spec.branch:
        clone_cmd.extend(["--branch", spec.branch])
    clone_cmd.extend([spec.repo_url, str(repo_dir)])
    _require_ok(run_cmd(clone_cmd), f"{spec.label} git clone")
    resolved_branch, target_ref = _resolve_remote_default_ref(
        repo_dir, explicit_branch=spec.branch, run_cmd=run_cmd
    )
    _require_ok(
        _git(repo_dir, "checkout", "--detach", target_ref, run_cmd=run_cmd),
        f"{spec.label} checkout --detach {target_ref}",
    )
    info.update(
        branch=resolved_branch,
        new_sha=_git_head_sha(repo_dir, run_cmd=run_cmd),
        updated=True,
        status="cloned",
    )
    return info


def update_detached_repo(
    repo_dir: Path,
    spec: RepoUpdateSpec,
    *,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
) -> dict[str, Any]:
    """Clone or fast-forward a detached checkout to the latest remote branch commit."""
    info: dict[str, Any] = {
        "repo": str(repo_dir),
        "url": spec.repo_url,
        "branch": spec.branch,
        "old_sha": "",
        "new_sha": "",
        "updated": False,
        "status": "skipped",
    }
    if not (repo_dir / ".git").exists():
        return _clone_detached_repo(repo_dir, spec, info, run_cmd)

    _check_clean_tracked(repo_dir, label=spec.label, run_cmd=run_cmd)
    old_sha = _git_head_sha(repo_dir, run_cmd=run_cmd)
    info["old_sha"] = old_sha
    try:
        resolved_branch, target_ref = _resolve_remote_default_ref(
            repo_dir, explicit_branch=spec.branch, run_cmd=run_cmd
        )
    except RemoteFetchError as exc:
        if not spec.allow_stale_on_fetch_error:
            raise
        info.update(new_sha=old_sha, status="stale_fetch_failed", warning=str(exc))
        return info

    info["branch"] = resolved_branch
    target_sha = _require_ok(
        _git(repo_dir, "rev-parse", target_ref, run_cmd=run_cmd),
        f"{spec.label} rev-parse {target_ref}",
    )
    info["new_sha"] = target_sha
    if old_sha == target_sha:
        info["status"] = "up_to_date"
        return info
    if not spec.apply:
        info["updated"] = True
        info["status"] = "would_update"
        return info

    _require_ok(
        _git(repo_dir, "checkout", "--detach", target_ref, run_cmd=run_cmd),
        f"{spec.label} checkout --detach {target_ref}",
    )
    info["updated"] = True
    info["status"] = "updated"
    return info


def reinstall_sut_in_venv(
    sut_dir: Path,
    venv_python: Path,
    *,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
) -> str | None:
    """Reinstall ``JiuwenMemory`` into ``venv_python`` with offline fallback on transient errors."""
    if not venv_python.is_file():
        raise RuntimeError(
            f"Virtualenv python not found at {venv_python}; run environment setup first"
        )
    uv_bin = shutil.which("uv")
    if uv_bin:
        cmd = [
            uv_bin,
            "pip",
            "install",
            "--python",
            str(venv_python),
            "--reinstall-package",
            "JiuwenMemory",
            str(sut_dir),
            *_SUT_SAFETY_PINS,
        ]
    else:
        cmd = [
            str(venv_python),
            "-m",
            "pip",
            "install",
            "--upgrade",
            "--force-reinstall",
            "--no-deps",
            str(sut_dir),
        ]
    proc = run_cmd(cmd)
    if proc.returncode != 0 and uv_bin:
        detail = (proc.stderr or proc.stdout or "").lower()
        if any(token in detail for token in _PYPI_TRANSIENT_TOKENS):
            offline_cmd = [
                uv_bin,
                "pip",
                "install",
                "--offline",
                "--no-deps",
                "--python",
                str(venv_python),
                "--reinstall-package",
                "JiuwenMemory",
                str(sut_dir),
            ]
            if run_cmd(offline_cmd).returncode == 0:
                excerpt = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:200]
                return (
                    "sut venv reinstall fell back to --offline --no-deps after transient PyPI "
                    f"error: {excerpt}"
                )
    _require_ok(proc, "reinstall JiuwenMemory into venv")
    return None


__all__ = [
    "RemoteFetchError",
    "RepoUpdateSpec",
    "default_run_cmd",
    "reinstall_sut_in_venv",
    "update_detached_repo",
    "update_kit_repo",
]
