"""Summarize pytest and Node JUnit files without copying test payloads into GitHub Markdown."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from xml.etree.ElementTree import ParseError

REPORTS = {
    "static": {"architecture": "Architecture and repository checks"},
    "unit": {"frontend": "Frontend unit tests", "unit": "Python unit tests"},
    "integration": {"integration": "Offline integration tests"},
    "jiuwen": {"jiuwen": "Agent Memory compatibility"},
    "browser": {"browser": "Workbench and offline reports"},
}


Counts = tuple[int, int, int]


def read_counts(path: Path) -> Counts | None:
    # Only the test jobs parse XML. The overview runner needs just the standard library.
    from defusedxml import ElementTree as ET
    from defusedxml.common import DefusedXmlException

    try:
        cases = ET.parse(path).findall(".//testcase")
    except (OSError, ParseError, DefusedXmlException):
        return None
    if not cases:
        return None
    skipped = sum(case.find("skipped") is not None for case in cases)
    failed = sum(
        case.find("failure") is not None or case.find("error") is not None for case in cases
    )
    return len(cases) - failed - skipped, failed, skipped


def render_table(rows: dict[str, Counts | None], *, total: bool = False) -> bool:
    print("| Suite | Passed | Failures and errors | Skipped |")
    print("| --- | ---: | ---: | ---: |")
    passed = failed = skipped = 0
    missing = False
    for label, counts in rows.items():
        if counts is None:
            print(f"| {label} | No valid results | - | - |")
            missing = True
            continue
        p, f, s = counts
        print(f"| {label} | {p} | {f} | {s} |")
        passed += p
        failed += f
        skipped += s
    if total:
        title = "Subtotal" if missing else "Total"
        print(f"| **{title}** | **{passed}** | **{failed}** | **{skipped}** |")
    if missing or failed or skipped:
        print("\nTests failed, were skipped, or returned no results. See the job logs.")
        return False
    return True


def summarize(stage: str, directory: Path, output: Path | None = None) -> bool:
    """Use one unique output per matrix job. Only send counts to the overview."""
    suites = REPORTS[stage]
    data = {key: read_counts(directory / f"{key}.xml") for key in suites}
    if output:
        payload = json.dumps(data, separators=(",", ":"))
        with output.open("a", encoding="utf-8") as channel:
            print(f"{stage}={payload}", file=channel)
    return render_table({label: data[key] for key, label in suites.items()})


def parse_counts(values: object) -> Counts | None:
    if not isinstance(values, list) or len(values) != 3:
        return None
    if any(not isinstance(n, int) or isinstance(n, bool) or n < 0 for n in values):
        return None
    if not any(values):
        return None
    return values[0], values[1], values[2]


def render_overview(outputs: dict[str, str]) -> bool:
    """Keep the table order fixed even if the jobs finish out of order."""
    rows: dict[str, Counts | None] = {}
    for stage, suites in REPORTS.items():
        try:
            data = json.loads(outputs.get(stage, "{}"))
        except (ValueError, TypeError):
            data = {}
        for key, label in suites.items():
            values = data.get(key) if isinstance(data, dict) else None
            rows[label] = parse_counts(values)
    return render_table(rows, total=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=[*REPORTS, "overview"])
    parser.add_argument("directory", nargs="?", type=Path)
    args = parser.parse_args()
    if args.stage == "overview":
        ok = render_overview(json.loads(os.environ["TEST_RESULTS"]))
    else:
        if not args.directory:
            parser.error("a JUnit report directory is required")
        destination = os.environ.get("GITHUB_OUTPUT")
        ok = summarize(args.stage, args.directory, Path(destination) if destination else None)
    raise SystemExit(0 if ok else 1)
