"""Concurrent execution, reporting, and CLI entrypoint for QA cutoff replay."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from collections import Counter
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from mem_eval.benchmark.registry import parse_sampling_config
from mem_eval.common.hashing import sha256_file
from mem_eval.engine.launcher.manifest import CanonicalSourcePaths, build_daily_source_registry
from mem_eval.engine.replay import cutoff_replay as cutoff_replay_module
from mem_eval.engine.replay.cutoff_io import (
    CompletedResultLookup,
    QACutoffReplayError,
    QACutoffReplayOutcome,
    QACutoffReplayRequest,
    RankedReplaySource,
    ReplayCase,
    TaskErrorRecord,
    append_task_error,
    check_ranked_manifest_identity,
    completed_result,
    evaluation_from_result,
    qa_code_hashes,
    read_replay_json,
    result_path,
    summarize_cutoff,
    validate_or_write_prompt_manifest,
    write_replay_json,
)
from mem_eval.engine.replay.cutoff_replay import (
    case_retrieval_hash,
    execute_replay_case,
    load_qa_cutoff_cases,
    load_ranked_replay_source,
)
from mem_eval.metrics.evaluation_report import (
    CANONICAL_CUTOFFS,
    QueryEvaluation,
    build_evaluation_report,
    write_evaluation_report,
)
from mem_eval.model_access.qa_adapter_factory import build_qa_adapters
from mem_eval.sut.observer import snapshot_value

_POSITIONAL_FIELDS: tuple[str, ...] = (
    "cases",
    "cutoffs",
    "output_root",
    "answer_adapter",
    "judge_adapter",
    "workers",
    "task_attempts",
    "query_ids",
)
_PROGRESS_INTERVAL = 25


@dataclass(frozen=True)
class _ManifestInputs:
    args: argparse.Namespace
    source: Path
    artifact_root: Path | None
    memory_config: Path
    memory_payload: Mapping[str, Any]
    cutoffs: tuple[int, ...]
    selected_ids: tuple[str, ...]
    cases: tuple[ReplayCase, ...]
    source_report: Mapping[str, Any]
    ranked_source: RankedReplaySource | None


def _coerce_replay_request(
    request: QACutoffReplayRequest | Sequence[ReplayCase] | None,
    positional: tuple[Any, ...],
    overrides: dict[str, Any],
) -> QACutoffReplayRequest:
    if isinstance(request, QACutoffReplayRequest):
        if positional or overrides:
            raise ValueError("pass either QACutoffReplayRequest or individual arguments, not both")
        return request
    if request is None and not positional:
        return QACutoffReplayRequest(**overrides)
    all_positional = (request, *positional)
    if len(all_positional) > len(_POSITIONAL_FIELDS):
        raise TypeError(
            f"run_qa_cutoff_replay expected at most {len(_POSITIONAL_FIELDS)} "
            f"positional arguments, got {len(all_positional)}"
        )
    bound = dict(overrides)
    for name, value in zip(_POSITIONAL_FIELDS, all_positional, strict=False):
        if name in bound:
            raise TypeError(f"run_qa_cutoff_replay got multiple values for argument {name!r}")
        bound[name] = value
    return QACutoffReplayRequest(**bound)


def _execute_task(
    *,
    root: Path,
    source_run_id: str,
    req: QACutoffReplayRequest,
    case: ReplayCase,
    cutoff_and_lock: tuple[int, threading.Lock],
) -> tuple[str, int]:
    cutoff, lock = cutoff_and_lock
    path = result_path(root, cutoff, case.query.query_id)
    lookup = CompletedResultLookup(
        cutoff,
        case.query.query_id,
        case.query.evaluation.qa_prompt_profile_id,
        case_retrieval_hash(case, cutoff),
    )
    if completed_result(path, lookup) is not None:
        return ("skipped", cutoff)
    errors_path = root / "task-errors.jsonl"
    for attempt in range(1, req.task_attempts + 1):
        try:
            replayed = execute_replay_case(case, cutoff, req.answer_adapter, req.judge_adapter)
            write_replay_json(
                path,
                {
                    "schema_version": 2,
                    "replay": {
                        "source_run_id": source_run_id,
                        "source_query_execution_sha256": case.source_query_execution_sha256,
                        "source_retrieval_sha256": replayed.source_retrieval_sha256,
                        "source_history_build_sha256": case.source_history_build_sha256,
                        "top_k": cutoff,
                    },
                    "protocol_binding": snapshot_value(replayed.execution.binding),
                    "answer": snapshot_value(replayed.execution.answer),
                    "answer_raw": replayed.execution.answer_raw,
                    "judge": snapshot_value(replayed.execution.judge),
                    "judge_outputs": list(replayed.execution.judge_outputs),
                    "evaluation": snapshot_value(replayed.evaluation),
                },
            )
            return ("completed", cutoff)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            record = TaskErrorRecord(source_run_id, case.query.query_id, cutoff, attempt, exc)
            append_task_error(errors_path, lock, record)
    return ("failed", cutoff)


def _collect_and_report_cutoffs(
    *,
    root: Path,
    source_run_id: str,
    normalized_cutoffs: tuple[int, ...],
    selected_cases: tuple[ReplayCase, ...],
    counts_and_partial: tuple[Counter[int], bool],
) -> tuple[dict[int, tuple[QueryEvaluation, ...]], dict[int, Mapping[str, Any]]]:
    failed, allow_partial_report = counts_and_partial
    evaluations: dict[int, tuple[QueryEvaluation, ...]] = {}
    reports: dict[int, Mapping[str, Any]] = {}
    for cutoff in normalized_cutoffs:
        items: list[QueryEvaluation] = []
        for case in selected_cases:
            lookup = CompletedResultLookup(
                cutoff,
                case.query.query_id,
                case.query.evaluation.qa_prompt_profile_id,
                case_retrieval_hash(case, cutoff),
            )
            payload = completed_result(result_path(root, cutoff, case.query.query_id), lookup)
            if payload is not None:
                items.append(evaluation_from_result(payload))
        evaluations[cutoff] = tuple(items)
        if len(items) != len(selected_cases):
            failed[cutoff] = max(failed[cutoff], len(selected_cases) - len(items))
            if not allow_partial_report:
                continue
        report = build_evaluation_report(
            items,
            campaign={"replay_kind": "qa_cutoff", "source_run_id": source_run_id, "top_k": cutoff},
            extra={"query_count": len(items), "selected_query_count": len(selected_cases)},
        )
        write_evaluation_report(report, root / f"top{cutoff}")
        reports[cutoff] = report
    return evaluations, reports


def run_qa_cutoff_replay(
    request: QACutoffReplayRequest | Sequence[ReplayCase] | None = None,
    *positional: Any,
    **overrides: Any,
) -> QACutoffReplayOutcome:
    """Execute concurrent Answer/Judge replay across cutoffs and emit reports and markers."""
    req = _coerce_replay_request(request, positional, overrides)
    if req.workers <= 0:
        raise QACutoffReplayError("workers must be positive")
    if req.task_attempts <= 0:
        raise QACutoffReplayError("task_attempts must be positive")
    normalized_cutoffs = tuple(sorted(dict.fromkeys(int(value) for value in req.cutoffs)))
    selected = set(req.query_ids)
    selected_cases = tuple(
        case for case in req.cases if not selected or case.query.query_id in selected
    )
    missing_ids = selected - {case.query.query_id for case in selected_cases}
    if missing_ids:
        raise QACutoffReplayError(f"unknown query ids: {sorted(missing_ids)[:5]}")

    root = Path(req.output_root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    validate_or_write_prompt_manifest(root, selected_cases)

    lock = threading.Lock()
    completed: Counter[int] = Counter()
    skipped: Counter[int] = Counter()
    failed: Counter[int] = Counter()
    tasks = [(case, cutoff) for case in selected_cases for cutoff in normalized_cutoffs]
    total, finished = len(tasks), 0
    src_run_id = selected_cases[0].source_run_id if selected_cases else ""

    with ThreadPoolExecutor(max_workers=req.workers) as executor:
        futures = [
            executor.submit(
                _execute_task,
                root=root,
                source_run_id=src_run_id,
                req=req,
                case=case,
                cutoff_and_lock=(cutoff, lock),
            )
            for case, cutoff in tasks
        ]
        for future in as_completed(futures):
            status, cutoff = future.result()
            with lock:
                bucket = (
                    completed
                    if status == "completed"
                    else skipped
                    if status == "skipped"
                    else failed
                )
                bucket[cutoff] += 1
                finished += 1
                if finished % _PROGRESS_INTERVAL == 0 or finished == total:
                    progress = {
                        "replayed": finished,
                        "total": total,
                        "completed": dict(sorted(completed.items())),
                        "skipped": dict(sorted(skipped.items())),
                        "failed": dict(sorted(failed.items())),
                    }
                    sys.stdout.write(json.dumps(progress, sort_keys=True) + "\n")
                    sys.stdout.flush()

    evaluations, reports = _collect_and_report_cutoffs(
        root=root,
        source_run_id=src_run_id,
        normalized_cutoffs=normalized_cutoffs,
        selected_cases=selected_cases,
        counts_and_partial=(failed, req.allow_partial_report),
    )
    write_replay_json(
        root / "summary.json",
        {
            "schema_version": 2,
            "source_run_id": src_run_id,
            "cutoffs": {
                str(c): summarize_cutoff(c, evaluations.get(c, ())) for c in normalized_cutoffs
            },
            "reports": {str(c): f"top{c}/report.json" for c in reports},
        },
    )
    outcome = QACutoffReplayOutcome(
        evaluations, dict(completed), dict(skipped), dict(failed), reports
    )
    marker = root / "REPLAY_COMPLETE"
    all_ok = outcome.ok and all(
        len(evaluations.get(c, ())) == len(selected_cases) for c in normalized_cutoffs
    )
    if all_ok:
        marker.write_text(datetime.now(UTC).isoformat() + "\n", encoding="utf-8")
    else:
        marker.unlink(missing_ok=True)
    return outcome


def parse_cutoffs(raw: str) -> tuple[int, ...]:
    """Parse a comma-separated list of positive cutoff integers."""
    try:
        values = tuple(int(value.strip()) for value in raw.split(",") if value.strip())
    except ValueError as exc:
        raise ValueError("--cutoffs must contain comma-separated integers") from exc
    if not values:
        raise ValueError("--cutoffs must not be empty")
    return tuple(sorted(dict.fromkeys(values)))


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for running QA cutoff replay."""
    parser = argparse.ArgumentParser(
        description="Run Answer/Judge replay for stored top-k cutoffs from a source run."
    )
    parser.add_argument("--source-result", required=True)
    parser.add_argument("--artifact-root", help="canonical artifact root when separated")
    parser.add_argument("--output", required=True)
    parser.add_argument("--memory-config", required=True)
    parser.add_argument("--cutoffs", default="10,20,50,100")
    parser.add_argument("--workers", type=int, default=40)
    parser.add_argument("--task-attempts", type=int, default=3)
    parser.add_argument("--timeout-seconds", type=float, default=120.0)
    parser.add_argument("--query-id", action="append", default=[])
    parser.add_argument("--allow-failed-source", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--ranked-snapshot", action="store_true")
    for flag in (
        "--sampling-config",
        "--selection-manifest",
        "--locomo-questions",
        "--locomo-conversations",
    ):
        parser.add_argument(flag, type=Path)
    return parser


def _load_ranked_cli_source(
    args: argparse.Namespace, source: Path, cutoffs: tuple[int, ...]
) -> RankedReplaySource:
    required = (
        args.sampling_config,
        args.selection_manifest,
        args.locomo_questions,
        args.locomo_conversations,
    )
    if not all(required):
        raise ValueError("ranked snapshot requires source sampling, manifest and LoCoMo inputs")
    if not set(cutoffs).issubset(CANONICAL_CUTOFFS):
        raise ValueError("ranked snapshot cutoffs must be canonical")
    frozen = read_replay_json(args.selection_manifest)
    if sha256_file(args.sampling_config) != frozen["config_sha256"]:
        raise ValueError("source sampling config hash does not match")
    selection = read_replay_json(source / "artifacts/canonical/selection.json")
    for field_name in ("selection_digest", "query_manifest_sha256"):
        if frozen[field_name] != selection[field_name]:
            raise ValueError(f"source {field_name} does not match")
    requests = parse_sampling_config(
        yaml.safe_load(args.sampling_config.read_text(encoding="utf-8"))
    )
    registry = build_daily_source_registry(
        CanonicalSourcePaths(None, args.locomo_questions, args.locomo_conversations, None, None),
        frozen["raw_inputs"],
    )
    locomo = registry.create("locomo_refined").materialize(requests["locomo_refined"])
    return load_ranked_replay_source(source, {q.query_id: q for q in locomo.queries})


def _build_replay_manifest(inputs: _ManifestInputs) -> dict[str, Any]:
    migration_path = inputs.source / "migration-manifest.json"
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "replay_kind": "qa_cutoff",
        "created_at": datetime.now(UTC).isoformat(),
        "source_result": str(inputs.source),
        "artifact_root": str(inputs.artifact_root or inputs.source / "artifacts"),
        "source_report_sha256": (
            None if inputs.ranked_source else sha256_file(inputs.source / "report.json")
        ),
        "source_report_content_sha256": inputs.source_report.get("report_content_sha256"),
        "source_query_count": len(inputs.cases),
        "source_migration_manifest_sha256": (
            sha256_file(migration_path) if migration_path.is_file() else None
        ),
        "cutoffs": list(inputs.cutoffs),
        "selected_query_ids": list(inputs.selected_ids),
        "allow_failed_source": inputs.args.allow_failed_source,
        "workers": inputs.args.workers,
        "task_attempts": inputs.args.task_attempts,
        "timeout_seconds": inputs.args.timeout_seconds,
        "answer_judge_model": os.getenv("ANSWER_JUDGE_MODEL", ""),
        "answer_judge_thinking_enabled": os.getenv("ANSWER_JUDGE_THINKING_ENABLED", ""),
        "answer_judge_reasoning_effort": os.getenv("ANSWER_JUDGE_REASONING_EFFORT", ""),
        "token_limit_enabled": inputs.memory_payload.get("globals", {}).get(
            "llm_token_limit_enabled"
        ),
        "memory_config_sha256": sha256_file(inputs.memory_config),
        "replay_module_sha256": sha256_file(Path(__file__).resolve()),
        "control_module_sha256": sha256_file(Path(cutoff_replay_module.__file__).resolve()),
    }
    if inputs.ranked_source is not None:
        manifest.update(
            {
                "replay_kind": "qa_ranked_snapshot",
                "source_run_id": inputs.cases[0].source_run_id,
                "source_evidence_sha256": inputs.ranked_source.evidence_sha256,
                "missing_queries_by_source": dict(inputs.ranked_source.missing),
                "source_selection_manifest_sha256": sha256_file(inputs.args.selection_manifest),
                "answer_max_tokens": os.getenv("ANSWER_MAX_TOKENS", "16384"),
                "judge_max_tokens": os.getenv("JUDGE_MAX_TOKENS", "4096"),
                "answer_judge_gateway": os.getenv("JUDGE_BASE_URL", ""),
                "qa_code_sha256": qa_code_hashes(),
            }
        )
    return manifest


