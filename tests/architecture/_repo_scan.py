"""Shared repository discovery helpers for architecture guardrail tests."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "work",
        "cache",
        "datasets",
        "formal91p8",
        "__pycache__",
        "node_modules",
        ".assistant-artifacts",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".codex-staging-locomo-latest",
    }
)

SKIP_REL_PREFIXES = (
    "local-mini8/reports",
    "work/",
    "cache/",
    "datasets/",
)

LOCAL_SECRET_FILES = frozenset(
    {
        "config.env",
        ".env",
        "local-mini8/local.env",
        "docs/az-api.txt",
        "docs/ali-api-key.txt",
    }
)


def iter_repo_files(root: Path = REPO_ROOT) -> Iterator[tuple[str, Path]]:
    """Yield ``(posix_relpath, abs_path)`` for relevant repository files."""
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            if dirname in SKIP_DIR_NAMES:
                continue
            child_rel = dirname if rel_dir == "." else f"{rel_dir}/{dirname}"
            if any(
                child_rel == prefix.rstrip("/") or child_rel.startswith(prefix)
                for prefix in SKIP_REL_PREFIXES
            ):
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            abs_path = Path(dirpath) / filename
            rel_path = filename if rel_dir == "." else f"{rel_dir}/{filename}"
            if rel_path in LOCAL_SECRET_FILES:
                continue
            yield rel_path, abs_path


def count_lines(path: Path) -> int:
    """Count lines in a UTF-8 text file consistently."""
    return len(path.read_text(encoding="utf-8", errors="replace").splitlines())


def is_test_python_file(rel_path: str) -> bool:
    """Return True when ``rel_path`` is a test module."""
    name = Path(rel_path).name
    return rel_path.startswith(("tests/", "template/evaluation/smoke_test/")) or name.startswith(
        "test_"
    )
