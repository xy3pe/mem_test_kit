"""Method manifest, SUT semantic overlay, and method fingerprint builders."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import yaml

from mem_eval.common.contracts.method_manifest import (
    materialize_method_manifest,
    materialize_method_sources,
    method_fingerprint,
)
from mem_eval.common.contracts.native_suts import native_semantics
from mem_eval.common.contracts.specs import (
    ChatModelSpec,
    DatasetSpec,
    EmbeddingModelSpec,
    MemorySpec,
    MethodManifest,
    PromptSpec,
    ProtocolSpec,
    TokenLimit,
    canonical_sha256,
)
from mem_eval.common.contracts.sut import SUTSpec
from mem_eval.engine.identity.fingerprints import (
    IdentityError,
    bool_env,
    bool_with_default,
    method_config_sha256,
    optional_text_env,
    read_method_sources,
    required_env,
    required_int,
    resolve_method_config_rel,
    resolve_method_sources_rel,
    validate_sha256_digest,
)
from mem_eval.engine.sut_config import load_evaluator_config, load_sut_config

_EXTRACT_PROMPT_SOURCE = "jiuwen_memory/construction/extractor_impl/llm_extractor.py"
_QUERY_REWRITE_PROMPT_SOURCE = "jiuwen_memory/retrieval/query_parser_impl/simple_query_parser.py"

_V2_PROTOCOL_PROMPT_SOURCES: tuple[str, ...] = (
    "mem_eval/model_access/task_protocols.py",
    "mem_eval/model_access/task_protocol_runner.py",
    "mem_eval/model_access/dataset_protocols/longmemeval.py",
    "mem_eval/model_access/dataset_protocols/locomo_refined.py",
    "mem_eval/model_access/dataset_protocols/personamem.py",
    "mem_eval/model_access/dataset_protocols/beam.py",
    "mem_eval/model_access/dataset_protocols/qa_prompt_profiles.py",
    "mem_eval/model_access/dataset_protocols/registry.py",
    "mem_eval/common/contracts/qa_prompt_profiles.py",
    "mem_eval/metrics/mem0_longmemeval_prompt.py",
)

_LEGACY_PROTOCOL_PROMPT_SOURCES: tuple[str, ...] = (
    "evaluation/model_access/task_protocols.py",
    "evaluation/model_access/task_protocol_runner.py",
    "evaluation/model_access/dataset_protocols/longmemeval.py",
    "evaluation/model_access/dataset_protocols/locomo_refined.py",
    "evaluation/model_access/dataset_protocols/personamem.py",
    "evaluation/model_access/dataset_protocols/beam.py",
    "evaluation/model_access/dataset_protocols/qa_prompt_profiles.py",
    "evaluation/model_access/dataset_protocols/registry.py",
    "evaluation/contracts/qa_prompt_profiles.py",
    "evaluation/metrics/mem0_longmemeval_prompt.py",
)

_EVALUATION_PROTOCOL_PROFILES: list[str] = [
    "longmemeval-cleaned-2025-09",
    "locomo-refined-v1.0.0",
    "personamem-v2-official-mcq",
    "beam-b2da22e-official-rubric",
]

_STAGE_REQUEST_PROFILES: dict[str, str] = {
    "extract": "extract-v1",
    "answer": "answer-v1",
    "judge": "judge-v1",
    "query_rewrite": "query-rewrite-v1",
}

_NATIVE_SUT_EXCLUDED_PROTOCOL_FIELDS: tuple[str, ...] = (
    "chunk_size",
    "metric",
    "rrf",
    "dialogue_turn_max_chars",
    "oversized_dialogue_turn",
)


def _source_digest(sources: Mapping[str, str], path: str) -> str:
    try:
        return sources[path].removeprefix("sha256:")
    except KeyError as exc:
        raise IdentityError(f"required prompt source is not allowlisted: {path}") from exc


def _resolve_protocol_prompt_sources(sources: Mapping[str, str]) -> tuple[str, ...]:
    if any(path.startswith("mem_eval/") for path in sources):
        return _V2_PROTOCOL_PROMPT_SOURCES
    return _LEGACY_PROTOCOL_PROMPT_SOURCES


def _build_prompts(sources: Mapping[str, str]) -> dict[str, PromptSpec]:
    protocol_sources = _resolve_protocol_prompt_sources(sources)
    protocol_prompt_digest = canonical_sha256(
        {path: _source_digest(sources, path) for path in protocol_sources}
    )
    return {
        "extract": PromptSpec(
            prompt_id="jiuwen-extract",
            version="mem2.0",
            template_sha256=_source_digest(sources, _EXTRACT_PROMPT_SOURCE),
        ),
        "answer": PromptSpec(
            prompt_id="dataset-native-answer",
            version="phase37-v1",
            template_sha256=protocol_prompt_digest,
        ),
        "judge": PromptSpec(
            prompt_id="dataset-native-judge",
            version="phase37-v1",
            template_sha256=protocol_prompt_digest,
        ),
        "query_rewrite": PromptSpec(
            prompt_id="jiuwen-query-rewrite",
            version="f08",
            template_sha256=_source_digest(sources, _QUERY_REWRITE_PROMPT_SOURCE),
        ),
    }


def _build_chat_models(env: Mapping[str, str]) -> dict[str, ChatModelSpec]:
    token_limit_enabled = bool_env(env, "CHAT_TOKEN_LIMIT_ENABLED")
    extract_thinking_enabled = bool_with_default(env, "EXTRACT_THINKING_ENABLED", True)
    extract_reasoning_effort = optional_text_env(env, "EXTRACT_REASONING_EFFORT")
    if not extract_thinking_enabled and extract_reasoning_effort is not None:
        raise IdentityError(
            "EXTRACT_REASONING_EFFORT must be empty when EXTRACT_THINKING_ENABLED=false"
        )
    answer_judge_thinking_enabled = bool_env(env, "ANSWER_JUDGE_THINKING_ENABLED")
    answer_judge_reasoning_effort = optional_text_env(env, "ANSWER_JUDGE_REASONING_EFFORT")
    if not answer_judge_thinking_enabled and answer_judge_reasoning_effort is not None:
        raise IdentityError(
            "ANSWER_JUDGE_REASONING_EFFORT must be empty when ANSWER_JUDGE_THINKING_ENABLED=false"
        )

    chat_model = required_env(env, "CHAT_MODEL")
    answer_judge_model = required_env(env, "ANSWER_JUDGE_MODEL")
    answer_limit = (
        TokenLimit(True, required_int(env, "ANSWER_MAX_TOKENS"))
        if token_limit_enabled
        else TokenLimit(False)
    )
    judge_limit = (
        TokenLimit(True, required_int(env, "JUDGE_MAX_TOKENS"))
        if token_limit_enabled
        else TokenLimit(False)
    )
    extract_params: dict[str, Any] = {"request_profile": "nightly-chat-v1"}
    if not extract_thinking_enabled:
        extract_params["thinking"] = "disabled"
    qa_params: dict[str, Any] = {
        "request_profile": "nightly-chat-v1",
        "thinking": "provider-default" if answer_judge_thinking_enabled else "disabled",
    }
    return {
        "extract": ChatModelSpec(
            model=chat_model,
            reasoning_effort=extract_reasoning_effort,
            max_tokens=TokenLimit(False),
            parameters=dict(extract_params),
        ),
        "answer": ChatModelSpec(
            model=answer_judge_model,
            reasoning_effort=answer_judge_reasoning_effort,
            temperature=0.0,
            max_tokens=answer_limit,
            parameters=dict(qa_params),
        ),
        "judge": ChatModelSpec(
            model=answer_judge_model,
            reasoning_effort=answer_judge_reasoning_effort,
            temperature=0.0,
            max_tokens=judge_limit,
            parameters=dict(qa_params),
        ),
        "query_rewrite": ChatModelSpec(
            model=chat_model,
            reasoning_effort=extract_reasoning_effort,
            temperature=0.0,
            max_tokens=TokenLimit(False),
            parameters=dict(extract_params),
        ),
    }


def _apply_memory_and_sut_overrides(
    manifest: MethodManifest,
    method_config_path: Path,
    env: Mapping[str, str],
) -> MethodManifest:
    memory_config = yaml.safe_load(method_config_path.read_text(encoding="utf-8"))
    memory_config = memory_config.get("memory_api", memory_config)
    retrieval = memory_config.get("retriever", {}).get("default", {}).get("params", {})
    parameters: dict[str, Any] = {
        **manifest.protocol.parameters,
        "rerank": memory_config["globals"].get("rerank_enabled", False),
        "recall_top_k": retrieval.get("recall_max", 200),
    }
    evaluator_path = env.get("CANONICAL_EVALUATOR_CONFIG", "").strip()
    if evaluator_path:
        cutoffs = list(load_evaluator_config(evaluator_path).top_ns)
        parameters.update(reported_cutoffs=cutoffs, answer_cutoffs=cutoffs)
    updated = replace(manifest, protocol=replace(manifest.protocol, parameters=parameters))

    sut_path = env.get("CANONICAL_SUT_CONFIG", "").strip()
    if not sut_path:
        return updated
    sut = load_sut_config(sut_path)
    if sut.spec.kind == "jiuwen":
        return updated

    sut_parameters: dict[str, Any] = {
        **updated.protocol.parameters,
        "memory_sut": asdict(sut.spec),
        "evaluator_config_sha256": method_config_sha256(method_config_path),
        "recall_top_k": 100,
        "reported_cutoffs": [100],
        "answer_cutoffs": [100],
        "retrieval_input": "question_only",
    }
    for field_name in _NATIVE_SUT_EXCLUDED_PROTOCOL_FIELDS:
        sut_parameters.pop(field_name, None)
    return replace(
        updated,
        protocol=replace(updated.protocol, parameters=sut_parameters),
        memory=MemorySpec(sut.spec.kind, sut.spec.commit, sut.spec.semantic_config_sha256),
    )


def build_method_manifest(
    deployment_root: str | Path,
    env: Mapping[str, str],
    dataset_sha256: str,
    sample_selection_sha256: str,
) -> MethodManifest:
    """Build and materialize a full ``MethodManifest`` from a deployment root and env."""
    validate_sha256_digest(sample_selection_sha256, "sample selection sha256")
    root = Path(deployment_root)
    sources_rel = resolve_method_sources_rel(root)
    method_config_rel = resolve_method_config_rel(root)
    method_config_path = root / method_config_rel

    sources = materialize_method_sources(root, read_method_sources(root / sources_rel))
    code_sources = tuple(path for path in sources if path != method_config_rel)
    query_rewrite_enabled = bool_env(env, "QUERY_REWRITE_ENABLED")

    manifest = MethodManifest(
        schema_version=1,
        method_id="longmemeval-s-cleaned-formal-v1",
        method_version="1",
        dataset=DatasetSpec("longmemeval_s_cleaned", "cleaned", dataset_sha256),
        protocol=ProtocolSpec(
            protocol_id="full-stack",
            version="0804",
            parameters={
                "all_haystack_sessions_ingested": True,
                "answer_context_order": "rrf-retrieval-order-after-cutoff",
                "answer_cutoffs": [50, 10, 20],
                "chunk_size": 1024,
                "context_mode": "full_haystack",
                "dialogue_turn_max_chars": 4096,
                "granularity": "dialogue_turn",
                "metric": "IP",
                "oracle_sessions": False,
                "oversized_dialogue_turn": "sentence-fallback-with-bounded-prior-context",
                "post_retrieval_time_sort": False,
                "query_rewrite_enabled": query_rewrite_enabled,
                "recall_top_k": 200,
                "rerank": False,
                "reported_cutoffs": [10, 20, 50],
                "rrf": "vector2-keyword1-k20",
                "sample_selection_sha256": sample_selection_sha256,
                "evaluation_protocol_profiles": list(_EVALUATION_PROTOCOL_PROFILES),
            },
        ),
        memory=MemorySpec(
            "jiuwen-memory",
            "mem2.0",
            method_config_sha256(method_config_path),
            (),
        ),
        prompts=_build_prompts(sources),
        chat_models=_build_chat_models(env),
        stage_request_profiles=dict(_STAGE_REQUEST_PROFILES),
        embedding_model=EmbeddingModelSpec(
            model=required_env(env, "EMBED_MODEL"),
            dimensions=required_int(env, "EMBED_DIMENSION"),
            normalize=False,
            batch_size=1,
            parameters={"input_type": "text", "encoding": "float"},
        ),
        request_contract_version="nightly-chat-v1",
        code_allowlist={path: sources[path] for path in code_sources},
    )
    manifest = _apply_memory_and_sut_overrides(manifest, method_config_path, env)
    return materialize_method_manifest(manifest, root)


def method_manifest_from_payload(raw: Mapping[str, Any]) -> MethodManifest:
    """Deserialize a ``MethodManifest`` from a JSON identity mapping."""
    try:
        protocols = raw["protocol"]
        memory = raw["memory"]
        dataset = raw["dataset"]
        return MethodManifest(
            schema_version=int(raw["schema_version"]),
            method_id=raw["method_id"],
            method_version=raw["method_version"],
            dataset=DatasetSpec(**dataset),
            protocol=ProtocolSpec(
                protocol_id=protocols["protocol_id"],
                version=protocols["version"],
                parameters=protocols["parameters"],
            ),
            memory=MemorySpec(
                memory_id=memory["memory_id"],
                version=memory["version"],
                config_sha256=memory["config_sha256"],
                feature_set=tuple(memory["feature_set"]),
            ),
            prompts={stage: PromptSpec(**value) for stage, value in raw["prompts"].items()},
            chat_models={
                stage: ChatModelSpec(
                    model=value["model"],
                    reasoning_effort=value["reasoning_effort"],
                    temperature=value["temperature"],
                    top_p=value["top_p"],
                    max_tokens=TokenLimit(**value["max_tokens"]),
                    parameters=value["parameters"],
                )
                for stage, value in raw["chat_models"].items()
            },
            stage_request_profiles=raw["stage_request_profiles"],
            embedding_model=EmbeddingModelSpec(
                model=raw["embedding_model"]["model"],
                dimensions=raw["embedding_model"]["dimensions"],
                normalize=raw["embedding_model"]["normalize"],
                batch_size=raw["embedding_model"]["batch_size"],
                parameters=raw["embedding_model"]["parameters"],
            ),
            request_contract_version=raw["request_contract_version"],
            code_allowlist=raw["code_allowlist"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise IdentityError(f"invalid method manifest in identity: {exc}") from exc


def verify_method_manifest_payload(
    manifest: MethodManifest,
    deployment_root: Path,
    expected_fingerprint: Any,
) -> None:
    """Verify frozen method sources, SUT semantics, method config, and fingerprint."""
    materialized = materialize_method_manifest(manifest, deployment_root)
    if dict(materialized.code_allowlist) != dict(manifest.code_allowlist):
        raise IdentityError("deployment method sources do not match the frozen manifest")
    method_config_path = deployment_root / resolve_method_config_rel(deployment_root)
    native_spec = manifest.protocol.parameters.get("memory_sut")
    if native_spec:
        spec = SUTSpec(**native_spec)
        expected_semantic = canonical_sha256(native_semantics(spec.kind))
        expected_memory = MemorySpec(spec.kind, spec.commit, spec.semantic_config_sha256)
        evaluator_digest = manifest.protocol.parameters.get("evaluator_config_sha256")
        if (
            expected_semantic != spec.semantic_config_sha256
            or manifest.memory != expected_memory
            or evaluator_digest != method_config_sha256(method_config_path)
        ):
            raise IdentityError("native SUT semantics do not match the frozen manifest")
    elif method_config_sha256(method_config_path) != manifest.memory.config_sha256:
        raise IdentityError("deployment method config does not match the frozen manifest")
    if method_fingerprint(materialized) != expected_fingerprint:
        raise IdentityError("deployment method fingerprint mismatch")


__all__ = [
    "build_method_manifest",
    "method_manifest_from_payload",
    "verify_method_manifest_payload",
]
