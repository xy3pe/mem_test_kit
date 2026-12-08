"""Isolated Agent Memory SUT repository / fork / branch / MR resolver and checkout manager.

Supports:
1. Official repo + branch (default https://gitcode.com/openJiuwen/agent-memory.git @ mem2.0).
2. Fork repo + branch, including direct browser tree URLs (.../tree/<branch>).
3. MR / PR numbers (!559, MR#559, PR#123) or pasted MR/PR URLs (.../pull/559, .../merge_requests/559).

Security & isolation invariants:
- Fail-closed HTTPS host whitelist (gitcode.com, github.com, extensible via MINI8_ALLOWED_SUT_HOSTS).
- Rejects file://, ext::, ssh://, embedded URL credentials, option-like args, and `..` traversal.
- Optional host GITCODE_TOKEN / GITHUB_TOKEN injected only via ephemeral GIT_ASKPASS (never persisted).
- Per-repo-hash bare mirrors (`<bench>/env/sut-mirrors/<sha256[:10]>.git`) + immutable detached
  checkouts (`<bench>/env/sut-checkouts/<sha12>/`); never mutates `<bench>/env/sut`.
"""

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
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping
from urllib.parse import unquote, urlsplit
from uuid import uuid4


OFFICIAL_SUT_REPO = "https://gitcode.com/openJiuwen/agent-memory.git"
OFFICIAL_SUT_BRANCH = "mem2.0"
DEFAULT_ALLOWED_GIT_HOSTS = frozenset({"gitcode.com", "github.com"})
EMPTY_SUT_SOURCE = {"repo_url": "", "ref": ""}

_REPO_ONLY_RE = re.compile(
    r"^/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/([A-Za-z0-9][A-Za-z0-9._-]{0,99})(?:\.git)?/?$"
)
_REPO_TREE_RE = re.compile(
    r"^/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/tree/(.+?)/?$"
)
_REPO_MR_RE = re.compile(
    r"^/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/(?:merge_requests|pull)/(\d{1,8})(?:/.*)?$"
)
_MR_SHORT_RE = re.compile(r"^(?:mr[#/\s-]?|!)(\d{1,8})$", re.IGNORECASE)
_PR_SHORT_RE = re.compile(r"^pr[#/\s-]?(\d{1,8})$", re.IGNORECASE)
_MR_FULL_RE = re.compile(r"^refs/merge-requests/(\d{1,8})/head$")
_PR_FULL_RE = re.compile(r"^refs/pull/(\d{1,8})/head$")
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/+@-]{0,199}$")
_FORBIDDEN_REF_TOKENS = ("..", "@{", "//", ".lock", "\\", "~", "^", ":", "?", "*", "[")


def allowed_git_hosts() -> frozenset[str]:
    extra = os.getenv("MINI8_ALLOWED_SUT_HOSTS", "").strip()
    if not extra:
        return DEFAULT_ALLOWED_GIT_HOSTS
    hosts = set(DEFAULT_ALLOWED_GIT_HOSTS)
    for item in extra.split(","):
        host = item.strip().lower()
        if host and re.fullmatch(r"[a-z0-9.-]+", host):
            hosts.add(host)
    return frozenset(hosts)


def _validate_https_host(parsed) -> str:
    if parsed.scheme != "https":
        raise ValueError("代码仓库仅支持 HTTPS 协议（例如 https://gitcode.com/<owner>/agent-memory.git）")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("代码仓库 URL 不能包含凭据信息")
    if parsed.query or parsed.fragment or parsed.port is not None:
        raise ValueError("代码仓库 URL 不能包含端口、查询参数或锚点")
    host = (parsed.hostname or "").strip().lower()
    if not host or host not in allowed_git_hosts():
        allowed = "、".join(sorted(allowed_git_hosts()))
        raise ValueError(f"不支持的代码托管域名 {host!r}，当前允许：{allowed}")
    return host


