"""AST import-boundary gate enforcing unidirectional architecture layers."""

from __future__ import annotations

import ast
import json
import unittest
from pathlib import Path

from tests.architecture._repo_scan import REPO_ROOT, iter_repo_files

BASELINE_PATH = Path(__file__).resolve().with_name("import_boundary_baseline.json")

_CONTRACTS_FORBIDDEN = (
    "sqlite3",
    "httpx",
    "openai",
    "pymilvus",
    "elasticsearch",
    "redis",
    "http.server",
    "evaluation.control",
    "evaluation.storage",
    "evaluation.sut",
    "evaluation.model_access",
    "evaluation.benchmark",
    "evaluation.metrics",
    "evaluation.scripts",
    "mem_eval.engine",
    "mem_eval.storage",
    "mem_eval.sut",
    "mem_eval.model_access",
    "mem_eval.benchmark",
    "mem_eval.metrics",
    "mem_eval_workbench",
    "mem_eval_gateway",
)

_BENCH_METRICS_FORBIDDEN = (
    "evaluation.control",
    "evaluation.sut",
    "evaluation.storage",
    "evaluation.scripts",
    "mem_eval.engine",
    "mem_eval.sut",
    "mem_eval.storage",
    "mem_eval_workbench",
    "mem_eval_gateway",
    "gateway",
    "template.gateway",
)


def _matches_prefix(module_name: str, prefixes: tuple[str, ...]) -> bool:
    return any(module_name == p or module_name.startswith(f"{p}.") for p in prefixes)


def _local_mini8_module_names(root: Path) -> frozenset[str]:
    mini8_dir = root / "local-mini8"
    if not mini8_dir.is_dir():
        return frozenset()
    return frozenset(p.stem for p in mini8_dir.glob("*.py") if p.stem != "__init__")


def _module_package_parts(rel_path: str) -> list[str]:
    """Return dotted package parts for a Python source path."""
    parts = list(Path(rel_path).with_suffix("").parts)
    if parts and parts[0] == "template":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        return parts[:-1]
    return parts[:-1]


def _resolve_relative_import(
    rel_path: str,
    level: int,
    module: str | None,
    names: list[ast.alias],
) -> list[str]:
    """Resolve relative ``from ... import ...`` nodes to canonical dotted module paths."""
    pkg = _module_package_parts(rel_path)
    up = max(0, level - 1)
    base = pkg[: len(pkg) - up] if up <= len(pkg) else []
    if module:
        return [".".join([*base, module])] if base else [module]
    return [
        ".".join([*base, alias.name]) if base else alias.name
        for alias in names
        if alias.name != "*"
    ]


def _extract_imported_modules(path: Path, rel_path: str = "") -> list[str]:
    source = path.read_text(encoding="utf-8", errors="replace")
    tree = ast.parse(source, filename=str(path))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                imported.extend(
                    _resolve_relative_import(rel_path, node.level, node.module, node.names)
                )
            elif node.module:
                imported.append(node.module)
    return imported


def _check_module_import(
    rel_path: str,
    imported_mod: str,
    mini8_mods: frozenset[str],
) -> list[tuple[str, str, str]]:
    top = imported_mod.split(".")[0]
    found: list[tuple[str, str, str]] = []

    if rel_path.startswith(("template/evaluation/contracts/", "mem_eval/common/")) and (
        _matches_prefix(imported_mod, _CONTRACTS_FORBIDDEN)
    ):
        found.append((rel_path, imported_mod, "contracts-purity"))

    if rel_path.startswith(("template/gateway/", "mem_eval_gateway/")):
        is_eval_import = top in {"evaluation", "mem_eval", "mem_eval_workbench", "local_mini8"}
        if is_eval_import or imported_mod.startswith("template.evaluation") or top in mini8_mods:
            found.append((rel_path, imported_mod, "gateway-isolation"))

    is_core_non_cli = rel_path.startswith(("template/evaluation/", "mem_eval/")) and not (
        rel_path.startswith("template/evaluation/scripts/")
    )
    if is_core_non_cli and (
        top in {"gateway", "mem_eval_gateway"} or imported_mod.startswith("template.gateway")
    ):
        found.append((rel_path, imported_mod, "core-no-gateway-import"))

    if rel_path.startswith(
        (
            "template/evaluation/benchmark/",
            "template/evaluation/metrics/",
            "mem_eval/benchmark/",
            "mem_eval/metrics/",
        )
    ) and _matches_prefix(imported_mod, _BENCH_METRICS_FORBIDDEN):
        found.append((rel_path, imported_mod, "bench-metrics-isolation"))

    if rel_path.startswith(("template/evaluation/", "mem_eval/")) and (
        top in {"mem_eval_workbench", "local_mini8"} or top in mini8_mods
    ):
        found.append((rel_path, imported_mod, "core-no-workbench-import"))

    return found


