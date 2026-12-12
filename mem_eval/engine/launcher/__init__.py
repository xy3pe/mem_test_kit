"""Canonical multi-dataset launcher, manifest, bootstrap, freeze, and query recovery."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from mem_eval.engine.launcher.freeze import (
    CANONICAL_CUTOFFS,
    CanonicalRunResult,
    FreezeRunRequest,
    collect_add_metrics,
    collect_evaluations,
    collect_query_cost_metrics,
    collect_reuse_metrics,
    comparison_cutoffs,
    comparison_identity,
    evaluation_from_mapping,
    freeze_canonical_run,
)
from mem_eval.engine.launcher.manifest import (
    DAILY_V1_SOURCE_VERSIONS,
    CanonicalArtifacts,
    CanonicalLauncherError,
    CanonicalRunIdentity,
    CanonicalSourcePaths,
    DailySourceRegistryOptions,
    build_daily_source_registry,
    canonical_run_identity_from_payload,
    history_artifact_path,
    history_build_path,
    history_from_mapping,
    history_query_index_path,
    load_selection_index,
    materialize_daily_selection,
    query_artifact_path,
    query_from_mapping,
    query_manifest_sha256,
    query_result_path,
    retrieval_snapshot_path,
    selection_digest,
    selection_index_path,
    smoke_selection,
    source_queries,
    validate_frozen_selection,
)

if TYPE_CHECKING:
    from mem_eval.engine.launcher.bootstrap import (
        BootstrapRunRequest,
        CanonicalPreparation,
        JobCommandContext,
        JobEnvironmentSpec,
        MilvusCollectionReleaser,
        bootstrap_canonical_run,
        build_job_environment,
        build_worker_command,
        load_reused_history_snapshot,
        put_or_validate_json,
        release_milvus_enabled,
        resolve_storage_namespace_run_id,
        write_selection_artifacts,
    )
    from mem_eval.engine.launcher.launcher import (
        CanonicalLauncher,
        CanonicalLauncherConfig,
        history_subset,
    )
    from mem_eval.engine.launcher.query_recovery import (
        QueryRetryRequest,
        retry_failed_query,
    )

_DEFERRED = {
    "BootstrapRunRequest": "bootstrap",
    "CanonicalLauncher": "launcher",
    "CanonicalLauncherConfig": "launcher",
    "CanonicalPreparation": "bootstrap",
    "JobCommandContext": "bootstrap",
    "JobEnvironmentSpec": "bootstrap",
    "MilvusCollectionReleaser": "bootstrap",
    "QueryRetryRequest": "query_recovery",
    "bootstrap_canonical_run": "bootstrap",
    "build_job_environment": "bootstrap",
    "build_worker_command": "bootstrap",
    "history_subset": "launcher",
    "load_reused_history_snapshot": "bootstrap",
    "put_or_validate_json": "bootstrap",
    "release_milvus_enabled": "bootstrap",
    "resolve_storage_namespace_run_id": "bootstrap",
    "retry_failed_query": "query_recovery",
    "write_selection_artifacts": "bootstrap",
}

__all__ = [
    "CANONICAL_CUTOFFS",
    "DAILY_V1_SOURCE_VERSIONS",
    "BootstrapRunRequest",
    "CanonicalArtifacts",
    "CanonicalLauncher",
    "CanonicalLauncherConfig",
    "CanonicalLauncherError",
    "CanonicalPreparation",
    "CanonicalRunIdentity",
    "CanonicalRunResult",
    "CanonicalSourcePaths",
    "DailySourceRegistryOptions",
    "FreezeRunRequest",
    "JobCommandContext",
    "JobEnvironmentSpec",
    "MilvusCollectionReleaser",
    "QueryRetryRequest",
    "bootstrap_canonical_run",
    "build_daily_source_registry",
    "build_job_environment",
    "build_worker_command",
    "canonical_run_identity_from_payload",
    "collect_add_metrics",
    "collect_evaluations",
    "collect_query_cost_metrics",
    "collect_reuse_metrics",
    "comparison_cutoffs",
    "comparison_identity",
    "evaluation_from_mapping",
    "freeze_canonical_run",
    "history_artifact_path",
    "history_build_path",
    "history_from_mapping",
    "history_query_index_path",
    "history_subset",
    "load_reused_history_snapshot",
    "load_selection_index",
    "materialize_daily_selection",
    "put_or_validate_json",
    "query_artifact_path",
    "query_from_mapping",
    "query_manifest_sha256",
    "query_result_path",
    "release_milvus_enabled",
    "resolve_storage_namespace_run_id",
    "retrieval_snapshot_path",
    "retry_failed_query",
    "selection_digest",
    "selection_index_path",
    "smoke_selection",
    "source_queries",
    "validate_frozen_selection",
    "write_selection_artifacts",
]


def __getattr__(name: str) -> Any:
    """Workers reading an artifact need no launch, bootstrap or repair services."""
    if name not in _DEFERRED:
        raise AttributeError(name)
    value = getattr(import_module(f".{_DEFERRED[name]}", __name__), name)
    globals()[name] = value
    return value