def _parse_https_url_components(text: str) -> tuple[str, str, str]:
    """Parse an HTTPS repo, tree, or MR/PR URL into `(canonical_repo_url, extracted_ref, host)`."""
    parsed = urlsplit(text)
    host = _validate_https_host(parsed)
    path = parsed.path or ""

    mr_match = _REPO_MR_RE.fullmatch(path)
    if mr_match:
        owner, repo, num = mr_match.group(1), mr_match.group(2).removesuffix(".git"), mr_match.group(3)
        if not repo or owner in {".", ".."} or repo in {".", ".."}:
            raise ValueError("仓库 URL 路径无效")
        return f"https://{host}/{owner}/{repo}.git", f"PR#{num}", host

    tree_match = _REPO_TREE_RE.fullmatch(path)
    if tree_match:
        owner, repo, raw_branch = tree_match.group(1), tree_match.group(2).removesuffix(".git"), tree_match.group(3)
        if not repo or owner in {".", ".."} or repo in {".", ".."}:
            raise ValueError("仓库 URL 路径无效")
        branch = unquote(raw_branch).strip("/")
        display_ref, _ = normalize_ref(branch)
        return f"https://{host}/{owner}/{repo}.git", display_ref, host

    repo_match = _REPO_ONLY_RE.fullmatch(path)
    if repo_match:
        owner, repo = repo_match.group(1), repo_match.group(2).removesuffix(".git")
        if not repo or owner in {".", ".."} or repo in {".", ".."}:
            raise ValueError("仓库 URL 路径无效")
        return f"https://{host}/{owner}/{repo}.git", "", host

    raise ValueError(
        "仓库 URL 应为 https://gitcode.com/<owner>/<repo>.git（也支持直接粘贴 /tree/<分支> 或 /pull/<PR号> 链接）"
    )


