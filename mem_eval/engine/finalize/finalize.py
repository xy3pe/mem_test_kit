"""Finalization workflow: run closing, summary/hash writing, and gateway metrics capture."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.engine.finalize.verify import (
    AttemptManifest,
    AttemptUnhealthy,
    AttemptValidation,
    AttemptValidationError,
    FinalizeError,
    HealthCheck,
    build_attempt_manifest,
    check_attempt_health,
    reason_for,
    sha256_file,
    temporal_record_is_valid,
    validate_sample_attempt,
    validate_scheduler_success,
)
from mem_eval.engine.run_status import verify_completed_run
from mem_eval.metrics.run_summary import summarize_run
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.canonical_artifacts import (
    freeze_canonical_artifacts,
    write_final_hashes,
)
from mem_eval.storage.run_store import RunStore, SchedulerSnapshot


@dataclass(frozen=True)
class GatewayMetricsConfig:
    """Optional gateway metrics and response-cache completeness requirements."""

    llm_metrics_url: str = ""
    llm_metrics_token: str = ""
    embedding_metrics_url: str = ""
    embedding_metrics_token: str = ""
    cache_metrics_url: str = ""
    cache_metrics_token: str = ""
    required_cache_mode: str = ""
    cache_wait_seconds: float = 300.0


@dataclass(frozen=True)
class FinalizeExperimentRequest:
    """Parameters governing the end-to-end experiment finalization workflow."""

    run_id: str
    expected_sample_ids: tuple[int, ...]
    experiment_root: str | Path
    dataset_path: str | Path
    commit: str
    deployment: str
    workers: int
    state_path: str | Path | None = None
    gateway_metrics: GatewayMetricsConfig = GatewayMetricsConfig()
    auto_publish: bool = False
    publish_script: str | Path | None = None
    poll_seconds: float = 60.0


def _find_finalize_stage(
    stage_states: tuple[Any, ...],
    sample_id: int,
    attempt: int,
) -> Any:
    for item in stage_states:
        matches = (
            item.sample_id == sample_id
            and item.sample_attempt == attempt
            and item.stage_name == "sample.finalize"
        )
        if matches:
            return item
    return None


def finalize_run(
    store: RunStore,
    artifacts: ArtifactStore,
    run_id: str,
    expected_sample_ids: tuple[int, ...],
) -> Mapping[str, Any]:
    """Close a terminal run only when every expected sample is accepted."""
    snapshot = store.scheduler_snapshot(run_id)
    if not snapshot.terminal:
        raise FinalizeError(
            "run scheduler is not terminal: "
            f"state={snapshot.schedule.state} queued={snapshot.queued} "
            f"running={snapshot.running}"
        )
    expected = tuple(sorted(set(expected_sample_ids)))
    validate_scheduler_success(store, run_id, expected, snapshot=snapshot)
    succeeded_tasks = [
        task for task in store.list_tasks(run_id, "succeeded") if task.kind == "longmemeval.sample"
    ]
    succeeded_ids = {task.sample_id for task in succeeded_tasks}
    missing = [sample_id for sample_id in expected if sample_id not in succeeded_ids]
    if missing:
        raise FinalizeError(f"completed run is missing samples: {missing}")

    stage_states = store.list_stage_states(run_id)
    for sample_id in expected:
        candidates = [task for task in succeeded_tasks if task.sample_id == sample_id]
        if len(candidates) != 1:
            raise FinalizeError(f"sample {sample_id} has {len(candidates)} accepted attempts")
        state = _find_finalize_stage(stage_states, sample_id, candidates[0].sample_attempt)
        if state is None or state.result is None or len(state.result.artifacts) != 1:
            raise FinalizeError(f"sample {sample_id} has no canonical finalize artifact")
        artifacts.read_json(state.result.artifacts[0])

    store.set_run_status(run_id, "completed")
    return {
        "run_id": run_id,
        "samples": len(expected),
        "state": "completed",
        "job_statuses": {
            "queued": snapshot.queued,
            "running": snapshot.running,
            "succeeded": snapshot.succeeded,
            "failed": snapshot.failed,
            "blocked": snapshot.blocked,
            "cancelled": snapshot.cancelled,
        },
    }


def _scheduler_status_payload(snapshot: SchedulerSnapshot) -> dict[str, Any]:
    return {
        "run_id": snapshot.schedule.run_id,
        "schedule": asdict(snapshot.schedule),
        "terminal": snapshot.terminal,
        "queued": snapshot.queued,
        "running": snapshot.running,
        "succeeded": snapshot.succeeded,
        "failed": snapshot.failed,
        "blocked": snapshot.blocked,
        "cancelled": snapshot.cancelled,
    }


def wait_for_scheduler_terminal(
    store: RunStore,
    run_id: str,
    experiment_root: str | Path,
    *,
    poll_seconds: float = 60.0,
) -> SchedulerSnapshot:
    """Poll the scheduler until terminal, recovering expired leases on each cycle."""
    if poll_seconds <= 0:
        raise ValueError("poll_seconds must be positive")
    runtime = Path(experiment_root) / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    log_path = runtime / "finalizer.log"
    while True:
        recovered = store.recover_expired_scheduler_jobs(run_id)
        atomic_write_json(runtime / "scheduler_recover.json", {"recovered": recovered})
        snapshot = store.scheduler_snapshot(run_id)
        atomic_write_json(runtime / "scheduler_status.json", _scheduler_status_payload(snapshot))
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(
                f"{datetime.now().astimezone().isoformat()} "
                f"terminal={str(snapshot.terminal).lower()} "
                f"state={snapshot.schedule.state} queued={snapshot.queued} "
                f"running={snapshot.running} succeeded={snapshot.succeeded} "
                f"failed={snapshot.failed} blocked={snapshot.blocked} "
                f"cancelled={snapshot.cancelled}\n"
            )
        if snapshot.terminal:
            return snapshot
        time.sleep(poll_seconds)


def _strict_summary(summary: Mapping[str, Any], expected: int) -> None:
    incomplete_buckets = (
        summary.get("failed"),
        summary.get("blocked"),
        summary.get("invalid"),
        summary.get("missing"),
    )
    if summary.get("valid") != expected or any(incomplete_buckets):
        raise FinalizeError(
            "stage summary is not strictly complete: "
            f"valid={summary.get('valid')} expected={expected} "
            f"failed={len(summary.get('failed') or [])} "
            f"blocked={len(summary.get('blocked') or [])} "
            f"invalid={len(summary.get('invalid') or [])} "
            f"missing={len(summary.get('missing') or [])}"
        )


def _cache_is_complete(payload: Mapping[str, Any]) -> bool:
    cache = payload.get("cache") or {}
    conditions = (
        cache.get("mode") == "read-write-required",
        cache.get("required") is True,
        cache.get("complete") is True,
        int(cache.get("pending_writes") or 0) == 0,
        int(cache.get("read_errors") or 0) == 0,
        int(cache.get("write_dropped") or 0) == 0,
        int(cache.get("write_errors") or 0) == 0,
        cache.get("balanced") is True,
    )
    return all(conditions)


def capture_gateway_metrics(
    metrics_url: str,
    token: str,
    output_path: str | Path,
) -> Mapping[str, Any]:
    """Fetch one gateway metrics JSON document and write it atomically."""
    response = httpx.get(
        metrics_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=5.0,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("gateway metrics must be a JSON object")
    atomic_write_json(output_path, payload)
    return payload


def require_complete_response_cache(
    metrics_url: str,
    token: str,
    output_path: str | Path,
    *,
    wait_seconds: float = 300.0,
    poll_seconds: float = 5.0,
) -> Mapping[str, Any]:
    """Wait until the required gateway response cache reports balanced completion."""
    if wait_seconds <= 0 or poll_seconds <= 0:
        raise ValueError("cache wait and poll intervals must be positive")
    deadline = time.monotonic() + wait_seconds
    last: Mapping[str, Any] = {}
    while True:
        try:
            payload = capture_gateway_metrics(metrics_url, token, output_path)
            last = payload
            if _cache_is_complete(payload):
                return payload
        except (httpx.HTTPError, ValueError):
            pass
        if time.monotonic() >= deadline:
            raise FinalizeError(f"required response cache is not complete: {last}")
        time.sleep(poll_seconds)


def _update_nightly_state(request: FinalizeExperimentRequest, status: str) -> None:
    if request.state_path is None:
        return
    state_path = Path(request.state_path)
    previous: dict[str, Any] = {}
    if state_path.is_file():
        loaded = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            previous = loaded
    previous.update(
        {
            "updated_at": datetime.now().astimezone().isoformat(),
            "status": status,
            "commit": request.commit,
            "deploy": request.deployment,
            "result": str(Path(request.experiment_root).resolve()),
            "scheduler_max_workers": request.workers,
            "run_id": request.run_id,
            "attempt_id": int(os.getenv("ATTEMPT_ID", "1")),
            "attempt_kind": os.getenv("ATTEMPT_KIND", ""),
            "run_date": os.getenv("RUN_DATE", ""),
            "run_label": os.getenv("RUN_LABEL", ""),
            "kit_commit": os.getenv("KIT_COMMIT", ""),
            "sut_commit": os.getenv("SUT_COMMIT", request.commit),
            "release_contract_sha256": os.getenv("RELEASE_CONTRACT_SHA256", ""),
            "method_fingerprint": os.getenv("METHOD_FINGERPRINT", ""),
            "runtime_deployment_id": os.getenv("RUNTIME_DEPLOYMENT_ID", ""),
            "llm_policy_revision": os.getenv("LLM_POLICY_REVISION", ""),
            "embedding_policy_revision": os.getenv("EMBEDDING_POLICY_REVISION", ""),
            "identity_file": os.getenv("IDENTITY_FILE", ""),
        }
    )
    atomic_write_json(state_path, previous)


def _stop_runtime_processes(experiment_root: str | Path) -> None:
    runtime = Path(experiment_root) / "runtime"
    for name in ("llm_gateway.pid", "embedding_gateway.pid", "redis.pid"):
        path = runtime / name
        with suppress(FileNotFoundError, ProcessLookupError, ValueError):
            pid = int(path.read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGTERM)


def _capture_gateway_and_cache_metrics(runtime: Path, config: GatewayMetricsConfig) -> None:
    metric_errors: dict[str, str] = {}
    targets = (
        ("llm", config.llm_metrics_url, config.llm_metrics_token, "llm_gateway_metrics.json"),
        (
            "embedding",
            config.embedding_metrics_url,
            config.embedding_metrics_token,
            "embedding_gateway_metrics.json",
        ),
    )
    for name, url, token, filename in targets:
        if not url:
            continue
        try:
            capture_gateway_metrics(url, token, runtime / filename)
        except (httpx.HTTPError, ValueError) as exc:
            if name == "llm" and config.required_cache_mode == "read-write-required":
                raise FinalizeError(f"required LLM gateway metrics unavailable: {exc}") from exc
            metric_errors[name] = str(exc)
    if metric_errors:
        atomic_write_json(runtime / "gateway_metrics_errors.json", metric_errors)
    if config.required_cache_mode == "read-write-required":
        if not config.cache_metrics_url:
            raise FinalizeError("required response cache has no metrics endpoint")
        require_complete_response_cache(
            config.cache_metrics_url,
            config.cache_metrics_token,
            runtime / "llm_gateway_metrics.json",
            wait_seconds=config.cache_wait_seconds,
        )


def _run_auto_publish(exp: Path, runtime: Path, publish_script: str | Path | None) -> None:
    if publish_script is None or not Path(publish_script).is_file():
        (runtime / "GITCODE_PUBLISH_FAILED").touch()
        return
    with (runtime / "gitcode_publish.log").open("w", encoding="utf-8") as handle:
        completed = subprocess.run(
            [str(publish_script), str(exp)],
            stdout=handle,
            stderr=subprocess.STDOUT,
            check=False,
        )
    if completed.returncode != 0:
        (runtime / "GITCODE_PUBLISH_FAILED").touch()


def _mark_experiment_failed(store: RunStore, request: FinalizeExperimentRequest, exp: Path) -> None:
    (exp / "EXPERIMENT_FAILED").touch()
    with suppress(Exception):
        store.set_run_status(request.run_id, "failed")
    with suppress(Exception):
        _update_nightly_state(request, status="failed")


def finalize_experiment(
    store: RunStore,
    artifacts: ArtifactStore,
    request: FinalizeExperimentRequest,
) -> Mapping[str, Any]:
    """Wait for terminal scheduler state, verify run integrity, freeze artifacts, and seal."""
    exp = Path(request.experiment_root)
    runtime = exp / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "finalizer.pid").write_text(f"{os.getpid()}\n", encoding="ascii")
    try:
        snapshot = wait_for_scheduler_terminal(
            store, request.run_id, exp, poll_seconds=request.poll_seconds
        )
        expected = tuple(sorted(set(request.expected_sample_ids)))
        validate_scheduler_success(store, request.run_id, expected, snapshot=snapshot)
        summary = summarize_run(
            exp,
            request.dataset_path,
            request.expected_sample_ids,
            request.run_id,
            tasks=store.list_tasks(request.run_id),
        )
        _strict_summary(summary, len(expected))
        verification = verify_completed_run(
            store, artifacts, request.run_id, request.expected_sample_ids
        )
        atomic_write_json(runtime / "run_store_verification.json", verification)
        if verification.get("ok") is not True:
            raise FinalizeError("RunStore verification failed")

        _capture_gateway_and_cache_metrics(runtime, request.gateway_metrics)

        canonical = freeze_canonical_artifacts(exp, request.expected_sample_ids)
        finalized = dict(
            finalize_run(store, artifacts, request.run_id, request.expected_sample_ids)
        )
        finalized["canonical_samples"] = canonical["canonical_samples"]
        finalized["final_hashes"] = write_final_hashes(
            exp,
            (
                "runtime/stage_summary.json",
                "runtime/manifest.txt",
                "runtime/code_hashes.txt",
                "runtime/canonical_artifact_manifest.json",
            ),
        )
        _update_nightly_state(request, status="complete")
        (exp / "LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE").touch()
        (exp / "EXPERIMENT_COMPLETE").touch()
        (exp / "EXPERIMENT_FAILED").unlink(missing_ok=True)
        atomic_write_json(runtime / "scheduler_finalize.json", finalized)
        if request.auto_publish:
            _run_auto_publish(exp, runtime, request.publish_script)
        return finalized
    except Exception:
        _mark_experiment_failed(store, request, exp)
        raise
    finally:
        _stop_runtime_processes(exp)


__all__ = [
    "AttemptManifest",
    "AttemptUnhealthy",
    "AttemptValidation",
    "AttemptValidationError",
    "FinalizeError",
    "FinalizeExperimentRequest",
    "GatewayMetricsConfig",
    "HealthCheck",
    "build_attempt_manifest",
    "capture_gateway_metrics",
    "check_attempt_health",
    "finalize_experiment",
    "finalize_run",
    "reason_for",
    "require_complete_response_cache",
    "sha256_file",
    "temporal_record_is_valid",
    "validate_sample_attempt",
    "validate_scheduler_success",
    "wait_for_scheduler_terminal",
]
