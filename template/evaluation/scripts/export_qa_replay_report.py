#!/usr/bin/env python3
"""Export reporting artifacts from a completed QA cutoff replay."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from evaluation.control.qa_replay_report import (
    QAReplayReportError,
    generate_qa_replay_report,
)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay-result", required=True)
    parser.add_argument(
        "--output",
        help="write derived artifacts here; defaults to the replay result directory",
    )
    parser.add_argument(
        "--source-deployment",
        help="deployment root used to include source model roles in the report",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    replay_result = Path(args.replay_result).expanduser().resolve()
    output = Path(args.output).expanduser().resolve() if args.output else None
    source_deployment = (
        Path(args.source_deployment).expanduser().resolve()
        if args.source_deployment
        else None
    )
    result = generate_qa_replay_report(
        replay_result,
        output_root=output,
        source_deployment=source_deployment,
    )
    print(
        json.dumps(
            {
                "output_root": result.output_root,
                "row_count": result.row_count,
                "artifacts": result.artifacts,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, QAReplayReportError, ValueError) as exc:
        print(f"qa replay report export failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