def normalize_repo_url(raw: Any, *, allow_local: bool = False) -> str:
    """Validate and canonicalize an Agent Memory repository URL (official or fork)."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("代码仓库 URL 必须是字符串")
    text = raw.strip()
    if not text:
        return ""
    if len(text) > 360 or any(ord(ch) < 32 or ch.isspace() for ch in text):
        raise ValueError("代码仓库 URL 包含无效字符或长度超限")
    if text.startswith("-"):
        raise ValueError("代码仓库 URL 不能以连字符开头")

    if allow_local and text.startswith("/"):
        candidate = Path(text)
        if ".." in candidate.parts:
            raise ValueError("本地仓库路径不能包含 ..")
        resolved = candidate.resolve()
        if not resolved.is_dir():
            raise ValueError(f"本地仓库目录不存在：{resolved}")
        return str(resolved)

    repo_url, _, _ = _parse_https_url_components(text)
    return repo_url


def normalize_ref(raw: Any, *, host: str = "") -> tuple[str, str]:
    """Validate a branch/tag/commit/PR reference and return `(display_ref, fetch_ref)`."""
    if raw is None:
        return "", ""
    if not isinstance(raw, str):
        raise ValueError("分支 / Commit / PR 必须是字符串")
    text = raw.strip()
    if not text:
        return "", ""
    if len(text) > 200 or any(ord(ch) < 32 for ch in text):
        raise ValueError("分支 / Commit / PR 长度超限或包含控制字符")
    if text.startswith("-"):
        raise ValueError("分支 / Commit / PR 不能以连字符开头")

    mr_match = _MR_SHORT_RE.fullmatch(text)
    if mr_match:
        num = mr_match.group(1)
        if host == "github.com":
            return f"PR#{num}", f"refs/pull/{num}/head"
        return f"PR#{num}", f"refs/merge-requests/{num}/head"
    mr_full = _MR_FULL_RE.fullmatch(text)
    if mr_full:
        num = mr_full.group(1)
        return f"PR#{num}", text
    pr_match = _PR_SHORT_RE.fullmatch(text)
    if pr_match:
        num = pr_match.group(1)
        if host == "gitcode.com":
            return f"PR#{num}", f"refs/merge-requests/{num}/head"
        return f"PR#{num}", f"refs/pull/{num}/head"
    pr_full = _PR_FULL_RE.fullmatch(text)
    if pr_full:
        num = pr_full.group(1)
        return f"PR#{num}", text

    if any(ch.isspace() for ch in text):
        raise ValueError("分支 / Commit / PR 不能包含空格")
    if any(tok in text for tok in _FORBIDDEN_REF_TOKENS):
        raise ValueError(f"分支 / Commit / PR 包含非法片段：{text!r}")
    if text.endswith("/") or text.endswith(".") or not _SAFE_REF_RE.fullmatch(text):
        raise ValueError(f"分支 / Commit / PR 格式无效：{text!r}")
    if text.startswith("refs/") and not text.startswith(("refs/heads/", "refs/tags/")):
        raise ValueError("仅支持普通分支名、标签名、Commit SHA 或 PR 编号")
    return text, text


def extract_mr_number(ref: str) -> str:
    text = (ref or "").strip()
    for pat in (_MR_SHORT_RE, _PR_SHORT_RE, _MR_FULL_RE, _PR_FULL_RE):
        match = pat.fullmatch(text)
        if match:
            return match.group(1)
    return ""


def normalize_sut_source(payload: Any, *, allow_local: bool = False) -> dict[str, str]:
    """Normalize `sut_source` (supports direct repo URL, browser /tree/<branch>, or /pull/<id> links)."""
    if payload is None:
        return dict(EMPTY_SUT_SOURCE)
    if not isinstance(payload, Mapping):
        raise ValueError("代码来源配置必须是对象")
    unknown = set(payload.keys()) - {"repo_url", "ref"}
    if unknown:
        raise ValueError(f"代码来源包含未知字段：{', '.join(sorted(unknown))}")

    raw_repo = payload.get("repo_url", "")
    raw_ref = payload.get("ref", "")
    if raw_repo is not None and not isinstance(raw_repo, str):
        raise ValueError("代码仓库 URL 必须是字符串")
    if raw_ref is not None and not isinstance(raw_ref, str):
        raise ValueError("分支 / Commit / PR 必须是字符串")

    repo_text = (raw_repo or "").strip()
    ref_text = (raw_ref or "").strip()

    # Allow users to paste a full GitCode/GitHub /tree/<branch> or /pull/<id> URL into either field!
    extracted_ref = ""
    detected_host = ""
    if ref_text.startswith(("https://", "http://")):
        parsed_repo, parsed_ref, detected_host = _parse_https_url_components(ref_text)
        if repo_text:
            canon_repo = normalize_repo_url(repo_text, allow_local=allow_local)
            if canon_repo.lower() != parsed_repo.lower():
                raise ValueError("分支/PR 链接中的仓库地址与「代码仓库 URL」不一致，请保持一致或留空仓库 URL")
        repo_text = parsed_repo
        ref_text = parsed_ref
    elif repo_text.startswith(("https://", "http://")):
        parsed_repo, extracted_ref, detected_host = _parse_https_url_components(repo_text)
        repo_text = parsed_repo
        if extracted_ref and not ref_text:
            ref_text = extracted_ref
    elif repo_text:
        repo_text = normalize_repo_url(repo_text, allow_local=allow_local)

    if repo_text and not detected_host and repo_text.startswith("https://"):
        detected_host = (urlsplit(repo_text).hostname or "").lower()

    display_ref, _ = normalize_ref(ref_text, host=detected_host)
    return {"repo_url": repo_text, "ref": display_ref}


def is_custom_sut_source(source: Mapping[str, Any] | None) -> bool:
    if not isinstance(source, Mapping):
        return False
    return bool(str(source.get("repo_url") or "").strip() or str(source.get("ref") or "").strip())


def is_official_default_source(repo_url: str, ref: str) -> bool:
    """Return True ONLY for official openJiuwen/agent-memory on mem2.0 (primary daily trend)."""
    norm_repo = (repo_url or "").strip().rstrip("/")
    norm_ref = (ref or "").strip()
    official_no_git = OFFICIAL_SUT_REPO[:-4].lower()
    repo_is_official = (
        not norm_repo
        or norm_repo.lower() == OFFICIAL_SUT_REPO.lower()
        or norm_repo.lower() == official_no_git
    )
    ref_is_default = not norm_ref or norm_ref == OFFICIAL_SUT_BRANCH
    return repo_is_official and ref_is_default


def is_report_official_main(subject_section: Mapping[str, Any]) -> bool:
    """Single canonical check determining whether a report's 1_test_subject is official mem2.0 main."""
    if not isinstance(subject_section, Mapping):
        return True
    if "is_official_main" in subject_section and isinstance(subject_section["is_official_main"], bool):
        return bool(subject_section["is_official_main"])
    if subject_section.get("is_custom_branch"):
        return False
    if str(subject_section.get("sut_mr") or "").strip():
        return False
    ref = str(subject_section.get("ref") or subject_section.get("sut_branch") or "").strip()
    if ref and ref != OFFICIAL_SUT_BRANCH:
        return False
    explicit_repo = str(subject_section.get("sut_repo") or "").strip()
    if explicit_repo and not is_official_default_source(explicit_repo, ""):
        return False
    subj_type = str(subject_section.get("subject_type") or "").strip()
    subj_id = str(subject_section.get("subject_id") or "").strip()
    if subj_type == "agent_memory" or subj_id == "agent_memory":
        repo = str(subject_section.get("repository") or "").strip()
        if repo:
            host = (urlsplit(repo).hostname or "").strip().lower()
            if host in allowed_git_hosts() and not is_official_default_source(repo, ""):
                return False
    return True


