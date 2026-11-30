#!/usr/bin/env python3
"""Generate the three Jiuwen comparison configurations without starting a run."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from evaluation.control.jiuwen_config import prepare_jiuwen_arms


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=_ROOT / "evaluation/configs/longmemeval_0804.yml")
    parser.add_argument("--schema", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    prepare_jiuwen_arms(args.base, args.schema, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
