"""端到端 benchmark 评测入口（骨架）——write→recall→(LLM judge) 答案级评测。

    python3 evaluation/scripts/run_e2e_eval.py --dataset longmemeval --data PATH \
      --config evaluation/configs/longmemeval_0804.yml --oracle-sessions --infer

与 IR 评测共用 harness/runner，额外挂 ``qa_accuracy``。要真正出 QA 分，需：
  1) 补全数据集适配器（如 :class:`evaluation.benchmark.locomo_adapter.LoCoMoDataset`）；
  2) 注入 LLM judge（``qa_accuracy(judge=...)``）。

未注入 judge 时仍会跑 IR/性能指标，QA 行标记 skipped——即可先观察检索召回是否覆盖
证据，再决定接 judge。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
from importlib import import_module
from jiuwen_memory_entry.core.config_loader import load_layer as load_config_layer
from typing import Callable, Mapping

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _p in (os.path.join(_ROOT, "src"), _ROOT):
    if _p not in sys.path:
        sys.path.append(_p)

to_markdown = import_module("evaluation.core.report").to_markdown
to_json = import_module("evaluation.core.report").to_json
Config = import_module("jiuwen_memory.config.config").Config
Runner = import_module("evaluation.core.runner").Runner
ir_metrics = import_module("evaluation.metrics.ir_metrics").ir_metrics
_llm_judge_module = import_module("evaluation.metrics.llm_judge")
LLMJudge = _llm_judge_module.LLMJudge
GENERIC_PROMPT_PROFILE = _llm_judge_module.GENERIC_PROMPT_PROFILE
LONGMEMEVAL_PROMPT_PROFILE = _llm_judge_module.LONGMEMEVAL_PROMPT_PROFILE
LLMAdapter = import_module("evaluation.model_access.llm_adapter").LLMAdapter
bool_from_config = import_module(
    "evaluation.model_access.llm_adapter"
).bool_from_config
ContentPolicyRejected = import_module(
    "evaluation.model_access.common_call"
).ContentPolicyRejected
LLMStage = import_module("evaluation.model_access.llm_stage").LLMStage
resolve_stage_policy = import_module(
    "evaluation.model_access.llm_stage"
).resolve_stage_policy
_longmemeval_prompts = import_module("evaluation.metrics.mem0_longmemeval_prompt")
perf_metrics = import_module("evaluation.metrics.perf_metrics").perf_metrics
qa_accuracy = import_module("evaluation.metrics.qa_metrics").qa_accuracy
ArtifactStore = import_module("evaluation.storage.artifact_store").ArtifactStore
RunStore = import_module("evaluation.storage.run_store").RunStore
SamplePipeline = import_module(
    "evaluation.control.sample_pipeline"
).SamplePipeline
memory_store_reuse_request = import_module(
    "evaluation.control.memory_store_reuse"
).memory_store_reuse_request
logger = logging.getLogger(__name__)


def _parse_samples(raw: str | None) -> list[int] | None:
    if raw is None:
        return None
    try:
        return [int(value.strip()) for value in raw.split(",") if value.strip()]
    except ValueError as exc:
        raise ValueError("--samples must contain comma-separated integer indices") from exc


def _reuse_arguments(args) -> tuple[str | None, str | None]:
    request = memory_store_reuse_request(
        args.memory_store_reuse_result, args.memory_store_reuse_run_id
    )
    if request is None:
        return (None, None)
    return (str(request.result_root), request.source_run_id)

def _parse_cutoffs(raw: str) -> list[int]:
    try:
        cutoffs = [int(value.strip()) for value in raw.split(",") if value.strip()]
    except ValueError as exc:
        raise ValueError("--answer-cutoffs must contain comma-separated integers") from exc
    if not cutoffs:
        raise ValueError("--answer-cutoffs must not be empty")
    return cutoffs


def _prompt_pair_chat(adapter: LLMAdapter) -> Callable[[str, str], str]:
    """Bind LLMJudge's two-prompt contract to LLMAdapter's message-list contract."""

    def chat(system_prompt: str, user_prompt: str) -> str:
        messages: list[object] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})
        return adapter.chat(messages)

    return chat


def _build_judge(args, get_config):
    token_limit_enabled = bool_from_config(
        get_config("llm_token_limit_enabled", False),
        name="llm_token_limit_enabled",
    )
    thinking_raw = os.environ.get("ANSWER_JUDGE_THINKING_ENABLED")
    if thinking_raw is None:
        raise ValueError("missing required configuration: ANSWER_JUDGE_THINKING_ENABLED")
    thinking_enabled = bool_from_config(
        thinking_raw,
        name="ANSWER_JUDGE_THINKING_ENABLED",
    )
    reasoning_effort = os.environ.get("ANSWER_JUDGE_REASONING_EFFORT")
    if reasoning_effort is None:
        reasoning_effort = "high"
    else:
        reasoning_effort = reasoning_effort.strip() or None
    if not thinking_enabled and reasoning_effort is not None:
        raise ValueError(
            "ANSWER_JUDGE_REASONING_EFFORT must be empty when "
            "ANSWER_JUDGE_THINKING_ENABLED=false"
        )
    answer = LLMAdapter(
        stage=LLMStage.ANSWER,
        model=args.judge_model,
        base_url=args.judge_base_url,
        api_key=args.judge_api_key,
        policy=resolve_stage_policy(
            LLMStage.ANSWER,
            get_config,
            attempt_timeout_override=args.llm_timeout,
        ).call,
        default_temperature=args.answer_temperature,
        default_max_tokens=args.answer_max_tokens,
        token_limit_enabled=token_limit_enabled,
        reasoning_effort=reasoning_effort,
        thinking_enabled=thinking_enabled,
    )
    judge = LLMAdapter(
        stage=LLMStage.JUDGE,
        model=args.judge_model,
        base_url=args.judge_base_url,
        api_key=args.judge_api_key,
        policy=resolve_stage_policy(
            LLMStage.JUDGE,
            get_config,
            attempt_timeout_override=args.llm_timeout,
        ).call,
        default_temperature=args.judge_temperature,
        default_max_tokens=args.judge_max_tokens,
        token_limit_enabled=token_limit_enabled,
        reasoning_effort=reasoning_effort,
        thinking_enabled=thinking_enabled,
    )
    prompt_profile = (
        LONGMEMEVAL_PROMPT_PROFILE
        if args.dataset == "longmemeval"
        else GENERIC_PROMPT_PROFILE
    )
    configured_judge = LLMJudge(
        chat=_prompt_pair_chat(answer),
        judge_chat=_prompt_pair_chat(judge),
        strict=args.judge_strict,
        prompt_profile=prompt_profile,
    )
    return configured_judge, token_limit_enabled, reasoning_effort, thinking_enabled


def _load_memory_config(path: str | None) -> tuple[Config, dict]:
    if not path:
        return Config(), {}
    raw = load_config_layer(path)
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
    return Config.from_dict(payload), payload


def _load_dataset(name: str, data: str | None, args: argparse.Namespace):
    if name == "locomo":
        from evaluation.benchmark.locomo_adapter import LoCoMoDataset

        return LoCoMoDataset(data) if data else LoCoMoDataset()
    if name == "longmemeval":
        from evaluation.benchmark.longmemeval_adapter import LongMemEvalDataset

        kwargs = {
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
        from evaluation.benchmark.jsonl_dataset import JsonlDataset

        return JsonlDataset(name)
    raise ValueError(f"未知数据集：{name}（支持 'locomo' / 'longmemeval' 或 *.jsonl 路径）")


def _evaluation_protocol(
    args: argparse.Namespace,
    memory_config: dict,
    token_limit_enabled: bool | None,
    reasoning_effort: str | None,
    thinking_enabled: bool | None,
) -> dict[str, object]:
    return {
        "version": "0804",
        "context_mode": (
            "oracle_sessions" if args.oracle_sessions else "full_haystack"
        ),
        "granularity": args.granularity,
        "dialogue_turn_max_chars": args.dialogue_turn_max_chars,
        "oversized_dialogue_turn": (
            "sentence_fallback_with_bounded_prior_context"
        ),
        "extraction_fidelity_mode": False,
        "retain_source": False,
        "chunk_size": memory_config.get("globals", {}).get("chunk_size"),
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
        "answer_prompt_sha256": hashlib.sha256(
            _longmemeval_prompts.ANSWER_GENERATION_PROMPT.encode()
        ).hexdigest(),
        "judge_prompt_profile": LONGMEMEVAL_PROMPT_PROFILE,
        "judge_prompt_sha256": hashlib.sha256(
            _longmemeval_prompts.JUDGE_PROMPT.encode()
        ).hexdigest(),
        "answer_temperature": args.answer_temperature,
        "answer_max_tokens": args.answer_max_tokens,
        "judge_temperature": args.judge_temperature,
        "judge_max_tokens": args.judge_max_tokens,
        "llm_token_limit_enabled": token_limit_enabled,
        "answer_reasoning_effort": reasoning_effort,
        "judge_reasoning_effort": reasoning_effort,
        "answer_thinking_enabled": thinking_enabled,
        "judge_thinking_enabled": thinking_enabled,
        "model_access_stage_contract": "explicit_v1",
        "llm_timeout": args.llm_timeout,
        "artifact_schema": "longmemeval_lossless_evidence_v1",
    }

def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description="端到端 QA 评测")
    parser.add_argument(
        "--dataset",
        default="longmemeval",
        help="'locomo' / 'longmemeval' 或 *.jsonl 路径",
    )
    parser.add_argument("--data", default=None, help="数据集原始文件路径（如 locomo10.json）")
    parser.add_argument("--samples", default=None, help="逗号分隔的 sample 下标")
    parser.add_argument("--max-questions", type=int, default=None)
    parser.add_argument("--scope-org", default="longmemeval-0804")
    parser.add_argument(
        "--granularity",
        choices=("turn", "dialogue_turn", "session"),
        default="turn",
    )
    parser.add_argument(
        "--dialogue-turn-max-chars",
        type=int,
        default=4096,
        help="split oversized dialogue turns into bounded sentence requests",
    )
    parser.add_argument(
        "--recall-top-k",
        "--top-k",
        dest="recall_top_k",
        type=int,
        default=200,
        help="retrieve this many items before answer cutoff (LoCoMo v5: 200)",
    )
    parser.add_argument(
        "--answer-cutoff",
        type=int,
        default=50,
        help="number of retrieved items shown to the answer model",
    )
    parser.add_argument(
        "--answer-cutoffs",
        default="50,200",
        help="comma-separated LoCoMo-style answer cutoffs",
    )
    parser.add_argument("--oracle-sessions", action="store_true")
    parser.add_argument("--infer", action="store_true")
    parser.add_argument(
        "--concurrency",
        type=int,
        default=10,
        help="parallel isolated sample scopes (LoCoMo v5: 10)",
    )
    parser.add_argument("--config", default=None, help="Mem2.0 two-level YAML config")
    parser.add_argument("--json", default=None, help="write the machine-readable report")
    parser.add_argument(
        "--artifact-dir",
        default=None,
        help="write lossless pre-dedup, persisted-unit, and retrieval evidence",
    )
    parser.add_argument("--run-store", default=None, help="formal RunStore SQLite path")
    parser.add_argument("--artifact-root", default=None, help="immutable Stage artifact root")
    parser.add_argument("--run-id", default=None, help="formal run identity")
    parser.add_argument("--run-attempt-id", default=os.getenv("ATTEMPT_ID"))
    parser.add_argument("--sample-id", type=int, default=None, help="formal sample identity")
    parser.add_argument("--sample-attempt", type=int, default=1)
    parser.add_argument("--method-fingerprint", default=None)
    parser.add_argument("--deployment-id", default=None)
    parser.add_argument("--memory-store-manifest", default=None)
    parser.add_argument(
        "--memory-store-reuse-result",
        default=os.getenv("MEMORY_STORE_REUSE_RESULT"),
        help="terminal source result root for read-only memory-store reuse",
    )
    parser.add_argument(
        "--memory-store-reuse-run-id",
        default=os.getenv("MEMORY_STORE_REUSE_RUN_ID"),
        help="terminal source run id for read-only memory-store reuse",
    )
    # judge（OpenAI 兼容；缺省读环境变量）；三者齐备才启用，否则 QA 跳过。
    parser.add_argument(
        "--judge-model",
        default=os.getenv("JUDGE_MODEL") or os.getenv("MODEL_NAME"),
        help="answer/judge 模型名",
    )
    parser.add_argument(
        "--judge-base-url",
        default=os.getenv("JUDGE_BASE_URL") or os.getenv("API_BASE"),
        help="answer/judge OpenAI 兼容 base_url",
    )
    parser.add_argument(
        "--judge-api-key",
        default=os.getenv("JUDGE_API_KEY") or os.getenv("API_KEY"),
        help="answer/judge API key",
    )
    parser.add_argument("--answer-temperature", type=float, default=0.01)
    parser.add_argument("--answer-max-tokens", type=int, default=2048)
    parser.add_argument("--judge-temperature", type=float, default=0.0)
    parser.add_argument("--judge-max-tokens", type=int, default=512)
    parser.add_argument("--llm-timeout", type=float, default=120.0)
    parser.add_argument("--judge-strict", action="store_true", help="用严格判分 prompt")
    args = parser.parse_args()

    try:
        reuse_result, reuse_run_id = _reuse_arguments(args)
    except ValueError as exc:
        logger.error("%s", exc)
        return 2
    if reuse_result and args.run_store is None:
        logger.error("memory-store reuse is only supported in formal RunStore mode")
        return 2

    try:
        dataset = _load_dataset(args.dataset, args.data, args)
        config, memory_config = _load_memory_config(args.config)
        if args.infer and not args.config:
            raise ValueError("--infer requires --config with a real LLM extractor")
    except (OSError, ValueError) as exc:
        logger.error("%s", exc)
        return 2

    judge = None
    token_limit_enabled: bool | None = None
    reasoning_effort: str | None = None
    thinking_enabled: bool | None = None
    if args.judge_model and args.judge_base_url and args.judge_api_key:
        globals_config = memory_config.get("globals", {})
        get_config = globals_config.get
        try:
            judge, token_limit_enabled, reasoning_effort, thinking_enabled = _build_judge(
                args, get_config
            )
        except ValueError as exc:
            logger.error("%s", exc)
            return 2

    ir_ks = (10, 40, 50) if args.dataset == "longmemeval" else (1, 3, 5, 10)
    report_metadata = (
        _evaluation_protocol(
            args,
            memory_config,
            token_limit_enabled,
            reasoning_effort,
            thinking_enabled,
        )
        if args.dataset == "longmemeval"
        else {}
    )
    qa_records: list[dict[str, object]] = []
    pipeline_payload: Mapping[str, object] | None = None
    if args.run_store is not None:
        required = {
            "--artifact-root": args.artifact_root,
            "--artifact-dir": args.artifact_dir,
            "--json": args.json,
            "--run-id": args.run_id,
            "--run-attempt-id": args.run_attempt_id,
            "--sample-id": args.sample_id,
            "--method-fingerprint": args.method_fingerprint,
            "--deployment-id": args.deployment_id,
            "--memory-store-manifest": args.memory_store_manifest,
        }
        missing = [name for name, value in required.items() if value in (None, "")]
        if missing:
            logger.error("formal RunStore mode requires: %s", ", ".join(missing))
            return 2
        if judge is None:
            logger.error("formal RunStore mode requires answer/judge configuration")
            return 2
        try:
            pipeline = SamplePipeline(
                dataset=dataset,
                sample_id=int(args.sample_id),
                sample_attempt=args.sample_attempt,
                run_id=args.run_id,
                run_attempt_id=args.run_attempt_id,
                method_fingerprint=args.method_fingerprint,
                deployment_id=args.deployment_id,
                run_store=RunStore(args.run_store),
                artifact_store=ArtifactStore(args.artifact_root),
                judge=judge,
                owner_id=f"sample:{args.sample_id}:{args.sample_attempt}:{os.getpid()}",
                artifact_dir=args.artifact_dir,
                config=config,
                config_factory=(
                    (lambda: _load_memory_config(args.config)[0])
                    if reuse_result is not None
                    else None
                ),
                manifest_path=args.memory_store_manifest,
                report_metadata=report_metadata,
                ir_ks=ir_ks,
                memory_store_reuse_result=reuse_result,
                memory_store_reuse_run_id=reuse_run_id,
            )
            pipeline_result = pipeline.run()
            result = pipeline_result.run_result
            pipeline_payload = pipeline_result.result_payload
        except ContentPolicyRejected as exc:
            logger.error("sample blocked by upstream content policy: %s", exc)
            return 86
    else:
        runner = Runner(
            [
                ir_metrics(ks=ir_ks),
                perf_metrics(),
                qa_accuracy(judge=judge, concurrency=args.concurrency),
            ]
        )
        try:
            result = runner.run(
                dataset,
                config=config,
                concurrency=args.concurrency,
                artifact_dir=args.artifact_dir,
            )
        except ContentPolicyRejected as exc:
            logger.error("sample blocked by upstream content policy: %s", exc)
            return 86
        qa_records = [dict(item) for item in judge.records] if judge is not None else []
    logger.info(to_markdown(result))
    if args.json:
        if pipeline_payload is not None:
            payload = dict(pipeline_payload)
        else:
            payload = to_json(result)
            if report_metadata:
                payload["evaluation_protocol"] = dict(report_metadata)
            if qa_records:
                payload["qa_records"] = qa_records
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        logger.info("\n[json] %s", args.json)
    if judge is None:
        logger.info(
            "\n[note] 未配置 judge（需 --judge-model/--judge-base-url/--judge-api-key "
            "或对应环境变量），"
            "qa_accuracy 已跳过；仅出 IR/性能。"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