def short_repo_label(repo_url: str) -> str:
    """Compact credential-free display label such as `alice/agent-memory`."""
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
def _ephemeral_git_env(repo_url: str) -> Iterator[dict[str, str]]:
    """Provide non-interactive git env with optional in-memory token via temporary GIT_ASKPASS."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.pop("GIT_ASKPASS", None)
    token = _token_for_repo(repo_url) if repo_url.startswith("https://") else ""
    if not token:
        yield env
        return
    tmp_dir = Path(tempfile.mkdtemp(prefix="mem2-askpass-"))
    try:
        os.chmod(tmp_dir, 0o700)
        script = tmp_dir / "askpass.sh"
        script.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  *Username*|*username*) printf "%s\\n" "oauth2" ;;\n'
            '  *) printf "%s\\n" "$MEM2_GIT_ASKPASS_TOKEN" ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        os.chmod(script, stat.S_IRUSR | stat.S_IXUSR)
        env["GIT_ASKPASS"] = str(script)
        env["MEM2_GIT_ASKPASS_TOKEN"] = token
        yield env
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _run_git(
    args: list[str],
    *,
    repo_url: str = "",
    allow_file_protocol: bool = False,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    protocol_cfg = "protocol.file.allow=always" if allow_file_protocol else "protocol.file.allow=never"
    cmd = ["git", "-c", protocol_cfg, *args]
    with _ephemeral_git_env(repo_url) as env:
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
            raise ValueError(f"拉取代码超时（>{int(timeout)}s），请检查仓库地址或网络连接") from exc


def _mirror_paths(bench_root: Path, effective_repo: str) -> tuple[Path, Path]:
    """Return `(mirror_dir, lock_path)` hashed by repo_url so forks never collide."""
    mirrors_root = bench_root / "env" / "sut-mirrors"
    mirrors_root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(effective_repo.encode("utf-8")).hexdigest()[:10]
    return mirrors_root / f"{digest}.git", mirrors_root / f".fetch-{digest}.lock"


def _ensure_mirror(mirror_dir: Path) -> None:
    if (mirror_dir / "HEAD").is_file() and (mirror_dir / "objects").is_dir():
        return
    mirror_dir.mkdir(parents=True, exist_ok=True)
    proc = _run_git(["init", "--bare", "--", str(mirror_dir)], timeout=30.0)
    if proc.returncode != 0:
        raise ValueError(f"无法初始化本地代码镜像：{proc.stderr.strip() or proc.stdout.strip()}")


def _ls_remote_commit(
    repo_url: str,
    fetch_ref: str,
    *,
    allow_file_protocol: bool,
    timeout: float = 20.0,
) -> str:
    """Fast `git ls-remote` resolution (1-2s, downloads zero objects); peels annotated tags."""
    candidates: list[str]
    query_patterns: list[str]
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
    proc = _run_git(
        ["ls-remote", "--", repo_url, *query_patterns],
        repo_url=repo_url,
        allow_file_protocol=allow_file_protocol,
        timeout=timeout,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[-1] if detail else "仓库不可访问"
        raise ValueError(f"无法连接仓库 {repo_url}：{msg}")
    parsed: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and _HEX_SHA_RE.fullmatch(parts[0]):
            parsed[parts[1]] = parts[0]
    for cand in candidates:
        if cand in parsed:
            return parsed[cand]
    alt = None
    if fetch_ref.startswith("refs/merge-requests/"):
        alt = fetch_ref.replace("refs/merge-requests/", "refs/pull/")
    elif fetch_ref.startswith("refs/pull/"):
        alt = fetch_ref.replace("refs/pull/", "refs/merge-requests/")
    if alt:
        # Hosts expose PRs as either refs/merge-requests/<n>/head (GitCode/GitLab) or refs/pull/<n>/head (GitHub).
        proc2 = _run_git(
            ["ls-remote", "--", repo_url, alt],
            repo_url=repo_url,
            allow_file_protocol=allow_file_protocol,
            timeout=timeout,
        )
        if proc2.returncode == 0:
            for line in proc2.stdout.splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and parts[1] == alt and _HEX_SHA_RE.fullmatch(parts[0]):
                    return parts[0]
    raise ValueError(f"在仓库 {short_repo_label(repo_url)} 中找不到分支或引用 {fetch_ref}")


def _fetch_commit_into_mirror(
    mirror_dir: Path,
    repo_url: str,
    fetch_ref: str,
    *,
    allow_file_protocol: bool,
    timeout: float,
) -> str:
    git_dir = str(mirror_dir)
    is_sha = bool(_HEX_SHA_RE.fullmatch(fetch_ref))

    if is_sha:
        direct = _run_git(
            ["--git-dir", git_dir, "fetch", "--no-tags", "--", repo_url, fetch_ref],
            repo_url=repo_url,
            allow_file_protocol=allow_file_protocol,
            timeout=timeout,
        )
        if direct.returncode == 0:
            rev = _run_git(
                ["--git-dir", git_dir, "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
                timeout=15.0,
            )
            if rev.returncode == 0 and rev.stdout.strip():
                return rev.stdout.strip()
        heads = _run_git(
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
            raise ValueError(f"无法拉取仓库 {repo_url}：{msg}")
        rev = _run_git(
            ["--git-dir", git_dir, "rev-parse", "--verify", f"{fetch_ref}^{{commit}}"],
            timeout=15.0,
        )
        if rev.returncode != 0 or not rev.stdout.strip():
            raise ValueError(f"在仓库 {repo_url} 中找不到 Commit {fetch_ref}")
        return rev.stdout.strip()

    proc = _run_git(
        ["--git-dir", git_dir, "fetch", "--no-tags", "--", repo_url, fetch_ref],
        repo_url=repo_url,
        allow_file_protocol=allow_file_protocol,
        timeout=timeout,
    )
    if proc.returncode != 0 and fetch_ref.startswith(("refs/merge-requests/", "refs/pull/")):
        alt = (
            fetch_ref.replace("refs/merge-requests/", "refs/pull/")
            if fetch_ref.startswith("refs/merge-requests/")
            else fetch_ref.replace("refs/pull/", "refs/merge-requests/")
        )
        proc = _run_git(
            ["--git-dir", git_dir, "fetch", "--no-tags", "--", repo_url, alt],
            repo_url=repo_url,
            allow_file_protocol=allow_file_protocol,
            timeout=timeout,
        )
    if proc.returncode != 0 and not fetch_ref.startswith("refs/") and fetch_ref != "HEAD":
        proc = _run_git(
            ["--git-dir", git_dir, "fetch", "--no-tags", "--", repo_url, f"refs/heads/{fetch_ref}"],
            repo_url=repo_url,
            allow_file_protocol=allow_file_protocol,
            timeout=timeout,
        )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[-1] if detail else "找不到该分支/PR 或仓库不可访问"
        raise ValueError(f"无法拉取 {repo_url} @ {fetch_ref}：{msg}")
    rev = _run_git(
        ["--git-dir", git_dir, "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
        timeout=15.0,
    )
    if rev.returncode != 0 or not rev.stdout.strip():
        raise ValueError(f"无法解析 {repo_url} @ {fetch_ref} 对应的 Commit")
    return rev.stdout.strip()


def _commit_metadata(mirror_dir: Path, commit: str) -> tuple[str, str]:
    proc = _run_git(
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
    """Detect whether target checkout's pyproject.toml third-party deps differ from base SUT."""
    if base_sut is None or checkout_dir is None:
        return False, ""
    base_hash = _pyproject_deps_digest(base_sut)
    target_hash = _pyproject_deps_digest(checkout_dir)
    if not base_hash or not target_hash or base_hash == target_hash:
        return False, ""
    return (
        True,
        "目标分支的 pyproject.toml 第三方依赖与主线环境存在差异；当前运行通过 PYTHONPATH 隔离源码，不修改公共 venv，若出现缺包报错请单独安装隔离环境。",
    )


