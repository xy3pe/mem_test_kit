"""Run isolated native SUT smoke through the frozen A/B/C benchmark and QA chain."""

import argparse
import json
from pathlib import Path

from evaluation.control.native_comparison import run_native_smoke


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-state", required=True, type=Path)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--sut-config", required=True, type=Path)
    parser.add_argument("--memory-config", required=True, type=Path)
    parser.add_argument("--evaluator-config", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--history-events", default=8, type=int)
    args = parser.parse_args()
    result = run_native_smoke(**vars(args))
    print(json.dumps(result))
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
