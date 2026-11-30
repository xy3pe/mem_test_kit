#!/usr/bin/env python3
"""Run Answer/Judge replay for stored top-k cutoffs from a source run."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import yaml

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from evaluation.control.qa_cutoff_replay import (  # noqa: E402
    QACutoffReplayError,
    load_qa_cutoff_cases,
    load_ranked_replay_source,
    run_qa_cutoff_replay,
)
from evaluation.benchmark.source import parse_sampling_config  # noqa: E402
from evaluation.control.canonical_launcher import (  # noqa: E402
    CanonicalSourcePaths,
    build_daily_source_registry,
)
from evaluation.metrics.evaluation_report import CANONICAL_CUTOFFS  # noqa: E402
from evaluation.model_access.qa_adapter_factory import build_qa_adapters  # noqa: E402


def _read_json(path: Path) -> Mapping[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError(f"expected JSON object: {path}")
    return payload


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_cutoffs(raw: str) -> tuple[int, ...]:
    try:
        values = tuple(
            int(value.strip()) for value in raw.split(",") if value.strip()
        )
    except ValueError as exc:
        raise ValueError("--cutoffs must contain comma-separated integers") from exc
    if not values:
        raise ValueError("--cutoffs must not be empty")
    return tuple(sorted(dict.fromkeys(values)))


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-result", required=True)
    parser.add_argument(
        "--artifact-root",
        help="canonical artifact root when separated from source-result",
    )
    parser.add_argument("--output", required=True)
    parser.add_argument("--memory-config", required=True)
    parser.add_argument("--cutoffs", default="10,20,50,100")
    parser.add_argument("--workers", type=int, default=40)
    parser.add_argument("--task-attempts", type=int, default=3)
    parser.add_argument("--timeout-seconds", type=float, default=120.0)
    parser.add_argument(
        "--query-id",
        action="append",
        default=[],
        help="restrict replay to one or more query ids",
    )
    parser.add_argument(
        "--allow-failed-source",
        action="store_true",
        help="allow an explicit query subset from a terminally failed source run",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--ranked-snapshot", action="store_true")
    parser.add_argument("--sampling-config", type=Path)
    parser.add_argument("--selection-manifest", type=Path)
    parser.add_argument("--locomo-questions", type=Path)
    parser.add_argument("--locomo-conversations", type=Path)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    source = Path(args.source_result).expanduser().resolve()
    artifact_root = (
        Path(args.artifact_root).expanduser().resolve()
        if args.artifact_root
        else None
    )
    output = Path(args.output).expanduser().resolve()
    memory_config = Path(args.memory_config).expanduser().resolve()
    cutoffs = _parse_cutoffs(args.cutoffs)
    ranked_source = None
    if args.ranked_snapshot:
        if not all((args.sampling_config, args.selection_manifest,
                    args.locomo_questions, args.locomo_conversations)):
            raise ValueError("ranked snapshot requires source sampling, manifest and LoCoMo inputs")
        if not set(cutoffs).issubset(CANONICAL_CUTOFFS):
            raise ValueError("ranked snapshot cutoffs must be canonical")
        frozen = _read_json(args.selection_manifest)
        if _sha256_file(args.sampling_config) != frozen["config_sha256"]:
            raise ValueError("source sampling config hash does not match")
        selection = _read_json(source / "artifacts/canonical/selection.json")
        for field in ("selection_digest", "query_manifest_sha256"):
            if frozen[field] != selection[field]:
                raise ValueError(f"source {field} does not match")
        requests = parse_sampling_config(yaml.safe_load(args.sampling_config.read_text()))
        registry = build_daily_source_registry(
            CanonicalSourcePaths(
                longmemeval_data=None,
                locomo_questions=args.locomo_questions,
                locomo_conversations=args.locomo_conversations,
                personamem_root=None,
                beam_parquet=None,
            ),
            frozen["raw_inputs"],
        )
        locomo = registry.create("locomo_refined").materialize(requests["locomo_refined"])
        ranked_source = load_ranked_replay_source(
            source, {query.query_id: query for query in locomo.queries}
        )
        cases = ranked_source.cases
        source_report = {}
    else:
        source_report = _read_json(source / "report.json")
        cases = load_qa_cutoff_cases(
            source,
            cutoffs=cutoffs,
            allow_failed_source=args.allow_failed_source,
            artifact_root=artifact_root,
        )
    selected_ids = tuple(dict.fromkeys(args.query_id))
    if args.allow_failed_source and not selected_ids:
        raise ValueError("--allow-failed-source requires at least one --query-id")
    if args.dry_run:
        print(
            json.dumps(
                {
                    "source_result": str(source),
                    "artifact_root": str(
                        artifact_root or source / "artifacts"
                    ),
                    "source_query_count": len(cases),
                    "cutoffs": list(cutoffs),
                    "workers": args.workers,
                    "eligible_by_source": {
                        key: sum(case.source_id == key for case in cases)
                        for key in sorted({case.source_id for case in cases})
                    },
                    "missing_by_source": (
                        {key: len(value) for key, value in ranked_source.missing.items()}
                        if ranked_source else {}
                    ),
                },
                sort_keys=True,
            )
        )
        return 0

    raw = yaml.safe_load(memory_config.read_text(encoding="utf-8"))
    memory_payload = raw.get("memory_api", raw) if isinstance(raw, Mapping) else raw
    if not isinstance(memory_payload, Mapping):
        raise ValueError("memory config root (or memory_api) must be a mapping")
    output.mkdir(parents=True, exist_ok=True)
    audit_file = output / "api_audit.jsonl"
    os.environ.setdefault(
        "RUN_ID",
        f"qa-cutoff-replay:{str(source_report.get('campaign', {}).get('run_id', source.name))}",
    )
    answer_adapter, judge_adapter = build_qa_adapters(
        memory_payload,
        timeout_seconds=args.timeout_seconds,
        audit_file=audit_file,
    )
    manifest = {
        "schema_version": 1,
        "replay_kind": "qa_cutoff",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_result": str(source),
        "artifact_root": str(artifact_root or source / "artifacts"),
        "source_report_sha256": None if ranked_source else _sha256_file(source / "report.json"),
        "source_report_content_sha256": source_report.get(
            "report_content_sha256"
        ),
        "source_query_count": len(cases),
        "source_migration_manifest_sha256": (
            _sha256_file(source / "migration-manifest.json")
            if (source / "migration-manifest.json").is_file()
            else None
        ),
        "cutoffs": list(cutoffs),
        "selected_query_ids": list(selected_ids),
        "allow_failed_source": args.allow_failed_source,
        "workers": args.workers,
        "task_attempts": args.task_attempts,
        "timeout_seconds": args.timeout_seconds,
        "answer_judge_model": os.getenv("ANSWER_JUDGE_MODEL", ""),
        "answer_judge_thinking_enabled": os.getenv(
            "ANSWER_JUDGE_THINKING_ENABLED", ""
        ),
        "answer_judge_reasoning_effort": os.getenv(
            "ANSWER_JUDGE_REASONING_EFFORT", ""
        ),
        "token_limit_enabled": memory_payload.get("globals", {}).get(
            "llm_token_limit_enabled"
        ),
        "memory_config_sha256": _sha256_file(memory_config),
        "replay_module_sha256": _sha256_file(Path(__file__).resolve()),
        "control_module_sha256": _sha256_file(
            _ROOT / "evaluation" / "control" / "qa_cutoff_replay.py"
        ),
    }
    if ranked_source:
        manifest.update({
            "replay_kind": "qa_ranked_snapshot",
            "source_run_id": cases[0].source_run_id,
            "source_evidence_sha256": ranked_source.evidence_sha256,
            "missing_queries_by_source": dict(ranked_source.missing),
            "source_selection_manifest_sha256": _sha256_file(args.selection_manifest),
            "answer_max_tokens": os.getenv("ANSWER_MAX_TOKENS", "16384"),
            "judge_max_tokens": os.getenv("JUDGE_MAX_TOKENS", "4096"),
            "answer_judge_gateway": os.getenv("JUDGE_BASE_URL", ""),
            "qa_code_sha256": {
                str(path.relative_to(_ROOT)): _sha256_file(path)
                for path in sorted((_ROOT / "evaluation" / "model_access").rglob("*.py"))
            } | {
                str(path.relative_to(_ROOT)): _sha256_file(path)
                for path in (
                    _ROOT / "evaluation/benchmark/locomo_refined_source.py",
                    _ROOT / "evaluation/metrics/mem0_longmemeval_prompt.py",
                )
            },
        })
        manifest_path = output / "manifest.json"
        if manifest_path.is_file():
            previous = dict(_read_json(manifest_path))
            manifest["created_at"] = previous.get("created_at")
            if json.loads(json.dumps(manifest)) != previous:
                raise ValueError("ranked replay identity changed; use a fresh output directory")
        elif any(output.iterdir()):
            raise ValueError("ranked replay output is nonempty and has no manifest")
    _write_json(output / "manifest.json", manifest)
    outcome = run_qa_cutoff_replay(
        cases,
        cutoffs,
        output,
        answer_adapter,
        judge_adapter,
        args.workers,
        args.task_attempts,
        selected_ids,
        allow_partial_report=ranked_source is not None,
    )
    print(
        json.dumps(
            {
                "ok": outcome.ok,
                "completed": dict(sorted(outcome.completed.items())),
                "skipped": dict(sorted(outcome.skipped.items())),
                "failed": dict(sorted(outcome.failed.items())),
                "reports": {
                    str(key): f"top{key}/report.json"
                    for key, value in sorted(outcome.reports.items())
                },
            },
            sort_keys=True,
        )
    )
    return 0 if outcome.ok else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, QACutoffReplayError, ValueError) as exc:
        print(f"qa cutoff replay failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