def _verify_clean_checkout(checkout_dir: Path, expected_commit: str) -> bool:
    if not (checkout_dir / "jiuwen_memory/api").is_dir() or not (checkout_dir / ".git").exists():
        return False
    head = _run_git(["-C", str(checkout_dir), "rev-parse", "HEAD"], timeout=10.0)
    if head.returncode != 0 or head.stdout.strip() != expected_commit:
        return False
    status = _run_git(["-C", str(checkout_dir), "status", "--porcelain"], timeout=10.0)
    return status.returncode == 0 and not status.stdout.strip()


def _materialize_checkout(bench: Path, mirror_dir: Path, commit: str) -> Path:
    checkouts_root = bench / "env" / "sut-checkouts"
    checkouts_root.mkdir(parents=True, exist_ok=True)
    lock_path = checkouts_root / ".checkout.lock"
    with lock_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target = checkouts_root / commit[:12]
        if target.exists():
            if _verify_clean_checkout(target, commit):
                return target.resolve()
            head = _run_git(["-C", str(target), "rev-parse", "HEAD"], timeout=10.0)
            if head.returncode == 0 and head.stdout.strip() and head.stdout.strip() != commit:
                target = checkouts_root / commit
                if target.exists():
                    if _verify_clean_checkout(target, commit):
                        return target.resolve()
                    shutil.rmtree(target, ignore_errors=True)
            else:
                shutil.rmtree(target, ignore_errors=True)

        tmp_dir = checkouts_root / f".tmp-{commit[:12]}-{uuid4().hex[:8]}"
        try:
            clone_proc = _run_git(
                ["clone", "--no-checkout", "--shared", "--", str(mirror_dir), str(tmp_dir)],
                allow_file_protocol=True,
                timeout=120.0,
            )
            if clone_proc.returncode != 0:
                raise ValueError(
                    f"无法创建隔离代码目录：{clone_proc.stderr.strip() or clone_proc.stdout.strip()}"
                )
            co_proc = _run_git(
                ["-C", str(tmp_dir), "checkout", "--detach", commit],
                timeout=60.0,
            )
            if co_proc.returncode != 0:
                raise ValueError(
                    f"无法检出目标提交 {commit[:12]}：{co_proc.stderr.strip() or co_proc.stdout.strip()}"
                )
            if not (tmp_dir / "jiuwen_memory/api").is_dir():
                raise ValueError("所选仓库/分支缺少 jiuwen_memory/api 目录，不是有效的 Agent Memory 代码仓")
            os.replace(tmp_dir, target)
            return target.resolve()
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise


