"""Zero-exception repository hygiene gates: zero sys.path hacks, secrets, syntax."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tomllib
import unittest
from pathlib import Path

from tests.architecture._repo_scan import REPO_ROOT, iter_repo_files

_SYS_PATH_RX = re.compile(r"sys\.path\.(?:insert|append)|spec_from_file_location")

_SECRET_RX = re.compile(
    r"(?:sk-[A-Za-z0-9]{20,}"
    r"|ghp_[A-Za-z0-9]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)"
)

_SECRET_SCAN_SUFFIXES = frozenset(
    {".py", ".sh", ".js", ".cjs", ".mjs", ".css", ".yml", ".yaml", ".json", ".toml", ".md", ".env"}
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


def format_sys_path_violations(counts: dict[str, int]) -> list[str]:
    """Format violation messages for any sys.path/importlib bypass."""
    return [
        f"FORBIDDEN SYS.PATH/IMPORTLIB BYPASS: {rel_path} has {count} occurrence(s). "
        "Use standard package imports instead."
        for rel_path, count in sorted(counts.items())
    ]


def scan_hardcoded_secrets(root: Path = REPO_ROOT) -> list[str]:
    """Scan repository text files for leaked API keys or private keys."""
    findings: list[str] = []
    for rel_path, abs_path in iter_repo_files(root):
        if abs_path.suffix not in _SECRET_SCAN_SUFFIXES:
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


_PROD_IP_RX = re.compile(r"\b(?:113\.46\.219\.251|113\.47\.11\.30)\b")
_PROD_IP_SCAN_PREFIXES = (
    "mem_eval/",
    "mem_eval_gateway/",
    "mem_eval_workbench/",
    "configs/",
    "deploy/",
    "scripts/",
)


def scan_hardcoded_prod_ips(root: Path = REPO_ROOT) -> list[str]:
    """Reject hardcoded routine/production host IPs in code, configs, and deploy assets."""
    findings: list[str] = []
    for rel_path, abs_path in iter_repo_files(root):
        if not rel_path.startswith(_PROD_IP_SCAN_PREFIXES):
            continue
        if abs_path.suffix not in _SECRET_SCAN_SUFFIXES:
            continue
        lines = abs_path.read_text(encoding="utf-8", errors="replace").splitlines()
        for line_no, line in enumerate(lines, start=1):
            if _PROD_IP_RX.search(line):
                findings.append(f"HARDCODED PROD IP: {rel_path}:{line_no}")
    return findings


class HygieneAndSecretsTest(unittest.TestCase):
    """Static hygiene, zero sys.path bypasses, secret scanning, and syntax checks."""

    def test_zero_sys_path_or_spec_bypasses(self) -> None:
        counts = collect_sys_path_bypasses(REPO_ROOT)
        errors = format_sys_path_violations(counts)
        if errors:
            self.fail("\n".join(errors))

    def test_sys_path_checker_rejects_bypasses(self) -> None:
        errors = format_sys_path_violations({"mem_eval/new_mod.py": 1})
        self.assertIn("FORBIDDEN SYS.PATH/IMPORTLIB BYPASS: mem_eval/new_mod.py", "\n".join(errors))

    def test_no_legacy_directories_remain(self) -> None:
        for legacy in (
            "local-mini8",
            "template",
            "infra",
            "mem2-eval-launch-gate",
            "mem2-run-health",
        ):
            self.assertFalse(
                (REPO_ROOT / legacy).exists(),
                f"Retired directory '{legacy}/' must not exist in repository.",
            )

    def test_no_retired_mem2_headers_or_units_remain(self) -> None:
        systemd_dir = REPO_ROOT / "deploy" / "systemd"
        retired_units = sorted(p.name for p in systemd_dir.glob("mem2-*"))
        self.assertEqual(retired_units, [], f"Retired mem2 systemd units found: {retired_units}")

        header_hits: list[str] = []
        for rel_path, abs_path in iter_repo_files(REPO_ROOT):
            if not rel_path.startswith(
                ("mem_eval/", "mem_eval_gateway/", "mem_eval_workbench/", "tests/")
            ):
                continue
            if rel_path == "tests/architecture/test_hygiene_and_secrets.py":
                continue
            if abs_path.suffix not in {".py", ".js", ".mjs", ".cjs"}:
                continue
            text = abs_path.read_text(encoding="utf-8", errors="ignore")
            if "x-mem2-" in text.lower():
                header_hits.append(rel_path)
        self.assertEqual(header_hits, [], f"Retired X-Mem2-* headers found in: {header_hits}")

    def test_secret_scanner_detects_leaked_key_pattern(self) -> None:
        fake_key = "sk-" + ("A1b2C3d4E5" * 3)
        self.assertIsNotNone(_SECRET_RX.search(fake_key))

    def test_no_hardcoded_secrets(self) -> None:
        findings = scan_hardcoded_secrets(REPO_ROOT)
        if findings:
            self.fail("\n".join(findings))

    def test_no_hardcoded_prod_ips_in_code_or_configs(self) -> None:
        findings = scan_hardcoded_prod_ips(REPO_ROOT)
        if findings:
            self.fail("\n".join(findings))

    def test_method_sources_manifest_paths_exist(self) -> None:
        manifest = REPO_ROOT / "configs" / "suites" / "method_sources.txt"
        self.assertTrue(manifest.is_file())
        missing: list[str] = []
        for raw_line in manifest.read_text(encoding="utf-8").splitlines():
            entry = raw_line.split("#", 1)[0].strip()
            if not entry or entry.startswith("jiuwen_memory/"):
                continue
            if not (REPO_ROOT / entry).is_file():
                missing.append(entry)
        self.assertEqual(missing, [], f"Missing method_sources.txt paths: {missing}")

    def test_fastapi_openapi_has_no_duplicate_operation_ids(self) -> None:
        import tempfile
        import warnings

        from mem_eval_workbench.server.app import create_app
        from mem_eval_workbench.server.config import WorkbenchConfig

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            app = create_app(
                WorkbenchConfig(
                    bench=base / "bench",
                    sut=base / "sut",
                    root=base / "tasks",
                    daily_reports=base / "reports",
                )
            )
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                schema = app.openapi()
            dup_warnings = [
                str(item.message)
                for item in caught
                if "Duplicate Operation ID" in str(item.message)
            ]
            self.assertEqual(dup_warnings, [])
            self.assertGreater(len(schema.get("paths", {})), 50)

    def test_pyproject_toml_is_valid(self) -> None:
        pyproject_path = REPO_ROOT / "pyproject.toml"
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        self.assertIn("project", data)
        self.assertIn("ruff", data.get("tool", {}))
        self.assertIn("pytest", data.get("tool", {}))
        scripts = data["project"].get("scripts", {})
        self.assertEqual(set(scripts), {"mem-eval", "mem-daily", "mem-workbench"})

    def test_shell_scripts_pass_bash_syntax(self) -> None:
        if shutil.which("bash") is None:
            self.skipTest("bash not available in PATH")
        errors: list[str] = []
        for rel_path, abs_path in iter_repo_files(REPO_ROOT):
            if abs_path.suffix == ".sh" or rel_path == ".githooks/pre-commit":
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

    def test_check_sh_full_fails_closed_when_required_tools_missing(self) -> None:
        if shutil.which("bash") is None:
            self.skipTest("bash not available in PATH")
        env = dict(os.environ)
        env["NODE_BIN"] = "/nonexistent/node"
        env["MYPY_BIN"] = "/nonexistent/mypy"
        proc = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts" / "check.sh"), "--full"],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("node", proc.stderr)
        self.assertIn("/nonexistent/mypy", proc.stderr)
        self.assertNotIn("All checks passed", proc.stdout)


if __name__ == "__main__":
    unittest.main()
