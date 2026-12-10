"""Score competitor retrieval results with pinned task protocols and emit daily reports."""

from __future__ import annotations

import argparse
import fcntl
import getpass
import hashlib
import json
import os
import signal
import sys
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval.engine.launcher.manifest import query_from_mapping
from mem_eval.metrics.daily_metrics import public_error
from mem_eval.metrics.failure_diagnosis import normalize_competitor_contexts
from mem_eval.model_access import llm_adapter
from mem_eval.model_access.qa_adapter_factory import build_qa_adapters
from mem_eval.model_access.task_protocol_runner import TaskProtocolRunner
from mem_eval.model_access.task_protocols import DEFAULT_TASK_PROTOCOL_RESOLVER
from mem_eval.sut.observer import snapshot_value
from mem_eval_workbench.daily.deepseek_worker import DailyLLMCall
from mem_eval_workbench.daily.response_transport import (
    llm_store,
    load_llm_api_keys,
    telemetry_scope,
)
from mem_eval_workbench.daily.suite_config import (
    DEFAULT_SUITE_CONFIG,
    REPO_ROOT,
    TargetConfig,
    load_suite_config,
)
from mem_eval_workbench.reporting.daily_report import generate_report_for_run


@dataclass(frozen=True)
class CompetitorScoreOptions:
    """Configuration options controlling ``score_competitor``."""

    out_dir: Path
    frozen_dir: Path
    cache_dir: Path
    memory_config: Path | None = None
    retry_failed: bool = False
    deadline_epoch: float | None = None
    time_limit_seconds: float | None = None


