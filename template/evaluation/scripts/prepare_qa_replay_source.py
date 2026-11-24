#!/usr/bin/env python3
"""Prepare a schema-v2 QA replay source from a completed legacy run."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from evaluation.benchmark.source import parse_sampling_config  # noqa: E402
from evaluation.control.canonical_launcher import (  # noqa: E402
    CanonicalSourcePaths,
    build_daily_source_registry,
)
from evaluation.control.qa_replay_source import (  # noqa: E402
    QASourceMigrationError,
    prepare_qa_replay_source,
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-result", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--sampling-config", required=True)
    parser.add_argument("--longmemeval-data", required=True)
    parser.add_argument("--locomo-questions", required=True)
    parser.add_argument("--locomo-conversations", required=True)
    parser.add_argument("--personamem-root", required=True)
    parser.add_argument("--beam-parquet", required=True)
    parser.add_argument("--required-top-k", type=int, default=100)
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    sampling_path = Path(args.sampling_config).expanduser().resolve()
    source_paths = CanonicalSourcePaths(
        longmemeval_data=Path(args.longmemeval_data).expanduser().resolve(),
        locomo_questions=Path(args.locomo_questions).expanduser().resolve(),
        locomo_conversations=Path(args.locomo_conversations).expanduser().resolve(),
        personamem_root=Path(args.personamem_root).expanduser().resolve(),
        beam_parquet=Path(args.beam_parquet).expanduser().resolve(),
    )
    for path in (
        sampling_path,
        source_paths.longmemeval_data,
        source_paths.locomo_questions,
        source_paths.locomo_conversations,
        source_paths.personamem_root,
        source_paths.beam_parquet,
    ):
        if not path.exists():
            raise FileNotFoundError(f"canonical input does not exist: {path}")
    sampling_config = yaml.safe_load(sampling_path.read_text(encoding="utf-8"))
    if not isinstance(sampling_config, dict):
        raise ValueError("sampling config must be a mapping")
    registry = build_daily_source_registry(
        source_paths,
        {
            "longmemeval": {
                "longmemeval_s_cleaned_sha256": _sha256_file(
                    source_paths.longmemeval_data
                )
            }
        },
    )
    requests = parse_sampling_config(sampling_config)
    selections = {
        source_id: registry.create(source_id).materialize(request)
        for source_id, request in sorted(requests.items())
    }
    summary = prepare_qa_replay_source(
        source_result=args.source_result,
        output=args.output,
        selections=selections,
        required_top_k=args.required_top_k,
        dry_run=args.dry_run,
    )
    print(
        json.dumps(
            {
                "source_result": summary.source_result,
                "output": summary.output,
                "query_count": summary.query_count,
                "history_count": summary.history_count,
                "source_query_counts": dict(summary.source_query_counts),
                "query_manifest_sha256": summary.query_manifest_sha256,
                "dry_run": summary.dry_run,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, QASourceMigrationError, ValueError) as exc:
        print(f"qa replay source preparation failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
