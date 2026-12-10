"""Repository URL normalization, display labels, and safe HTTP(S) URL validation."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_SSH_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+@([A-Za-z0-9._-]+):(.+)$")
_LOCAL_SCHEME = "file://"


def validate_http_url(raw: Any, label: str = "url", *, allow_empty: bool = False) -> str:
    """Validate an HTTP(S) URL without embedded credentials or control characters."""
    text = str(raw or "").strip()
    if not text:
        if allow_empty:
            return ""
        raise ValueError(f"{label} must be a non-empty HTTP(S) URL")
    if len(text) > 512 or "$" in text or any(ord(ch) < 32 for ch in text):
        raise ValueError(f"{label} contains invalid characters")
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"{label} must be a valid HTTP(S) URL")
    if parsed.username or parsed.password:
        raise ValueError(f"{label} must not embed credentials")
    return text.rstrip("/")


def normalize_repo_url(raw: Any, *, allow_local: bool = False) -> str:
    """Normalize a Git repository URL (HTTPS or allowed local path) without credentials."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("repository URL must be non-empty")
    if len(text) > 512 or any(ord(ch) < 32 for ch in text):
        raise ValueError("repository URL contains invalid characters")
    if text.startswith("https://"):
        parsed = urlsplit(text)
        if not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("HTTPS repository URL must have a hostname and no credentials")
        clean_path = parsed.path.rstrip("/")
        if not clean_path or clean_path == "/":
            raise ValueError("HTTPS repository URL must include a repository path")
        return f"https://{parsed.netloc}{clean_path}"
    if allow_local:
        local = text[len(_LOCAL_SCHEME) :] if text.startswith(_LOCAL_SCHEME) else text
        resolved = Path(local).expanduser().resolve()
        if resolved.exists():
            return str(resolved)
    raise ValueError(f"unsupported repository URL: {text!r}")


def short_repo_label(repo_url: str) -> str:
    """Return compact ``owner/repo`` display label from a Git HTTPS/SSH URL or local path."""
    raw = str(repo_url or "").strip().rstrip("/")
    if not raw:
        return ""
    if raw.endswith(".git"):
        raw = raw[:-4]
    ssh_match = _SSH_REPO_RE.match(raw)
    if ssh_match:
        path_part = ssh_match.group(2).strip("/")
    elif "://" in raw:
        path_part = urlsplit(raw).path.strip("/")
    else:
        path_part = raw.strip("/")
    parts = [segment for segment in path_part.split("/") if segment]
    if len(parts) >= 2:
        return f"{parts[-2]}/{parts[-1]}"
    return parts[-1] if parts else raw
