"""Summarize pytest and Node JUnit files without copying test payloads into GitHub Markdown."""

from __future__ import annotations

import argparse
from pathlib import Path
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

REPORTS = {
    "static": {"architecture": "架构与仓库规范"},
    "unit": {"frontend": "前端单元测试", "unit": "Python 单元测试"},
    "integration": {"integration": "离线集成测试"},
    "jiuwen": {"jiuwen": "Agent Memory 兼容性"},
    "browser": {"browser": "工作台与离线报告"},
}


def summarize(stage: str, directory: Path) -> bool:
    """Only accept complete reports with nonempty, successful test suites."""
    print("| 测试范围 | 通过 | 失败或错误 | 跳过 |")
    print("| --- | ---: | ---: | ---: |")
    complete = True
    for name, label in REPORTS[stage].items():
        try:
            cases = ET.parse(directory / f"{name}.xml").findall(".//testcase")
        except (OSError, ParseError, DefusedXmlException):
            cases = []
        if not cases:
            print(f"| {label} | 无有效测试结果 | — | — |")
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
        print("\n测试未完整通过，请查看当前任务的步骤日志。")
    return complete


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=REPORTS)
    parser.add_argument("directory", type=Path)
    arguments = parser.parse_args()
    raise SystemExit(0 if summarize(arguments.stage, arguments.directory) else 1)
