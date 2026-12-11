"""Isolated Agent Memory SUT repository / fork / branch / PR resolver and checkout manager.

Security & isolation invariants:
- Fail-closed HTTPS host allowlist (gitcode.com, github.com; env MINI8_ALLOWED_SUT_HOSTS).
- Rejects file://, ext::, ssh://, embedded URL credentials, option-like args, and ``..`` traversal.
- Optional host tokens injected only via ephemeral ``GIT_ASKPASS`` (never persisted).
- Per-repo-hash bare mirrors + immutable detached checkouts; never mutates ``<bench>/env/sut``.
"""

from __future__ import annotations

import fcntl
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from mem_eval_workbench.daily.sut_source_git import (
    HEX_SHA_RE,
    OFFICIAL_SUT_BRANCH,
    OFFICIAL_SUT_REPO,
    SUTSourceError,
    check_dependency_drift,
    commit_metadata,
    ensure_mirror,
    fetch_commit_into_mirror,
    has_remote_origin,
    latest_official_main_revision,
    ls_remote_commit,
    materialize_checkout,
    mirror_paths,
    record_official_main_head,
    short_repo_label,
)

DEFAULT_ALLOWED_GIT_HOSTS = frozenset({"gitcode.com", "github.com"})
EMPTY_SUT_SOURCE = {"repo_url": "", "ref": ""}

_REPO_ONLY_RE = re.compile(
    r"^/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/([A-Za-z0-9][A-Za-z0-9._-]{0,99})(?:\.git)?/?$"
)
_REPO_TREE_RE = re.compile(
    r"^/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/tree/(.+?)/?$"
)
_REPO_MR_RE = re.compile(
    r"^/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/([A-Za-z0-9][A-Za-z0-9._-]{0,99})"
    r"/(?:merge_requests|pull)/(\d{1,8})(?:/.*)?$"
)
_MR_SHORT_RE = re.compile(r"^(?:mr[#/\s-]?|!)(\d{1,8})$", re.IGNORECASE)
_PR_SHORT_RE = re.compile(r"^pr[#/\s-]?(\d{1,8})$", re.IGNORECASE)
_MR_FULL_RE = re.compile(r"^refs/merge-requests/(\d{1,8})/head$")
_PR_FULL_RE = re.compile(r"^refs/pull/(\d{1,8})/head$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/+@-]{0,199}$")
_FORBIDDEN_REF_TOKENS = ("..", "@{", "//", ".lock", "\\", "~", "^", ":", "?", "*", "[")


@dataclass(frozen=True)
class SutResolveOptions:
    """Options controlling SUT source resolution and checkout materialization."""

    allow_local: bool = False
    materialize: bool = True
    fast_ls_remote: bool = False
    base_sut: Path | None = None
    timeout_seconds: float = 120.0


def allowed_git_hosts() -> frozenset[str]:
    """Return the active allowlist of HTTPS git hosting domains."""
    extra = os.getenv("MINI8_ALLOWED_SUT_HOSTS", "").strip()
    if not extra:
        return DEFAULT_ALLOWED_GIT_HOSTS
    hosts = set(DEFAULT_ALLOWED_GIT_HOSTS)
    for item in extra.split(","):
        host = item.strip().lower()
        if host and re.fullmatch(r"[a-z0-9.-]+", host):
            hosts.add(host)
    return frozenset(hosts)


def _validate_https_host(parsed: Any) -> str:
    if parsed.scheme != "https":
        raise SUTSourceError(
            "代码仓库仅支持 HTTPS 协议（例如 https://gitcode.com/<owner>/agent-memory.git）"
        )
    if parsed.username is not None or parsed.password is not None:
        raise SUTSourceError("代码仓库 URL 不能包含凭据信息")
    if parsed.query or parsed.fragment or parsed.port is not None:
        raise SUTSourceError("代码仓库 URL 不能包含端口、查询参数或锚点")
    host = (parsed.hostname or "").strip().lower()
    if not host or host not in allowed_git_hosts():
        allowed = "、".join(sorted(allowed_git_hosts()))
        raise SUTSourceError(f"不支持的代码托管域名 {host!r}，当前允许：{allowed}")
    return host


