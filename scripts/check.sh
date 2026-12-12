#!/usr/bin/env bash
# Shared local and CI entry point. Dependency installation is deliberately separate.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"
MODE=fast
case "${1:---fast}" in
  --fast) MODE=fast ;;
  --full) MODE=full ;;
  --stage)
    MODE="${2:-}"
    case "$MODE" in
      static|unit|integration|jiuwen|browser) ;;
      *) echo 'Expected --stage static|unit|integration|jiuwen|browser' >&2; exit 2 ;;
    esac
    shift ;;
  *) echo "Unknown argument: $1" >&2; exit 2 ;;
esac
if (( $# > 1 )); then echo "Unexpected argument: $2" >&2; exit 2; fi

PYTHON_BIN="${PYTHON_BIN:-$ROOT_DIR/.venv/bin/python}"
if [[ ! -x "$PYTHON_BIN" && "$PYTHON_BIN" == "$ROOT_DIR/.venv/bin/python" ]] && command -v uv >/dev/null; then
  PYTHON_BIN="uv run --offline --python 3.11 python"
fi
read -r -a PYTHON_CMD <<< "$PYTHON_BIN"
RUFF_BIN="${RUFF_BIN:-$ROOT_DIR/.venv/bin/ruff}"
MYPY_BIN="${MYPY_BIN:-$ROOT_DIR/.venv/bin/mypy}"
NODE_BIN="${NODE_BIN:-$(command -v node || true)}"
if [[ ! -x "$MYPY_BIN" && "$MYPY_BIN" == "$ROOT_DIR/.venv/bin/mypy" ]] && command -v mypy >/dev/null; then
  MYPY_BIN="$(command -v mypy)"
fi

missing=()
command -v "${PYTHON_CMD[0]}" >/dev/null || missing+=("$PYTHON_BIN")
if [[ "$MODE" == full || "$MODE" == static || "$MODE" == unit || "$MODE" == browser ]]; then
  [[ -x "$NODE_BIN" ]] || missing+=("node")
fi
if [[ "$MODE" == full || "$MODE" == static ]]; then
  [[ -x "$MYPY_BIN" ]] || missing+=("$MYPY_BIN")
  [[ -x "$RUFF_BIN" ]] || command -v uv >/dev/null || missing+=("ruff")
fi
if (( ${#missing[@]} )); then
  printf 'Missing required tools (%s): %s\n' "$MODE" "${missing[*]}" >&2
  exit 1
fi

REPORT_DIR="${CI_REPORT_DIR:-}"
if [[ -n "$REPORT_DIR" ]]; then mkdir -p "$REPORT_DIR"; fi

heading() {
  printf '\n==> %s\n' "$1"
}

python_tests() {
  local suite="$1"
  shift
  if [[ -n "$REPORT_DIR" ]]; then
    set -- "$@" "--junitxml=$REPORT_DIR/$suite.xml"
  fi
  "${PYTHON_CMD[@]}" -m pytest --strict-markers "$@"
}

node_tests() {
  local suite="$1"
  shift
  if [[ -n "$REPORT_DIR" ]]; then
    set -- --test-reporter=spec --test-reporter-destination=stdout \
      --test-reporter=junit "--test-reporter-destination=$REPORT_DIR/$suite.xml" "$@"
  fi
  "$NODE_BIN" --test "$@"
}

static_checks() {
  heading "Shell syntax"
  while IFS= read -r -d '' file; do
    bash -n "$file"
  done < <(find . -maxdepth 4 -type f -name '*.sh' \
    -not -path './.git/*' -not -path './.venv/*' -not -path './venv/*' \
    -not -path './work/*' -not -path './cache/*' -print0)
  if [[ -f .githooks/pre-commit ]]; then bash -n .githooks/pre-commit; fi

  heading "JavaScript syntax"
  if [[ -x "$NODE_BIN" ]]; then
    while IFS= read -r -d '' file; do
      "$NODE_BIN" --check "$file"
    done < <(find mem_eval_workbench/frontend mem_eval_workbench/reporting/assets tests \
      -name node_modules -prune -o -type f \( -name '*.js' -o -name '*.cjs' -o -name '*.mjs' \) -print0)
  else
    echo "[skip] Node.js unavailable in fast mode"
  fi

  heading "Lint and formatting (Ruff)"
  local paths=(mem_eval mem_eval_gateway mem_eval_workbench mem-eval-run-health scripts tests)
  local ruff=("$RUFF_BIN")
  if [[ ! -x "$RUFF_BIN" ]]; then ruff=(uv run --offline --python 3.11 ruff); fi
  "${ruff[@]}" check "${paths[@]}"
  "${ruff[@]}" format --check "${paths[@]}"

  heading "Type checking (mypy)"
  if [[ -x "$MYPY_BIN" ]]; then
    "$MYPY_BIN" mem_eval mem_eval_gateway mem_eval_workbench
  else
    echo "[skip] mypy unavailable in fast mode"
  fi

  heading "Architecture and repository checks"
  python_tests architecture tests/architecture
}

if [[ "$MODE" == fast || "$MODE" == full || "$MODE" == static ]]; then
  static_checks
fi

# Local runs retain automatic SDK detection. CI runs the two disjoint selections separately.
if [[ "$MODE" == unit || "$MODE" == integration ]]; then
  set -- -m "not jiuwen"
else
  set --
fi
if [[ "$MODE" == fast || "$MODE" == full || "$MODE" == unit ]]; then
  if [[ -x "$NODE_BIN" ]]; then
    heading "Frontend unit tests"
    node_tests frontend tests/unit/mem_eval_workbench/frontend/test_*.mjs
  fi
  heading "Python unit tests"
  python_tests unit tests/unit "$@"
fi
if [[ "$MODE" == full || "$MODE" == integration ]]; then
  heading "Offline integration tests"
  python_tests integration tests/integration "$@"
fi
if [[ "$MODE" == jiuwen ]]; then
  heading "Agent Memory compatibility"
  "${PYTHON_CMD[@]}" -c 'import jiuwen_memory'
  python_tests jiuwen tests/unit tests/integration -m jiuwen
fi
if [[ "$MODE" == browser ]]; then
  heading "Browser tests for the workbench and offline reports"
  export PYTHON_BIN
  node_tests browser tests/e2e/mem_eval_workbench/test_{daily_report_layout,workbench_responsiveness,workbench_theme}.cjs
fi
echo "==> All checks passed (mode=${MODE})."
