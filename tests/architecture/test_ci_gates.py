"""Exercise the public check entry point and fail-closed CI reporting."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.architecture._repo_scan import REPO_ROOT


def test_jiuwen_stage_requires_the_sdk(tmp_path: Path) -> None:
    # A clean interpreter with no site packages must never report a successful SDK run.
    result = subprocess.run(
        ["bash", "scripts/check.sh", "--stage", "jiuwen"],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHON_BIN": f"{sys.executable} -I -S", "CI_REPORT_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "jiuwen_memory" in result.stderr


@pytest.mark.parametrize(
    ("case", "success"),
    [
        ("<testcase/>", True),
        ("<testcase><skipped/></testcase>", False),
        ("<testcase><error/></testcase>", False),
        ("<testcase><failure/></testcase>", False),
        ("", False),
        ("<unclosed>", False),
    ],
)
def test_ci_summary_requires_complete_results(tmp_path: Path, case: str, success: bool) -> None:
    from scripts.ci_summary import summarize

    report = tmp_path / "unit.xml"
    report.write_text(f"<testsuites><testsuite>{case}</testsuite></testsuites>", encoding="utf-8")
    assert not summarize("unit", tmp_path), "missing Node results must block the unit gate"
    (tmp_path / "frontend.xml").write_text("<testsuite><testcase/></testsuite>", encoding="utf-8")
    assert summarize("unit", tmp_path) is success


def test_ci_summary_rejects_entity_declarations(tmp_path: Path) -> None:
    from scripts.ci_summary import summarize

    (tmp_path / "jiuwen.xml").write_text(
        '<!DOCTYPE testsuite [<!ENTITY sample "demo">]>'
        '<testsuite><testcase name="&sample;"/></testsuite>',
        encoding="utf-8",
    )
    assert not summarize("jiuwen", tmp_path)


def test_matrix_summary_combines_all_suites_in_one_table(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts.ci_summary import render_overview

    results = {
        "browser": '{"browser":[9,0,0]}',
        "integration": '{"integration":[218,0,0]}',
        "unit": '{"frontend":[28,0,0],"unit":[522,0,0]}',
        "jiuwen": '{"jiuwen":[11,0,0]}',
        "static": '{"architecture":[28,0,0]}',
    }
    assert render_overview(results)
    table = capsys.readouterr().out
    assert table.count("| Suite |") == 1
    assert table.index("Architecture") < table.index("Frontend") < table.index("Workbench")
    assert "**816**" in table

    results["integration"] = '{"integration":[217,1,0]}'
    assert not render_overview(results)
    assert "| Offline integration tests | 217 | 1 | 0 |" in capsys.readouterr().out
    del results["unit"]
    assert not render_overview(results)
    partial = capsys.readouterr().out
    assert partial.count("No valid results") == 2
    assert "Subtotal" in partial

    results["unit"] = '{"frontend":[true,0,0],"unit":[0,0,0]}'
    assert not render_overview(results)
    assert capsys.readouterr().out.count("No valid results") == 2


def test_matrix_outputs_do_not_expose_test_content(tmp_path: Path) -> None:
    from scripts.ci_summary import summarize

    output = tmp_path / "output"
    (tmp_path / "jiuwen.xml").write_text(
        '<testsuite><testcase name="input"><failure>details</failure></testcase></testsuite>',
        encoding="utf-8",
    )
    assert not summarize("jiuwen", tmp_path, output)
    assert output.read_text(encoding="utf-8").strip() == 'jiuwen={"jiuwen":[0,1,0]}'