def _load_cli_cases(
    args: argparse.Namespace, source: Path, artifact_root: Path | None, cutoffs: tuple[int, ...]
) -> tuple[tuple[ReplayCase, ...], Mapping[str, Any], RankedReplaySource | None]:
    if args.ranked_snapshot:
        ranked = _load_ranked_cli_source(args, source, cutoffs)
        return ranked.cases, {}, ranked
    source_report = read_replay_json(source / "report.json")
    cases = load_qa_cutoff_cases(
        source,
        cutoffs=cutoffs,
        allow_failed_source=args.allow_failed_source,
        artifact_root=artifact_root,
    )
    return cases, source_report, None


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for executing QA cutoff or ranked-snapshot replay."""
    args = build_parser().parse_args(argv)
    source = Path(args.source_result).expanduser().resolve()
    artifact_root = Path(args.artifact_root).expanduser().resolve() if args.artifact_root else None
    output = Path(args.output).expanduser().resolve()
    memory_config = Path(args.memory_config).expanduser().resolve()
    cutoffs = parse_cutoffs(args.cutoffs)
    cases, source_report, ranked_source = _load_cli_cases(args, source, artifact_root, cutoffs)
    selected_ids = tuple(dict.fromkeys(args.query_id))
    if args.allow_failed_source and not selected_ids:
        raise ValueError("--allow-failed-source requires at least one --query-id")
    if args.dry_run:
        eligible = {
            k: sum(c.source_id == k for c in cases) for k in sorted({c.source_id for c in cases})
        }
        missing = {k: len(v) for k, v in ranked_source.missing.items()} if ranked_source else {}
        sys.stdout.write(
            json.dumps(
                {
                    "source_result": str(source),
                    "artifact_root": str(artifact_root or source / "artifacts"),
                    "source_query_count": len(cases),
                    "cutoffs": list(cutoffs),
                    "workers": args.workers,
                    "eligible_by_source": eligible,
                    "missing_by_source": missing,
                },
                sort_keys=True,
            )
            + "\n"
        )
        return 0

    raw = yaml.safe_load(memory_config.read_text(encoding="utf-8"))
    memory_payload = raw.get("memory_api", raw) if isinstance(raw, Mapping) else raw
    if not isinstance(memory_payload, Mapping):
        raise ValueError("memory config root (or memory_api) must be a mapping")
    output.mkdir(parents=True, exist_ok=True)
    campaign_run_id = str(source_report.get("campaign", {}).get("run_id", source.name))
    os.environ.setdefault("RUN_ID", f"qa-cutoff-replay:{campaign_run_id}")
    answer_adapter, judge_adapter = build_qa_adapters(
        memory_payload, timeout_seconds=args.timeout_seconds, audit_file=output / "api_audit.jsonl"
    )
    manifest = _build_replay_manifest(
        _ManifestInputs(
            args,
            source,
            artifact_root,
            memory_config,
            memory_payload,
            cutoffs,
            selected_ids,
            cases,
            source_report,
            ranked_source,
        )
    )
    if ranked_source is not None:
        check_ranked_manifest_identity(output, manifest)
    write_replay_json(output / "manifest.json", manifest)
    outcome = run_qa_cutoff_replay(
        QACutoffReplayRequest(
            cases,
            cutoffs,
            output,
            answer_adapter,
            judge_adapter,
            args.workers,
            args.task_attempts,
            selected_ids,
            ranked_source is not None,
        )
    )
    result_summary = {
        "ok": outcome.ok,
        "completed": dict(sorted(outcome.completed.items())),
        "skipped": dict(sorted(outcome.skipped.items())),
        "failed": dict(sorted(outcome.failed.items())),
        "reports": {str(key): f"top{key}/report.json" for key in sorted(outcome.reports)},
    }
    sys.stdout.write(json.dumps(result_summary, sort_keys=True) + "\n")
    return 0 if outcome.ok else 1


__all__ = [
    "QACutoffReplayError",
    "QACutoffReplayOutcome",
    "QACutoffReplayRequest",
    "build_parser",
    "main",
    "parse_cutoffs",
    "run_qa_cutoff_replay",
]


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, QACutoffReplayError, ValueError) as exc:
        sys.stderr.write(f"qa cutoff replay failed: {exc}\n")
        raise SystemExit(1) from exc
