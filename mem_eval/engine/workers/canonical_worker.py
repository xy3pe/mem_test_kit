"""CLI entrypoint, job orchestration, and facade for canonical evaluation worker jobs."""

from __future__ import annotations

import argparse
import os
import traceback
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from typing import Any

from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.engine.jiuwen_config import load_jiuwen_config
from mem_eval.engine.launcher.manifest import (
    history_build_path,
    history_from_mapping,
    query_from_mapping,
)
from mem_eval.engine.lifecycle import (
    READONLY_REUSE_PURPOSE,
    CanonicalHistoryReuseQuery,
    FailedAttemptCleanupRequest,
    MemoryStoreLifecycle,
    allocation_from_mapping,
    apply_allocation_to_environment,
    resolve_canonical_history_store_reuse,
    restore_source_scope,
    verify_memory_store_allocation,
)
from mem_eval.engine.workers.canonical_history import (
    DATELESS_OBSERVATION_DATE,
    HistoryJobContext,
    parse_datetime,
    record_http_history_failure,
    run_http_history_job,
    run_jiuwen_history_job,
    seeds_from_history,
    write_add_metrics,
)
from mem_eval.engine.workers.canonical_io import (
    RUNNING_METRICS_FLUSH_SECONDS,
    RUNNING_METRICS_FLUSH_TURNS,
    build_adapters,
    build_query_index_payload,
    canonical_manifest_sha256,
    collect_query_usage,
    compact_unit_metadata,
    http_sut_scope,
    inverse_units,
    load_comparison_configs,
    load_memory_config,
    load_query_build_payload,
    provenance_index,
    query_read_config_payload,
    read_json,
    record_sut_query_audit,
    refresh_elasticsearch_indexes,
    runtime_scope,
    should_flush_running_metrics,
    snapshot_value,
    sut_usage_metrics,
    top_ns,
    usage_from_sut_observations,
    validate_job,
    with_strong_milvus_config,
    write_json,
)
from mem_eval.engine.workers.canonical_query import (
    QueryEvaluationSpec,
    QueryRuntime,
    build_query_evaluation,
    execute_query_cutoffs,
    write_query_state,
)
from mem_eval.model_access.common_call import ContentPolicyRejected, ModelCallContext
from mem_eval.model_access.task_protocol_runner import TaskProtocolRunner
from mem_eval.model_access.task_protocols import DEFAULT_TASK_PROTOCOL_RESOLVER
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.backend_clients import open_memory_store_backends
from mem_eval.sut.eval_harness import EvalHarness
from mem_eval.sut.factory import build_memory_sut
from mem_eval.sut.schema_temporal import method_query_extensions

# Stable underscore aliases for compatibility with legacy metric and launcher test suites.
_RUNNING_METRICS_FLUSH_SECONDS = RUNNING_METRICS_FLUSH_SECONDS
_RUNNING_METRICS_FLUSH_TURNS = RUNNING_METRICS_FLUSH_TURNS
_build_adapters = build_adapters
_build_query_index_payload = build_query_index_payload
_collect_query_usage = collect_query_usage
_load_memory_config = load_memory_config
_load_query_build_payload = load_query_build_payload
_provenance_index = provenance_index
_query_evaluation = build_query_evaluation
_query_read_config_payload = query_read_config_payload
_read_json = read_json
_refresh_elasticsearch_indexes = refresh_elasticsearch_indexes
_seeds_from_history = seeds_from_history
_should_flush_running_metrics = should_flush_running_metrics
_usage_from_sut_observations = usage_from_sut_observations
_with_strong_milvus_config = with_strong_milvus_config
_write_json = write_json