def _effective_repo_and_ref(
    repo_url: str, ref: str, *, allow_local: bool
) -> tuple[str, str, str, str]:
    normalized = normalize_sut_source({"repo_url": repo_url, "ref": ref}, allow_local=allow_local)
    effective_repo = normalized["repo_url"] or OFFICIAL_SUT_REPO
    host = (urlsplit(effective_repo).hostname or "").lower() if effective_repo.startswith("https://") else ""
    display_ref, fetch_ref = normalize_ref(normalized["ref"], host=host)
    if not fetch_ref:
        if effective_repo.lower() == OFFICIAL_SUT_REPO.lower():
            display_ref = OFFICIAL_SUT_BRANCH
            fetch_ref = OFFICIAL_SUT_BRANCH
        else:
            display_ref = "HEAD"
            fetch_ref = "HEAD"
    mr_num = extract_mr_number(display_ref) or extract_mr_number(fetch_ref)
    return effective_repo, display_ref, fetch_ref, mr_num


_OFFICIAL_HEAD_FILENAME = ".official-main-head.json"


def _record_official_main_head(bench_root: Path, commit: str, *, mirror_dir: Path | None = None) -> None:
    if not _HEX_SHA_RE.fullmatch(commit or ""):
        return
    mirrors_root = bench_root / "env" / "sut-mirrors"
    mirrors_root.mkdir(parents=True, exist_ok=True)
    tags: list[str] = []
    if mirror_dir is not None and mirror_dir.is_dir():
        proc = _run_git(["--git-dir", str(mirror_dir), "tag", "--points-at", commit], timeout=10.0)
        if proc.returncode == 0:
            tags = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    payload = {
        "commit": commit,
        "repo_url": OFFICIAL_SUT_REPO,
        "ref": OFFICIAL_SUT_BRANCH,
        "tags": tags,
    }
    target = mirrors_root / _OFFICIAL_HEAD_FILENAME
    tmp = mirrors_root / f".official-head-{uuid4().hex[:8]}.tmp"
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def has_remote_origin(sut: Path | str) -> bool:
    """Return True when `sut` is a git checkout with a configured `origin` remote."""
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
    """Return latest fetched official `mem2.0` `(commit, tags)`, falling back to startup `env/sut`."""
    path = Path(bench).resolve() / "env" / "sut-mirrors" / _OFFICIAL_HEAD_FILENAME
    if path.is_file():
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = None
        if isinstance(doc, dict) and _HEX_SHA_RE.fullmatch(str(doc.get("commit") or "")):
            raw_tags = doc.get("tags")
            tags = [str(t) for t in raw_tags if isinstance(t, str)] if isinstance(raw_tags, list) else []
            return str(doc["commit"]), tags
    return str(fallback_revision or ""), list(fallback_tags or ())


