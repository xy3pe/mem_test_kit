"""Git mirror, detached checkout, and dependency-drift helpers for isolated SUT sources."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.errors import SourceError

OFFICIAL_SUT_REPO = "https://gitcode.com/openJiuwen/agent-memory.git"
OFFICIAL_SUT_BRANCH = "mem2.0"
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_OFFICIAL_HEAD_FILENAME = ".official-main-head.json"


class SUTSourceError(SourceError, ValueError):
    """Fail-closed error raised when validating or materializing an Agent Memory SUT source."""


def short_repo_label(repo_url: str) -> str:
    """Return compact credential-free display label such as ``alice/agent-memory``."""
    text = (repo_url or "").strip()
    if not text:
        return "openJiuwen/agent-memory"
    parsed = urlsplit(text)
    if parsed.scheme == "https" and parsed.path:
        path = parsed.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        return path
    return Path(text).name or text


def _token_for_repo(repo_url: str) -> str:
    host = (urlsplit(repo_url).hostname or "").strip().lower()
    if host == "gitcode.com":
        return os.getenv("GITCODE_TOKEN", "").strip()
    if host == "github.com":
        return os.getenv("GITHUB_TOKEN", "").strip()
    return os.getenv("MINI8_SUT_GIT_TOKEN", "").strip()


@contextmanager
def ephemeral_git_env(repo_url: str) -> Iterator[dict[str, str]]:
    """Provide non-interactive git env with optional in-memory token via temporary GIT_ASKPASS."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.pop("GIT_ASKPASS", None)
    token = _token_for_repo(repo_url) if repo_url.startswith("https://") else ""
    if not token:
        yield env
        return
    tmp_dir = Path(tempfile.mkdtemp(prefix="mem-eval-askpass-"))
    try:
        os.chmod(tmp_dir, 0o700)
        script = tmp_dir / "askpass.sh"
        script.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  *Username*|*username*) printf "%s\\n" "oauth2" ;;\n'
            '  *) printf "%s\\n" "$MEM_EVAL_GIT_ASKPASS_TOKEN" ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        os.chmod(script, stat.S_IRUSR | stat.S_IXUSR)
        env["GIT_ASKPASS"] = str(script)
        env["MEM_EVAL_GIT_ASKPASS_TOKEN"] = token
        yield env
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def run_git(
    args: list[str],
    *,
    repo_url: str = "",
    allow_file_protocol: bool = False,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    """Run a non-interactive git command with fail-closed protocol controls."""
    protocol_cfg = (
        "protocol.file.allow=always" if allow_file_protocol else "protocol.file.allow=never"
    )
    cmd = ["git", "-c", protocol_cfg, *args]
    with ephemeral_git_env(repo_url) as env:
        try:
            return subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise SUTSourceError(
                f"拉取代码超时（>{int(timeout)}s），请检查仓库地址或网络连接"
            ) from exc


def mirror_paths(bench_root: Path, effective_repo: str) -> tuple[Path, Path]:
    """Return ``(mirror_dir, lock_path)`` hashed by repo URL so forks never collide."""
    mirrors_root = bench_root / "env" / "sut-mirrors"
    mirrors_root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(effective_repo.encode("utf-8")).hexdigest()[:10]
    return mirrors_root / f"{digest}.git", mirrors_root / f".fetch-{digest}.lock"


def ensure_mirror(mirror_dir: Path) -> None:
    """Initialize a bare git mirror directory if not already present."""
    if (mirror_dir / "HEAD").is_file() and (mirror_dir / "objects").is_dir():
        return
    mirror_dir.mkdir(parents=True, exist_ok=True)
    proc = run_git(["init", "--bare", "--", str(mirror_dir)], timeout=30.0)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise SUTSourceError(f"无法初始化本地代码镜像：{detail}")


def _alt_pr_ref(fetch_ref: str) -> str | None:
    if fetch_ref.startswith("refs/merge-requests/"):
        return fetch_ref.replace("refs/merge-requests/", "refs/pull/")
    if fetch_ref.startswith("refs/pull/"):
        return fetch_ref.replace("refs/pull/", "refs/merge-requests/")
    return None


def ls_remote_commit(
    repo_url: str,
    fetch_ref: str,
    *,
    allow_file_protocol: bool,
    timeout: float = 20.0,
) -> str:
    """Resolve remote ref via ``git ls-remote`` and peel annotated tags."""
    if fetch_ref == "HEAD" or fetch_ref.startswith("refs/"):
        candidates = [f"{fetch_ref}^{{}}", fetch_ref]
        query_patterns = [fetch_ref, f"{fetch_ref}^{{}}"]
    else:
        candidates = [
            f"refs/heads/{fetch_ref}",
            f"refs/tags/{fetch_ref}^{{}}",
            f"refs/tags/{fetch_ref}",
        ]
        query_patterns = [
            f"refs/heads/{fetch_ref}",
            f"refs/tags/{fetch_ref}",
            f"refs/tags/{fetch_ref}^{{}}",
        ]
    proc = run_git(
        ["ls-remote", "--", repo_url, *query_patterns],
        repo_url=repo_url,
        allow_file_protocol=allow_file_protocol,
        timeout=timeout,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[-1] if detail else "仓库不可访问"
        raise SUTSourceError(f"无法连接仓库 {repo_url}：{msg}")
    parsed: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and HEX_SHA_RE.fullmatch(parts[0]):
            parsed[parts[1]] = parts[0]
    for cand in candidates:
        if cand in parsed:
            return parsed[cand]
    alt = _alt_pr_ref(fetch_ref)
    if alt:
        proc2 = run_git(
            ["ls-remote", "--", repo_url, alt],
            repo_url=repo_url,
            allow_file_protocol=allow_file_protocol,
            timeout=timeout,
        )
        if proc2.returncode == 0:
            for line in proc2.stdout.splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and parts[1] == alt and HEX_SHA_RE.fullmatch(parts[0]):
                    return parts[0]
    raise SUTSourceError(f"在仓库 {short_repo_label(repo_url)} 中找不到分支或引用 {fetch_ref}")


def _fetch_sha_into_mirror(
    git_dir: str,
    repo_url: str,
    fetch_ref: str,
    *,
    allow_file_protocol: bool,
    timeout: float,
) -> str:
    direct = run_git(
        ["--git-dir", git_dir, "fetch", "--no-tags", "--", repo_url, fetch_ref],
        repo_url=repo_url,
        allow_file_protocol=allow_file_protocol,
        timeout=timeout,
    )
    if direct.returncode == 0:
        rev = run_git(
            ["--git-dir", git_dir, "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
            timeout=15.0,
        )
        if rev.returncode == 0 and rev.stdout.strip():
            return rev.stdout.strip()
    heads = run_git(
        [
            "--git-dir",
            git_dir,
            "fetch",
            "--no-tags",
            "--prune",
            "--",
            repo_url,
            "+refs/heads/*:refs/remotes/adhoc/*",
        ],
        repo_url=repo_url,
        allow_file_protocol=allow_file_protocol,
        timeout=timeout,
    )
    if heads.returncode != 0:
        detail = (heads.stderr or heads.stdout or "").strip().splitlines()
        msg = detail[-1] if detail else "仓库不可访问"
        raise SUTSourceError(f"无法拉取仓库 {repo_url}：{msg}")
    rev = run_git(
        ["--git-dir", git_dir, "rev-parse", "--verify", f"{fetch_ref}^{{commit}}"],
        timeout=15.0,
    )
    if rev.returncode != 0 or not rev.stdout.strip():
        raise SUTSourceError(f"在仓库 {repo_url} 中找不到 Commit {fetch_ref}")
    return rev.stdout.strip()


def fetch_commit_into_mirror(
    mirror_dir: Path,
    repo_url: str,
    fetch_ref: str,
    *,
    allow_file_protocol: bool,
    timeout: float,
) -> str:
    """Fetch ``fetch_ref`` into ``mirror_dir`` and return the resolved commit SHA."""
    git_dir = str(mirror_dir)
    if HEX_SHA_RE.fullmatch(fetch_ref):
        return _fetch_sha_into_mirror(
            git_dir,
            repo_url,
            fetch_ref,
            allow_file_protocol=allow_file_protocol,
            timeout=timeout,
        )
    proc = run_git(
        ["--git-dir", git_dir, "fetch", "--no-tags", "--", repo_url, fetch_ref],
        repo_url=repo_url,
        allow_file_protocol=allow_file_protocol,
        timeout=timeout,
    )
    alt = _alt_pr_ref(fetch_ref)
    if proc.returncode != 0 and alt:
        proc = run_git(
            ["--git-dir", git_dir, "fetch", "--no-tags", "--", repo_url, alt],
            repo_url=repo_url,
            allow_file_protocol=allow_file_protocol,
            timeout=timeout,
        )
    if proc.returncode != 0 and not fetch_ref.startswith("refs/") and fetch_ref != "HEAD":
        proc = run_git(
            ["--git-dir", git_dir, "fetch", "--no-tags", "--", repo_url, f"refs/heads/{fetch_ref}"],
            repo_url=repo_url,
            allow_file_protocol=allow_file_protocol,
            timeout=timeout,
        )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[-1] if detail else "找不到该分支/PR 或仓库不可访问"
        raise SUTSourceError(f"无法拉取 {repo_url} @ {fetch_ref}：{msg}")
    rev = run_git(
        ["--git-dir", git_dir, "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
        timeout=15.0,
    )
    if rev.returncode != 0 or not rev.stdout.strip():
        raise SUTSourceError(f"无法解析 {repo_url} @ {fetch_ref} 对应的 Commit")
    return rev.stdout.strip()


def commit_metadata(mirror_dir: Path, commit: str) -> tuple[str, str]:
    """Return ``(subject, committed_at_iso)`` for ``commit`` in ``mirror_dir``."""
    proc = run_git(
        ["--git-dir", str(mirror_dir), "show", "-s", "--format=%s%n%cI", commit],
        timeout=15.0,
    )
    if proc.returncode != 0:
        return "", ""
    lines = proc.stdout.splitlines()
    subject = lines[0].strip() if len(lines) >= 1 else ""
    committed_at = lines[1].strip() if len(lines) >= 2 else ""
    return subject[:160], committed_at


def _pyproject_deps_digest(sut_dir: Path) -> str:
    pyproject = sut_dir / "pyproject.toml"
    if not pyproject.is_file():
        return ""
    try:
        doc = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    project = doc.get("project") if isinstance(doc.get("project"), dict) else {}
    deps = project.get("dependencies") if isinstance(project.get("dependencies"), list) else []
    normalized = sorted(str(item).strip() for item in deps if str(item).strip())
    return hashlib.sha256("\n".join(normalized).encode("utf-8")).hexdigest()[:16]


def check_dependency_drift(base_sut: Path | None, checkout_dir: Path | None) -> tuple[bool, str]:
    """Detect whether target checkout's ``pyproject.toml`` deps differ from ``base_sut``."""
    if base_sut is None or checkout_dir is None:
        return False, ""
    base_hash = _pyproject_deps_digest(base_sut)
    target_hash = _pyproject_deps_digest(checkout_dir)
    if not base_hash or not target_hash or base_hash == target_hash:
        return False, ""
    return (
        True,
        "目标分支的 pyproject.toml 第三方依赖与主线环境存在差异；当前运行通过 PYTHONPATH "
        "隔离源码，不修改公共 venv，若出现缺包报错请单独安装隔离环境。",
    )


def _verify_clean_checkout(checkout_dir: Path, expected_commit: str) -> bool:
    if not (checkout_dir / "jiuwen_memory/api").is_dir() or not (checkout_dir / ".git").exists():
        return False
    head = run_git(["-C", str(checkout_dir), "rev-parse", "HEAD"], timeout=10.0)
    if head.returncode != 0 or head.stdout.strip() != expected_commit:
        return False
    status = run_git(["-C", str(checkout_dir), "status", "--porcelain"], timeout=10.0)
    return status.returncode == 0 and not status.stdout.strip()


def _select_checkout_target(checkouts_root: Path, commit: str) -> tuple[Path, bool]:
    target = checkouts_root / commit[:12]
    if not target.exists():
        return target, False
    if _verify_clean_checkout(target, commit):
        return target.resolve(), True
    head = run_git(["-C", str(target), "rev-parse", "HEAD"], timeout=10.0)
    head_sha = head.stdout.strip() if head.returncode == 0 else ""
    if head_sha and head_sha != commit:
        target = checkouts_root / commit
        if target.exists():
            if _verify_clean_checkout(target, commit):
                return target.resolve(), True
            shutil.rmtree(target, ignore_errors=True)
    else:
        shutil.rmtree(target, ignore_errors=True)
    return target, False


def materialize_checkout(bench: Path, mirror_dir: Path, commit: str) -> Path:
    """Create or reuse an immutable detached checkout for ``commit``."""
    checkouts_root = bench / "env" / "sut-checkouts"
    checkouts_root.mkdir(parents=True, exist_ok=True)
    lock_path = checkouts_root / ".checkout.lock"
    with lock_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target, ready = _select_checkout_target(checkouts_root, commit)
        if ready:
            return target
        tmp_dir = checkouts_root / f".tmp-{commit[:12]}-{uuid4().hex[:8]}"
        try:
            clone_proc = run_git(
                ["clone", "--no-checkout", "--shared", "--", str(mirror_dir), str(tmp_dir)],
                allow_file_protocol=True,
                timeout=120.0,
            )
            if clone_proc.returncode != 0:
                detail = clone_proc.stderr.strip() or clone_proc.stdout.strip()
                raise SUTSourceError(f"无法创建隔离代码目录：{detail}")
            co_proc = run_git(["-C", str(tmp_dir), "checkout", "--detach", commit], timeout=60.0)
            if co_proc.returncode != 0:
                detail = co_proc.stderr.strip() or co_proc.stdout.strip()
                raise SUTSourceError(f"无法检出目标提交 {commit[:12]}：{detail}")
            if not (tmp_dir / "jiuwen_memory/api").is_dir():
                raise SUTSourceError(
                    "所选仓库/分支缺少 jiuwen_memory/api 目录，不是有效的 Agent Memory 代码仓"
                )
            os.replace(tmp_dir, target)
            return target.resolve()
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise


def record_official_main_head(
    bench_root: Path,
    commit: str,
    *,
    mirror_dir: Path | None = None,
) -> None:
    """Atomically record the latest fetched official ``mem2.0`` commit and tags."""
    if not HEX_SHA_RE.fullmatch(commit or ""):
        return
    mirrors_root = bench_root / "env" / "sut-mirrors"
    mirrors_root.mkdir(parents=True, exist_ok=True)
    tags: list[str] = []
    if mirror_dir is not None and mirror_dir.is_dir():
        proc = run_git(["--git-dir", str(mirror_dir), "tag", "--points-at", commit], timeout=10.0)
        if proc.returncode == 0:
            tags = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    payload = {
        "commit": commit,
        "repo_url": OFFICIAL_SUT_REPO,
        "ref": OFFICIAL_SUT_BRANCH,
        "tags": tags,
    }
    try:
        atomic_write_json(mirrors_root / _OFFICIAL_HEAD_FILENAME, payload)
    except OSError:
        return


def has_remote_origin(sut: Path | str) -> bool:
    """Return True when ``sut`` is a git checkout with a configured ``origin`` remote."""
    sut_path = Path(sut)
    git_entry = sut_path / ".git"
    if not git_entry.exists():
        return False
    cfg_path = git_entry / "config"
    if cfg_path.is_file():
        try:
            in_origin = False
            for raw in cfg_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if line.startswith("[") and line.endswith("]"):
                    in_origin = line == '[remote "origin"]'
                elif in_origin and line.startswith("url") and "=" in line:
                    _, val = line.split("=", 1)
                    if val.strip():
                        return True
            return False
        except OSError:
            pass
    try:
        proc = subprocess.run(
            ["git", "-C", str(sut_path), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and bool(proc.stdout.strip())


def latest_official_main_revision(
    bench: Path,
    fallback_revision: str = "",
    fallback_tags: list[str] | tuple[str, ...] = (),
) -> tuple[str, list[str]]:
    """Return latest fetched official ``mem2.0`` ``(commit, tags)``, falling back cleanly."""
    path = Path(bench).resolve() / "env" / "sut-mirrors" / _OFFICIAL_HEAD_FILENAME
    if path.is_file():
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = None
        if isinstance(doc, dict) and HEX_SHA_RE.fullmatch(str(doc.get("commit") or "")):
            raw_tags = doc.get("tags")
            tags = (
                [str(item) for item in raw_tags if isinstance(item, str)]
                if isinstance(raw_tags, list)
                else []
            )
            return str(doc["commit"]), tags
    return str(fallback_revision or ""), list(fallback_tags or ())
