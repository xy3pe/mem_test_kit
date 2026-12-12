"""End-to-end benchmark evaluation entrypoint: write -> recall -> optional LLM judge.

Shares ``Runner``/``EvalHarness`` with IR evaluation and attaches ``qa_accuracy``
when answer/judge endpoints are configured. Supports both ad-hoc local execution
and formal RunStore-backed ``SamplePipeline`` execution.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.dataset_types import Dataset, RunResult
from mem_eval.common.hashing import sha256_bytes
from mem_eval.engine.lifecycle.store_reuse_match import memory_store_reuse_request
from mem_eval.engine.workers.ir_runner import Runner, to_json, to_markdown
from mem_eval.metrics.ir_metrics import ir_metrics
from mem_eval.metrics.llm_judge import (
    GENERIC_PROMPT_PROFILE,
    LONGMEMEVAL_PROMPT_PROFILE,
    LLMJudge,
)
from mem_eval.metrics.mem0_longmemeval_prompt import ANSWER_GENERATION_PROMPT, JUDGE_PROMPT
from mem_eval.metrics.perf_metrics import perf_metrics
from mem_eval.metrics.qa_metrics import qa_accuracy
from mem_eval.model_access.common_call import ContentPolicyRejected
from mem_eval.model_access.llm_adapter import LLMAdapter, LLMAdapterConfig, bool_from_config
from mem_eval.model_access.llm_stage import LLMStage, resolve_stage_policy
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore

logger = logging.getLogger(__name__)
_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_CONTENT_POLICY_EXIT_CODE = 86


@dataclass(frozen=True)
class _JudgeSettings:
    token_limit_enabled: bool | None = None
    reasoning_effort: str | None = None
    thinking_enabled: bool | None = None


@dataclass(frozen=True)
class _FormalRunContext:
    dataset: Dataset
    config: Any
    judge: LLMJudge
    report_metadata: Mapping[str, object]
    ir_ks: tuple[int, ...]
    reuse_result: str | None
    reuse_run_id: str | None


def _parse_samples(raw: str | None) -> list[int] | None:
    if raw is None:
        return None
    parts = [value.strip() for value in raw.split(",") if value.strip()]
    try:
        return [int(value) for value in parts]
    except ValueError as exc:
        raise ValueError("--samples must contain comma-separated integer indices") from exc


def _reuse_arguments(args: Any) -> tuple[str | None, str | None]:
    request = memory_store_reuse_request(
        args.memory_store_reuse_result,
        args.memory_store_reuse_run_id,
    )
    return (
        (str(request.result_root), request.source_run_id) if request is not None else (None, None)
    )


def _parse_cutoffs(raw: str) -> list[int]:
    parts = [value.strip() for value in raw.split(",") if value.strip()]
    try:
        cutoffs = [int(value) for value in parts]
    except ValueError as exc:
        raise ValueError("--answer-cutoffs must contain comma-separated integers") from exc
    if not cutoffs:
        raise ValueError("--answer-cutoffs must not be empty")
    return cutoffs


def _prompt_pair_chat(adapter: LLMAdapter) -> Callable[[str, str], str]:
    """Bind ``LLMJudge``'s two-prompt contract to ``LLMAdapter``'s message-list contract."""

    def chat(system_prompt: str, user_prompt: str) -> str:
        messages: list[object] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})
        return adapter.chat(messages)

    return chat


def _resolve_thinking_options() -> tuple[bool, str | None]:
    thinking_raw = os.environ.get("ANSWER_JUDGE_THINKING_ENABLED")
    if thinking_raw is None:
        raise ValueError("missing required configuration: ANSWER_JUDGE_THINKING_ENABLED")
    thinking_enabled = bool_from_config(thinking_raw, name="ANSWER_JUDGE_THINKING_ENABLED")
    reasoning_raw = os.environ.get("ANSWER_JUDGE_REASONING_EFFORT")
    reasoning_effort = "high" if reasoning_raw is None else (reasoning_raw.strip() or None)
    if not thinking_enabled and reasoning_effort is not None:
        raise ValueError(
            "ANSWER_JUDGE_REASONING_EFFORT must be empty when ANSWER_JUDGE_THINKING_ENABLED=false"
        )
    return thinking_enabled, reasoning_effort


def _build_stage_adapter(
    stage: LLMStage,
    args: Any,
    get_config: Callable[..., Any],
    settings: _JudgeSettings,
) -> LLMAdapter:
    is_answer = stage == LLMStage.ANSWER
    policy = resolve_stage_policy(stage, get_config, attempt_timeout_override=args.llm_timeout).call
    return LLMAdapter(
        LLMAdapterConfig(
            stage=stage,
            model=args.judge_model,
            base_url=args.judge_base_url,
            api_key=args.judge_api_key,
            policy=policy,
            default_temperature=(args.answer_temperature if is_answer else args.judge_temperature),
            default_max_tokens=(args.answer_max_tokens if is_answer else args.judge_max_tokens),
            token_limit_enabled=bool(settings.token_limit_enabled),
            reasoning_effort=settings.reasoning_effort,
            thinking_enabled=bool(settings.thinking_enabled),
        )
    )


def _build_judge(
    args: Any,
    get_config: Callable[..., Any],
) -> tuple[LLMJudge, bool, str | None, bool]:
    token_limit_enabled = bool_from_config(
        get_config("llm_token_limit_enabled", False),
        name="llm_token_limit_enabled",
    )
    thinking_enabled, reasoning_effort = _resolve_thinking_options()
    settings = _JudgeSettings(
        token_limit_enabled=token_limit_enabled,
        reasoning_effort=reasoning_effort,
        thinking_enabled=thinking_enabled,
    )
    answer = _build_stage_adapter(LLMStage.ANSWER, args, get_config, settings)
    judge = _build_stage_adapter(LLMStage.JUDGE, args, get_config, settings)
    profile = (
        LONGMEMEVAL_PROMPT_PROFILE if args.dataset == "longmemeval" else GENERIC_PROMPT_PROFILE
    )
    configured = LLMJudge(
        chat=_prompt_pair_chat(answer),
        judge_chat=_prompt_pair_chat(judge),
        strict=args.judge_strict,
        prompt_profile=profile,
    )
    return configured, token_limit_enabled, reasoning_effort, thinking_enabled


def _expand_env_placeholders(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        value = os.environ.get(name)
        if value is not None:
            return value
        return default if default is not None else match.group(0)

    return _ENV_VAR_PATTERN.sub(_replace, text)


def _load_yaml_layer(path: str) -> Any:
    try:
        from jiuwen_memory_entry.core.config_loader import load_layer

        return load_layer(path)
    except ImportError:
        raw_text = Path(path).read_text(encoding="utf-8")
        return yaml.safe_load(_expand_env_placeholders(raw_text))


def _load_memory_config(path: str | None) -> tuple[Any, dict[str, Any]]:
    if not path:
        try:
            from jiuwen_memory.config.config import Config

            return Config(), {}
        except ImportError:
            return None, {}
    raw = _load_yaml_layer(path)
    payload = raw.get("memory_api", raw) if isinstance(raw, dict) else raw
    if not isinstance(payload, dict):
        raise ValueError("config root (or memory_api) must be a mapping")
    query_parser = payload.get("query_parser", {})
    if isinstance(query_parser, dict):
        default_parser = query_parser.get("default", {})
        if isinstance(default_parser, dict):
            params = default_parser.get("params", {})
            if isinstance(params, dict) and "rewrite_enabled" in params:
                params["rewrite_enabled"] = bool_from_config(
                    params["rewrite_enabled"], name="rewrite_enabled"
                )
    try:
        from jiuwen_memory.config.config import Config

        return Config.from_dict(payload), payload
    except ImportError:
        return payload, payload


def _load_dataset(name: str, data: str | None, args: argparse.Namespace) -> Dataset:
    if name == "locomo":
        from mem_eval.benchmark.adapters.locomo import LoCoMoDataset

        return LoCoMoDataset(data) if data else LoCoMoDataset()
    if name == "longmemeval":
        from mem_eval.benchmark.adapters.longmemeval import LongMemEvalDataset

        kwargs: dict[str, Any] = {
            "samples": _parse_samples(args.samples),
            "max_questions": args.max_questions,
            "scope_org": args.scope_org,
            "granularity": args.granularity,
            "top_k": args.recall_top_k,
            "answer_cutoff": args.answer_cutoff,
            "answer_cutoffs": _parse_cutoffs(args.answer_cutoffs),
            "infer": args.infer,
            "oracle_sessions": args.oracle_sessions,
            "dialogue_turn_max_chars": args.dialogue_turn_max_chars,
        }
        return LongMemEvalDataset(data, **kwargs) if data else LongMemEvalDataset(**kwargs)
    if name.endswith(".jsonl"):
        from mem_eval.benchmark.sources.jsonl_dataset import JsonlDataset

        return JsonlDataset(name)
    raise ValueError(f"unknown dataset: {name} (expected 'locomo', 'longmemeval', or *.jsonl path)")


def _evaluation_protocol(
    args: argparse.Namespace,
    memory_config: Mapping[str, Any],
    settings: _JudgeSettings,
) -> dict[str, object]:
    globals_cfg = memory_config.get("globals", {})
    chunk_size = globals_cfg.get("chunk_size") if isinstance(globals_cfg, Mapping) else None
    return {
        "version": "0804",
        "context_mode": ("oracle_sessions" if args.oracle_sessions else "full_haystack"),
        "granularity": args.granularity,
        "dialogue_turn_max_chars": args.dialogue_turn_max_chars,
        "oversized_dialogue_turn": "sentence_fallback",
        "extraction_fidelity_mode": False,
        "chunk_size": chunk_size,
        "recall_top_k": args.recall_top_k,
        "answer_cutoff": args.answer_cutoff,
        "answer_cutoffs": _parse_cutoffs(args.answer_cutoffs),
        "infer": args.infer,
        "concurrency": args.concurrency,
        "raw_fallback": False,
        "raw_always": False,
        "date_prefix": False,
        "disable_thinking_injection": False,
        "answer_prompt_profile": LONGMEMEVAL_PROMPT_PROFILE,
        "answer_prompt_sha256": sha256_bytes(ANSWER_GENERATION_PROMPT.encode("utf-8")),
        "judge_prompt_profile": LONGMEMEVAL_PROMPT_PROFILE,
        "judge_prompt_sha256": sha256_bytes(JUDGE_PROMPT.encode("utf-8")),
        "answer_temperature": args.answer_temperature,
        "answer_max_tokens": args.answer_max_tokens,
        "judge_temperature": args.judge_temperature,
        "judge_max_tokens": args.judge_max_tokens,
        "llm_token_limit_enabled": settings.token_limit_enabled,
        "answer_reasoning_effort": settings.reasoning_effort,
        "judge_reasoning_effort": settings.reasoning_effort,
        "answer_thinking_enabled": settings.thinking_enabled,
        "judge_thinking_enabled": settings.thinking_enabled,
        "model_access_stage_contract": "explicit_v1",
        "llm_timeout": args.llm_timeout,
        "artifact_schema": "longmemeval_lossless_evidence_v1",
    }


def _resolve_sample_pipeline_cls() -> Any:
    try:
        from mem_eval.engine.workers.sample_pipeline import SamplePipeline

        return SamplePipeline
    except ImportError:
        from mem_eval.engine.sample_pipeline import SamplePipeline  # type: ignore[no-redef]

        return SamplePipeline


_FORMAL_REQUIRED_FLAGS: tuple[tuple[str, str], ...] = (
    ("--artifact-root", "artifact_root"),
    ("--artifact-dir", "artifact_dir"),
    ("--json", "json"),
    ("--run-id", "run_id"),
    ("--run-attempt-id", "run_attempt_id"),
    ("--sample-id", "sample_id"),
    ("--method-fingerprint", "method_fingerprint"),
    ("--deployment-id", "deployment_id"),
    ("--memory-store-manifest", "memory_store_manifest"),
)


def _validate_formal_args(args: argparse.Namespace, judge: LLMJudge | None) -> str | None:
    missing = [flag for flag, attr in _FORMAL_REQUIRED_FLAGS if getattr(args, attr) in (None, "")]
    if missing:
        return f"formal RunStore mode requires: {', '.join(missing)}"
    return "formal RunStore mode requires answer/judge configuration" if judge is None else None


def _run_formal_pipeline(
    args: argparse.Namespace,
    context: _FormalRunContext,
) -> tuple[RunResult, Mapping[str, object]]:
    pipeline_cls = _resolve_sample_pipeline_cls()
    config_factory = (
        (lambda: _load_memory_config(args.config)[0]) if context.reuse_result is not None else None
    )
    pipeline = pipeline_cls(
        dataset=context.dataset,
        sample_id=int(args.sample_id),
        sample_attempt=args.sample_attempt,
        run_id=args.run_id,
        run_attempt_id=args.run_attempt_id,
        method_fingerprint=args.method_fingerprint,
        deployment_id=args.deployment_id,
        run_store=RunStore(args.run_store),
        artifact_store=ArtifactStore(args.artifact_root),
        judge=context.judge,
        owner_id=f"sample:{args.sample_id}:{args.sample_attempt}:{os.getpid()}",
        artifact_dir=args.artifact_dir,
        config=context.config,
        config_factory=config_factory,
        manifest_path=args.memory_store_manifest,
        report_metadata=context.report_metadata,
        ir_ks=context.ir_ks,
        memory_store_reuse_result=context.reuse_result,
        memory_store_reuse_run_id=context.reuse_run_id,
    )
    pipeline_result = pipeline.run()
    return pipeline_result.run_result, pipeline_result.result_payload


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for end-to-end QA evaluation."""
    parser = argparse.ArgumentParser(description="End-to-end QA evaluation")
    add = parser.add_argument
    add("--dataset", default="longmemeval", help="'locomo', 'longmemeval', or *.jsonl path")
    add("--data", default=None, help="raw dataset file path")
    add("--samples", default=None, help="comma-separated sample indices")
    add("--max-questions", type=int, default=None)
    add("--scope-org", default="longmemeval-0804")
    add("--granularity", choices=("turn", "dialogue_turn", "session"), default="turn")
    add("--dialogue-turn-max-chars", type=int, default=4096)
    add("--recall-top-k", "--top-k", dest="recall_top_k", type=int, default=200)
    add("--answer-cutoff", type=int, default=50)
    add("--answer-cutoffs", default="50,200")
    add("--oracle-sessions", action="store_true")
    add("--infer", action="store_true")
    add("--concurrency", type=int, default=10)
    add("--config", default=None, help="Mem2.0 two-level YAML config")
    add("--json", default=None, help="write the machine-readable report")
    add("--artifact-dir", default=None, help="write pre-dedup, persisted-unit, retrieval evidence")
    add("--run-store", default=None, help="formal RunStore SQLite path")
    add("--artifact-root", default=None, help="immutable Stage artifact root")
    add("--run-id", default=None, help="formal run identity")
    add("--run-attempt-id", default=os.getenv("ATTEMPT_ID"))
    add("--sample-id", type=int, default=None, help="formal sample identity")
    add("--sample-attempt", type=int, default=1)
    add("--method-fingerprint", default=None)
    add("--deployment-id", default=None)
    add("--memory-store-manifest", default=None)
    add("--memory-store-reuse-result", default=os.getenv("MEMORY_STORE_REUSE_RESULT"))
    add("--memory-store-reuse-run-id", default=os.getenv("MEMORY_STORE_REUSE_RUN_ID"))
    add("--judge-model", default=os.getenv("JUDGE_MODEL") or os.getenv("MODEL_NAME"))
    add("--judge-base-url", default=os.getenv("JUDGE_BASE_URL") or os.getenv("API_BASE"))
    add("--judge-api-key", default=os.getenv("JUDGE_API_KEY") or os.getenv("API_KEY"))
    add("--answer-temperature", type=float, default=0.01)
    add("--answer-max-tokens", type=int, default=2048)
    add("--judge-temperature", type=float, default=0.0)
    add("--judge-max-tokens", type=int, default=512)
    add("--llm-timeout", type=float, default=120.0)
    add("--judge-strict", action="store_true", help="use strict grading prompt")
    return parser


