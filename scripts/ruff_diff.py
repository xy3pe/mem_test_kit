#!/usr/bin/env python3
"""Incremental Ruff gate: full check on added .py files, diff-line check on modified files."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def parse_changed_lines(diff_text: str) -> set[int]:
    """Parse ``git diff -U0`` output and return the set of 1-based changed line numbers."""
    lines: set[int] = set()
    for raw in diff_text.splitlines():
        match = _HUNK_RE.match(raw)
        if not match:
            continue
        start = int(match.group(1))
        count = 1 if match.group(2) is None else int(match.group(2))
        if count == 0:
            continue
        lines.update(range(start, start + count))
    return lines


def filter_ruff_findings(
    findings: list[dict[str, object]],
    changed_lines: set[int] | None,
) -> list[dict[str, object]]:
    """Keep all findings when ``changed_lines`` is None, else keep findings overlapping diff."""
    if changed_lines is None:
        return list(findings)
    kept: list[dict[str, object]] = []
    for item in findings:
        loc = item.get("location")
        end_loc = item.get("end_location")
        start_row = int(loc["row"]) if isinstance(loc, dict) and "row" in loc else 0
        if isinstance(end_loc, dict) and "row" in end_loc:
            end_row = int(end_loc["row"])
        else:
            end_row = start_row
        if any(row in changed_lines for row in range(start_row, max(start_row, end_row) + 1)):
            kept.append(item)
    return kept


def _git(*args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else ""


def _parse_name_status(output: str) -> tuple[list[str], list[str]]:
    added: list[str] = []
    modified: list[str] = []
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status, rel_path = parts[0], parts[-1]
        if not Path(rel_path).is_file():
            continue
        (added if status.startswith("A") else modified).append(rel_path)
    return added, modified


def _collect_targets(base: str | None, staged: bool) -> tuple[list[str], list[str]]:
    """Return ``(added_files, modified_files)`` of existing Python paths."""
    if base:
        out = _git("diff", "--name-status", "--diff-filter=ACMR", f"{base}...HEAD", "--", "*.py")
        added, modified = _parse_name_status(out)
    elif staged:
        out = _git("diff", "--cached", "--name-status", "--diff-filter=ACMR", "--", "*.py")
        added, modified = _parse_name_status(out)
    else:
        out = _git("diff", "--name-status", "--diff-filter=ACMR", "HEAD", "--", "*.py")
        added, modified = _parse_name_status(out)
        untracked = _git("ls-files", "--others", "--exclude-standard", "--", "*.py")
        added.extend(p for p in untracked.splitlines() if p and Path(p).is_file())
    return sorted(set(added)), sorted(set(modified))


def _diff_lines_for_file(rel_path: str, base: str | None, staged: bool) -> set[int]:
    if base:
        diff_text = _git("diff", "-U0", f"{base}...HEAD", "--", rel_path)
    elif staged:
        diff_text = _git("diff", "--cached", "-U0", "--", rel_path)
    else:
        diff_text = _git("diff", "-U0", "HEAD", "--", rel_path)
    return parse_changed_lines(diff_text)


def _run_ruff_json(ruff_bin: str, files: list[str]) -> list[dict[str, object]]:
    proc = subprocess.run(
        [ruff_bin, "check", "--output-format=json", *files],
        capture_output=True,
        text=True,
        check=False,
    )
    if not proc.stdout.strip():
        return []
    parsed = json.loads(proc.stdout)
    return parsed if isinstance(parsed, list) else []


def _format_finding(item: dict[str, object]) -> str:
    filename = str(item.get("filename", ""))
    loc = item.get("location")
    row = loc.get("row", 0) if isinstance(loc, dict) else 0
    col = loc.get("column", 0) if isinstance(loc, dict) else 0
    code = str(item.get("code") or "RUFF")
    msg = str(item.get("message") or "")
    return f"{filename}:{row}:{col}: {code} {msg}"


def _check_added(ruff_bin: str, added: list[str], check_format: bool) -> list[str]:
    violations = [_format_finding(item) for item in _run_ruff_json(ruff_bin, added)]
    if check_format:
        fmt = subprocess.run(
            [ruff_bin, "format", "--check", *added],
            capture_output=True,
            text=True,
            check=False,
        )
        if fmt.returncode != 0:
            detail = (fmt.stdout + fmt.stderr).strip()
            violations.append(f"ruff format --check failed on added files:\n{detail}")
    return violations


def _check_modified(
    ruff_bin: str,
    modified: list[str],
    base: str | None,
    staged: bool,
) -> list[str]:
    by_path: dict[str, list[dict[str, object]]] = {}
    cwd = Path.cwd().resolve()
    for item in _run_ruff_json(ruff_bin, modified):
        raw_file = Path(str(item.get("filename", "")))
        try:
            rel = raw_file.resolve().relative_to(cwd).as_posix()
        except ValueError:
            rel = raw_file.as_posix()
        by_path.setdefault(rel, []).append(item)

    violations: list[str] = []
    for rel_path in modified:
        changed = _diff_lines_for_file(rel_path, base, staged)
        for item in filter_ruff_findings(by_path.get(rel_path, []), changed):
            violations.append(_format_finding(item))
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=None, help="Compare git diff against <base>...HEAD.")
    parser.add_argument("--staged", action="store_true", help="Inspect staged changes only.")
    parser.add_argument(
        "--check-format-added",
        action="store_true",
        help="Also run ``ruff format --check`` on newly added .py files.",
    )
    args = parser.parse_args(argv)

    ruff_bin = shutil.which("ruff")
    if ruff_bin is None:
        print("  [skip] ruff not found in PATH")
        return 0

    added, modified = _collect_targets(args.base, args.staged)
    if not added and not modified:
        print("  [ok] no modified .py files")
        return 0

    violations: list[str] = []
    if added:
        violations.extend(_check_added(ruff_bin, added, args.check_format_added))
    if modified:
        violations.extend(_check_modified(ruff_bin, modified, args.base, args.staged))

    if violations:
        for line in violations:
            print(line, file=sys.stderr)
        return 1

    print(f"  [ok] ruff diff check passed (added={len(added)}, modified={len(modified)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