def slug(text: str) -> str:
    """Return a 24-hex stable slug for ``text``."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def read_json(path: Path) -> dict[str, Any]:
    """Read a UTF-8 JSON object from disk."""
    return dict(json.loads(path.read_bytes()))


def _safe_read_json(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError):
        return default


def commit_json(path: Path, obj: Any) -> None:
    """Atomically write formatted JSON with 0o644 permissions."""
    atomic_write_json(path, obj, mode=0o644)


def _resolve_target(args: argparse.Namespace) -> TargetConfig:
    suite = load_suite_config(args.suite_config)
    selected = suite.select_targets(
        target_ids=(args.target,) if args.target else (),
        subjects=(args.system,) if args.system else (),
        config_groups=(args.config_group,) if args.config_group else (),
        include_disabled=True,
    )
    competitors = [target for target in selected if target.subject_type == "competitor"]
    if len(competitors) != 1:
        raise SystemExit(
            f"Expected exactly 1 competitor target, matched {[t.id for t in competitors]}"
        )
    return competitors[0]


def _resolve_api_key() -> str:
    keys = load_llm_api_keys()
    key = keys[0] if keys else ""
    if key:
        return key
    if sys.stdin.isatty():
        key = getpass.getpass("Inference credential (hidden): ").strip()
    if not key:
        raise ValueError(
            "Missing inference credential: set API_KEY, MINI8_PROVIDER_KEY, "
            "or MINI8_PROVIDER_KEYS_FILE in environment"
        )
    return key


def _build_memory_payload(target: TargetConfig, custom_config: Path | None) -> dict[str, Any]:
    candidates = [
        custom_config,
        REPO_ROOT / "configs" / "suites" / "longmemeval_0804.yml",
        REPO_ROOT / "template" / "evaluation" / "configs" / "longmemeval_0804.yml",
    ]
    chosen = next((p for p in candidates if p is not None and p.is_file()), None)
    if chosen is None:
        raise FileNotFoundError("Base memory configuration longmemeval_0804.yml not found")
    raw = yaml.safe_load(chosen.read_text(encoding="utf-8"))
    payload = dict(raw.get("memory_api", raw))
    globals_cfg = payload.setdefault("globals", {})
    globals_cfg["llm_token_limit_enabled"] = True
    globals_cfg["llm_max_tokens"] = target.llm.max_tokens
    globals_cfg["qa_llm_max_attempts"] = target.llm.max_attempts
    globals_cfg["qa_llm_attempt_timeout_seconds"] = target.llm.attempt_timeout_seconds
    globals_cfg["qa_llm_deadline_seconds"] = target.llm.deadline_seconds
    return payload


def _load_evidence_doc(out_dir: Path, query_id: str, history_id: str) -> dict[str, Any]:
    evidence_path = out_dir / f"evidence-{slug(query_id)}.json"
    hist_path = out_dir / f"history-{slug(history_id)}.json"
    if evidence_path.is_file():
        parsed = _safe_read_json(evidence_path)
        return (
            parsed
            if isinstance(parsed, dict)
            else {"status": "failed", "error": f"corrupt_artifact: {evidence_path.name}"}
        )
    if hist_path.is_file():
        parsed_hist = _safe_read_json(hist_path)
        if not isinstance(parsed_hist, dict):
            return {"status": "failed", "error": f"corrupt_artifact: {hist_path.name}"}
        if parsed_hist.get("status") != "complete":
            return parsed_hist
    return {"status": "failed", "error": "Missing evidence artifact"}


def _configure_scoring_env(target: TargetConfig, out_dir: Path, cache_dir: Path) -> None:
    key = _resolve_api_key()
    thinking = "true" if target.llm.thinking_enabled else "false"
    effective_cache = (
        cache_dir.resolve() if target.cache.shared_llm_cache else (out_dir / "llm-cache").resolve()
    )
    run_spec_path = out_dir / "run-spec.json"
    run_id = (
        read_json(run_spec_path).get("run_id", f"competitor-{target.subject_id}")
        if run_spec_path.is_file()
        else f"competitor-{target.subject_id}"
    )
    os.environ.update(
        API_KEY=key,
        JUDGE_API_KEY=os.getenv("JUDGE_API_KEY") or key,
        MODEL_NAME=target.llm.model,
        ANSWER_JUDGE_MODEL=target.llm.model,
        API_BASE=target.llm.endpoint,
        JUDGE_BASE_URL=target.llm.endpoint,
        MINI8_MAX_TOKENS=str(target.llm.max_tokens),
        ANSWER_MAX_TOKENS=str(target.llm.max_tokens),
        JUDGE_MAX_TOKENS=str(target.llm.max_tokens),
        MINI8_THINKING_ENABLED=thinking,
        MINI8_ALLOW_THINKING=thinking,
        EXTRACT_THINKING_ENABLED=thinking,
        ANSWER_JUDGE_THINKING_ENABLED=thinking,
        MINI8_LLM_CACHE_MODE=target.cache.llm_cache_mode,
        MINI8_LLM_RPM=str(target.llm.rpm),
        MINI8_CACHE_DIR=str(effective_cache),
        RUN_ID=str(run_id),
    )


def _score_one_cutoff(
    target: TargetConfig,
    *,
    query: Any,
    source_id: str,
    cutoff: int,
    ctx: dict[str, Any],
) -> bool:
    """Score one ``(query, cutoff)`` cell; returns True if it failed/blocked."""
    out_dir: Path = ctx["out_dir"]
    score_dir = out_dir / "scores" / slug(query.query_id) / str(cutoff)
    target_file = score_dir / "result.json"
    if target_file.exists():
        existing = _safe_read_json(target_file)
        if isinstance(existing, dict) and (
            existing.get("status") == "succeeded" or not ctx["retry_failed"]
        ):
            return False

    evidence_obj: dict[str, Any] = ctx["evidence_obj"]
    protocol = ctx["protocol"]
    binding = ctx["binding"]
    row: dict[str, Any] = {
        "source": source_id,
        "query": query.query_id,
        "history": query.history_id,
        "depth": cutoff,
        "protocol": protocol.protocol_id,
        "retrieval_latency_ms": ctx["retrieval_latency_ms"],
    }
    raw_hits = evidence_obj.get("hits")
    hits_valid = isinstance(raw_hits, list) and all(
        isinstance(hit, dict) and isinstance(hit.get("content"), str) for hit in raw_hits[:cutoff]
    )
    if evidence_obj.get("status") != "complete" or not hits_valid:
        default_err = (
            "Missing sealed history"
            if evidence_obj.get("status") != "complete"
            else "corrupt_artifact: invalid or missing hits in evidence artifact"
        )
        row.update(status="blocked", error=evidence_obj.get("error") or default_err, actual_k=0)
        commit_json(target_file, row)
        return True

    top_hits = raw_hits[:cutoff]
    contexts = [hit["content"] for hit in top_hits]
    row["retrieved_contexts"] = list(normalize_competitor_contexts(top_hits, top_k=cutoff))
    score_dir.mkdir(parents=True, exist_ok=True)
    os.environ["LME_CLIENT_API_AUDIT_PATH"] = str(score_dir / "api_audit.jsonl")
    answer_adapter, judge_adapter = build_qa_adapters(
        ctx["payload"], timeout_seconds=target.llm.qa_timeout_seconds
    )
    runner = TaskProtocolRunner(
        protocol=protocol,
        binding=binding,
        answer_adapter=answer_adapter,
        judge_adapter=judge_adapter,
    )
    tick = time.perf_counter()
    failed = False
    try:
        with telemetry_scope(
            phase="query_eval",
            source_id=source_id,
            history_id=query.history_id,
            query_id=query.query_id,
            top_k=cutoff,
        ):
            result = runner.execute(
                query, contexts, observe_answer_input=lambda _answer_input: None
            )
        row.update(
            status="succeeded",
            answer=result.answer.answer,
            judge=snapshot_value(result.judge),
            logical_prompt_tokens=result.prompt_tokens,
            logical_completion_tokens=result.completion_tokens,
            answer_latency_ms=round(result.answer_latency_ms, 3),
            judge_latency_ms=round(result.judge_latency_ms, 3),
        )
    except Exception as exc:  # noqa: BLE001
        failed = True
        row.update(status="failed", error=public_error(str(exc)), error_type=type(exc).__name__)
    row.update(actual_k=len(contexts), seconds=round(time.perf_counter() - tick, 4))
    commit_json(target_file, row)
    print(target.subject_name, source_id, query.query_id, cutoff, row["status"], flush=True)
    return failed


def _finalize_scoring_outputs(
    target: TargetConfig,
    *,
    all_queries: Sequence[dict[str, Any]],
    opts: CompetitorScoreOptions,
    run_stats: dict[str, Any],
) -> tuple[bool, bool]:
    score_started = float(run_stats["score_started"])
    failed_count = int(run_stats["failed_count"])
    time_boxed = bool(run_stats["time_boxed"])
    out_dir = opts.out_dir.resolve()
    timing_path = out_dir / "timing.json"
    raw_timing = _safe_read_json(timing_path, {})
    timing = dict(raw_timing) if isinstance(raw_timing, dict) else {}
    elapsed_scoring = round(time.perf_counter() - score_started, 4)
    prev_val = timing.get("scoring_phase_seconds", 0.0)
    prev_scoring = (
        float(prev_val)
        if opts.retry_failed
        and isinstance(prev_val, (int, float))
        and not isinstance(prev_val, bool)
        else 0.0
    )
    scoring_seconds = round(prev_scoring + elapsed_scoring, 4)
    raw_ret = timing.get("retrieval_phase_seconds")
    retrieval_seconds = (
        float(raw_ret)
        if isinstance(raw_ret, (int, float)) and not isinstance(raw_ret, bool)
        else 0.0
    )
    timing.update(
        finished_at=datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        scoring_phase_seconds=scoring_seconds,
        total_wall_seconds=round(retrieval_seconds + scoring_seconds, 4),
    )
    commit_json(timing_path, timing)

    missing_results = 0
    incomplete_results = 0
    blocked_missing = 0
    for doc in all_queries:
        q_obj = query_from_mapping(doc["query"])
        for cutoff in target.cutoffs:
            res_path = out_dir / "scores" / slug(q_obj.query_id) / str(cutoff) / "result.json"
            res_doc = _safe_read_json(res_path)
            if not isinstance(res_doc, dict):
                missing_results += 1
            elif res_doc.get("status") != "succeeded":
                incomplete_results += 1
                err_text = str(res_doc.get("error") or "").lower()
                if res_doc.get("status") == "blocked" and "missing" in err_text:
                    blocked_missing += 1

    status_path = out_dir / "run-status.json"
    prior_doc = _safe_read_json(status_path, {})
    prior_tb = isinstance(prior_doc, dict) and prior_doc.get("completion_reason") == "time_boxed"
    effective_tb = time_boxed or (prior_tb and (missing_results > 0 or blocked_missing > 0))
    any_failures = failed_count > 0 or incomplete_results > 0 or missing_results > 0
    reason = "time_boxed" if effective_tb else ("completed" if not any_failures else "failed")
    commit_json(
        status_path,
        {
            "schema_version": 1,
            "completion_reason": reason,
            "time_limit_seconds": opts.time_limit_seconds,
            "finished_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        },
    )
    generate_report_for_run(
        out_dir, frozen_dir=opts.frozen_dir.resolve(), subject_type="competitor"
    )
    return effective_tb, any_failures


def _score_query_all_cutoffs(
    target: TargetConfig,
    doc: dict[str, Any],
    *,
    opts: CompetitorScoreOptions,
    payload: dict[str, Any],
) -> tuple[int, bool]:
    out_dir = opts.out_dir.resolve()
    query = query_from_mapping(doc["query"])
    source_id = str(doc["source_id"])
    evidence_obj = _load_evidence_doc(out_dir, query.query_id, query.history_id)
    retrieval_ms = evidence_obj.get("wall_ms")
    if retrieval_ms is None and isinstance(evidence_obj.get("seconds"), (int, float)):
        retrieval_ms = float(evidence_obj["seconds"]) * 1000.0
    query = replace(
        query,
        metadata={
            **query.metadata,
            "source_id": source_id,
            "query_id": query.query_id,
            "question_type": query.raw_family,
        },
    )
    protocol, binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(query, source_id=source_id)
    os.environ["LME_AUDIT_SAMPLE"] = f"{query.history_id}/1"
    cell_ctx = {
        "out_dir": out_dir,
        "retry_failed": opts.retry_failed,
        "evidence_obj": evidence_obj,
        "retrieval_latency_ms": retrieval_ms,
        "protocol": protocol,
        "binding": binding,
        "payload": payload,
    }
    failed = 0
    for cutoff in target.cutoffs:
        if opts.deadline_epoch is not None and time.time() >= opts.deadline_epoch:
            return failed, True
        if _score_one_cutoff(target, query=query, source_id=source_id, cutoff=cutoff, ctx=cell_ctx):
            failed += 1
    return failed, False


def score_competitor(
    target: TargetConfig,
    *,
    options: CompetitorScoreOptions | None = None,
    **kwargs: Any,
) -> int:
    """Score retrieved competitor evidence across all queries and cutoffs and emit reports."""
    opts = options if options is not None else CompetitorScoreOptions(**kwargs)
    out_dir = opts.out_dir.resolve()
    frozen_dir = opts.frozen_dir.resolve()
    os.umask(0o077)
    score_started = time.perf_counter()

    _configure_scoring_env(target, out_dir, opts.cache_dir)
    llm_adapter.LLMCall = DailyLLMCall
    llm_store()

    payload = _build_memory_payload(target, opts.memory_config)
    all_queries = [
        read_json(p) for p in sorted((frozen_dir / "artifacts/canonical/queries").glob("*.json"))
    ]
    if not all_queries:
        raise RuntimeError(
            f"No canonical query fixtures found under {frozen_dir / 'artifacts/canonical/queries'}"
        )

    failed_count = 0
    time_boxed = False
    try:
        for doc in all_queries:
            if opts.deadline_epoch is not None and time.time() >= opts.deadline_epoch:
                time_boxed = True
                break
            q_failed, q_tb = _score_query_all_cutoffs(target, doc, opts=opts, payload=payload)
            failed_count += q_failed
            if q_tb:
                time_boxed = True
                break
    except KeyboardInterrupt:
        time_boxed = True
    finally:
        prev_sigterm = None
        with suppress(ValueError, OSError):
            prev_sigterm = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            effective_tb, any_failures = _finalize_scoring_outputs(
                target,
                all_queries=all_queries,
                opts=opts,
                run_stats={
                    "score_started": score_started,
                    "failed_count": failed_count,
                    "time_boxed": time_boxed,
                },
            )
        finally:
            if prev_sigterm is not None:
                with suppress(ValueError, OSError):
                    signal.signal(signal.SIGTERM, prev_sigterm)

    if effective_tb:
        return 3
    return 0 if not any_failures else 1


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for competitor QA/judge scoring."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite-config", type=Path, default=DEFAULT_SUITE_CONFIG)
    parser.add_argument("--target", default=None)
    parser.add_argument("--system", default=None)
    parser.add_argument("--config-group", default=None)
    parser.add_argument("--frozen-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cache-dir", type=Path, default=None)
    parser.add_argument("--memory-config", type=Path, default=None)
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument("--deadline-epoch", type=float, default=None)
    parser.add_argument("--time-limit-seconds", type=float, default=None)
    args = parser.parse_args(argv)

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    target = _resolve_target(args)
    bench_root = Path(os.getenv("DAILY_BENCH_ROOT", "/Volumes/data1/agent-memory-daily-bench"))
    cache_dir = (
        args.cache_dir or Path(os.getenv("MINI8_CACHE_DIR", str(bench_root / "cache")))
    ).resolve()

    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / ".scoring.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return score_competitor(
            target,
            out_dir=args.out,
            frozen_dir=args.frozen_dir,
            cache_dir=cache_dir,
            memory_config=args.memory_config,
            retry_failed=args.retry_failed,
            deadline_epoch=args.deadline_epoch,
            time_limit_seconds=args.time_limit_seconds,
        )


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = [
    "CompetitorScoreOptions",
    "commit_json",
    "main",
    "read_json",
    "score_competitor",
    "slug",
]
