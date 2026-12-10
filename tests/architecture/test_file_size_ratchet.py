"""Zero-exception file-size gate enforcing coding-standards.md hard limits."""

from __future__ import annotations

import unittest
from pathlib import Path

from tests.architecture._repo_scan import (
    REPO_ROOT,
    count_lines,
    is_test_python_file,
    iter_repo_files,
)

PROD_PY_LIMIT = 600
TEST_PY_LIMIT = 800
JS_LIMIT = 450
CSS_LIMIT = 400
SH_LIMIT = 200
ROOT_AGENTS_LIMIT = 180


def limit_for_path(rel_path: str) -> int | None:
    """Return line limit for a tracked source path, or None if unrestricted."""
    suffix = Path(rel_path).suffix
    if suffix == ".py":
        return TEST_PY_LIMIT if is_test_python_file(rel_path) else PROD_PY_LIMIT
    if suffix in {".js", ".cjs", ".mjs"}:
        return JS_LIMIT
    if suffix == ".css":
        return CSS_LIMIT
    if suffix == ".sh":
        return SH_LIMIT
    return None


def collect_oversized_files(root: Path = REPO_ROOT) -> dict[str, int]:
    """Scan repository and return ``{rel_path: line_count}`` exceeding hard limits."""
    oversized: dict[str, int] = {}
    for rel_path, abs_path in iter_repo_files(root):
        limit = limit_for_path(rel_path)
        if limit is None:
            continue
        lines = count_lines(abs_path)
        if lines > limit:
            oversized[rel_path] = lines
    return oversized


def format_size_violations(oversized: dict[str, int]) -> list[str]:
    """Format violation messages for any oversized files."""
    errors: list[str] = []
    for rel_path, lines in sorted(oversized.items()):
        limit = limit_for_path(rel_path)
        errors.append(
            f"OVERSIZED FILE: {rel_path} has {lines} lines (hard limit {limit}). "
            "Split into smaller focused modules."
        )
    return errors


class FileSizeLimitTest(unittest.TestCase):
    """Enforce zero-exception file size hard limits across the entire repository."""

    def test_all_files_within_hard_size_limits(self) -> None:
        oversized = collect_oversized_files(REPO_ROOT)
        errors = format_size_violations(oversized)
        if errors:
            self.fail("\n".join(errors))

    def test_root_agents_stays_concise(self) -> None:
        agents_path = REPO_ROOT / "AGENTS.md"
        lines = count_lines(agents_path)
        self.assertLessEqual(
            lines,
            ROOT_AGENTS_LIMIT,
            f"Root AGENTS.md has {lines} lines (limit {ROOT_AGENTS_LIMIT}).",
        )

    def test_size_checker_rejects_oversized_files(self) -> None:
        errors = format_size_violations(
            {
                "mem_eval/new_big.py": 601,
                "mem_eval_workbench/frontend/js/big.js": 451,
            }
        )
        joined = "\n".join(errors)
        self.assertIn("OVERSIZED FILE: mem_eval/new_big.py", joined)
        self.assertIn("OVERSIZED FILE: mem_eval_workbench/frontend/js/big.js", joined)


if __name__ == "__main__":
    unittest.main()
