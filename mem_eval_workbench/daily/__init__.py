"""Daily multi-subject evaluation runner, config loader, SUT resolver, and retention."""

from __future__ import annotations

from mem_eval_workbench.daily.backend_container import (
    BackendContainerError,
    EphemeralBackend,
    EphemeralBackendOptions,
    check_ephemeral_docker_ready,
    cleanup_orphaned_containers,
    ephemeral_backend,
)
from mem_eval_workbench.daily.response_transport import (
    CachedEmbeddingProxy,
    LocalTransport,
    resolve_llm_cache_namespace,
    telemetry_scope,
)
from mem_eval_workbench.daily.retention import (
    check_disk_watermark,
    prune_canonical_worker_logs,
    prune_reports_root,
    reap_orphan_processes,
)
from mem_eval_workbench.daily.run_target import (
    TargetRunOptions,
    prepare_target,
    probe_target_fingerprint,
    run_target,
)
from mem_eval_workbench.daily.runner import (
    DailyRunOptions,
    build_execution_plan,
    resolve_deadline_at_epoch,
    run_daily_suite,
    run_preflight,
)
from mem_eval_workbench.daily.suite_config import (
    DEFAULT_SUITE_CONFIG,
    SuiteConfig,
    SuiteConfigError,
    TargetConfig,
    load_suite_config,
    resolve_target,
)
from mem_eval_workbench.daily.sut_source import (
    EMPTY_SUT_SOURCE,
    SUTSourceError,
    normalize_sut_source,
    parse_pr_reference,
    prepare_sut_checkout,
    resolve_sut_source,
    validate_repo_url,
)
from mem_eval_workbench.daily.updater import DailyUpdateOptions, run_daily_update

__all__ = [
    "DEFAULT_SUITE_CONFIG",
    "EMPTY_SUT_SOURCE",
    "BackendContainerError",
    "CachedEmbeddingProxy",
    "DailyRunOptions",
    "DailyUpdateOptions",
    "EphemeralBackend",
    "EphemeralBackendOptions",
    "LocalTransport",
    "SUTSourceError",
    "SuiteConfig",
    "SuiteConfigError",
    "TargetConfig",
    "TargetRunOptions",
    "build_execution_plan",
    "check_disk_watermark",
    "check_ephemeral_docker_ready",
    "cleanup_orphaned_containers",
    "ephemeral_backend",
    "load_suite_config",
    "normalize_sut_source",
    "parse_pr_reference",
    "prepare_sut_checkout",
    "prepare_target",
    "probe_target_fingerprint",
    "prune_canonical_worker_logs",
    "prune_reports_root",
    "reap_orphan_processes",
    "resolve_deadline_at_epoch",
    "resolve_llm_cache_namespace",
    "resolve_sut_source",
    "resolve_target",
    "run_daily_suite",
    "run_daily_update",
    "run_preflight",
    "run_target",
    "telemetry_scope",
    "validate_repo_url",
]
