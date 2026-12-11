"""Canonical multi-dataset launcher orchestrating history-build and query-eval DAGs."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.benchmark import SelectedBenchmarkBundle
from mem_eval.common.hashing import sha256_bytes
from mem_eval.engine.history_query_scheduler import (
    HistoryQueryPoolConfig,
    HistoryQueryScheduler,
    HistoryQueryWorkerOutcome,
    HistoryQueryWorkerPool,
)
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
    release_milvus_enabled,
    resolve_storage_namespace_run_id,
)
from mem_eval.engine.launcher.freeze import (
    CanonicalRunResult,
    FreezeRunRequest,
    collect_add_metrics,
    collect_evaluations,
    collect_query_cost_metrics,
    collect_reuse_metrics,
    comparison_cutoffs,
    comparison_identity,
    freeze_canonical_run,
)
from mem_eval.engine.launcher.manifest import (
    CanonicalArtifacts,
    CanonicalLauncherError,
    CanonicalRunIdentity,
)
from mem_eval.engine.lifecycle.history_store_snapshot import HistoryStoreSnapshot
from mem_eval.engine.lifecycle.store_reuse_match import READONLY_REUSE_PURPOSE
from mem_eval.metrics.evaluation_report import QueryEvaluation
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.evaluation_jobs import EvaluationJob, EvaluationJobStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.observer import snapshot_value

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CanonicalLauncherConfig:
    """Typed configuration for initializing ``CanonicalLauncher``."""

    identity: CanonicalRunIdentity
    run_store: RunStore
    artifact_store: ArtifactStore
    experiment_root: Path
    selections: Mapping[str, SelectedBenchmarkBundle]
    frozen_manifest_sha256: str
    job_worker_command: Sequence[str]
    workers: int
    lease_seconds: float
    poll_seconds: float = 1.0
    reuse_result_root: str | Path | None = None
    reuse_run_id: str | None = None
    reused_history_store_dir: str | Path | None = None
    should_stop: Callable[[], bool] | None = None
    worker_runtime: Callable[..., Any] | None = None
    milvus_client_factory: Callable[[str], Any] | None = None
    cutoffs: tuple[int, ...] | None = None

    def __post_init__(self) -> None:
        if self.workers <= 0 or self.lease_seconds <= 0 or self.poll_seconds <= 0:
            raise ValueError("workers, lease, and poll interval must be positive")
        has_root = bool(self.reuse_result_root)
        has_run = bool((self.reuse_run_id or "").strip())
        if has_root != has_run:
            raise ValueError("reuse result root and run id must be supplied together")


class CanonicalLauncher:
    """Prepare, schedule, execute, and freeze canonical multi-dataset evaluation runs."""

    def __init__(
        self,
        config: CanonicalLauncherConfig | None = None,
        **overrides: Any,
    ) -> None:
        if config is not None and overrides:
            raise ValueError("pass either config or keyword overrides, not both")
        cfg = config if config is not None else CanonicalLauncherConfig(**overrides)
        reuse_root_value = (
            str(Path(cfg.reuse_result_root).expanduser().resolve()) if cfg.reuse_result_root else ""
        )
        self.identity = cfg.identity
        self.run_store = cfg.run_store
        self.artifact_store = cfg.artifact_store
        self.experiment_root = cfg.experiment_root
        self.selections = dict(cfg.selections)
        self.frozen_manifest_sha256 = cfg.frozen_manifest_sha256
        self.job_worker_command = tuple(cfg.job_worker_command)
        self.workers = cfg.workers
        self.lease_seconds = cfg.lease_seconds
        self.poll_seconds = cfg.poll_seconds
        self.reuse_result_root = reuse_root_value
        self.reuse_run_id = (cfg.reuse_run_id or "").strip()
        self.cutoffs = cfg.cutoffs
        self._reused_snapshot: HistoryStoreSnapshot | None = load_reused_history_snapshot(
            cfg.reused_history_store_dir
        )
        self.should_stop = cfg.should_stop
        self.worker_runtime = cfg.worker_runtime
        self.job_store = EvaluationJobStore(cfg.run_store)
        self.scheduler = HistoryQueryScheduler(cfg.identity.run_id, self.job_store)
        self.artifacts: CanonicalArtifacts | None = None
        self._release_lock = threading.Lock()
        self._released_histories: set[str] = set()
        self._load_lock = threading.Lock()
        self._loaded_reused_histories: set[str] = set()
        self._milvus_releaser = MilvusCollectionReleaser(cfg.milvus_client_factory)
        self._progress_lock = threading.Lock()
        self._progress: Counter[tuple[str, str]] = Counter()

    def prepare(self) -> CanonicalPreparation:
        """Register the run, freeze selection artifacts, and enqueue history/query DAG jobs."""
        preparation = bootstrap_canonical_run(
            BootstrapRunRequest(
                identity=self.identity,
                run_store=self.run_store,
                artifact_store=self.artifact_store,
                experiment_root=self.experiment_root,
                selections=self.selections,
                frozen_manifest_sha256=self.frozen_manifest_sha256,
                scheduler=self.scheduler,
                job_store=self.job_store,
                reused_snapshot=self._reused_snapshot,
            )
        )
        self.artifacts = preparation.artifacts
        return preparation

    def run(self) -> CanonicalRunResult:
        """Run all ready history/query jobs to completion and freeze reports and markers."""
        if self.artifacts is None:
            self.prepare()
        pool = HistoryQueryWorkerPool(
            self.scheduler,
            self._execute_job,
            HistoryQueryPoolConfig(
                workers=self.workers,
                lease_seconds=self.lease_seconds,
                poll_seconds=self.poll_seconds,
                should_stop=self.should_stop,
                on_job_finished=self._maybe_release_settled_history,
            ),
        )
        try:
            jobs_result = pool.run()
        finally:
            self._milvus_releaser.close()

        snapshot = self.scheduler.status()
        readonly_references = tuple(
            item
            for item in self.run_store.list_active_memory_store_references()
            if item[1] == self.identity.run_id and item[2] == READONLY_REUSE_PURPOSE
        )
        return freeze_canonical_run(
            FreezeRunRequest(
                identity=self.identity,
                selections=self.selections,
                frozen_manifest_sha256=self.frozen_manifest_sha256,
                experiment_root=self.experiment_root,
                artifact_root=self.artifact_store.root,
                jobs_result=jobs_result,
                snapshot=snapshot,
                jobs=self.scheduler.jobs(),
                reuse_result_root=self.reuse_result_root,
                cutoffs=self.cutoffs,
            ),
            on_report_written=lambda: self._release_readonly_references(readonly_references),
            on_status_decided=lambda status: self.run_store.set_run_status(
                self.identity.run_id, status
            ),
        )

    def _release_readonly_references(self, references: Sequence[tuple[str, str, str]]) -> None:
        for memory_store_id, run_id, purpose in references:
            self.run_store.add_memory_store_reference(
                memory_store_id,
                run_id,
                purpose,
                active=False,
            )

    def _prepare_worker_env(
        self,
        job: EvaluationJob,
        history_artifact: Path,
        output_dir: Path,
    ) -> dict[str, str]:
        if self.artifacts is None:
            raise RuntimeError("canonical launcher is not prepared")
        namespace_run_id = resolve_storage_namespace_run_id(self.identity, self._reused_snapshot)
        env = os.environ.copy()
        env.update(
            self._job_environment(
                run_id=namespace_run_id,
                history_id=job.history_id,
                sample_id=self.artifacts.history_sample_ids[job.history_id],
                attempt=job.lease_epoch,
            )
        )
        env["LME_CLIENT_API_AUDIT_PATH"] = str(output_dir / "api_audit.jsonl")
        if self._reused_snapshot is not None and job.kind == "query_eval":
            self._ensure_reused_history_loaded(job.history_id, env)
        storage_key = sha256_bytes(env["ES_FULLTEXT_INDEX"].encode("utf-8"))
        component_root = self.experiment_root / "runtime" / "component-stores" / storage_key
        component_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        env["MINI8_COMPONENT_STORE_ROOT"] = str(component_root)
        if os.environ.get("MINI8_VIDEO_TEXT_MODEL"):
            scope = json.loads(history_artifact.read_bytes())["runtime_scope"]
            env.update(MINI8_MEDIA_ORG=scope["org"], MINI8_MEDIA_USER=scope["user"])
        return env

    def _execute_job(self, job: EvaluationJob) -> HistoryQueryWorkerOutcome:
        outcome = self._run_job_process(job)
        with self._progress_lock:
            self._progress[(job.kind, outcome.status)] += 1
            done = sum(n for (kind, _), n in self._progress.items() if kind == job.kind)
            failed = self._progress[(job.kind, "failed")]
        logger.info(
            "%s %s history=%s query=%s (%s finished: %d, failed: %d)",
            job.kind,
            outcome.status,
            job.history_id,
            job.query_id or "-",
            job.kind,
            done,
            failed,
        )
        return outcome

    def _run_job_process(self, job: EvaluationJob) -> HistoryQueryWorkerOutcome:
        if self.artifacts is None:
            raise RuntimeError("canonical launcher is not prepared")
        job_file = self.experiment_root / "runtime/jobs" / f"{job.job_id}.json"
        atomic_write_json(
            job_file,
            snapshot_value({"schema_version": 1, "job": job}),
            sort_keys=True,
        )
        output_dir = self.experiment_root / "canonical-worker" / job.kind / job.job_id
        output_dir.mkdir(parents=True, exist_ok=True)
        history_artifact = self.artifact_store.root / self.artifacts.history_paths[job.history_id]
        query_artifact = (
            self.artifact_store.root / self.artifacts.query_paths[job.query_id]
            if job.kind == "query_eval"
            else None
        )
        command = build_worker_command(
            JobCommandContext(
                job_worker_command=self.job_worker_command,
                job=job,
                job_file=job_file,
                history_artifact_path=history_artifact,
                output_dir=output_dir,
                artifact_root=self.artifact_store.root,
                run_store_path=self.run_store.database_path,
                identity=self.identity,
                query_artifact_path=query_artifact,
                reuse_result_root=self.reuse_result_root,
                reuse_run_id=self.reuse_run_id,
            )
        )
        env = self._prepare_worker_env(job, history_artifact, output_dir)
        timeout = float(os.getenv("CANONICAL_JOB_TIMEOUT_SECONDS", "43200"))
        with (output_dir / "worker.log").open("w", encoding="utf-8") as log_handle:
            try:
                runtime = (
                    self.worker_runtime(job, env, history_artifact)
                    if self.worker_runtime
                    else nullcontext()
                )
                with runtime:
                    completed = subprocess.run(
                        command,
                        cwd=self.experiment_root,
                        env=env,
                        stdout=log_handle,
                        stderr=subprocess.STDOUT,
                        timeout=timeout,
                        check=False,
                    )
            except subprocess.TimeoutExpired:
                atomic_write_json(
                    output_dir / "outcome.json",
                    {"status": "failed", "failure_class": "job_timeout"},
                    sort_keys=True,
                )
                return HistoryQueryWorkerOutcome("failed")
        if completed.returncode == 0:
            return HistoryQueryWorkerOutcome("succeeded")
        outcome_file = output_dir / "outcome.json"
        if outcome_file.is_file():
            payload = json.loads(outcome_file.read_text(encoding="utf-8"))
            if str(payload.get("status", "failed")) == "blocked":
                return HistoryQueryWorkerOutcome("blocked")
        return HistoryQueryWorkerOutcome("failed")

    def _ensure_reused_history_loaded(self, history_id: str, env: Mapping[str, str]) -> None:
        with self._load_lock:
            if history_id in self._loaded_reused_histories:
                return
            self._milvus_releaser.ensure_loaded(
                env.get("MEM_EVAL_MILVUS_URI", ""),
                (
                    env.get("MEM_EVAL_MILVUS_COLLECTION", ""),
                    env.get("MEM_EVAL_MILVUS_COLLECTION_L0", ""),
                    env.get("MEM_EVAL_MILVUS_COLLECTION_L1", ""),
                ),
            )
            self._loaded_reused_histories.add(history_id)

    def _maybe_release_settled_history(self, job: EvaluationJob, _status: str) -> None:
        if self.artifacts is None or self.reuse_result_root or not release_milvus_enabled():
            return
        if not self.scheduler.is_history_settled(job.history_id):
            return
        with self._release_lock:
            if job.history_id in self._released_histories:
                return
            self._released_histories.add(job.history_id)
        namespace_run_id = resolve_storage_namespace_run_id(self.identity, self._reused_snapshot)
        env = self._job_environment(
            run_id=namespace_run_id,
            history_id=job.history_id,
            sample_id=self.artifacts.history_sample_ids[job.history_id],
            attempt=job.lease_epoch,
        )
        self._milvus_releaser.release(
            env.get("MEM_EVAL_MILVUS_URI", ""),
            (
                env.get("MEM_EVAL_MILVUS_COLLECTION", ""),
                env.get("MEM_EVAL_MILVUS_COLLECTION_L0", ""),
                env.get("MEM_EVAL_MILVUS_COLLECTION_L1", ""),
            ),
        )

    @staticmethod
    def _comparison_identity() -> Mapping[str, Any]:
        return comparison_identity()

    @staticmethod
    def _comparison_cutoffs() -> tuple[int, ...]:
        return comparison_cutoffs()

    @staticmethod
    def _job_environment(
        *,
        run_id: str,
        history_id: str,
        sample_id: int,
        attempt: int,
    ) -> dict[str, str]:
        return build_job_environment(
            JobEnvironmentSpec(
                run_id=run_id,
                history_id=history_id,
                sample_id=sample_id,
                attempt=attempt,
            )
        )

    def _collect_evaluations(self) -> list[QueryEvaluation]:
        return collect_evaluations(
            self.scheduler.jobs(),
            self.selections,
            self.artifact_store.root,
            cutoffs=self.cutoffs,
        )

    def _collect_add_metrics(self) -> dict[str, Any]:
        return collect_add_metrics(
            self.scheduler.jobs(),
            self.selections,
            self.experiment_root,
        )

    def _collect_reuse_metrics(self) -> dict[str, Any]:
        return collect_reuse_metrics(
            self.scheduler.jobs(),
            self.experiment_root,
            require_reused=bool(self.reuse_result_root),
        )

    def _collect_query_cost_metrics(self) -> dict[str, Any]:
        return collect_query_cost_metrics(
            self.scheduler.jobs(),
            self.artifact_store.root,
        )


def history_subset(
    selections: Mapping[str, SelectedBenchmarkBundle],
    history_ids: Sequence[str],
) -> dict[str, SelectedBenchmarkBundle]:
    """Filter materialized selections to an explicit non-empty subset of history IDs."""
    requested = {hid.strip() for hid in history_ids if hid.strip()}
    if not requested:
        raise CanonicalLauncherError("history subset must not be empty")
    available = {h.history_id for b in selections.values() for h in b.histories}
    missing = sorted(requested - available)
    if missing:
        raise CanonicalLauncherError(f"history is not selected: {', '.join(missing)}")

    result: dict[str, SelectedBenchmarkBundle] = {}
    for source_id, bundle in sorted(selections.items()):
        histories = tuple(h for h in bundle.histories if h.history_id in requested)
        if not histories:
            continue
        queries = tuple(q for q in bundle.queries if q.history_id in requested)
        q_hids = {q.history_id for q in queries}
        without = sorted(h.history_id for h in histories if h.history_id not in q_hids)
        if without:
            raise CanonicalLauncherError("selected history has no queries: " + ", ".join(without))
        selected_histories: dict[str, set[str]] = {}
        for query in queries:
            selected_histories.setdefault(query.raw_family, set()).add(query.history_id)
        diagnostics = replace(
            bundle.diagnostics,
            actual_query_count_by_family=dict(
                sorted(Counter(q.raw_family for q in queries).items())
            ),
            selected_history_count_by_family={
                fam: len(ids) for fam, ids in sorted(selected_histories.items())
            },
            selected_history_count=len(histories),
            history_reuse_count=0,
            capacity_failures=(),
        )
        result[source_id] = replace(
            bundle, histories=histories, queries=queries, diagnostics=diagnostics
        )
    return result


__all__ = [
    "CanonicalLauncher",
    "CanonicalLauncherConfig",
    "history_subset",
]