def _configure_optional_judge(
    args: argparse.Namespace,
    memory_config: Mapping[str, Any],
) -> tuple[LLMJudge | None, _JudgeSettings]:
    if not (args.judge_model and args.judge_base_url and args.judge_api_key):
        return None, _JudgeSettings()
    globals_cfg = memory_config.get("globals", {})
    get_config = globals_cfg.get if isinstance(globals_cfg, Mapping) else {}.get
    judge, token_limit, reasoning_effort, thinking_enabled = _build_judge(args, get_config)
    return judge, _JudgeSettings(token_limit, reasoning_effort, thinking_enabled)


def _execute_evaluation(
    args: argparse.Namespace,
    dataset: Dataset,
    config: Any,
    judge: LLMJudge | None,
    extras: tuple[Mapping[str, object], tuple[int, ...], str | None, str | None],
) -> tuple[RunResult, Mapping[str, object] | None, list[dict[str, object]]]:
    report_metadata, ir_ks, reuse_result, reuse_run_id = extras
    if args.run_store is not None:
        error = _validate_formal_args(args, judge)
        if error or judge is None:
            raise ValueError(error or "formal RunStore mode requires answer/judge configuration")
        context = _FormalRunContext(
            dataset, config, judge, report_metadata, ir_ks, reuse_result, reuse_run_id
        )
        result, pipeline_payload = _run_formal_pipeline(args, context)
        return result, pipeline_payload, []
    metrics: list[Callable[..., Any]] = [ir_metrics(ks=ir_ks)]
    if args.concurrency == 1:
        metrics.append(perf_metrics())
    else:
        logger.info(
            "[note] concurrency=%s: perf_metrics skipped because wall-clock latencies "
            "measured under shared-SUT contention are not comparable; rerun with "
            "--concurrency 1 for latency metrics.",
            args.concurrency,
        )
    metrics.append(qa_accuracy(judge=judge, concurrency=args.concurrency))
    runner = Runner(metrics)
    result = runner.run(
        dataset, config=config, concurrency=args.concurrency, artifact_dir=args.artifact_dir
    )
    qa_records = [dict(item) for item in judge.records] if judge is not None else []
    return result, None, qa_records