def _check_owner_repo(owner: str, repo: str) -> None:
    if not repo or owner in {".", ".."} or repo in {".", ".."}:
        raise SUTSourceError("仓库 URL 路径无效")


def _parse_https_url_components(text: str) -> tuple[str, str, str]:
    """Parse an HTTPS repo, tree, or MR/PR URL into ``(repo_url, extracted_ref, host)``."""
    parsed = urlsplit(text)
    host = _validate_https_host(parsed)
    path = parsed.path or ""

    mr_match = _REPO_MR_RE.fullmatch(path)
    if mr_match:
        owner = mr_match.group(1)
        repo = mr_match.group(2).removesuffix(".git")
        num = mr_match.group(3)
        _check_owner_repo(owner, repo)
        return f"https://{host}/{owner}/{repo}.git", f"PR#{num}", host

    tree_match = _REPO_TREE_RE.fullmatch(path)
    if tree_match:
        owner = tree_match.group(1)
        repo = tree_match.group(2).removesuffix(".git")
        _check_owner_repo(owner, repo)
        branch = unquote(tree_match.group(3)).strip("/")
        display_ref, _ = normalize_ref(branch)
        return f"https://{host}/{owner}/{repo}.git", display_ref, host

    repo_match = _REPO_ONLY_RE.fullmatch(path)
    if repo_match:
        owner = repo_match.group(1)
        repo = repo_match.group(2).removesuffix(".git")
        _check_owner_repo(owner, repo)
        return f"https://{host}/{owner}/{repo}.git", "", host

    raise SUTSourceError(
        "仓库 URL 应为 https://gitcode.com/<owner>/<repo>.git"
        "（也支持直接粘贴 /tree/<分支> 或 /pull/<PR号> 链接）"
    )


def validate_repo_url(
    raw: Any,
    *,
    allow_local: bool = False,
    allow_empty: bool = False,
) -> str:
    """Validate and canonicalize an Agent Memory repository URL (official or fork)."""
    if raw is None:
        if allow_empty:
            return ""
        raise SUTSourceError("代码仓库 URL 不能为空")
    if not isinstance(raw, str):
        raise SUTSourceError("代码仓库 URL 必须是字符串")
    text = raw.strip()
    if not text:
        if allow_empty:
            return ""
        raise SUTSourceError("代码仓库 URL 不能为空")
    if len(text) > 360 or any(ord(ch) < 32 or ch.isspace() for ch in text):
        raise SUTSourceError("代码仓库 URL 包含无效字符或长度超限")
    if text.startswith("-"):
        raise SUTSourceError("代码仓库 URL 不能以连字符开头")

    if allow_local and text.startswith("/"):
        candidate = Path(text)
        if ".." in candidate.parts:
            raise SUTSourceError("本地仓库路径不能包含 ..")
        resolved = candidate.resolve()
        if not resolved.is_dir():
            raise SUTSourceError(f"本地仓库目录不存在：{resolved}")
        return str(resolved)

    repo_url, _, _ = _parse_https_url_components(text)
    return repo_url


def normalize_repo_url(raw: Any, *, allow_local: bool = False) -> str:
    """Validate and canonicalize an optional repository URL (empty returns ``""``)."""
    return validate_repo_url(raw, allow_local=allow_local, allow_empty=True)