def resolve_sut_source(
    bench: Path,
    repo_url: str = "",
    ref: str = "",
    *,
    allow_local: bool = False,
    materialize: bool = True,
    fast_ls_remote: bool = False,
    base_sut: Path | None = None,
    timeout_seconds: float = 120.0,
) -> dict[str, Any]:
    """Resolve official/fork repo + branch/commit/MR into a verified commit and optional isolated checkout."""
    bench_root = Path(bench).resolve()
    effective_repo, display_ref, fetch_ref, mr_num = _effective_repo_and_ref(
        repo_url, ref, allow_local=allow_local
    )
    allow_file_proto = allow_local and effective_repo.startswith("/")
    is_sha = bool(_HEX_SHA_RE.fullmatch(fetch_ref))
    is_official = is_official_default_source(effective_repo, display_ref)

    subject = ""
    committed_at = ""
    checkout_dir = ""
    deps_changed = False
    deps_warning = ""

    if fast_ls_remote and not materialize and not is_sha:
        commit = _ls_remote_commit(
            effective_repo,
            fetch_ref,
            allow_file_protocol=allow_file_proto,
            timeout=min(timeout_seconds, 25.0),
        )
        if is_official:
            _record_official_main_head(bench_root, commit)
    else:
        mirror_dir, lock_path = _mirror_paths(bench_root, effective_repo)
        with lock_path.open("a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _ensure_mirror(mirror_dir)
            commit = _fetch_commit_into_mirror(
                mirror_dir,
                effective_repo,
                fetch_ref,
                allow_file_protocol=allow_file_proto,
                timeout=timeout_seconds,
            )
            subject, committed_at = _commit_metadata(mirror_dir, commit)
            if is_official:
                _record_official_main_head(bench_root, commit, mirror_dir=mirror_dir)

        if materialize:
            co_path = _materialize_checkout(bench_root, mirror_dir, commit)
            checkout_dir = str(co_path)
            base_dir = base_sut if base_sut is not None else (bench_root / "env" / "sut")
            deps_changed, deps_warning = check_dependency_drift(base_dir, co_path)

    return {
        "repo_url": effective_repo,
        "sut_repo": effective_repo,
        "repo_label": short_repo_label(effective_repo),
        "ref": display_ref,
        "sut_branch": "" if mr_num else display_ref,
        "sut_mr": mr_num,
        "normalized_ref": fetch_ref,
        "commit": commit,
        "short_commit": commit[:12],
        "subject": subject,
        "committed_at": committed_at,
        "is_official_default": is_official,
        "is_official_main": is_official,
        "checkout_dir": checkout_dir,
        "deps_changed": deps_changed,
        "deps_warning": deps_warning,
    }