def main(argv: Sequence[str] | None = None) -> int:
    """Run end-to-end QA evaluation from CLI arguments."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = build_parser().parse_args(argv)
    try:
        reuse_result, reuse_run_id = _reuse_arguments(args)
        if reuse_result and args.run_store is None:
            raise ValueError("memory-store reuse is only supported in formal RunStore mode")
        dataset = _load_dataset(args.dataset, args.data, args)
        config, memory_config = _load_memory_config(args.config)
        if args.infer and not args.config:
            raise ValueError("--infer requires --config with a real LLM extractor")
        judge, judge_settings = _configure_optional_judge(args, memory_config)
    except (OSError, ValueError) as exc:
        logger.error("%s", exc)
        return 2

    ir_ks = (10, 40, 50) if args.dataset == "longmemeval" else (1, 3, 5, 10)
    report_metadata = (
        _evaluation_protocol(args, memory_config, judge_settings)
        if args.dataset == "longmemeval"
        else {}
    )
    try:
        result, pipeline_payload, qa_records = _execute_evaluation(
            args, dataset, config, judge, (report_metadata, ir_ks, reuse_result, reuse_run_id)
        )
    except ValueError as exc:
        logger.error("%s", exc)
        return 2
    except ContentPolicyRejected as exc:
        logger.error("sample blocked by upstream content policy: %s", exc)
        return _CONTENT_POLICY_EXIT_CODE

    logger.info("%s", to_markdown(result))
    if args.json:
        payload: dict[str, Any] = (
            dict(pipeline_payload) if pipeline_payload is not None else to_json(result)
        )
        if pipeline_payload is None and report_metadata:
            payload["evaluation_protocol"] = dict(report_metadata)
        if pipeline_payload is None and qa_records:
            payload["qa_records"] = qa_records
        atomic_write_json(args.json, payload)
        logger.info("\n[json] %s", args.json)
    if judge is None:
        logger.info(
            "\n[note] judge not configured (--judge-model/--judge-base-url/--judge-api-key "
            "or env vars); qa_accuracy skipped, emitting IR/perf only."
        )
    return 0


__all__ = ["LLMAdapter", "LLMAdapterConfig", "LLMJudge", "build_parser", "main"]


if __name__ == "__main__":
    sys.exit(main())
