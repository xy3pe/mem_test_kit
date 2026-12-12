"""Zero-exception AST import-boundary gate enforcing unidirectional architecture layers."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

from tests.architecture._repo_scan import REPO_ROOT, iter_repo_files

_COMMON_FORBIDDEN = (
    "sqlite3",
    "httpx",
    "openai",
    "pymilvus",
    "elasticsearch",
    "redis",
    "fastapi",
    "uvicorn",
    "http.server",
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
    "mem_eval.engine",
    "mem_eval.sut",
    "mem_eval.storage",
    "mem_eval_workbench",
    "mem_eval_gateway",
    "sqlite3",
    "httpx",
)

_STORAGE_FORBIDDEN = (
    "mem_eval.engine",
    "mem_eval.sut",
    "mem_eval.model_access",
    "mem_eval_workbench",
    "mem_eval_gateway",
)

_CHECKED_LAYER_PREFIXES = (
    "mem_eval/",
    "mem_eval_gateway/",
    "mem_eval_workbench/",
)


def _matches_prefix(module_name: str, prefixes: tuple[str, ...]) -> bool:
    return any(module_name == p or module_name.startswith(f"{p}.") for p in prefixes)


def _module_package_parts(rel_path: str) -> list[str]:
    """Return dotted package parts for a Python source path."""
    parts = list(Path(rel_path).with_suffix("").parts)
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
                if node.module in {"mem_eval", "mem_eval_workbench", "mem_eval_gateway"}:
                    imported.extend(
                        f"{node.module}.{name.name}" for name in node.names if name.name != "*"
                    )
    return imported


def _check_module_import(rel_path: str, imported_mod: str) -> list[tuple[str, str, str]]:
    top = imported_mod.split(".")[0]
    found: list[tuple[str, str, str]] = []

    if top in {"template", "evaluation", "local_mini8"}:
        found.append((rel_path, imported_mod, "no-legacy-imports"))

    if rel_path.startswith("mem_eval/common/") and _matches_prefix(imported_mod, _COMMON_FORBIDDEN):
        found.append((rel_path, imported_mod, "common-purity"))

    if rel_path.startswith("mem_eval_gateway/") and top in {"mem_eval", "mem_eval_workbench"}:
        found.append((rel_path, imported_mod, "gateway-isolation"))

    if rel_path.startswith("mem_eval/") and top == "mem_eval_gateway":
        found.append((rel_path, imported_mod, "core-no-gateway-import"))

    if rel_path.startswith("mem_eval/") and top == "mem_eval_workbench":
        found.append((rel_path, imported_mod, "core-no-workbench-import"))

    if rel_path.startswith(("mem_eval/benchmark/", "mem_eval/metrics/")) and _matches_prefix(
        imported_mod, _BENCH_METRICS_FORBIDDEN
    ):
        found.append((rel_path, imported_mod, "bench-metrics-isolation"))

    if rel_path.startswith("mem_eval/storage/") and _matches_prefix(
        imported_mod, _STORAGE_FORBIDDEN
    ):
        found.append((rel_path, imported_mod, "storage-isolation"))

    return found


def collect_import_violations(root: Path = REPO_ROOT) -> set[tuple[str, str, str]]:
    """Collect all cross-layer import violations across repository Python files."""
    violations: set[tuple[str, str, str]] = set()
    for rel_path, abs_path in iter_repo_files(root):
        if not rel_path.endswith(".py") or not rel_path.startswith(_CHECKED_LAYER_PREFIXES):
            continue
        for imported_mod in _extract_imported_modules(abs_path, rel_path):
            violations.update(_check_module_import(rel_path, imported_mod))
    return violations


class ImportBoundariesTest(unittest.TestCase):
    """Verify zero-exception AST-level import direction invariants across packages."""

    def test_unidirectional_import_boundaries(self) -> None:
        violations = collect_import_violations(REPO_ROOT)
        if violations:
            lines = [
                f"FORBIDDEN IMPORT [{rule}]: {rel_path} imports '{mod}'."
                for rel_path, mod, rule in sorted(violations)
            ]
            self.fail("\n".join(lines))

    def test_boundary_checker_rejects_forbidden_edges(self) -> None:
        self.assertTrue(_check_module_import("mem_eval/common/hashing.py", "sqlite3"))
        self.assertTrue(_check_module_import("mem_eval_gateway/runtime/server.py", "mem_eval"))
        self.assertTrue(
            _check_module_import("mem_eval/engine/launcher/launcher.py", "mem_eval_gateway")
        )
        self.assertTrue(_check_module_import("mem_eval/benchmark/registry.py", "mem_eval.sut"))
        self.assertTrue(_check_module_import("mem_eval/metrics/run_summary.py", "mem_eval.storage"))
        self.assertTrue(
            _check_module_import("mem_eval/engine/launcher/launcher.py", "mem_eval_workbench")
        )
        self.assertTrue(_check_module_import("mem_eval_workbench/daily/runner.py", "template"))
        rel_bare = _resolve_relative_import(
            "mem_eval/benchmark/registry.py", 2, None, [ast.alias(name="sut")]
        )
        self.assertEqual(rel_bare, ["mem_eval.sut"])
        self.assertTrue(_check_module_import("mem_eval/benchmark/registry.py", rel_bare[0]))


if __name__ == "__main__":
    unittest.main()


def test_absolute_package_import_cannot_hide_a_reverse_dependency(tmp_path: Path) -> None:
    module = tmp_path / "client.py"
    module.write_text("from mem_eval import engine as runner", encoding="utf-8")
    names = _extract_imported_modules(module)
    assert any(_check_module_import("mem_eval/common/client.py", name) for name in names)