def parse_pr_reference(ref: str, *, host: str = "") -> tuple[str, str, str] | None:
    """Parse a PR/MR shorthand or ref into ``(number, display_ref, fetch_ref)`` or ``None``."""
    text = (ref or "").strip()
    mr_match = _MR_SHORT_RE.fullmatch(text)
    if mr_match:
        num = mr_match.group(1)
        fetch = (
            f"refs/pull/{num}/head" if host == "github.com" else f"refs/merge-requests/{num}/head"
        )
        return num, f"PR#{num}", fetch
    mr_full = _MR_FULL_RE.fullmatch(text)
    if mr_full:
        num = mr_full.group(1)
        return num, f"PR#{num}", text
    pr_match = _PR_SHORT_RE.fullmatch(text)
    if pr_match:
        num = pr_match.group(1)
        fetch = (
            f"refs/merge-requests/{num}/head" if host == "gitcode.com" else f"refs/pull/{num}/head"
        )
        return num, f"PR#{num}", fetch
    pr_full = _PR_FULL_RE.fullmatch(text)
    if pr_full:
        num = pr_full.group(1)
        return num, f"PR#{num}", text
    return None


def normalize_ref(raw: Any, *, host: str = "") -> tuple[str, str]:
    """Validate a branch/tag/commit/PR reference and return ``(display_ref, fetch_ref)``."""
    if raw is None:
        return "", ""
    if not isinstance(raw, str):
        raise SUTSourceError("分支 / Commit / PR 必须是字符串")
    text = raw.strip()
    if not text:
        return "", ""
    if len(text) > 200 or any(ord(ch) < 32 for ch in text):
        raise SUTSourceError("分支 / Commit / PR 长度超限或包含控制字符")
    if text.startswith("-"):
        raise SUTSourceError("分支 / Commit / PR 不能以连字符开头")

    parsed_pr = parse_pr_reference(text, host=host)
    if parsed_pr is not None:
        return parsed_pr[1], parsed_pr[2]

    if any(ch.isspace() for ch in text):
        raise SUTSourceError("分支 / Commit / PR 不能包含空格")
    if any(tok in text for tok in _FORBIDDEN_REF_TOKENS):
        raise SUTSourceError(f"分支 / Commit / PR 包含非法片段：{text!r}")
    if text.endswith(("/", ".")) or not _SAFE_REF_RE.fullmatch(text):
        raise SUTSourceError(f"分支 / Commit / PR 格式无效：{text!r}")
    if text.startswith("refs/") and not text.startswith(("refs/heads/", "refs/tags/")):
        raise SUTSourceError("仅支持普通分支名、标签名、Commit SHA 或 PR 编号")
    return text, text


def extract_mr_number(ref: str) -> str:
    """Return numeric PR/MR ID extracted from ``ref`` or ``""``."""
    parsed = parse_pr_reference(ref)
    return parsed[0] if parsed is not None else ""


def _resolve_url_and_ref_inputs(
    repo_text: str,
    ref_text: str,
    *,
    allow_local: bool,
) -> tuple[str, str, str]:
    detected_host = ""
    if ref_text.startswith(("https://", "http://")):
        parsed_repo, parsed_ref, detected_host = _parse_https_url_components(ref_text)
        if repo_text:
            canon_repo = normalize_repo_url(repo_text, allow_local=allow_local)
            if canon_repo.lower() != parsed_repo.lower():
                raise SUTSourceError(
                    "分支/PR 链接中的仓库地址与「代码仓库 URL」不一致，请保持一致或留空仓库 URL"
                )
        return parsed_repo, parsed_ref, detected_host
    if repo_text.startswith(("https://", "http://")):
        parsed_repo, extracted_ref, detected_host = _parse_https_url_components(repo_text)
        return parsed_repo, (ref_text or extracted_ref), detected_host
    if repo_text:
        repo_text = normalize_repo_url(repo_text, allow_local=allow_local)
    if repo_text and repo_text.startswith("https://"):
        detected_host = (urlsplit(repo_text).hostname or "").lower()
    return repo_text, ref_text, detected_host


