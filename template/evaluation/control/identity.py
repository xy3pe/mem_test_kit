"""Build and verify the Phase 1 method, deployment, policy, and state identity."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import yaml

from ..contracts.method_manifest import (
    materialize_method_manifest,
    materialize_method_sources,
    method_fingerprint,
)
from ..contracts.runtime_identity import (
    ReleaseIdentity,
    ReleaseIdentityError,
    resolve_release_identity,
    runtime_deployment_id,
    runtime_policy_revision,
)
from ..contracts.specs import (
    ChatModelSpec,
    ContractError,
    DatasetSpec,
    DeploymentContract,
    EmbeddingModelSpec,
    MemorySpec,
    MethodManifest,
    PromptSpec,
    ProtocolSpec,
    ProviderPolicy,
    RuntimeStateSnapshot,
    TokenLimit,
    canonical_json_bytes,
    canonical_sha256,
)


IDENTITY_SCHEMA_VERSION = 1
DEPLOYMENT_CONTRACT_PATH = "template/evaluation/configs/deployment_contract.json"
METHOD_SOURCES_PATH = "template/evaluation/configs/method_sources.txt"
DEPLOYMENT_METHOD_SOURCES_PATH = "evaluation/configs/method_sources.txt"
METHOD_CONFIG_PATH = "evaluation/configs/longmemeval_0804.yml"
DISTRIBUTION_ROOTS = (
    "evaluation",
    "gateway",
    "runtime_tools_nightly_lme500",
    "bootstrap/bootstrap",
)
MUTABLE_OVERLAY_FILES = {"evaluation/benchmark/data", "runtime_tools_nightly_lme500/run.env"}
KEY_POOL_HMAC_LABEL = b"mem2-lme-runtime-policy-v1"
_RUNTIME_GLOBAL_PREFIXES = (
    "construction_llm_",
    "qa_llm_",
    "embedding_",
    "empty_output_",
)
_RUNTIME_GLOBAL_NAMES = {
    "embedder_api_key",
    "embedder_base_url",
    "embedder_max_batch",
    "embedder_ssl_verify",
    "llm_api_key",
    "llm_base_url",
}


class IdentityError(ContractError):
    """The run identity cannot be built or verified."""


@dataclass(frozen=True)
class ResumeDecision:
    action: str
    reason: str
    run_id: str = ""
    attempt_id: int = 1


def _read_json(path: str | Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IdentityError(f"cannot read JSON from {path}: {exc}") from exc


def _write_json_atomic(path: str | Path, payload: Mapping[str, Any]) -> None:
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.name}.{os.getpid()}.tmp")
    data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, output)
        os.chmod(output, 0o644)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def read_method_sources(path: str | Path) -> tuple[str, ...]:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise IdentityError(f"cannot read method source allowlist: {exc}") from exc
    sources = []
    for line in lines:
        value = line.split("#", 1)[0].strip()
        if value:
            sources.append(value)
    if not sources:
        raise IdentityError("method source allowlist cannot be empty")
    if len(sources) != len(set(sources)):
        raise IdentityError("method source allowlist contains duplicates")
    return tuple(sources)


def _is_mutable_overlay_path(relative_path: str) -> bool:
    if relative_path in MUTABLE_OVERLAY_FILES:
        return True
    if any(relative_path.startswith(root + "/") for root in MUTABLE_OVERLAY_FILES):
        return True
    name = Path(relative_path).name
    return (
        name.endswith((".pid", ".log", ".pyc"))
        or name in {".DS_Store"}
        or "__pycache__" in Path(relative_path).parts
    )


def materialize_distribution(
    deployment_root: str | Path,
    roots: tuple[str, ...] = DISTRIBUTION_ROOTS,
) -> dict[str, str]:
    """Hash every immutable overlay source while excluding run-generated files."""

    root = Path(deployment_root).resolve()
    if not root.is_dir():
        raise IdentityError(f"deployment root does not exist: {deployment_root}")
    hashes: dict[str, str] = {}
    for relative_root in roots:
        candidate_root = root / relative_root
        if not candidate_root.exists():
            continue
        if candidate_root.is_symlink():
            raise IdentityError(f"distribution root cannot be a symlink: {relative_root}")
        for candidate in sorted(candidate_root.rglob("*")):
            if not candidate.is_file():
                continue
            if candidate.is_symlink():
                raise IdentityError(
                    f"distribution source cannot be a symlink: {candidate.relative_to(root)}"
                )
            relative_path = candidate.relative_to(root).as_posix()
            if _is_mutable_overlay_path(relative_path):
                continue
            hashes[relative_path] = f"sha256:{hashlib.sha256(candidate.read_bytes()).hexdigest()}"
    if not hashes:
        raise IdentityError("deployment distribution contains no source files")
    return hashes


def _source_digest(sources: Mapping[str, str], path: str) -> str:
    try:
        return sources[path].removeprefix("sha256:")
    except KeyError as exc:
        raise IdentityError(f"required prompt source is not allowlisted: {path}") from exc


def _method_config_sha256(path: str | Path) -> str:
    """Hash method semantics while excluding mutable runtime policy values."""

    try:
        payload = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise IdentityError(f"cannot read method config from {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise IdentityError("method config must be a mapping")
    memory_api = payload.get("memory_api", payload)
    if not isinstance(memory_api, dict):
        raise IdentityError("method config memory_api must be a mapping")
    globals_config = memory_api.get("globals")
    if not isinstance(globals_config, dict):
        raise IdentityError("method config globals must be a mapping")
    for name in tuple(globals_config):
        if name in _RUNTIME_GLOBAL_NAMES or name.startswith(_RUNTIME_GLOBAL_PREFIXES):
            globals_config.pop(name)
    return canonical_sha256(payload)


def _required_env(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise IdentityError(f"missing required configuration: {name}")
    return value


def _optional_text_env(env: Mapping[str, str], name: str) -> str | None:
    if name not in env:
        raise IdentityError(f"missing required configuration: {name}")
    value = env.get(name, "").strip()
    return value or None


def _required_int(env: Mapping[str, str], name: str, minimum: int = 1) -> int:
    raw = _required_env(env, name)
    try:
        value = int(raw)
    except ValueError as exc:
        raise IdentityError(f"{name} must be an integer") from exc
    if value < minimum:
        raise IdentityError(f"{name} must be at least {minimum}")
    return value


def _int_with_default(
    env: Mapping[str, str], name: str, default: int, minimum: int = 1
) -> int:
    raw = env.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise IdentityError(f"{name} must be an integer") from exc
    if value < minimum:
        raise IdentityError(f"{name} must be at least {minimum}")
    return value


def _float_with_default(
    env: Mapping[str, str], name: str, default: float, minimum: float = 0.0
) -> float:
    raw = env.get(name, str(default)).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise IdentityError(f"{name} must be a number") from exc
    if value < minimum:
        raise IdentityError(f"{name} must be at least {minimum}")
    return value


def _cache_mode(env: Mapping[str, str]) -> str:
    value = env.get("LLM_CACHE_MODE", "bypass").strip()
    allowed = {"bypass", "read-only", "read-write", "read-write-required"}
    if value not in allowed:
        raise IdentityError(f"invalid LLM_CACHE_MODE: {value!r}")
    return value


def _cache_reader_connections(env: Mapping[str, str]) -> int:
    value = _int_with_default(env, "LLM_CACHE_READER_CONNECTIONS", 2)
    if not 1 <= value <= 32:
        raise IdentityError("LLM_CACHE_READER_CONNECTIONS must be between 1 and 32")
    return value


def _bool_env(env: Mapping[str, str], name: str) -> bool:
    value = _required_env(env, name)
    if value not in {"true", "false"}:
        raise IdentityError(f"{name} must be true or false")
    return value == "true"


def _bool_with_default(
    env: Mapping[str, str], name: str, default: bool
) -> bool:
    raw = env.get(name)
    if raw is None:
        return default
    value = raw.strip()
    if value not in {"true", "false"}:
        raise IdentityError(f"{name} must be true or false")
    return value == "true"


def _prompt_spec(prompt_id: str, version: str, digest: str) -> PromptSpec:
    return PromptSpec(prompt_id=prompt_id, version=version, template_sha256=digest)


def build_method_manifest(
    deployment_root: str | Path,
    env: Mapping[str, str],
    dataset_sha256: str,
    sample_selection_sha256: str,
) -> MethodManifest:
    if (
        len(sample_selection_sha256) != 64
        or sample_selection_sha256.lower() != sample_selection_sha256
    ):
        raise IdentityError(
            "sample selection sha256 must be a lowercase 64-character digest"
        )
    try:
        int(sample_selection_sha256, 16)
    except ValueError as exc:
        raise IdentityError(
            "sample selection sha256 must be hexadecimal"
        ) from exc
    root = Path(deployment_root)
    sources = materialize_method_sources(root, read_method_sources(root / DEPLOYMENT_METHOD_SOURCES_PATH))
    code_sources = tuple(path for path in sources if path != METHOD_CONFIG_PATH)
    token_limit_enabled = _bool_env(env, "CHAT_TOKEN_LIMIT_ENABLED")
    query_rewrite_enabled = _bool_env(env, "QUERY_REWRITE_ENABLED")
    extract_thinking_enabled = _bool_with_default(
        env, "EXTRACT_THINKING_ENABLED", True
    )
    extract_reasoning_effort = _optional_text_env(env, "EXTRACT_REASONING_EFFORT")
    if not extract_thinking_enabled and extract_reasoning_effort is not None:
        raise IdentityError(
            "EXTRACT_REASONING_EFFORT must be empty when "
            "EXTRACT_THINKING_ENABLED=false"
        )
    extract_source_id_normalization = _bool_with_default(
        env, "EXTRACT_SOURCE_ID_NORMALIZATION", True
    )
    answer_judge_thinking_enabled = _bool_env(
        env, "ANSWER_JUDGE_THINKING_ENABLED"
    )
    answer_judge_reasoning_effort = _optional_text_env(
        env, "ANSWER_JUDGE_REASONING_EFFORT"
    )
    if not answer_judge_thinking_enabled and answer_judge_reasoning_effort is not None:
        raise IdentityError(
            "ANSWER_JUDGE_REASONING_EFFORT must be empty when "
            "ANSWER_JUDGE_THINKING_ENABLED=false"
        )
    answer_judge_model = _required_env(env, "ANSWER_JUDGE_MODEL")
    answer_limit = (
        TokenLimit(True, _required_int(env, "ANSWER_MAX_TOKENS"))
        if token_limit_enabled
        else TokenLimit(False)
    )
    judge_limit = (
        TokenLimit(True, _required_int(env, "JUDGE_MAX_TOKENS"))
        if token_limit_enabled
        else TokenLimit(False)
    )
    extract_prompt_source = "jiuwen_memory/construction/extractor_impl/llm_extractor.py"
    protocol_prompt_sources = (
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
    protocol_prompt_digest = canonical_sha256(
        {
            path: _source_digest(sources, path)
            for path in protocol_prompt_sources
        }
    )
    prompts = {
        "extract": _prompt_spec(
            "jiuwen-extract", "mem2.0", _source_digest(sources, extract_prompt_source)
        ),
        "answer": _prompt_spec(
            "dataset-native-answer",
            "phase37-v1",
            protocol_prompt_digest,
        ),
        "judge": _prompt_spec(
            "dataset-native-judge",
            "phase37-v1",
            protocol_prompt_digest,
        ),
        "query_rewrite": _prompt_spec(
            "jiuwen-query-rewrite",
            "f08",
            _source_digest(
                sources,
                "jiuwen_memory/retrieval/query_parser_impl/simple_query_parser.py",
            ),
        ),
    }
    chat_models = {
        "extract": ChatModelSpec(
            model=_required_env(env, "CHAT_MODEL"),
            reasoning_effort=extract_reasoning_effort,
            max_tokens=TokenLimit(False),
            parameters={
                "request_profile": "nightly-chat-v1",
                "source_id_normalization": (
                    "stable-ordinal-v1"
                    if extract_source_id_normalization
                    else "none"
                ),
                **(
                    {}
                    if extract_thinking_enabled
                    else {"thinking": "disabled"}
                ),
            },
        ),
        "answer": ChatModelSpec(
            model=answer_judge_model,
            reasoning_effort=answer_judge_reasoning_effort,
            temperature=0.0,
            max_tokens=answer_limit,
            parameters={
                "request_profile": "nightly-chat-v1",
                "thinking": (
                    "provider-default" if answer_judge_thinking_enabled else "disabled"
                ),
            },
        ),
        "judge": ChatModelSpec(
            model=answer_judge_model,
            reasoning_effort=answer_judge_reasoning_effort,
            temperature=0.0,
            max_tokens=judge_limit,
            parameters={
                "request_profile": "nightly-chat-v1",
                "thinking": (
                    "provider-default" if answer_judge_thinking_enabled else "disabled"
                ),
            },
        ),
        "query_rewrite": ChatModelSpec(
            model=_required_env(env, "CHAT_MODEL"),
            reasoning_effort=extract_reasoning_effort,
            temperature=0.0,
            max_tokens=TokenLimit(False),
            parameters={
                "request_profile": "nightly-chat-v1",
                **(
                    {}
                    if extract_thinking_enabled
                    else {"thinking": "disabled"}
                ),
            },
        ),
    }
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
                "evaluation_protocol_profiles": [
                    "longmemeval-cleaned-2025-09",
                    "locomo-refined-v1.0.0",
                    "personamem-v2-official-mcq",
                    "beam-b2da22e-official-rubric",
                ],
            },
        ),
        memory=MemorySpec(
            "jiuwen-memory",
            "mem2.0",
            _method_config_sha256(root / METHOD_CONFIG_PATH),
            (),
        ),
        prompts=prompts,
        chat_models=chat_models,
        stage_request_profiles={
            "extract": "extract-v1",
            "answer": "answer-v1",
            "judge": "judge-v1",
            "query_rewrite": "query-rewrite-v1",
        },
        embedding_model=EmbeddingModelSpec(
            model=_required_env(env, "EMBED_MODEL"),
            dimensions=_required_int(env, "EMBED_DIMENSION"),
            normalize=False,
            batch_size=1,
            parameters={"input_type": "text", "encoding": "float"},
        ),
        request_contract_version="nightly-chat-v1",
        code_allowlist={
            path: f"sha256:{hashlib.sha256((root / path).read_bytes()).hexdigest()}"
            for path in code_sources
        },
    )
    memory_config = yaml.safe_load((root / METHOD_CONFIG_PATH).read_text(encoding="utf-8"))
    memory_config = memory_config.get("memory_api", memory_config)
    retrieval = memory_config.get("retriever", {}).get("default", {}).get("params", {})
    parameters = {
        **manifest.protocol.parameters,
        "rerank": memory_config["globals"].get("rerank_enabled", False),
        "recall_top_k": retrieval.get("recall_max", 200),
    }
    evaluator_path = env.get("CANONICAL_EVALUATOR_CONFIG", "").strip()
    if evaluator_path:
        from .sut_config import load_evaluator_config

        cutoffs = list(load_evaluator_config(evaluator_path).top_ns)
        parameters.update(reported_cutoffs=cutoffs, answer_cutoffs=cutoffs)
    manifest = replace(manifest, protocol=replace(manifest.protocol, parameters=parameters))
    sut_path = env.get("CANONICAL_SUT_CONFIG", "").strip()
    if sut_path:
        from .sut_config import load_sut_config
        sut = load_sut_config(sut_path)
        if sut.spec.kind != "jiuwen":
            parameters = {
                **manifest.protocol.parameters,
                "memory_sut": asdict(sut.spec),
                "evaluator_config_sha256": _method_config_sha256(root / METHOD_CONFIG_PATH),
                "recall_top_k": 100,
                "reported_cutoffs": [100],
                "answer_cutoffs": [100],
                "retrieval_input": "question_only",
            }
            for field in ("chunk_size", "metric", "rrf", "dialogue_turn_max_chars", "oversized_dialogue_turn"):
                parameters.pop(field, None)
            manifest = replace(
                manifest,
                protocol=replace(manifest.protocol, parameters=parameters),
                memory=MemorySpec(sut.spec.kind, sut.spec.commit, sut.spec.semantic_config_sha256),
            )
    return materialize_method_manifest(manifest, root)


def build_deployment_contract(
    contract_path: str | Path,
    env: Mapping[str, str],
) -> DeploymentContract:
    raw = _read_json(contract_path)
    if not isinstance(raw, dict):
        raise IdentityError("deployment contract must be a JSON object")
    try:
        listener_specs = raw["listeners"]
        if not isinstance(listener_specs, dict) or not listener_specs:
            raise IdentityError("deployment contract listeners must be a non-empty object")
        listeners = []
        for role, template in sorted(listener_specs.items()):
            if not isinstance(role, str) or not isinstance(template, str):
                raise IdentityError("deployment listener role/template must be strings")
            listeners.append(template.format_map(env))
        return DeploymentContract(
            schema_version=int(raw["schema_version"]),
            topology=tuple(raw["topology"]),
            processes=tuple(raw["processes"]),
            routes=tuple(raw["routes"]),
            listeners=tuple(listeners),
            runtime_config_schema_sha256=canonical_sha256(raw["runtime_config_schema"]),
            cache_schema_sha256=canonical_sha256(raw["cache_schema"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise IdentityError(f"invalid deployment contract: {exc}") from exc


def _key_pool_revision(path: str | Path) -> str:
    try:
        keys = [
            line.strip()
            for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except OSError as exc:
        raise IdentityError(f"cannot read key file for opaque policy revision: {exc}") from exc
    if not keys:
        raise IdentityError(f"key file is empty: {path}")
    return hmac.new(
        KEY_POOL_HMAC_LABEL,
        "\0".join(sorted(keys)).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _positive_attempt(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise IdentityError(f"{name} must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise IdentityError(f"{name} must be a positive integer") from exc
    if parsed <= 0:
        raise IdentityError(f"{name} must be a positive integer")
    return parsed


def _business_attempt_profiles(
    path: str | Path,
) -> dict[str, dict[str, int]]:
    config_path = Path(path)
    try:
        payload = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise IdentityError(f"cannot read provider attempt config: {exc}") from exc
    if not isinstance(payload, dict):
        raise IdentityError("provider attempt config must be a mapping")
    memory_api = payload.get("memory_api", payload)
    if not isinstance(memory_api, dict):
        raise IdentityError("provider attempt config memory_api must be a mapping")
    globals_config = memory_api.get("globals", memory_api)
    if not isinstance(globals_config, dict):
        raise IdentityError("provider attempt config globals must be a mapping")
    construction = _positive_attempt(
        globals_config.get("construction_llm_max_attempts"),
        "construction_llm_max_attempts",
    )
    qa = _positive_attempt(
        globals_config.get("qa_llm_max_attempts"),
        "qa_llm_max_attempts",
    )
    empty_output = _positive_attempt(
        globals_config.get("empty_output_max_attempts", 2),
        "empty_output_max_attempts",
    )
    embedding = _positive_attempt(
        globals_config.get("embedding_max_attempts"),
        "embedding_max_attempts",
    )
    construction_profile = {
        "max_attempts": construction,
        "empty_output_max_attempts": empty_output,
    }
    qa_profile = {
        "max_attempts": qa,
        "empty_output_max_attempts": empty_output,
    }
    return {
        "extract": dict(construction_profile),
        "dedup.single": dict(construction_profile),
        "dedup.batch": dict(construction_profile),
        "merge": dict(construction_profile),
        "answer": dict(qa_profile),
        "judge": dict(qa_profile),
        "embedding": {
            "max_attempts": embedding,
            "empty_output_max_attempts": 1,
        },
    }


def build_provider_policies(
    env: Mapping[str, str],
    method_config_path: str | Path,
) -> dict[str, ProviderPolicy]:
    attempts = _business_attempt_profiles(method_config_path)
    llm = ProviderPolicy(
        provider="llm",
        max_concurrency=_required_int(env, "CHAT_CONCURRENCY"),
        max_inflight_per_key=_int_with_default(
            env, "CHAT_MAX_INFLIGHT_PER_KEY", 10
        ),
        rpm_limit=_int_with_default(env, "CHAT_RPM_LIMIT", 60),
        tpm_limit=0,
        business_attempts={
            stage: attempts[stage]
            for stage in (
                "extract",
                "dedup.single",
                "dedup.batch",
                "merge",
                "answer",
                "judge",
            )
        },
        request_timeout_seconds=1800.0,
        backoff_seconds=(1.0, 2.0, 4.0),
        rate_limit_cooldown_seconds=_float_with_default(
            env, "CHAT_RATE_LIMIT_COOLDOWN_SECONDS", 60.0
        ),
        key_pool_revision=_key_pool_revision(_required_env(env, "CHAT_KEY_FILE")),
        cache_mode=_cache_mode(env),
        cache_reader_connections=_cache_reader_connections(env),
    )
    embedding = ProviderPolicy(
        provider="embedding",
        max_concurrency=_required_int(env, "BGE_CONCURRENCY"),
        max_inflight_per_key=_int_with_default(
            env, "BGE_MAX_INFLIGHT_PER_KEY", 128
        ),
        rpm_limit=_required_int(env, "BGE_RPM_LIMIT"),
        tpm_limit=_required_int(env, "BGE_TPM_LIMIT"),
        business_attempts={"embedding": attempts["embedding"]},
        request_timeout_seconds=300.0,
        backoff_seconds=(1.0, 2.0, 4.0),
        rate_limit_cooldown_seconds=_float_with_default(
            env, "BGE_RATE_LIMIT_COOLDOWN_SECONDS", 30.0
        ),
        key_pool_revision=_key_pool_revision(_required_env(env, "EMBED_KEY_FILE")),
        cache_mode="bypass",
        cache_reader_connections=1,
    )
    return {"llm": llm, "embedding": embedding}


def build_identity(
    kit_root: str | Path,
    deployment_root: str | Path,
    sut_commit_sha: str,
    dataset_sha256: str,
    sample_selection_sha256: str,
    env: Mapping[str, str],
) -> dict[str, Any]:
    method = build_method_manifest(
        deployment_root, env, dataset_sha256, sample_selection_sha256
    )
    deployment = build_deployment_contract(Path(kit_root) / DEPLOYMENT_CONTRACT_PATH, env)
    release = resolve_release_identity(
        kit_root,
        [DEPLOYMENT_CONTRACT_PATH, METHOD_SOURCES_PATH],
        sut_commit_sha=sut_commit_sha,
    )
    policies = build_provider_policies(
        env, Path(deployment_root) / METHOD_CONFIG_PATH
    )
    distribution = materialize_distribution(deployment_root)
    payload = {
        "schema_version": IDENTITY_SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "release_identity": asdict(release),
        "method_manifest": asdict(method),
        "method_fingerprint": method_fingerprint(method),
        "deployment_contract": asdict(deployment),
        "runtime_deployment_id": runtime_deployment_id(release, deployment),
        "runtime_policy": {name: asdict(policy) for name, policy in policies.items()},
        "runtime_policy_revisions": {
            name: runtime_policy_revision(policy) for name, policy in policies.items()
        },
        "runtime_state_snapshot": asdict(
            RuntimeStateSnapshot(
                captured_at=datetime.now(timezone.utc).isoformat(),
                key_states={},
                inflight=0,
                queue_depth=0,
            )
        ),
        "distribution_manifest": distribution,
    }
    verify_identity_payload(payload, deployment_root)
    return payload


def _method_manifest_from_payload(raw: Mapping[str, Any]) -> MethodManifest:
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
            prompts={
                stage: PromptSpec(**value) for stage, value in raw["prompts"].items()
            },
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


def _release_identity_from_payload(raw: Mapping[str, Any]) -> ReleaseIdentity:
    try:
        return ReleaseIdentity(**raw)
    except (TypeError, ReleaseIdentityError) as exc:
        raise IdentityError(f"invalid release identity: {exc}") from exc


def _deployment_contract_from_payload(raw: Mapping[str, Any]) -> DeploymentContract:
    try:
        return DeploymentContract(**raw)
    except (TypeError, ContractError) as exc:
        raise IdentityError(f"invalid deployment contract in identity: {exc}") from exc


def _provider_policy_from_payload(raw: Mapping[str, Any]) -> ProviderPolicy:
    try:
        values = dict(raw)
        values["backoff_seconds"] = tuple(values["backoff_seconds"])
        return ProviderPolicy(**values)
    except (KeyError, TypeError, ContractError) as exc:
        raise IdentityError(f"invalid provider policy in identity: {exc}") from exc


def _git_output(deployment_root: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=deployment_root,
            capture_output=True,
            check=False,
            text=True,
        )
    except OSError as exc:
        raise IdentityError(f"cannot execute git in deployment: {exc}") from exc
    if result.returncode != 0:
        raise IdentityError(result.stderr.strip() or "git command failed")
    return result.stdout.strip()


def verify_identity_payload(
    payload: Mapping[str, Any],
    deployment_root: str | Path,
) -> None:
    root = Path(deployment_root).resolve()
    if payload.get("schema_version") != IDENTITY_SCHEMA_VERSION:
        raise IdentityError("unsupported identity schema version")
    try:
        release = _release_identity_from_payload(payload["release_identity"])
        deployment = _deployment_contract_from_payload(payload["deployment_contract"])
        manifest = _method_manifest_from_payload(payload["method_manifest"])
        policies = {
            name: _provider_policy_from_payload(raw)
            for name, raw in payload["runtime_policy"].items()
        }
        distribution = payload["distribution_manifest"]
    except (KeyError, TypeError) as exc:
        raise IdentityError(f"identity is missing required fields: {exc}") from exc

    actual_commit = _git_output(root, "rev-parse", "HEAD")
    if actual_commit != release.sut_commit_sha:
        raise IdentityError(
            f"deployment SUT commit mismatch: expected {release.sut_commit_sha}, got {actual_commit}"
        )
    if _git_output(root, "status", "--porcelain", "--untracked-files=all", "--", "jiuwen_memory"):
        raise IdentityError("jiuwen_memory in deployment is not zero-diff")

    materialized = materialize_method_manifest(manifest, root)
    if dict(materialized.code_allowlist) != dict(manifest.code_allowlist):
        raise IdentityError("deployment method sources do not match the frozen manifest")
    native_spec = manifest.protocol.parameters.get("memory_sut")
    if native_spec:
        from ..contracts.sut import SUTSpec
        from ..contracts.native_suts import native_semantics
        spec = SUTSpec(**native_spec)
        if (
            canonical_sha256(native_semantics(spec.kind)) != spec.semantic_config_sha256
            or manifest.memory != MemorySpec(spec.kind, spec.commit, spec.semantic_config_sha256)
            or manifest.protocol.parameters.get("evaluator_config_sha256") != _method_config_sha256(root / METHOD_CONFIG_PATH)
        ):
            raise IdentityError("native SUT semantics do not match the frozen manifest")
    elif _method_config_sha256(root / METHOD_CONFIG_PATH) != manifest.memory.config_sha256:
        raise IdentityError("deployment method config does not match the frozen manifest")
    if method_fingerprint(materialized) != payload.get("method_fingerprint"):
        raise IdentityError("deployment method fingerprint mismatch")
    if runtime_deployment_id(release, deployment) != payload.get("runtime_deployment_id"):
        raise IdentityError("deployment id mismatch")
    expected_revisions = {
        name: runtime_policy_revision(policy) for name, policy in policies.items()
    }
    if expected_revisions != payload.get("runtime_policy_revisions"):
        raise IdentityError("runtime policy revision mismatch")
    actual_distribution = materialize_distribution(root)
    if actual_distribution != distribution:
        changed = sorted(set(actual_distribution) | set(distribution))
        changed = [
            path
            for path in changed
            if actual_distribution.get(path) != distribution.get(path)
        ]
        raise IdentityError(
            "deployment overlay files changed: " + ", ".join(changed[:5])
        )


def load_identity(path: str | Path) -> dict[str, Any]:
    raw = _read_json(path)
    if not isinstance(raw, dict):
        raise IdentityError("identity file must be a JSON object")
    return raw


def write_identity(path: str | Path, payload: Mapping[str, Any]) -> None:
    _write_json_atomic(path, payload)


def identity_fields(payload: Mapping[str, Any]) -> tuple[str, str, str, str, str, str]:
    try:
        release = payload["release_identity"]
        policies = payload["runtime_policy_revisions"]
        return (
            release["commit_sha"],
            release["sut_commit_sha"],
            release["release_contract_sha256"],
            payload["method_fingerprint"],
            payload["runtime_deployment_id"],
            f"{policies['llm']},{policies['embedding']}",
        )
    except (KeyError, TypeError) as exc:
        raise IdentityError(f"identity fields are incomplete: {exc}") from exc


def _state_identity(state: Mapping[str, Any]) -> tuple[str, str]:
    return (
        str(state.get("method_fingerprint", "")),
        str(state.get("runtime_deployment_id", "")),
    )


def decide_resume(
    previous_state: Mapping[str, Any] | None,
    candidate_identity: Mapping[str, Any],
) -> ResumeDecision:
    if previous_state is None:
        return ResumeDecision("new_run", "no previous run state")
    status = str(previous_state.get("status", ""))
    if status == "running":
        return ResumeDecision("refuse_running", "previous run is still running")
    previous_method, previous_deployment = _state_identity(previous_state)
    candidate_method = str(candidate_identity["method_fingerprint"])
    candidate_deployment = str(candidate_identity["runtime_deployment_id"])
    if not previous_method or not previous_deployment:
        return ResumeDecision("new_run", "previous state lacks Phase 1 identity")
    if previous_method != candidate_method:
        return ResumeDecision("new_run", "method fingerprint changed")
    if previous_deployment != candidate_deployment:
        run_id = str(previous_state.get("run_id", ""))
        if not run_id:
            return ResumeDecision("new_run", "previous run_id is missing")
        return ResumeDecision(
            "new_attempt",
            "deployment changed for the same method",
            run_id=run_id,
            attempt_id=int(previous_state.get("attempt_id", 1)) + 1,
        )
    if status == "complete":
        return ResumeDecision("refuse_complete", "run is already complete")
    if status == "failed":
        return ResumeDecision(
            "resume",
            "method and deployment match failed run",
            run_id=str(previous_state.get("run_id", "")),
            attempt_id=int(previous_state.get("attempt_id", 1)),
        )
    run_id = str(previous_state.get("run_id", ""))
    if not run_id:
        return ResumeDecision("new_run", "previous run_id is missing")
    return ResumeDecision(
        "new_attempt",
        "existing non-resumable attempt",
        run_id=run_id,
        attempt_id=int(previous_state.get("attempt_id", 1)) + 1,
    )


def check_state_identity(
    state: Mapping[str, Any],
    identity: Mapping[str, Any],
) -> None:
    if state.get("method_fingerprint") != identity.get("method_fingerprint"):
        raise IdentityError("state method_fingerprint does not match deployment identity")
    if state.get("runtime_deployment_id") != identity.get("runtime_deployment_id"):
        raise IdentityError("state runtime_deployment_id does not match deployment identity")
    try:
        release = identity["release_identity"]
        policies = identity["runtime_policy_revisions"]
    except (KeyError, TypeError) as exc:
        raise IdentityError(f"identity fields are incomplete: {exc}") from exc
    if state.get("sut_commit") != release["sut_commit_sha"]:
        raise IdentityError("state SUT commit does not match deployment identity")
    if state.get("kit_commit") != release["commit_sha"]:
        raise IdentityError("state kit commit does not match deployment identity")
    if state.get("release_contract_sha256") != release["release_contract_sha256"]:
        raise IdentityError("state release contract does not match deployment identity")
    if state.get("llm_policy_revision") != policies["llm"]:
        raise IdentityError("state LLM policy revision does not match deployment identity")
    if state.get("embedding_policy_revision") != policies["embedding"]:
        raise IdentityError("state embedding policy revision does not match deployment identity")


def canonical_identity_sha256(payload: Mapping[str, Any]) -> str:
    """Return a stable digest for the identity fields that drive resume."""

    try:
        resume_payload = {
            "method_fingerprint": payload["method_fingerprint"],
            "runtime_deployment_id": payload["runtime_deployment_id"],
            "release_identity": payload["release_identity"],
            "deployment_contract": payload["deployment_contract"],
        }
    except KeyError as exc:
        raise IdentityError(f"identity is incomplete: {exc}") from exc
    return canonical_sha256(resume_payload)
