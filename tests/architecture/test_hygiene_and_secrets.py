"""Repository hygiene gates: sys.path ratchet, secret scanning, TOML/Shell/JS syntax."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tomllib
import unittest
from pathlib import Path

from tests.architecture._repo_scan import REPO_ROOT, iter_repo_files

SYS_PATH_BASELINE_PATH = Path(__file__).resolve().with_name("sys_path_baseline.json")

_SYS_PATH_RX = re.compile(r"sys\.path\.(?:insert|append)|spec_from_file_location")

_SECRET_RX = re.compile(
    r"(?:sk-[A-Za-z0-9]{20,}"
    r"|ghp_[A-Za-z0-9]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)"
)

_SECRET_SCAN_SUFFIXES = frozenset(
    {".py", ".sh", ".js", ".css", ".yml", ".yaml", ".json", ".toml", ".md", ".env"}
)


def collect_sys_path_bypasses(root: Path = REPO_ROOT) -> dict[str, int]:
    """Count ``sys.path.insert/append`` and ``spec_from_file_location`` per Python file."""
    counts: dict[str, int] = {}
    for rel_path, abs_path in iter_repo_files(root):
        if (
            not rel_path.endswith(".py")
            or rel_path == "tests/architecture/test_hygiene_and_secrets.py"
        ):
            continue
        text = abs_path.read_text(encoding="utf-8", errors="replace")
        hits = len(_SYS_PATH_RX.findall(text))
        if hits > 0:
            counts[rel_path] = hits
    return counts


def evaluate_sys_path_ratchet(
    counts: dict[str, int],
    baseline: dict[str, int],
) -> list[str]:
    """Reject new or increased sys.path/importlib bypasses and flag stale baseline items."""
    errors: list[str] = []
    for rel_path, count in sorted(counts.items()):
        if rel_path not in baseline:
            errors.append(
                f"NEW SYS.PATH/IMPORTLIB BYPASS: {rel_path} has {count} occurrence(s). "
                "Use package imports instead of mutating sys.path."
            )
        elif count > baseline[rel_path]:
            errors.append(
                f"SYS.PATH REGRESSION: {rel_path} increased from {baseline[rel_path]} to {count}."
            )
    for rel_path in sorted(set(baseline) - set(counts)):
        errors.append(
            f"STALE SYS.PATH BASELINE: {rel_path} now has 0 occurrences; "
            "remove it from sys_path_baseline.json."
        )
    return errors


def scan_hardcoded_secrets(root: Path = REPO_ROOT) -> list[str]:
    """Scan repository text files for leaked API keys or private keys."""
    findings: list[str] = []
    for rel_path, abs_path in iter_repo_files(root):
        if abs_path.suffix not in _SECRET_SCAN_SUFFIXES and abs_path.name != "mem2-lme":
            continue
        if rel_path == "tests/architecture/test_hygiene_and_secrets.py":
            continue
        lines = abs_path.read_text(encoding="utf-8", errors="replace").splitlines()
        for line_no, line in enumerate(lines, start=1):
            if "secret-allowlist" in line:
                continue
            match = _SECRET_RX.search(line)
            if match:
                findings.append(
                    f"POTENTIAL SECRET: {rel_path}:{line_no} matched '{match.group(0)[:12]}...'"
                )
    return findings


class HygieneAndSecretsTest(unittest.TestCase):
    """Static hygiene, secret scanning, and syntax checks for repo assets."""

    def test_sys_path_ratchet(self) -> None:
        baseline: dict[str, int] = json.loads(SYS_PATH_BASELINE_PATH.read_text(encoding="utf-8"))
        counts = collect_sys_path_bypasses(REPO_ROOT)
        errors = evaluate_sys_path_ratchet(counts, baseline)
        if errors:
            self.fail("\n".join(errors))

    def test_sys_path_ratchet_rejects_new_and_increased_usage(self) -> None:
        errors = evaluate_sys_path_ratchet(
            counts={"mem_eval/new_mod.py": 1, "local-mini8/daily_runner.py": 6},
            baseline={"local-mini8/daily_runner.py": 5},
        )
        joined = "\n".join(errors)
        self.assertIn("NEW SYS.PATH/IMPORTLIB BYPASS: mem_eval/new_mod.py", joined)
        self.assertIn("SYS.PATH REGRESSION: local-mini8/daily_runner.py", joined)

    def test_secret_scanner_detects_leaked_key_pattern(self) -> None:
        fake_key = "sk-" + ("A1b2C3d4E5" * 3)
        self.assertIsNotNone(_SECRET_RX.search(fake_key))

    def test_no_hardcoded_secrets(self) -> None:
        findings = scan_hardcoded_secrets(REPO_ROOT)
        if findings:
            self.fail("\n".join(findings))

    def test_pyproject_toml_is_valid(self) -> None:
        pyproject_path = REPO_ROOT / "pyproject.toml"
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        self.assertIn("project", data)
        self.assertIn("ruff", data.get("tool", {}))
        self.assertIn("pytest", data.get("tool", {}))

    def test_shell_scripts_pass_bash_syntax(self) -> None:
        if shutil.which("bash") is None:
            self.skipTest("bash not available in PATH")
        errors: list[str] = []
        for rel_path, abs_path in iter_repo_files(REPO_ROOT):
            if abs_path.suffix == ".sh" or rel_path in {"mem2-lme", ".githooks/pre-commit"}:
                proc = subprocess.run(
                    ["bash", "-n", str(abs_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    errors.append(f"bash -n failed for {rel_path}: {proc.stderr.strip()}")
        if errors:
            self.fail("\n".join(errors))

    def test_javascript_files_pass_node_syntax(self) -> None:
        if shutil.which("node") is None:
            self.skipTest("node not available in PATH")
        errors: list[str] = []
        for rel_path, abs_path in iter_repo_files(REPO_ROOT):
            if abs_path.suffix not in {".js", ".cjs", ".mjs"}:
                continue
            proc = subprocess.run(
                ["node", "--check", str(abs_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                errors.append(f"node --check failed for {rel_path}: {proc.stderr.strip()}")
        if errors:
            self.fail("\n".join(errors))

    def test_ruff_diff_hunk_parser_and_filter(self) -> None:
        from scripts.ruff_diff import filter_ruff_findings, parse_changed_lines

        diff = "@@ -10,0 +12,2 @@\n+a = 1\n+b = 2\n@@ -30,2 +32,0 @@\n-old\n@@ -50 +50 @@\n+c = 3\n"
        changed = parse_changed_lines(diff)
        self.assertEqual(changed, {12, 13, 50})
        findings = [
            {"code": "E501", "location": {"row": 5}, "end_location": {"row": 5}},
            {"code": "F401", "location": {"row": 13}, "end_location": {"row": 13}},
            {"code": "B904", "location": {"row": 49}, "end_location": {"row": 51}},
        ]
        filtered = filter_ruff_findings(findings, changed)
        self.assertEqual([f["code"] for f in filtered], ["F401", "B904"])


if __name__ == "__main__":
    unittest.main()
