"""Summarize pytest and Node JUnit files without copying test payloads into GitHub Markdown."""

from __future__ import annotations

import argparse
from pathlib import Path
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

REPORTS = {
    "static": {"architecture": "Architecture and repository checks"},
    "unit": {"frontend": "Frontend unit tests", "unit": "Python unit tests"},
    "integration": {"integration": "Offline integration tests"},
    "jiuwen": {"jiuwen": "Agent Memory compatibility"},
    "browser": {"browser": "Workbench and offline reports"},
}


def summarize(stage: str, directory: Path) -> bool:
    """Only accept complete reports with nonempty, successful test suites."""
    print("| Suite | Passed | Failures and errors | Skipped |")
    print("| --- | ---: | ---: | ---: |")
    complete = True
    for name, label in REPORTS[stage].items():
        try:
            cases = ET.parse(directory / f"{name}.xml").findall(".//testcase")
        except (OSError, ParseError, DefusedXmlException):
            cases = []
        if not cases:
            print(f"| {label} | No valid results | - | - |")
            complete = False
            continue
        skipped = sum(case.find("skipped") is not None for case in cases)
        failed = sum(
            case.find("failure") is not None or case.find("error") is not None for case in cases
        )
        print(f"| {label} | {len(cases) - failed - skipped} | {failed} | {skipped} |")
        if failed or skipped:
            complete = False
    if not complete:
        print("\nTests failed, were skipped, or returned no results. See the job log.")
    return complete


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=REPORTS)
    parser.add_argument("directory", type=Path)
    arguments = parser.parse_args()
    raise SystemExit(0 if summarize(arguments.stage, arguments.directory) else 1)
