#!/usr/bin/env bash
# Local quality gate script.
# Usage:
#   bash scripts/check.sh          # fast offline gates (syntax + changed ruff + architecture)
#   bash scripts/check.sh --fast   # alias for default fast offline gates
#   bash scripts/check.sh --full   # fast gates + full tests/unit (requires SUT git dependency)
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

echo "==> [1/4] Shell syntax check (bash -n)"
while IFS= read -r -d '' sh_file; do
  bash -n "$sh_file"
done < <(find . -maxdepth 4 -type f -name '*.sh' \
  -not -path './.git/*' \
  -not -path './.venv/*' \
  -not -path './venv/*' \
  -not -path './work/*' \
  -not -path './cache/*' \
  -print0)
for extra_sh in ./mem2-lme ./.githooks/pre-commit; do
  if [[ -f "$extra_sh" ]]; then
    bash -n "$extra_sh"
  fi
done

echo "==> [2/4] Frontend & test JS/CJS syntax check (node --check)"
if command -v node >/dev/null 2>&1; then
  for js_root in local-mini8/console-ui mem_eval_workbench/frontend tests; do
    if [[ -d "$js_root" ]]; then
      while IFS= read -r -d '' js_file; do
        node --check "$js_file"
      done < <(find "$js_root" -type f \( -name '*.js' -o -name '*.cjs' -o -name '*.mjs' \) -print0)
    fi
  done
  if [[ -d tests/unit/local_mini8 ]]; then
    while IFS= read -r -d '' js_test; do
      node --test "$js_test"
    done < <(find tests/unit/local_mini8 -type f -name 'test_*.js' -print0)
  fi
else
  echo "  [skip] node not found in PATH"
fi

echo "==> [3/4] Python lint on changed lines / added files (ruff)"
python3 scripts/ruff_diff.py

echo "==> [4/4] Architecture guard tests (offline)"
uv run --offline --no-project --python 3.11 \
  python -m unittest discover -s tests/architecture -v

if [[ "$MODE" == "full" ]]; then
  echo "==> [5/5] Full unit test suite (with locked SUT dependency)"
  SUT_COMMIT="$(sed -n 's/^FORMAL_BASE_COMMIT=//p' config.env 2>/dev/null || true)"
  SUT_COMMIT="${SUT_COMMIT:-$(sed -n 's/^FORMAL_BASE_COMMIT=//p' config.env.example)}"
  uv run --no-project --python 3.11 \
    --with 'pyyaml==6.0.3' \
    --with 'httpx==0.28.1' \
    --with 'pytest>=8,<9' \
    --with 'tiktoken==0.12.0' \
    --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@${SUT_COMMIT}" \
    python -m unittest discover -s tests/unit -v
fi

echo "==> All checks passed (mode=${MODE})."
