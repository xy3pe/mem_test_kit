"""Fail-closed daily repository updater for mem_test_kit, agent-memory SUT, and competitors.

Updates tracked repositories before ``daily.sh run`` while holding the shared
``.daily-suite.lock`` so it never races with active evaluation or retention prune jobs:

1. ``mem_test_kit`` (``MINI8_KIT``): fast-forwards clean working tree on configured/current branch.
2. ``agent-memory`` (``MINI8_SUT``): fetches ``MINI8_SUT_BRANCH`` (default ``mem2.0``), detaches to
   ``origin/<branch>``, and reinstalls ``JiuwenMemory`` into ``$MINI8_WORK/venv`` when the commit
   SHA changes (or ``--force-reinstall`` is passed).
3. Enabled competitor repositories from ``daily_suite.yml`` (e.g. ``Resurface``, ``mnemotree``):
   clones if absent, fetches ``origin``, and detaches to the latest remote default-branch commit.

Any dirty tracked file, git failure, or venv reinstall failure fails closed and is reported in
``errors`` so scheduled runs never silently evaluate stale code as today's latest commit.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from suite_config import DailySuiteConfig


class _RemoteFetchError(RuntimeError):
    """Raised when remote git fetch fails (transient network/timeout error)."""

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_SUT_REPO = "https://gitcode.com/openJiuwen/agent-memory.git"
DEFAULT_SUT_BRANCH = "mem2.0"

# Keep core storage/SDK dependency pins aligned with setup.sh when reinstalling JiuwenMemory.
_SUT_SAFETY_PINS = (
    "setuptools<81",
    "pymilvus==2.4.13",
    "marshmallow<4",
    "redis>=5,<6",
    "elasticsearch>=8,<9",
)


def _env_flag(environ: Mapping[str, str], name: str, default: bool) -> bool:
    raw = str(environ.get(name, "")).strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean for {name}: {raw!r}")


def _default_run_cmd(
    cmd: Sequence[str], *, cwd: Path | None = None, timeout: float = 180.0
) -> subprocess.CompletedProcess[str]:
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
    "unexpected disconnect",
    "recv failure",
    "broken pipe",
    "http2 framing layer",
    "ssl",
    "tls",
    "gnutls",
    "the requested url returned error: 500",
    "the requested url returned error: 502",
    "the requested url returned error: 503",
    "the requested url returned error: 504",
)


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
    for idx in range(1, max(1, attempts) + 1):
        proc = run_cmd(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "http.connectTimeout=20",
                "-c",
                "http.lowSpeedLimit=1000",
                "-c",
                "http.lowSpeedTime=25",
                "fetch",
                *fetch_args,
            ]
        )
        if proc.returncode == 0:
            return proc
        last = proc
        if not _is_transient_fetch_error(proc):
            return proc
        if idx < attempts:
            time.sleep(min(5, idx * 2))
    assert last is not None
    return last


def _require_ok(proc: subprocess.CompletedProcess[str], label: str) -> str:
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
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


def _git_head_sha(
    repo: Path,
    *,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
) -> str:
    return _require_ok(_git(repo, "rev-parse", "HEAD", run_cmd=run_cmd), "git rev-parse HEAD")


def _require_fetch_ok(proc: subprocess.CompletedProcess[str], label: str) -> str:
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        if _is_transient_fetch_error(proc):
            raise _RemoteFetchError(f"{label} failed: {detail}")
        raise RuntimeError(f"{label} failed: {detail}")
    return (proc.stdout or "").strip()


def _resolve_remote_default_ref(
    repo: Path,
    *,
    explicit_branch: str,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[str, str]:
    """Return ``(branch_name, remote_ref)`` after fetching ``origin``."""
    if explicit_branch:
        ref = f"origin/{explicit_branch}"
        _require_fetch_ok(
            _git_fetch_with_retry(repo, "origin", explicit_branch, run_cmd=run_cmd),
            f"git fetch origin {explicit_branch}",
        )
        _require_ok(
            _git(repo, "rev-parse", "--verify", ref, run_cmd=run_cmd),
            f"git rev-parse {ref}",
        )
        return explicit_branch, ref

    _require_fetch_ok(
        _git_fetch_with_retry(repo, "origin", run_cmd=run_cmd), "git fetch origin"
    )
    sym = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", run_cmd=run_cmd)
    if sym.returncode == 0 and (sym.stdout or "").strip():
        ref = sym.stdout.strip()
        branch = ref.removeprefix("origin/")
        return branch, ref

    for candidate in ("main", "master"):
        ref = f"origin/{candidate}"
        chk = _git(repo, "rev-parse", "--verify", ref, run_cmd=run_cmd)
        if chk.returncode == 0:
            return candidate, ref

    raise RuntimeError(
        f"Unable to determine default remote branch for {repo} (no origin/HEAD, origin/main, or origin/master)"
    )


def _update_kit_repo(
    kit_dir: Path,
    *,
    branch: str,
    apply: bool,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
    allow_stale_on_fetch_error: bool = False,
) -> dict[str, Any]:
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
    except _RemoteFetchError as exc:
        if not allow_stale_on_fetch_error:
            raise
        info["branch"] = target_branch
        info["new_sha"] = old_sha
        info["status"] = "stale_fetch_failed"
        info["warning"] = str(exc)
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
            shallow = _git(
                kit_dir, "rev-parse", "--is-shallow-repository", run_cmd=run_cmd
            )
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


def _update_detached_repo(
    repo_dir: Path,
    *,
    label: str,
    repo_url: str,
    branch: str,
    apply: bool,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
    allow_stale_on_fetch_error: bool = False,
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "repo": str(repo_dir),
        "url": repo_url,
        "branch": branch,
        "old_sha": "",
        "new_sha": "",
        "updated": False,
        "status": "skipped",
    }

    if not (repo_dir / ".git").exists():
        if not repo_url:
            raise RuntimeError(f"{label} repository missing and no URL configured: {repo_dir}")
        if not apply:
            info["updated"] = True
            info["status"] = "would_clone"
            return info
        repo_dir.parent.mkdir(parents=True, exist_ok=True)
        clone_cmd = ["git", "clone"]
        if branch:
            clone_cmd.extend(["--branch", branch])
        clone_cmd.extend([repo_url, str(repo_dir)])
        _require_ok(run_cmd(clone_cmd), f"{label} git clone")
        resolved_branch, target_ref = _resolve_remote_default_ref(
            repo_dir, explicit_branch=branch, run_cmd=run_cmd
        )
        _require_ok(
            _git(repo_dir, "checkout", "--detach", target_ref, run_cmd=run_cmd),
            f"{label} checkout --detach {target_ref}",
        )
        info["branch"] = resolved_branch
        info["new_sha"] = _git_head_sha(repo_dir, run_cmd=run_cmd)
        info["updated"] = True
        info["status"] = "cloned"
        return info

    _check_clean_tracked(repo_dir, label=label, run_cmd=run_cmd)
    old_sha = _git_head_sha(repo_dir, run_cmd=run_cmd)
    info["old_sha"] = old_sha

    try:
        resolved_branch, target_ref = _resolve_remote_default_ref(
            repo_dir, explicit_branch=branch, run_cmd=run_cmd
        )
    except _RemoteFetchError as exc:
        if not allow_stale_on_fetch_error:
            raise
        info["new_sha"] = old_sha
        info["status"] = "stale_fetch_failed"
        info["warning"] = str(exc)
        return info
    info["branch"] = resolved_branch
    target_sha = _require_ok(
        _git(repo_dir, "rev-parse", target_ref, run_cmd=run_cmd),
        f"{label} rev-parse {target_ref}",
    )
    info["new_sha"] = target_sha

    if old_sha == target_sha:
        info["status"] = "up_to_date"
        return info

    if not apply:
        info["updated"] = True
        info["status"] = "would_update"
        return info

    _require_ok(
        _git(repo_dir, "checkout", "--detach", target_ref, run_cmd=run_cmd),
        f"{label} checkout --detach {target_ref}",
    )
    info["updated"] = True
    info["status"] = "updated"
    return info


def _reinstall_sut_in_venv(
    sut_dir: Path,
    venv_python: Path,
    *,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
) -> str | None:
    if not venv_python.is_file():
        raise RuntimeError(
            f"Virtualenv python not found at {venv_python}; run `bash local-mini8/setup.sh install` first"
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
        if any(
            token in detail
            for token in (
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
        ):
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
            offline_proc = run_cmd(offline_cmd)
            if offline_proc.returncode == 0:
                return (
                    "sut venv reinstall fell back to --offline --no-deps after transient PyPI error: "
                    + (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:200]
                )
    _require_ok(proc, "reinstall JiuwenMemory into venv")
    return None


def update_repositories(
    *,
    suite: DailySuiteConfig,
    reports_root: str | Path,
    apply: bool = True,
    update_kit: bool | None = None,
    update_sut: bool | None = None,
    update_competitors: bool | None = None,
    kit_dir: str | Path | None = None,
    sut_dir: str | Path | None = None,
    work_dir: str | Path | None = None,
    kit_branch: str | None = None,
    sut_branch: str | None = None,
    sut_repo_url: str | None = None,
    force_reinstall: bool = False,
    allow_stale_non_sut: bool = False,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Update mem_test_kit, agent-memory SUT, and enabled competitor repos under global lock."""
    exec_cmd = run_cmd or _default_run_cmd
    environ = env if env is not None else os.environ

    def _get(name: str, default: str = "") -> str:
        return str(environ.get(name, default)).strip()

    do_kit = (
        update_kit
        if update_kit is not None
        else _env_flag(environ, "DAILY_UPDATE_KIT", True)
    )
    do_sut = (
        update_sut
        if update_sut is not None
        else _env_flag(environ, "DAILY_UPDATE_SUT", True)
    )
    do_comp = (
        update_competitors
        if update_competitors is not None
        else _env_flag(environ, "DAILY_UPDATE_COMPETITORS", True)
    )
    degrade_non_sut = bool(allow_stale_non_sut)

    root = Path(reports_root).resolve()
    bench_root = Path(
        _get("DAILY_BENCH_ROOT", "/Volumes/data1/agent-memory-daily-bench")
    )
    resolved_work = Path(
        work_dir or _get("MINI8_WORK") or (bench_root / "env")
    ).resolve()
    resolved_kit = Path(kit_dir or _get("MINI8_KIT") or HERE.parent).resolve()
    resolved_sut = Path(
        sut_dir or _get("MINI8_SUT") or (resolved_work / "sut")
    ).resolve()
    resolved_kit_branch = (
        kit_branch if kit_branch is not None else _get("DAILY_KIT_BRANCH", "")
    )
    resolved_sut_branch = (
        sut_branch
        if sut_branch is not None
        else (_get("MINI8_SUT_BRANCH") or DEFAULT_SUT_BRANCH)
    )
    resolved_sut_url = (
        sut_repo_url
        if sut_repo_url is not None
        else (_get("MINI8_SUT_REPO") or DEFAULT_SUT_REPO)
    )

    summary: dict[str, Any] = {
        "schema_version": 1,
        "mode": "apply" if apply else "dry_run",
        "ok": True,
        "updated_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "kit": None,
        "sut": None,
        "competitors": [],
        "warnings": [],
        "errors": [],
    }

    with ExitStack() as stack:
        if apply:
            root.mkdir(parents=True, exist_ok=True)
            lock_path = root / ".daily-suite.lock"
            lock_handle = stack.enter_context(lock_path.open("a"))
            try:
                fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit(
                    f"Another daily suite run, prune, or update is already active ({lock_path})"
                )
        else:
            stack.enter_context(nullcontext())

        if do_kit:
            try:
                kit_res = _update_kit_repo(
                    resolved_kit,
                    branch=resolved_kit_branch,
                    apply=apply,
                    run_cmd=exec_cmd,
                    allow_stale_on_fetch_error=degrade_non_sut,
                )
                summary["kit"] = kit_res
                if kit_res.get("status") == "stale_fetch_failed":
                    summary["warnings"].append(
                        f"kit: {kit_res.get('warning')} (continuing with clean local commit {kit_res.get('old_sha', '')[:12]})"
                    )
            except Exception as exc:
                summary["ok"] = False
                summary["errors"].append(f"kit: {exc}")

        enabled_targets = suite.select_targets(include_disabled=False)
        has_am = any(t.subject_type == "agent_memory" for t in enabled_targets)
        if do_sut and has_am:
            try:
                sut_res = _update_detached_repo(
                    resolved_sut,
                    label="agent-memory",
                    repo_url=resolved_sut_url,
                    branch=resolved_sut_branch,
                    apply=apply,
                    run_cmd=exec_cmd,
                )
                sut_res["venv_reinstalled"] = False
                if apply and (sut_res["updated"] or force_reinstall):
                    venv_python = resolved_work / "venv" / "bin" / "python"
                    reinstall_warning = _reinstall_sut_in_venv(
                        resolved_sut, venv_python, run_cmd=exec_cmd
                    )
                    sut_res["venv_reinstalled"] = True
                    if reinstall_warning:
                        sut_res["venv_reinstall_mode"] = "offline_no_deps_fallback"
                        sut_res["warning"] = reinstall_warning
                        summary["warnings"].append(f"sut: {reinstall_warning}")
                summary["sut"] = sut_res
            except Exception as exc:
                summary["ok"] = False
                summary["errors"].append(f"sut: {exc}")

        if do_comp:
            seen_dirs: set[Path] = set()
            for target in enabled_targets:
                if target.subject_type != "competitor":
                    continue
                adapter_name = str(
                    target.system_params.get("adapter") or target.subject_name
                ).strip()
                repo_dir = (resolved_work / adapter_name).resolve()
                if repo_dir in seen_dirs:
                    continue
                seen_dirs.add(repo_dir)
                branch_override = _get(
                    f"DAILY_COMPETITOR_BRANCH_{target.subject_id.upper()}", ""
                )
                try:
                    comp_res = _update_detached_repo(
                        repo_dir,
                        label=f"competitor:{adapter_name}",
                        repo_url=target.repository,
                        branch=branch_override,
                        apply=apply,
                        run_cmd=exec_cmd,
                        allow_stale_on_fetch_error=degrade_non_sut,
                    )
                    comp_res["subject_id"] = target.subject_id
                    comp_res["adapter"] = adapter_name
                    summary["competitors"].append(comp_res)
                    if comp_res.get("status") == "stale_fetch_failed":
                        summary["warnings"].append(
                            f"competitor:{adapter_name}: {comp_res.get('warning')} (continuing with clean local commit {comp_res.get('old_sha', '')[:12]})"
                        )
                except Exception as exc:
                    summary["ok"] = False
                    summary["errors"].append(f"competitor:{adapter_name}: {exc}")

    return summary