_CHECKED_LAYER_PREFIXES = (
    "template/evaluation/",
    "template/gateway/",
    "mem_eval/",
    "mem_eval_gateway/",
)


def collect_import_violations(root: Path = REPO_ROOT) -> set[tuple[str, str, str]]:
    """Collect all cross-layer import violations across repository Python files."""
    mini8_mods = _local_mini8_module_names(root)
    violations: set[tuple[str, str, str]] = set()
    for rel_path, abs_path in iter_repo_files(root):
        if not rel_path.endswith(".py") or not rel_path.startswith(_CHECKED_LAYER_PREFIXES):
            continue
        for imported_mod in _extract_imported_modules(abs_path, rel_path):
            violations.update(_check_module_import(rel_path, imported_mod, mini8_mods))
    return violations


def evaluate_import_boundaries(
    violations: set[tuple[str, str, str]],
    baseline: set[tuple[str, str, str]],
) -> list[str]:
    """Compare live violations against allowlisted legacy baseline."""
    errors: list[str] = []
    for rel_path, mod, rule in sorted(violations - baseline):
        errors.append(
            f"FORBIDDEN IMPORT [{rule}]: {rel_path} imports '{mod}'. "
            "See docs/architecture/engineering-overhaul-design.md."
        )
    for rel_path, mod, rule in sorted(baseline - violations):
        errors.append(
            f"STALE IMPORT BASELINE [{rule}]: {rel_path} -> '{mod}' is resolved; "
            "remove it from import_boundary_baseline.json."
        )
    return errors


class ImportBoundariesTest(unittest.TestCase):
    """Verify AST-level import direction invariants across packages."""

    def test_unidirectional_import_boundaries(self) -> None:
        raw_baseline: list[list[str]] = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        baseline = {(entry[0], entry[1], entry[2]) for entry in raw_baseline}
        violations = collect_import_violations(REPO_ROOT)
        errors = evaluate_import_boundaries(violations, baseline)
        if errors:
            self.fail("\n".join(errors))

    def test_boundary_checker_rejects_forbidden_edges(self) -> None:
        mini8_mods = frozenset({"daily_report"})
        self.assertTrue(_check_module_import("mem_eval/common/hashing.py", "sqlite3", mini8_mods))
        self.assertTrue(
            _check_module_import("mem_eval_gateway/runtime.py", "mem_eval.engine", mini8_mods)
        )
        self.assertTrue(
            _check_module_import("mem_eval/engine/launcher.py", "mem_eval_gateway", mini8_mods)
        )
        self.assertTrue(
            _check_module_import("mem_eval/benchmark/registry.py", "mem_eval.sut", mini8_mods)
        )
        self.assertTrue(
            _check_module_import("mem_eval/engine/launcher.py", "daily_report", mini8_mods)
        )
        rel_resolved = _resolve_relative_import(
            "template/evaluation/benchmark/source.py", 2, "sut.adapter", []
        )
        self.assertEqual(rel_resolved, ["evaluation.sut.adapter"])
        self.assertTrue(
            _check_module_import(
                "template/evaluation/benchmark/source.py", rel_resolved[0], mini8_mods
            )
        )
        rel_bare = _resolve_relative_import(
            "mem_eval/benchmark/source.py", 2, None, [ast.alias(name="sut")]
        )
        self.assertEqual(rel_bare, ["mem_eval.sut"])
        self.assertTrue(
            _check_module_import("mem_eval/benchmark/source.py", rel_bare[0], mini8_mods)
        )


if __name__ == "__main__":
    unittest.main()
