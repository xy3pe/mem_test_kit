"""Deployment contract, runtime policy, release identity, verification, and resume logic."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from mem_eval.common.contracts.method_manifest import method_fingerprint
from mem_eval.common.contracts.runtime_identity import (
    ReleaseIdentity,
    ReleaseIdentityError,
    resolve_release_identity,
    runtime_deployment_id,
    runtime_policy_revision,
)
from mem_eval.common.contracts.specs import (
    ContractError,
    DeploymentContract,
    ProviderPolicy,
    RuntimeStateSnapshot,
    canonical_sha256,
)
from mem_eval.engine.identity.fingerprints import (
    DEPLOYMENT_CONTRACT_PATH,
    IDENTITY_SCHEMA_VERSION,
    LEGACY_DEPLOYMENT_CONTRACT_PATH,
    LEGACY_METHOD_SOURCES_PATH,
    METHOD_SOURCES_PATH,
    IdentityError,
    float_with_default,
    git_output,
    int_with_default,
    key_pool_revision,
    materialize_distribution,
    positive_attempt,
    read_json,
    required_env,
    required_int,
    resolve_method_config_rel,
    resolve_relative_path,
    write_json_atomic,
)
from mem_eval.engine.identity.method_identity import (
    build_method_manifest,
    method_manifest_from_payload,
    verify_method_manifest_payload,
)

_ALLOWED_CACHE_MODES: frozenset[str] = frozenset(
    {"bypass", "read-only", "read-write", "read-write-required"}
)

_LLM_ATTEMPT_STAGES: tuple[str, ...] = (
    "extract",
    "dedup.single",
    "dedup.batch",
    "merge",
    "answer",
    "judge",
)


@dataclass(frozen=True)
class ResumeDecision:
    """Action selected when comparing previous run state with candidate identity."""

    action: str
    reason: str
    run_id: str = ""
    attempt_id: int = 1


@dataclass(frozen=True)
class IdentityBuildRequest:
    """Structured inputs for building a complete sealed run identity payload."""

    kit_root: str | Path
    deployment_root: str | Path
    sut_commit_sha: str
    dataset_sha256: str
    sample_selection_sha256: str
    env: Mapping[str, str]


def _cache_mode(env: Mapping[str, str]) -> str:
    value = env.get("LLM_CACHE_MODE", "bypass").strip()
    if value not in _ALLOWED_CACHE_MODES:
        raise IdentityError(f"invalid LLM_CACHE_MODE: {value!r}")
    return value


def _cache_reader_connections(env: Mapping[str, str]) -> int:
    value = int_with_default(env, "LLM_CACHE_READER_CONNECTIONS", 2)
    if not 1 <= value <= 32:
        raise IdentityError("LLM_CACHE_READER_CONNECTIONS must be between 1 and 32")
    return value


def build_deployment_contract(
    contract_path: str | Path,
    env: Mapping[str, str],
) -> DeploymentContract:
    """Load and expand a deployment contract JSON file using ``env`` listener ports."""
    raw = read_json(contract_path)
    if not isinstance(raw, dict):
        raise IdentityError("deployment contract must be a JSON object")
    try:
        listener_specs = raw["listeners"]
        if not isinstance(listener_specs, dict) or not listener_specs:
            raise IdentityError("deployment contract listeners must be a non-empty object")
        listeners: list[str] = []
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


def _business_attempt_profiles(path: str | Path) -> dict[str, dict[str, int]]:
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
    construction = positive_attempt(
        globals_config.get("construction_llm_max_attempts"),
        "construction_llm_max_attempts",
    )
    qa = positive_attempt(
        globals_config.get("qa_llm_max_attempts"),
        "qa_llm_max_attempts",
    )
    empty_output = positive_attempt(
        globals_config.get("empty_output_max_attempts", 2),
        "empty_output_max_attempts",
    )
    embedding = positive_attempt(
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
    """Build hot-updatable LLM and embedding ``ProviderPolicy`` contracts."""
    attempts = _business_attempt_profiles(method_config_path)
    llm = ProviderPolicy(
        provider="llm",
        max_concurrency=required_int(env, "CHAT_CONCURRENCY"),
        max_inflight_per_key=int_with_default(env, "CHAT_MAX_INFLIGHT_PER_KEY", 10),
        rpm_limit=int_with_default(env, "CHAT_RPM_LIMIT", 60),
        tpm_limit=0,
        business_attempts={stage: attempts[stage] for stage in _LLM_ATTEMPT_STAGES},
        request_timeout_seconds=1800.0,
        backoff_seconds=(1.0, 2.0, 4.0),
        rate_limit_cooldown_seconds=float_with_default(
            env, "CHAT_RATE_LIMIT_COOLDOWN_SECONDS", 60.0
        ),
        key_pool_revision=key_pool_revision(required_env(env, "CHAT_KEY_FILE")),
        cache_mode=_cache_mode(env),
        cache_reader_connections=_cache_reader_connections(env),
    )
    embedding = ProviderPolicy(
        provider="embedding",
        max_concurrency=required_int(env, "BGE_CONCURRENCY"),
        max_inflight_per_key=int_with_default(env, "BGE_MAX_INFLIGHT_PER_KEY", 128),
        rpm_limit=required_int(env, "BGE_RPM_LIMIT"),
        tpm_limit=required_int(env, "BGE_TPM_LIMIT"),
        business_attempts={"embedding": attempts["embedding"]},
        request_timeout_seconds=300.0,
        backoff_seconds=(1.0, 2.0, 4.0),
        rate_limit_cooldown_seconds=float_with_default(
            env, "BGE_RATE_LIMIT_COOLDOWN_SECONDS", 30.0
        ),
        key_pool_revision=key_pool_revision(required_env(env, "EMBED_KEY_FILE")),
        cache_mode="bypass",
        cache_reader_connections=1,
    )
    return {"llm": llm, "embedding": embedding}


def build_identity_from_request(request: IdentityBuildRequest) -> dict[str, Any]:
    """Build and immediately verify a complete run identity payload."""
    kit_root = Path(request.kit_root)
    deployment_root = Path(request.deployment_root)
    contract_rel = resolve_relative_path(
        kit_root, DEPLOYMENT_CONTRACT_PATH, LEGACY_DEPLOYMENT_CONTRACT_PATH
    )
    sources_rel = resolve_relative_path(kit_root, METHOD_SOURCES_PATH, LEGACY_METHOD_SOURCES_PATH)
    method_config_rel = resolve_method_config_rel(deployment_root)

    method = build_method_manifest(
        deployment_root,
        request.env,
        request.dataset_sha256,
        request.sample_selection_sha256,
    )
    deployment = build_deployment_contract(kit_root / contract_rel, request.env)
    release = resolve_release_identity(
        kit_root,
        [contract_rel, sources_rel],
        sut_commit_sha=request.sut_commit_sha,
    )
    policies = build_provider_policies(request.env, deployment_root / method_config_rel)
    distribution = materialize_distribution(deployment_root)
    now_timestamp = datetime.now(UTC).isoformat()
    payload: dict[str, Any] = {
        "schema_version": IDENTITY_SCHEMA_VERSION,
        "created_at": now_timestamp,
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
                captured_at=now_timestamp,
                key_states={},
                inflight=0,
                queue_depth=0,
            )
        ),
        "distribution_manifest": distribution,
    }
    verify_identity_payload(payload, deployment_root)
    return payload


def build_identity(
    kit_root: str | Path,
    deployment_root: str | Path,
    sut_commit_sha: str,
    dataset_sha256: str,
    *rest: Any,
    **options: Any,
) -> dict[str, Any]:
    """Build and verify a complete run identity (compatible with legacy 6-arg signature)."""
    if len(rest) > 2:
        raise TypeError("build_identity accepts at most 6 positional arguments")
    sample_selection_sha256 = (
        rest[0] if len(rest) >= 1 else options.pop("sample_selection_sha256", None)
    )
    env = rest[1] if len(rest) == 2 else options.pop("env", None)
    if options:
        raise TypeError(f"unexpected build_identity arguments: {sorted(options)}")
    if not isinstance(sample_selection_sha256, str) or not isinstance(env, Mapping):
        raise TypeError("build_identity requires sample_selection_sha256 (str) and env (Mapping)")
    return build_identity_from_request(
        IdentityBuildRequest(
            kit_root=kit_root,
            deployment_root=deployment_root,
            sut_commit_sha=sut_commit_sha,
            dataset_sha256=dataset_sha256,
            sample_selection_sha256=sample_selection_sha256,
            env=env,
        )
    )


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


def _verify_git_sut_checkout(root: Path, release: ReleaseIdentity) -> None:
    actual_commit = git_output(root, "rev-parse", "HEAD")
    if actual_commit != release.sut_commit_sha:
        raise IdentityError(
            f"deployment SUT commit mismatch: expected {release.sut_commit_sha}, "
            f"got {actual_commit}"
        )
    dirty_sut = git_output(
        root, "status", "--porcelain", "--untracked-files=all", "--", "jiuwen_memory"
    )
    if dirty_sut:
        raise IdentityError("jiuwen_memory in deployment is not zero-diff")


def _verify_distribution_manifest(root: Path, expected_distribution: Mapping[str, str]) -> None:
    actual_distribution = materialize_distribution(root)
    if actual_distribution != expected_distribution:
        all_paths = sorted(set(actual_distribution) | set(expected_distribution))
        changed = [
            path
            for path in all_paths
            if actual_distribution.get(path) != expected_distribution.get(path)
        ]
        raise IdentityError("deployment overlay files changed: " + ", ".join(changed[:5]))


def verify_identity_payload(
    payload: Mapping[str, Any],
    deployment_root: str | Path,
) -> None:
    """Verify that a serialized identity payload matches the live ``deployment_root``."""
    root = Path(deployment_root).resolve()
    if payload.get("schema_version") != IDENTITY_SCHEMA_VERSION:
        raise IdentityError("unsupported identity schema version")
    try:
        release = _release_identity_from_payload(payload["release_identity"])
        deployment = _deployment_contract_from_payload(payload["deployment_contract"])
        manifest = method_manifest_from_payload(payload["method_manifest"])
        policies = {
            name: _provider_policy_from_payload(raw)
            for name, raw in payload["runtime_policy"].items()
        }
        distribution = payload["distribution_manifest"]
    except (KeyError, TypeError) as exc:
        raise IdentityError(f"identity is missing required fields: {exc}") from exc

    _verify_git_sut_checkout(root, release)
    verify_method_manifest_payload(manifest, root, payload.get("method_fingerprint"))
    if runtime_deployment_id(release, deployment) != payload.get("runtime_deployment_id"):
        raise IdentityError("deployment id mismatch")
    expected_revisions = {
        name: runtime_policy_revision(policy) for name, policy in policies.items()
    }
    if expected_revisions != payload.get("runtime_policy_revisions"):
        raise IdentityError("runtime policy revision mismatch")
    _verify_distribution_manifest(root, distribution)


def load_identity(path: str | Path) -> dict[str, Any]:
    """Load an identity JSON object from ``path``."""
    raw = read_json(path)
    if not isinstance(raw, dict):
        raise IdentityError("identity file must be a JSON object")
    return raw


def write_identity(path: str | Path, payload: Mapping[str, Any]) -> None:
    """Atomically persist an identity payload to ``path``."""
    write_json_atomic(path, payload)


def identity_fields(payload: Mapping[str, Any]) -> tuple[str, str, str, str, str, str]:
    """Extract the 6 canonical TSV fields from an identity payload."""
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
    """Determine whether to start a new run, new attempt, resume, or refuse."""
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
    run_id = str(previous_state.get("run_id", ""))
    attempt_id = int(previous_state.get("attempt_id", 1))
    if previous_deployment != candidate_deployment:
        if not run_id:
            return ResumeDecision("new_run", "previous run_id is missing")
        return ResumeDecision(
            "new_attempt",
            "deployment changed for the same method",
            run_id=run_id,
            attempt_id=attempt_id + 1,
        )
    if status == "complete":
        return ResumeDecision("refuse_complete", "run is already complete")
    if status == "failed":
        return ResumeDecision(
            "resume",
            "method and deployment match failed run",
            run_id=run_id,
            attempt_id=attempt_id,
        )
    if not run_id:
        return ResumeDecision("new_run", "previous run_id is missing")
    return ResumeDecision(
        "new_attempt",
        "existing non-resumable attempt",
        run_id=run_id,
        attempt_id=attempt_id + 1,
    )


def check_state_identity(
    state: Mapping[str, Any],
    identity: Mapping[str, Any],
) -> None:
    """Verify that persisted run ``state`` matches ``identity`` across all immutable fields."""
    if state.get("method_fingerprint") != identity.get("method_fingerprint"):
        raise IdentityError("state method_fingerprint does not match deployment identity")
    if state.get("runtime_deployment_id") != identity.get("runtime_deployment_id"):
        raise IdentityError("state runtime_deployment_id does not match deployment identity")
    try:
        release = identity["release_identity"]
        policies = identity["runtime_policy_revisions"]
    except (KeyError, TypeError) as exc:
        raise IdentityError(f"identity fields are incomplete: {exc}") from exc
    checks = (
        ("sut_commit", release["sut_commit_sha"], "SUT commit"),
        ("kit_commit", release["commit_sha"], "kit commit"),
        ("release_contract_sha256", release["release_contract_sha256"], "release contract"),
        ("llm_policy_revision", policies["llm"], "LLM policy revision"),
        ("embedding_policy_revision", policies["embedding"], "embedding policy revision"),
    )
    for field_name, expected, label in checks:
        if state.get(field_name) != expected:
            raise IdentityError(f"state {label} does not match deployment identity")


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


__all__ = [
    "IdentityBuildRequest",
    "ResumeDecision",
    "build_deployment_contract",
    "build_identity",
    "build_identity_from_request",
    "build_provider_policies",
    "canonical_identity_sha256",
    "check_state_identity",
    "decide_resume",
    "identity_fields",
    "load_identity",
    "verify_identity_payload",
    "write_identity",
]