def normalize_sut_source(payload: Any, *, allow_local: bool = False) -> dict[str, str]:
    """Normalize ``sut_source`` (direct repo URL, browser ``/tree/<branch>``, or ``/pull/<id>``)."""
    if payload is None:
        return dict(EMPTY_SUT_SOURCE)
    if not isinstance(payload, Mapping):
        raise SUTSourceError("代码来源配置必须是对象")
    unknown = set(payload.keys()) - {"repo_url", "ref"}
    if unknown:
        raise SUTSourceError(f"代码来源包含未知字段：{', '.join(sorted(unknown))}")

    raw_repo = payload.get("repo_url", "")
    raw_ref = payload.get("ref", "")
    if raw_repo is not None and not isinstance(raw_repo, str):
        raise SUTSourceError("代码仓库 URL 必须是字符串")
    if raw_ref is not None and not isinstance(raw_ref, str):
        raise SUTSourceError("分支 / Commit / PR 必须是字符串")

    repo_text, ref_text, detected_host = _resolve_url_and_ref_inputs(
        (raw_repo or "").strip(), (raw_ref or "").strip(), allow_local=allow_local
    )
    display_ref, _ = normalize_ref(ref_text, host=detected_host)
    return {"repo_url": repo_text, "ref": display_ref}


def is_custom_sut_source(source: Mapping[str, Any] | None) -> bool:
    """Return True when a source mapping specifies any custom repo URL or ref."""
    if not isinstance(source, Mapping):
        return False
    return bool(str(source.get("repo_url") or "").strip() or str(source.get("ref") or "").strip())


def is_official_default_source(repo_url: str, ref: str) -> bool:
    """Return True ONLY for official ``openJiuwen/agent-memory`` on ``mem2.0``."""
    norm_repo = (repo_url or "").strip().rstrip("/")
    norm_ref = (ref or "").strip()
    official_no_git = OFFICIAL_SUT_REPO[:-4].lower()
    repo_is_official = not norm_repo or norm_repo.lower() in {
        OFFICIAL_SUT_REPO.lower(),
        official_no_git,
    }
    ref_is_default = not norm_ref or norm_ref == OFFICIAL_SUT_BRANCH
    return repo_is_official and ref_is_default


def is_report_official_main(subject_section: Mapping[str, Any]) -> bool:
    """Determine whether a report's ``1_test_subject`` represents official ``mem2.0`` main."""
    if not isinstance(subject_section, Mapping):
        return True
    explicit_flag = subject_section.get("is_official_main")
    if isinstance(explicit_flag, bool):
        return explicit_flag
    if subject_section.get("is_custom_branch") or str(subject_section.get("sut_mr") or "").strip():
        return False
    ref = str(subject_section.get("ref") or subject_section.get("sut_branch") or "").strip()
    if ref and ref != OFFICIAL_SUT_BRANCH:
        return False
    explicit_repo = str(subject_section.get("sut_repo") or "").strip()
    if explicit_repo and not is_official_default_source(explicit_repo, ""):
        return False
    subj_type = str(subject_section.get("subject_type") or "").strip()
    subj_id = str(subject_section.get("subject_id") or "").strip()
    if "agent_memory" in {subj_type, subj_id}:
        repo = str(subject_section.get("repository") or "").strip()
        host = (urlsplit(repo).hostname or "").strip().lower() if repo else ""
        if host in allowed_git_hosts() and not is_official_default_source(repo, ""):
            return False
    return True


def _effective_repo_and_ref(
    repo_url: str,
    ref: str,
    *,
    allow_local: bool,
) -> tuple[str, str, str, str]:
    normalized = normalize_sut_source({"repo_url": repo_url, "ref": ref}, allow_local=allow_local)
    effective_repo = normalized["repo_url"] or OFFICIAL_SUT_REPO
    host = (
        (urlsplit(effective_repo).hostname or "").lower()
        if effective_repo.startswith("https://")
        else ""
    )
    display_ref, fetch_ref = normalize_ref(normalized["ref"], host=host)
    if not fetch_ref:
        is_official_repo = effective_repo.lower() == OFFICIAL_SUT_REPO.lower()
        display_ref = OFFICIAL_SUT_BRANCH if is_official_repo else "HEAD"
        fetch_ref = display_ref
    mr_num = extract_mr_number(display_ref) or extract_mr_number(fetch_ref)
    return effective_repo, display_ref, fetch_ref, mr_num


