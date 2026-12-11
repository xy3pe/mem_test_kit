#!/usr/bin/env bash
# Local quality gate script.
# Usage:
#   bash scripts/check.sh          # fast offline gates (syntax + ruff + mypy + architecture + unit)
#   bash scripts/check.sh --fast   # alias for default fast offline gates
#   bash scripts/check.sh --full   # fast gates + integration tests
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

MODE="fast"
for arg in "$@"; do
  case "$arg" in
    --fast) MODE="fast" ;;
    --full) MODE="full" ;;
    *)
      echo "Unknown argument: $arg (supported: --fast, --full)" >&2
      exit 2
      ;;
  esac
done

PYTHON_BIN="${PYTHON_BIN:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  if [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
    PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
  else
    PYTHON_BIN="uv run --offline --python 3.11 python"
  fi
fi

RUFF_BIN="$ROOT_DIR/.venv/bin/ruff"
MYPY_BIN="$ROOT_DIR/.venv/bin/mypy"

echo "==> [1/5] Shell syntax check (bash -n)"
while IFS= read -r -d '' sh_file; do
  bash -n "$sh_file"
done < <(find . -maxdepth 4 -type f -name '*.sh' \
  -not -path './.git/*' \
  -not -path './.venv/*' \
  -not -path './venv/*' \
  -not -path './work/*' \
  -not -path './cache/*' \
  -print0)
if [[ -f ./.githooks/pre-commit ]]; then
  bash -n ./.githooks/pre-commit
fi

echo "==> [2/5] Frontend & reporting JS syntax + Node unit tests"
if command -v node >/dev/null 2>&1; then
  for js_root in mem_eval_workbench/frontend mem_eval_workbench/reporting/assets tests; do
    if [[ -d "$js_root" ]]; then
      while IFS= read -r -d '' js_file; do
        node --check "$js_file"
      done < <(find "$js_root" -type f \( -name '*.js' -o -name '*.cjs' -o -name '*.mjs' \) -print0)
    fi
  done
  if [[ -d tests/unit/mem_eval_workbench/frontend ]]; then
    while IFS= read -r -d '' js_test; do
      node --test "$js_test"
    done < <(find tests/unit/mem_eval_workbench/frontend -type f -name 'test_*.mjs' -print0)
  fi
else
  echo "  [skip] node not found in PATH"
fi

echo "==> [3/5] Whole-repo Ruff lint & format check"
if [[ -x "$RUFF_BIN" ]]; then
  "$RUFF_BIN" check mem_eval mem_eval_gateway mem_eval_workbench mem-eval-run-health scripts tests
  "$RUFF_BIN" format --check mem_eval mem_eval_gateway mem_eval_workbench mem-eval-run-health scripts tests
else
  uv run --offline --python 3.11 ruff check mem_eval mem_eval_gateway mem_eval_workbench mem-eval-run-health scripts tests
  uv run --offline --python 3.11 ruff format --check mem_eval mem_eval_gateway mem_eval_workbench mem-eval-run-health scripts tests
fi

echo "==> [4/5] Architecture guard tests (zero-baseline offline)"
$PYTHON_BIN -m pytest tests/architecture -v

echo "==> [5/5] Offline unit test suite & static type check"
$PYTHON_BIN -m pytest tests/unit -q
if [[ -x "$MYPY_BIN" ]]; then
  "$MYPY_BIN" mem_eval/common mem_eval/benchmark mem_eval/metrics mem_eval/storage
fi

if [[ "$MODE" == "full" ]]; then
  echo "==> [6/6] Integration test suite"
  $PYTHON_BIN -m pytest tests/integration -q
fi

echo "==> All checks passed (mode=${MODE})."
