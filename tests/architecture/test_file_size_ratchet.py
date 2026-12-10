"""File-size ratchet gate enforcing coding-standards.md hard limits."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from tests.architecture._repo_scan import (
    REPO_ROOT,
    count_lines,
    is_test_python_file,
    iter_repo_files,
)

BASELINE_PATH = Path(__file__).resolve().with_name("size_baseline.json")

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
    if suffix == ".js":
        return JS_LIMIT
    if suffix == ".css":
        return CSS_LIMIT
    if suffix == ".sh" or rel_path == "mem2-lme":
        return SH_LIMIT
    return None


def collect_oversized_files(root: Path = REPO_ROOT) -> dict[str, int]:
    """Scan repository and return ``{rel_path: line_count}`` exceeding limits."""
    oversized: dict[str, int] = {}
    for rel_path, abs_path in iter_repo_files(root):
        limit = limit_for_path(rel_path)
        if limit is None:
            continue
        lines = count_lines(abs_path)
        if lines > limit:
            oversized[rel_path] = lines
    return oversized


def evaluate_size_ratchet(
    oversized: dict[str, int],
    baseline: dict[str, int],
    root: Path = REPO_ROOT,
) -> list[str]:
    """Return violation messages for new/grown oversized files or stale baseline entries."""
    errors: list[str] = []
    for rel_path, lines in sorted(oversized.items()):
        limit = limit_for_path(rel_path)
        if rel_path not in baseline:
            errors.append(
                f"NEW OVERSIZED FILE: {rel_path} has {lines} lines (limit {limit}). "
                "Split into smaller modules instead of adding to size_baseline.json."
            )
            continue
        allowed = baseline[rel_path]
        if lines > allowed:
            errors.append(
                f"SIZE REGRESSION: {rel_path} grew from {allowed} to {lines} lines "
                f"(limit {limit}). Refactor down; never grow baselined files."
            )

    for rel_path, allowed in sorted(baseline.items()):
        target = root / rel_path
        limit = limit_for_path(rel_path)
        if not target.exists():
            errors.append(
                f"STALE BASELINE: {rel_path} no longer exists; remove it from size_baseline.json."
            )
        elif limit is not None and count_lines(target) <= limit:
            errors.append(
                f"STALE BASELINE: {rel_path} is now <= {limit} lines (baseline was {allowed}); "
                "remove it from size_baseline.json to lock in the improvement."
            )
    return errors


class FileSizeRatchetTest(unittest.TestCase):
    """Enforce file size limits and non-increasing ratchet on legacy oversized files."""

    def test_file_size_ratchet(self) -> None:
        baseline: dict[str, int] = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        oversized = collect_oversized_files(REPO_ROOT)
        errors = evaluate_size_ratchet(oversized, baseline, REPO_ROOT)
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

    def test_ratchet_rejects_new_and_grown_oversized_files(self) -> None:
        errors = evaluate_size_ratchet(
            oversized={"mem_eval/new_big.py": 601, "local-mini8/daily_report.py": 7000},
            baseline={"local-mini8/daily_report.py": 6586},
            root=REPO_ROOT,
        )
        joined = "\n".join(errors)
        self.assertIn("NEW OVERSIZED FILE: mem_eval/new_big.py", joined)
        self.assertIn("SIZE REGRESSION: local-mini8/daily_report.py", joined)


if __name__ == "__main__":
    unittest.main()