def ranked_event_sessions(
    ranked_unit_ids: list[str],
    inverse: Mapping[str, list[str]],
    key_sessions: Mapping[str, list[str]],
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    """Map ranked unit IDs to deduplicated source event IDs and session tuples."""
    events: list[str] = []
    sessions: list[tuple[str, ...]] = []
    seen: set[str] = set()
    for unit_id in ranked_unit_ids:
        for event_id in inverse.get(unit_id, ()):
            if event_id in seen:
                continue
            seen.add(event_id)
            events.append(event_id)
            sessions.append(tuple(sorted(set(key_sessions.get(event_id, ())))) or (event_id,))
    return tuple(events), tuple(sessions)


_ranked_event_sessions = ranked_event_sessions


def run_history_reuse_job(args: argparse.Namespace, ctx: HistoryJobContext) -> int:
    """Resolve and verify a read-only reused canonical history build."""
    source_root = getattr(args, "reuse_result_root", None)
    source_run_id = getattr(args, "reuse_run_id", None)
    if not source_root or not source_run_id:
        raise ValueError("jiuwen-st-rewrite requires --reuse-result-root and --reuse-run-id")
    reuse = resolve_canonical_history_store_reuse(
        CanonicalHistoryReuseQuery(
            source_result_root=source_root,
            source_run_id=source_run_id,
            history_id=ctx.history.history_id,
            expected_history_sha256=canonical_sha256(ctx.history),
            sut_commit=os.environ.get("SUT_COMMIT", ""),
        )
    )
    apply_allocation_to_environment(reuse.allocation)
    live = verify_memory_store_allocation(reuse.allocation, open_memory_store_backends)
    RunStore(Path(args.run_store).resolve()).add_memory_store_reference(
        reuse.memory_store_id, args.run_id, READONLY_REUSE_PURPOSE, active=True
    )
    build_payload = {
        **dict(reuse.build_payload),
        "schema_version": 3,
        "build_mode": "readonly_reuse",
        "query_ids": [str(item["query_id"]) for item in ctx.class_payload.get("queries", ())],
        "reuse": reuse.evidence(live),
    }
    write_json(Path(args.artifact_root) / history_build_path(ctx.history.history_id), build_payload)
    write_add_metrics(
        ctx,
        "reused",
        None,
        [],
        inherited_source=dict(reuse.source_add_metrics),
        reuse=build_payload["reuse"],
    )
    write_json(
        ctx.output_dir / "reuse.json",
        {
            "schema_version": 1,
            "run_id": args.run_id,
            "history_id": ctx.history.history_id,
            "sample_id": ctx.sample_id,
            **build_payload["reuse"],
        },
    )
    return 0


def run_history_job(args: argparse.Namespace) -> int:
    """Validate inputs and execute one canonical ``history_build`` job."""
    class_payload = read_json(args.history_artifact)
    history = history_from_mapping(class_payload["history"])
    if validate_job(args.job_file, "history_build").get("history_id") != history.history_id:
        raise ValueError("history job does not match history artifact")
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    ctx = HistoryJobContext(
        class_payload=class_payload,
        history=history,
        scope=runtime_scope(class_payload),
        sample_id=int(class_payload["sample_id"]),
        output_dir=output_dir,
    )
    sut_config, _evaluator_config = load_comparison_configs(args)
    if sut_config is not None and sut_config.spec.kind != "jiuwen":
        history_started = perf_counter()
        try:
            return run_http_history_job(args, ctx, sut_config)
        except Exception:
            record_http_history_failure(args, ctx, sut_config, history_started)
            raise
    config, memory_payload, arm = load_jiuwen_config(args.memory_config)
    if arm == "jiuwen-st-rewrite":
        return run_history_reuse_job(args, ctx)
    return run_jiuwen_history_job(args, ctx, config, memory_payload)


def prepare_query_runtime(args: argparse.Namespace) -> QueryRuntime:
    """Validate artifacts, restore reuse env, and assemble runtime clients for query_eval."""
    history_payload = read_json(args.history_artifact)
    query_payload = read_json(args.query_artifact)
    sut_cfg, eval_cfg = load_comparison_configs(args)
    use_index = (sut_cfg is None or sut_cfg.spec.kind == "jiuwen") and not getattr(
        args, "reuse_result_root", None
    )
    build_payload = load_query_build_payload(
        Path(args.artifact_root),
        str(history_payload["history"]["history_id"]),
        allow_index=use_index,
    )
    history = history_from_mapping(history_payload["history"])
    scope = runtime_scope(history_payload)
    query = query_from_mapping(query_payload["query"])
    job = validate_job(args.job_file, "query_eval")
    if job.get("history_id") != history.history_id or job.get("query_id") != query.query_id:
        raise ValueError("query job does not match query artifact")
    if build_payload.get("build_mode") == "readonly_reuse":
        if not isinstance(build_payload.get("reuse"), Mapping):
            raise ValueError("readonly reuse build requires reuse evidence")
        if not isinstance(build_payload.get("allocation"), Mapping):
            raise ValueError("readonly reuse build requires source allocation")
        allocation = allocation_from_mapping(build_payload["allocation"])
        apply_allocation_to_environment(allocation)
        scope = restore_source_scope(scope, allocation.scope)

    key_sessions = {
        str(k): [str(v) for v in vals] for k, vals in build_payload["key_sessions"].items()
    }
    config, memory_payload = load_memory_config(args.memory_config)
    config = with_strong_milvus_config(config, memory_payload)
    settings = memory_payload.get("globals", {})
    if eval_cfg is not None:
        configured = os.getenv("ANSWER_JUDGE_MODEL", "")
        if eval_cfg.answer_model != configured or eval_cfg.judge_model != configured:
            raise ValueError("evaluator Answer/Judge models must match ANSWER_JUDGE_MODEL")

    protocol_query = replace(
        query,
        metadata={
            **query.metadata,
            "source_id": query_payload["source_id"],
            "query_id": query.query_id,
            "question_type": query.raw_family,
        },
    )
    protocol, binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(
        protocol_query, source_id=str(query_payload["source_id"])
    )
    answer_adapter, judge_adapter = build_adapters(
        memory_payload, timeout_seconds=float(os.getenv("CANONICAL_LLM_TIMEOUT_SECONDS", "120"))
    )
    runner = TaskProtocolRunner(
        protocol=protocol,
        binding=binding,
        answer_adapter=answer_adapter,
        judge_adapter=judge_adapter,
    )
    harness: EvalHarness | None = None
    http_client: Any | None = None
    if sut_cfg is None or sut_cfg.spec.kind == "jiuwen":
        harness = EvalHarness(config=config, artifact_dir=args.output_dir)
    else:
        http_client = build_memory_sut(sut_cfg)
        expected_scope = snapshot_value(
            http_sut_scope(
                run_id=args.run_id,
                history_id=history.history_id,
                method_fingerprint=args.method_fingerprint,
                deployment_id=os.getenv("DEPLOYMENT_ID", args.run_id),
                attempt=int(args.attempt),
            )
        )
        if build_payload.get("sut_scope") != expected_scope:
            http_client.close()
            raise ValueError("query SUT scope differs from sealed history store")
    return QueryRuntime(
        args=args,
        query=query,
        query_payload=query_payload,
        history=history,
        scope=scope,
        build_payload=build_payload,
        key_sessions=key_sessions,
        inverse=provenance_index(build_payload),
        extensions=method_query_extensions(query.question, settings),
        schema_enabled=settings.get("schema_temporal_enabled") is True,
        call_context=ModelCallContext.from_environment(
            query_id=query.query_id, metadata={"history_id": history.history_id}
        ),
        protocol_query=protocol_query,
        binding=binding,
        runner=runner,
        cutoffs=top_ns(eval_cfg),
        harness=harness,
        http_client=http_client,
    )


def run_query_job(args: argparse.Namespace) -> int:
    """Execute one canonical ``query_eval`` job across all configured retrieval cutoffs."""
    return execute_query_cutoffs(prepare_query_runtime(args))


def cleanup_failed_history_job(
    args: argparse.Namespace, *, outcome_status: str, failure_class: str
) -> dict[str, Any]:
    """Delete allocated stores when a ``history_build`` job fails or is blocked."""
    if args.kind != "history_build":
        return {"attempted": False, "results": []}
    try:
        payload = read_json(args.history_artifact)
        sut_config, _ = load_comparison_configs(args)
        if sut_config is not None and sut_config.spec.kind != "jiuwen":
            history = history_from_mapping(payload["history"])
            client = build_memory_sut(sut_config)
            scope = http_sut_scope(
                run_id=args.run_id,
                history_id=history.history_id,
                method_fingerprint=args.method_fingerprint,
                deployment_id=os.getenv("DEPLOYMENT_ID", args.run_id),
                attempt=int(args.attempt),
            )
            client.delete(scope.store_id)
            client.close()
            row = {"store_id": scope.store_id, "ok": True, "backend": sut_config.spec.kind}
            return {"attempted": True, "results": [row]}
        lifecycle = MemoryStoreLifecycle(
            RunStore(Path(args.run_store).resolve()),
            ArtifactStore(Path(args.artifact_root).resolve()),
        )
        results = lifecycle.cleanup_failed_attempt(
            FailedAttemptCleanupRequest(
                run_id=args.run_id,
                sample_id=int(payload["sample_id"]),
                sample_attempt=int(args.attempt),
                outcome_status=outcome_status,
                failure_class=failure_class,
            ),
            backend_factory=open_memory_store_backends,
        )
        return {"attempted": True, "results": [snapshot_value(item) for item in results]}
    except Exception as exc:
        return {
            "attempted": True,
            "results": [],
            "error_type": type(exc).__name__,
            "error": str(exc)[:1000],
        }


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for a canonical history or query worker."""
    parser = argparse.ArgumentParser(description="Canonical evaluation job worker")
    parser.add_argument("kind", choices=("history_build", "query_eval"))
    for flag in (
        "--job-file",
        "--history-artifact",
        "--output-dir",
        "--artifact-root",
        "--memory-config",
    ):
        parser.add_argument(flag, required=True)
    for flag in (
        "--query-artifact",
        "--sut-config",
        "--evaluator-config",
        "--reuse-result-root",
        "--reuse-run-id",
    ):
        parser.add_argument(flag)
    parser.add_argument("--run-store", default=os.getenv("RUN_STORE", ""))
    parser.add_argument("--run-id", default=os.getenv("RUN_ID", ""))
    parser.add_argument("--method-fingerprint", default=os.getenv("METHOD_FINGERPRINT", ""))
    parser.add_argument("--attempt", default=os.getenv("ATTEMPT_ID", "1"))
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse and validate canonical worker CLI arguments."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.run_store or not args.run_id or not args.method_fingerprint:
        parser.error("run-store, run-id, and method-fingerprint are required")
    if args.kind == "query_eval" and not args.query_artifact:
        parser.error("query_eval requires --query-artifact")
    return args


def execute_job(args: argparse.Namespace) -> int:
    """Execute one validated canonical job and persist failure/blocked outcomes on error."""
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        return run_history_job(args) if args.kind == "history_build" else run_query_job(args)
    except ContentPolicyRejected as exc:
        cleanup = cleanup_failed_history_job(
            args, outcome_status="blocked", failure_class="content_policy"
        )
        write_json(
            output_dir / "outcome.json",
            {
                "status": "blocked",
                "failure_class": "content_policy",
                "error": str(exc)[:2000],
                "memory_store_cleanup": cleanup,
            },
        )
        return 86
    except Exception as exc:
        cleanup = cleanup_failed_history_job(
            args, outcome_status="failed", failure_class=type(exc).__name__
        )
        write_json(
            output_dir / "outcome.json",
            {
                "status": "failed",
                "failure_class": type(exc).__name__,
                "error": str(exc)[:4000],
                "traceback": traceback.format_exc()[-12000:],
                "memory_store_cleanup": cleanup,
            },
        )
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments and run one canonical evaluation job."""
    return execute_job(parse_args(argv))


__all__ = [
    "DATELESS_OBSERVATION_DATE",
    "RUNNING_METRICS_FLUSH_SECONDS",
    "RUNNING_METRICS_FLUSH_TURNS",
    "HistoryJobContext",
    "QueryEvaluationSpec",
    "QueryRuntime",
    "_RUNNING_METRICS_FLUSH_SECONDS",
    "_RUNNING_METRICS_FLUSH_TURNS",
    "_build_adapters",
    "_build_query_index_payload",
    "_collect_query_usage",
    "_load_memory_config",
    "_load_query_build_payload",
    "_provenance_index",
    "_query_evaluation",
    "_query_read_config_payload",
    "_ranked_event_sessions",
    "_read_json",
    "_refresh_elasticsearch_indexes",
    "_seeds_from_history",
    "_should_flush_running_metrics",
    "_usage_from_sut_observations",
    "_with_strong_milvus_config",
    "_write_json",
    "build_adapters",
    "build_parser",
    "build_query_evaluation",
    "build_query_index_payload",
    "canonical_manifest_sha256",
    "cleanup_failed_history_job",
    "collect_query_usage",
    "compact_unit_metadata",
    "execute_job",
    "execute_query_cutoffs",
    "http_sut_scope",
    "inverse_units",
    "load_comparison_configs",
    "load_memory_config",
    "load_query_build_payload",
    "main",
    "parse_args",
    "parse_datetime",
    "prepare_query_runtime",
    "provenance_index",
    "query_read_config_payload",
    "ranked_event_sessions",
    "read_json",
    "record_sut_query_audit",
    "refresh_elasticsearch_indexes",
    "run_history_job",
    "run_history_reuse_job",
    "run_http_history_job",
    "run_jiuwen_history_job",
    "run_query_job",
    "runtime_scope",
    "seeds_from_history",
    "should_flush_running_metrics",
    "snapshot_value",
    "sut_usage_metrics",
    "top_ns",
    "usage_from_sut_observations",
    "validate_job",
    "with_strong_milvus_config",
    "write_json",
    "write_query_state",
]

if __name__ == "__main__":
    raise SystemExit(main())