def resolve_sut_source(
    bench: Path,
    repo_url: str = "",
    ref: str = "",
    *,
    options: SutResolveOptions | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Resolve official/fork repo + branch/commit/PR into a commit and optional checkout."""
    opts = options if options is not None else SutResolveOptions(**kwargs)
    bench_root = Path(bench).resolve()
    effective_repo, display_ref, fetch_ref, mr_num = _effective_repo_and_ref(
        repo_url, ref, allow_local=opts.allow_local
    )
    allow_file_proto = opts.allow_local and effective_repo.startswith("/")
    is_sha = bool(HEX_SHA_RE.fullmatch(fetch_ref))
    is_official = is_official_default_source(effective_repo, display_ref)

    subject = ""
    committed_at = ""
    checkout_dir = ""
    deps_changed = False
    deps_warning = ""

    if opts.fast_ls_remote and not opts.materialize and not is_sha:
        commit = ls_remote_commit(
            effective_repo,
            fetch_ref,
            allow_file_protocol=allow_file_proto,
            timeout=min(opts.timeout_seconds, 25.0),
        )
        if is_official:
            record_official_main_head(bench_root, commit)
    else:
        mirror_dir, lock_path = mirror_paths(bench_root, effective_repo)
        with lock_path.open("a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            ensure_mirror(mirror_dir)
            commit = fetch_commit_into_mirror(
                mirror_dir,
                effective_repo,
                fetch_ref,
                allow_file_protocol=allow_file_proto,
                timeout=opts.timeout_seconds,
            )
            subject, committed_at = commit_metadata(mirror_dir, commit)
            if is_official:
                record_official_main_head(bench_root, commit, mirror_dir=mirror_dir)

        if opts.materialize:
            co_path = materialize_checkout(bench_root, mirror_dir, commit)
            checkout_dir = str(co_path)
            base_dir = opts.base_sut if opts.base_sut is not None else (bench_root / "env" / "sut")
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


def prepare_sut_checkout(
    bench: Path,
    repo_url: str = "",
    ref: str = "",
    *,
    options: SutResolveOptions | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Resolve and materialize an immutable detached SUT checkout for execution."""
    if options is not None:
        resolved_opts = SutResolveOptions(
            allow_local=options.allow_local,
            materialize=True,
            fast_ls_remote=False,
            base_sut=options.base_sut,
            timeout_seconds=options.timeout_seconds,
        )
    else:
        resolved_opts = SutResolveOptions(
            **{**kwargs, "materialize": True, "fast_ls_remote": False}
        )
    return resolve_sut_source(bench, repo_url, ref, options=resolved_opts)


__all__ = [
    "DEFAULT_ALLOWED_GIT_HOSTS",
    "EMPTY_SUT_SOURCE",
    "OFFICIAL_SUT_BRANCH",
    "OFFICIAL_SUT_REPO",
    "SUTSourceError",
    "SutResolveOptions",
    "allowed_git_hosts",
    "check_dependency_drift",
    "extract_mr_number",
    "has_remote_origin",
    "is_custom_sut_source",
    "is_official_default_source",
    "is_report_official_main",
    "latest_official_main_revision",
    "normalize_ref",
    "normalize_repo_url",
    "normalize_sut_source",
    "parse_pr_reference",
    "prepare_sut_checkout",
    "record_official_main_head",
    "resolve_sut_source",
    "short_repo_label",
    "validate_repo_url",
]
