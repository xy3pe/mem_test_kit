"""Thin operational CLI for the Mem2 LLM and embedding Gateways."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import tempfile
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import httpx

from evaluation.control.campaign import (
    CampaignPolicy,
    CampaignRun,
    CampaignPlan,
    CampaignRejection,
    apply_campaign_plan,
    plan_campaign,
)
from evaluation.control.doctor import RunDoctor
from evaluation.control.finalize import finalize_experiment
from evaluation.control.memory_store_lifecycle import (
    MemoryStoreLifecycle,
    MemoryStoreLifecycleError,
)
from evaluation.control.run_status import (
    SampleBlocked,
    SampleNotComplete,
    SamplePendingVerification,
    accept_completed_sample,
    export_completed_sample,
    run_status,
    verify_completed_run,
)
from evaluation.control.sample_pipeline import sample_task_payload_sha256
from evaluation.control.scheduler import (
    Scheduler,
    SchedulerJob,
    SchedulerLeaseConflict,
    SchedulerQueueFull,
    SchedulerStateConflict,
)
from evaluation.storage.artifact_store import ArtifactStore
from evaluation.storage.run_store import RunStore, RunStoreError
from evaluation.sut.backend_clients import open_memory_store_backends
from gateway.config import (
    ConfigError,
    GatewayManifestProvider,
    load_embedding_config,
    load_gateway_manifest,
    load_llm_config,
)
from gateway.shared import atomic_write_json, read_json_file


def _request_json(
    method: str,
    url: str,
    *,
    token: str = "",
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any]]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(timeout=timeout) as client:
        response = client.request(method, url, headers=headers)
    try:
        payload = response.json()
    except ValueError:
        payload = {"error": {"message": response.text[:500]}}
    if not isinstance(payload, dict):
        payload = {"error": {"message": "Gateway returned non-object JSON"}}
    return response.status_code, payload


def _provider_names(target: str) -> tuple[str, ...]:
    if target == "all":
        return ("llm", "embedding")
    if target not in {"llm", "embedding"}:
        raise ValueError("provider must be llm, embedding, or all")
    return (target,)


def gateway_status(
    providers: Mapping[str, GatewayManifestProvider],
    targets: tuple[str, ...],
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name in targets:
        provider = providers[name]
        try:
            health_status, health = _request_json("GET", f"{provider.url}/health")
            metrics_status, metrics = _request_json(
                "GET",
                f"{provider.url}/metrics",
                token=provider.local_tokens[0],
            )
            result[name] = {
                "url": provider.url,
                "health_http_status": health_status,
                "metrics_http_status": metrics_status,
                "health": health,
                "metrics": metrics,
            }
        except httpx.HTTPError as exc:
            result[name] = {
                "url": provider.url,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
    return result


def _wait_for_revision(
    provider: GatewayManifestProvider,
    revision: int,
    timeout_seconds: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    last: dict[str, Any] = {}
    while True:
        try:
            status, last = _request_json("GET", f"{provider.url}/health")
            if status == 200 and last.get("revision") == revision:
                return last
        except httpx.HTTPError as exc:
            last = {"error_type": type(exc).__name__, "error": str(exc)}
        if time.monotonic() >= deadline:
            raise ConfigError(
                f"revision {revision} was not applied within {timeout_seconds}s: {last}"
            )
        time.sleep(0.25)


def publish_provider_config(
    provider: GatewayManifestProvider,
    candidate_file: str | Path,
) -> tuple[int, dict[str, Any]]:
    raw = read_json_file(candidate_file)
    if not isinstance(raw, dict):
        raise ConfigError("candidate config must be a JSON object")
    if provider.name == "llm":
        candidate = load_llm_config(candidate_file)
    else:
        candidate = load_embedding_config(candidate_file)
    expected = load_llm_config if provider.name == "llm" else load_embedding_config

    destination = provider.config_file
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock_path = destination.with_suffix(destination.suffix + ".lock")
    with lock_path.open("a", encoding="utf-8") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        if destination.exists():
            current = expected(destination)
            if candidate.revision <= current.revision:
                raise ConfigError(
                    f"config revision must increase: current={current.revision} "
                    f"candidate={candidate.revision}"
                )
        atomic_write_json(destination, raw)
    return candidate.revision, raw


def drain_gateways(
    providers: Mapping[str, GatewayManifestProvider],
    targets: tuple[str, ...],
    timeout_seconds: float,
) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for name in targets:
        provider = providers[name]
        try:
            status, payload = _request_json(
                "POST",
                f"{provider.url}/admin/drain?timeout_seconds={timeout_seconds:g}",
                token=provider.local_tokens[0],
                timeout=timeout_seconds + 5.0,
            )
            results[name] = {"http_status": status, **payload}
        except httpx.HTTPError as exc:
            results[name] = {
                "ok": False,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
    return results


def _validate_candidate_payload(provider: str, payload: dict[str, Any]) -> None:
    parser = load_llm_config if provider == "llm" else load_embedding_config
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", delete=False, encoding="utf-8"
    ) as candidate:
        json.dump(payload, candidate)
        candidate_path = Path(candidate.name)
    try:
        parser(candidate_path)
    finally:
        candidate_path.unlink(missing_ok=True)


def scale_provider_concurrency(
    provider: GatewayManifestProvider,
    max_upstream_concurrency: int,
) -> tuple[int, dict[str, Any]]:
    if max_upstream_concurrency <= 0:
        raise ConfigError("max_upstream_concurrency must be positive")
    expected = load_llm_config if provider.name == "llm" else load_embedding_config
    destination = provider.config_file
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock_path = destination.with_suffix(destination.suffix + ".lock")
    with lock_path.open("a", encoding="utf-8") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = expected(destination)
        raw = read_json_file(destination)
        if not isinstance(raw, dict):
            raise ConfigError("published config must be a JSON object")
        raw["max_upstream_concurrency"] = max_upstream_concurrency
        raw["revision"] = current.revision + 1
        _validate_candidate_payload(provider.name, raw)
        atomic_write_json(destination, raw)
    return int(raw["revision"]), raw


def _memory_store_roots(values: list[str] | None) -> tuple[Path, ...]:
    raw = values or [
        item for item in os.getenv("MEMORY_STORE_ROOTS", "").split(",") if item
    ]
    if not raw:
        raise ValueError(
            "memory-store roots are required via --root or MEMORY_STORE_ROOTS"
        )
    return tuple(Path(item).expanduser().resolve() for item in raw)


def _run_store_roots(
    roots: tuple[Path, ...],
) -> tuple[tuple[Path, RunStore, ArtifactStore], ...]:
    discovered: dict[Path, tuple[Path, RunStore, ArtifactStore]] = {}
    for root in roots:
        direct = root / "runtime/run_store.sqlite3"
        candidates = [direct] if direct.is_file() else root.rglob("run_store.sqlite3")
        for database in candidates:
            if not database.is_file() or database.parent.name != "runtime":
                continue
            result_root = database.parent.parent.resolve()
            discovered[result_root] = (
                result_root,
                RunStore(database),
                ArtifactStore(result_root / "artifacts"),
            )
    return tuple(discovered[key] for key in sorted(discovered))


def _memory_store_inventory(roots: tuple[Path, ...]) -> dict[str, Any]:
    discovered = _run_store_roots(roots)
    active_ids = {
        memory_store_id
        for _result_root, store, _artifacts in discovered
        for memory_store_id, _run_id, _purpose
        in store.list_active_memory_store_references()
    }
    items: list[dict[str, Any]] = []
    totals: dict[str, int] = {}
    for result_root, store, artifacts in discovered:
        lifecycle = MemoryStoreLifecycle(store, artifacts)
        for run in store.list_runs():
            for record in lifecycle.list_records(run.run_id):
                manifest = record.manifest
                if record.deletion_state == "deleted":
                    status = "deleted"
                elif record.deletion_state == "delete_failed":
                    status = "delete_failed"
                elif manifest is None:
                    status = "incomplete"
                elif record.allocation.memory_store_id in active_ids:
                    status = "active"
                else:
                    status = manifest.status().value
                totals[status] = totals.get(status, 0) + 1
                allocation = record.allocation
                measurements = manifest.measurements if manifest else None
                items.append(
                    {
                        "memory_store_id": allocation.memory_store_id,
                        "run_id": allocation.run_id,
                        "sample_id": allocation.sample_id,
                        "sample_attempt": allocation.sample_attempt,
                        "purpose": allocation.purpose,
                        "status": status,
                        "active": allocation.memory_store_id in active_ids,
                        "result_root": str(result_root),
                        "manifest_path": record.manifest_artifact_path,
                        "redis": {
                            "database": allocation.redis.database,
                            "scope_prefix": allocation.redis.scope_prefix,
                            "object_count": (
                                measurements.redis.object_count
                                if measurements else None
                            ),
                            "storage_bytes": (
                                measurements.redis.storage_bytes
                                if measurements else None
                            ),
                        },
                        "elasticsearch": {
                            "object_count": (
                                measurements.elasticsearch.object_count
                                if measurements else None
                            ),
                            "storage_bytes": (
                                measurements.elasticsearch.storage_bytes
                                if measurements else None
                            ),
                        },
                        "milvus": {
                            "object_count": (
                                measurements.milvus.object_count
                                if measurements else None
                            ),
                            "storage_bytes": (
                                measurements.milvus.storage_bytes
                                if measurements else None
                            ),
                        },
                    }
                )
    return {
        "total": len(items),
        "statuses": totals,
        "redis_aof": _redis_aof_storage(),
        "stores": items,
    }


def _redis_aof_storage() -> dict[str, Any]:
    raw = os.getenv("REDIS_DATA_DIR", "").strip()
    if not raw:
        return {"path": "", "status": "unconfigured", "storage_bytes": None}
    root = Path(raw).expanduser().resolve()
    if not root.is_dir():
        return {"path": str(root), "status": "missing", "storage_bytes": None}
    size = sum(
        path.stat().st_size
        for path in root.rglob("*")
        if path.is_file()
    )
    return {"path": str(root), "status": "measured", "storage_bytes": size}


def _read_expected_samples(path: str | Path) -> tuple[int, ...]:
    try:
        values = tuple(
            int(line.strip())
            for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    except ValueError as exc:
        raise ValueError("expected samples file must contain integers") from exc
    if not values:
        raise ValueError("expected samples file must not be empty")
    return tuple(dict.fromkeys(values))


def _parse_sample_list(raw: str) -> tuple[int, ...]:
    try:
        values = tuple(int(item.strip()) for item in raw.split(",") if item.strip())
    except ValueError as exc:
        raise ValueError("sample list must contain comma-separated integers") from exc
    return values


def _sample_payload_hashes(
    data: str,
    sample_ids: tuple[int, ...],
    scope_org: str,
) -> dict[int, str]:
    from evaluation.benchmark.longmemeval_adapter import LongMemEvalDataset
    dataset = LongMemEvalDataset(
        data,
        samples=sample_ids,
        scope_org=scope_org,
        granularity="dialogue_turn",
        top_k=200,
        answer_cutoff=50,
        answer_cutoffs=(50, 10, 20),
        infer=True,
        dialogue_turn_max_chars=4096,
    )
    queries = dataset.queries()
    if len(queries) != len(sample_ids):
        raise ValueError("sample query count does not match scheduler sample count")

    seeds_by_scope: dict[tuple[str, str], list] = {}
    for seed in dataset.seeds():
        seeds_by_scope.setdefault(
            (seed.scope.org, seed.scope.user), []
        ).append(seed)

    hashes: dict[int, str] = {}
    for sample_id, query in zip(sample_ids, queries, strict=True):
        seeds = seeds_by_scope.get((query.scope.org, query.scope.user), [])
        if not seeds:
            raise ValueError(f"sample payload hash found no seeds for sample {sample_id}")
        hashes[sample_id] = sample_task_payload_sha256(sample_id, query, seeds)
    return hashes


def _find_memory_store(
    roots: tuple[Path, ...], memory_store_id: str
):
    for _result_root, store, artifacts in _run_store_roots(roots):
        lifecycle = MemoryStoreLifecycle(store, artifacts)
        for run in store.list_runs():
            for record in lifecycle.list_records(run.run_id):
                if record.allocation.memory_store_id != memory_store_id:
                    continue
                return store, lifecycle, record
    raise ValueError(f"unknown memory store: {memory_store_id}")


def _scheduler_payload(scheduler: Scheduler) -> dict[str, Any]:
    snapshot = scheduler.status()
    return {
        "run_id": scheduler.run_id,
        "state": snapshot.state,
        "terminal": snapshot.terminal,
        "max_workers": snapshot.max_workers,
        "queue_limit": snapshot.schedule.queue_limit,
        "priority": snapshot.schedule.priority,
        "max_attempts": snapshot.schedule.max_attempts,
        "queued": snapshot.queued,
        "running": snapshot.running,
        "succeeded": snapshot.succeeded,
        "failed": snapshot.failed,
        "blocked": snapshot.blocked,
        "cancelled": snapshot.cancelled,
    }


def _scheduler_main(args: argparse.Namespace) -> int:
    store = RunStore(args.run_store)
    if args.scheduler_command == "init":
        existing = store.get_run(args.run_id)
        if existing is None:
            store.register_run(
                args.run_id,
                args.method_fingerprint,
                args.deployment_id,
                args.run_attempt_id,
            )
        elif (
            existing.method_fingerprint != args.method_fingerprint
            or existing.deployment_id != args.deployment_id
            or existing.attempt_id != args.run_attempt_id
        ):
            raise ValueError("scheduler run identity differs from RunStore")

    scheduler = Scheduler(store, args.run_id)
    if args.scheduler_command in {"init", "configure"}:
        scheduler.configure(
            max_workers=args.max_workers,
            queue_limit=args.queue_limit,
            priority=args.priority,
            max_attempts=args.max_attempts,
        )
        payload = _scheduler_payload(scheduler)
    elif args.scheduler_command == "enqueue":
        sample_ids = _read_expected_samples(args.samples_file)
        result = scheduler.enqueue(
            sample_ids,
            payload_sha256=_sample_payload_hashes(
                args.data,
                sample_ids,
                args.scope_org,
            ),
            tail_sample_ids=_parse_sample_list(args.tail_samples),
        )
        payload = {"created": result.created}
    elif args.scheduler_command == "claim":
        job = scheduler.claim(
            args.worker_id,
            lease_seconds=args.lease_seconds,
        )
        print(json.dumps(None if job is None else asdict(job), sort_keys=True))
        return 0 if job is not None else 1
    elif args.scheduler_command == "finish":
        raw = json.loads(Path(args.job_file).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("job file must contain a JSON object")
        job = SchedulerJob(**raw)
        if job.run_id != args.run_id:
            raise ValueError("job run_id does not match --run-id")
        result = scheduler.finish(
            job,
            status=args.status,
            failure_class=args.failure_class,
        )
        payload = asdict(result)
    elif args.scheduler_command == "pause":
        scheduler.pause()
        payload = _scheduler_payload(scheduler)
    elif args.scheduler_command == "drain":
        scheduler.drain()
        payload = _scheduler_payload(scheduler)
    elif args.scheduler_command == "cancel":
        scheduler.cancel()
        payload = _scheduler_payload(scheduler)
    elif args.scheduler_command == "resume":
        scheduler.resume()
        payload = _scheduler_payload(scheduler)
    elif args.scheduler_command == "status":
        payload = _scheduler_payload(scheduler)
    elif args.scheduler_command == "recover":
        payload = {"recovered": scheduler.recover_expired()}
    elif args.scheduler_command == "finalize":
        payload = dict(
            finalize_experiment(
                store,
                ArtifactStore(args.artifact_root),
                args.run_id,
                _read_expected_samples(args.expected_samples),
                experiment_root=args.experiment_root,
                dataset_path=args.dataset,
                state_path=args.state,
                commit=args.commit,
                deployment=args.deployment,
                workers=args.workers,
                llm_metrics_url=args.llm_metrics_url,
                llm_metrics_token=args.llm_metrics_token,
                embedding_metrics_url=args.embedding_metrics_url,
                embedding_metrics_token=args.embedding_metrics_token,
                cache_metrics_url=args.llm_metrics_url,
                cache_metrics_token=args.llm_metrics_token,
                required_cache_mode=args.required_cache_mode,
                auto_publish=args.auto_publish,
                publish_script=args.publish_script,
                poll_seconds=args.poll_seconds,
                cache_wait_seconds=args.cache_wait_seconds,
            )
        )
    else:
        raise ValueError(f"unknown scheduler command: {args.scheduler_command}")
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def _load_campaign_runs(path: str | Path) -> tuple[CampaignRun, ...]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    items = raw.get("runs") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError("campaign runs file must contain a runs list")
    runs: list[CampaignRun] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("campaign run entries must be JSON objects")
        try:
            cache_hit = item.get("cache_hit_estimate")
            runs.append(
                CampaignRun(
                    run_id=str(item["run_id"]),
                    priority=int(item["priority"]),
                    requested_workers=int(item["requested_workers"]),
                    cache_ready=bool(item["cache_ready"]),
                    cache_hit_estimate=None if cache_hit is None else float(cache_hit),
                    cold_cache_authorized=bool(
                        item.get("cold_cache_authorized", False)
                    ),
                    llm_gateway_url=str(item["llm_gateway_url"]),
                    embedding_gateway_url=str(item["embedding_gateway_url"]),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid campaign run entry: {exc}") from exc
    return tuple(runs)


def _campaign_plan_payload(plan: CampaignPlan) -> dict[str, Any]:
    return {
        "admitted": [asdict(item) for item in plan.admitted],
        "rejected": [asdict(item) for item in plan.rejected],
        "per_run_workers": dict(plan.per_run_workers),
        "total_workers": plan.total_workers,
        "gateways": dict(plan.gateways),
    }


def _campaign_main(args: argparse.Namespace) -> int:
    if args.campaign_command == "plan":
        plan = plan_campaign(
            _load_campaign_runs(args.runs_file),
            CampaignPolicy(
                max_active_runs=args.max_active_runs,
                total_workers=args.total_workers,
            ),
        )
        print(
            json.dumps(
                _campaign_plan_payload(plan),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    raw = json.loads(Path(args.plan_file).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("campaign plan must be a JSON object")
    plan = CampaignPlan(
        admitted=tuple(CampaignRun(**item) for item in raw.get("admitted", [])),
        rejected=tuple(
            CampaignRejection(**item) for item in raw.get("rejected", [])
        ),
        per_run_workers=raw["per_run_workers"],
        total_workers=int(raw["total_workers"]),
        gateways=raw["gateways"],
    )
    stores: dict[str, RunStore] = {}
    for value in args.run_store:
        run_id, separator, path = value.partition("=")
        if not separator or not run_id or not path:
            raise ValueError("--run-store must be RUN_ID=PATH")
        if run_id in stores:
            raise ValueError(f"duplicate --run-store for {run_id}")
        stores[run_id] = RunStore(path)
    apply_campaign_plan(plan, stores)
    print(
        json.dumps(
            {
                "applied": True,
                "per_run_workers": dict(plan.per_run_workers),
                "total_workers": plan.total_workers,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    resources = parser.add_subparsers(dest="command", required=True)
    gateway = resources.add_parser("gateway")
    gateway_commands = gateway.add_subparsers(dest="gateway_command", required=True)

    status = gateway_commands.add_parser("status")
    status.add_argument("--manifest", required=True)
    status.add_argument("--provider", choices=("llm", "embedding", "all"), default="all")
    status.add_argument("--wait-seconds", type=float, default=0.0)
    status.add_argument("--revision", type=int)

    config = gateway_commands.add_parser("config")
    config.add_argument("provider", choices=("llm", "embedding"))
    config.add_argument("--manifest", required=True)
    config.add_argument("--file", required=True)
    config.add_argument("--wait-seconds", type=float, default=10.0)

    scale = gateway_commands.add_parser("scale")
    scale.add_argument("provider", choices=("llm", "embedding"))
    scale.add_argument("--manifest", required=True)
    scale.add_argument("--max-upstream-concurrency", type=int, required=True)
    scale.add_argument("--wait-seconds", type=float, default=10.0)

    drain = gateway_commands.add_parser("drain")
    drain.add_argument("target", choices=("llm", "embedding", "all"))
    drain.add_argument("--manifest", required=True)
    drain.add_argument("--timeout-seconds", type=float, default=30.0)

    run = resources.add_parser("run")
    run_commands = run.add_subparsers(dest="run_command", required=True)
    run_status_parser = run_commands.add_parser("status")
    run_status_parser.add_argument("--run-store", required=True)
    run_status_parser.add_argument("--run-id", required=True)
    run_status_parser.add_argument("--sample-id", type=int)
    set_status = run_commands.add_parser("set-status")
    set_status.add_argument("--run-store", required=True)
    set_status.add_argument("--run-id", required=True)
    set_status.add_argument(
        "--status", choices=("pending", "running", "completed", "failed", "paused"),
        required=True,
    )
    export = run_commands.add_parser("export-sample")
    export.add_argument("--run-store", required=True)
    export.add_argument("--artifact-root", required=True)
    export.add_argument("--run-id", required=True)
    export.add_argument("--sample-id", type=int, required=True)
    export.add_argument("--output-dir", required=True)
    accept = run_commands.add_parser("accept-sample")
    accept.add_argument("--run-store", required=True)
    accept.add_argument("--artifact-root", required=True)
    accept.add_argument("--run-id", required=True)
    accept.add_argument("--sample-id", type=int, required=True)
    accept.add_argument("--sample-attempt", type=int, required=True)
    accept.add_argument("--output-dir", required=True)
    verify = run_commands.add_parser("verify")
    verify.add_argument("--run-store", required=True)
    verify.add_argument("--artifact-root", required=True)
    verify.add_argument("--run-id", required=True)
    verify.add_argument("--expected-samples", required=True)

    scheduler = resources.add_parser("scheduler")
    scheduler_commands = scheduler.add_subparsers(
        dest="scheduler_command", required=True
    )
    initialized = scheduler_commands.add_parser("init")
    initialized.add_argument("--run-store", required=True)
    initialized.add_argument("--run-id", required=True)
    initialized.add_argument("--method-fingerprint", required=True)
    initialized.add_argument("--deployment-id", required=True)
    initialized.add_argument("--run-attempt-id", required=True)
    initialized.add_argument("--max-workers", type=int, required=True)
    initialized.add_argument("--queue-limit", type=int, required=True)
    initialized.add_argument("--priority", type=int, default=100)
    initialized.add_argument("--max-attempts", type=int, required=True)

    configured = scheduler_commands.add_parser("configure")
    configured.add_argument("--run-store", required=True)
    configured.add_argument("--run-id", required=True)
    configured.add_argument("--max-workers", type=int, required=True)
    configured.add_argument("--queue-limit", type=int, required=True)
    configured.add_argument("--priority", type=int, default=100)
    configured.add_argument("--max-attempts", type=int, required=True)

    enqueued = scheduler_commands.add_parser("enqueue")
    enqueued.add_argument("--run-store", required=True)
    enqueued.add_argument("--run-id", required=True)
    enqueued.add_argument("--data", required=True)
    enqueued.add_argument("--samples-file", required=True)
    enqueued.add_argument("--scope-org", required=True)
    enqueued.add_argument("--tail-samples", default="")

    claim = scheduler_commands.add_parser("claim")
    claim.add_argument("--run-store", required=True)
    claim.add_argument("--run-id", required=True)
    claim.add_argument("--worker-id", required=True)
    claim.add_argument("--lease-seconds", type=float, required=True)

    finished = scheduler_commands.add_parser("finish")
    finished.add_argument("--run-store", required=True)
    finished.add_argument("--job-file", required=True)
    finished.add_argument(
        "--status",
        choices=("succeeded", "failed", "blocked", "cancelled"),
        required=True,
    )
    finished.add_argument("--failure-class", default="")

    for command in ("pause", "drain", "cancel", "resume", "status"):
        command_parser = scheduler_commands.add_parser(command)
        command_parser.add_argument("--run-store", required=True)
        command_parser.add_argument("--run-id", required=True)

    recovered = scheduler_commands.add_parser("recover")
    recovered.add_argument("--run-store", required=True)
    recovered.add_argument("--run-id", required=True)

    finalized = scheduler_commands.add_parser("finalize")
    finalized.add_argument("--run-store", required=True)
    finalized.add_argument("--artifact-root", required=True)
    finalized.add_argument("--run-id", required=True)
    finalized.add_argument("--expected-samples", required=True)
    finalized.add_argument("--experiment-root", required=True)
    finalized.add_argument("--dataset", required=True)
    finalized.add_argument("--state", required=True)
    finalized.add_argument("--commit", required=True)
    finalized.add_argument("--deployment", required=True)
    finalized.add_argument("--workers", type=int, required=True)
    finalized.add_argument("--llm-metrics-url", default="")
    finalized.add_argument("--llm-metrics-token", default="")
    finalized.add_argument("--embedding-metrics-url", default="")
    finalized.add_argument("--embedding-metrics-token", default="")
    finalized.add_argument(
        "--required-cache-mode",
        choices=("", "bypass", "read-only", "read-write", "read-write-required"),
        default="",
    )
    finalized.add_argument("--auto-publish", action="store_true")
    finalized.add_argument("--publish-script")
    finalized.add_argument("--poll-seconds", type=float, default=60.0)
    finalized.add_argument("--cache-wait-seconds", type=float, default=300.0)

    campaign = resources.add_parser("campaign")
    campaign_commands = campaign.add_subparsers(
        dest="campaign_command", required=True
    )
    planned = campaign_commands.add_parser("plan")
    planned.add_argument("--runs-file", required=True)
    planned.add_argument("--max-active-runs", type=int, required=True)
    planned.add_argument("--total-workers", type=int, required=True)
    applied = campaign_commands.add_parser("apply")
    applied.add_argument("--plan-file", required=True)
    applied.add_argument(
        "--run-store",
        action="append",
        default=[],
        required=True,
        metavar="RUN_ID=PATH",
    )

    doctor_parser = resources.add_parser("doctor")
    doctor_parser.add_argument("--run-store", required=True)
    doctor_parser.add_argument("--artifact-root", required=True)
    doctor_parser.add_argument("--run-id", required=True)
    doctor_parser.add_argument("--repair-projection", action="store_true")

    memory = resources.add_parser("memory-stores")
    memory_commands = memory.add_subparsers(
        dest="memory_command", required=True
    )
    listed = memory_commands.add_parser("list")
    listed.add_argument("--root", action="append")
    deleted = memory_commands.add_parser("delete")
    deleted.add_argument("--id", required=True)
    deleted.add_argument("--root", action="append")
    return parser


def _resource_main(args: argparse.Namespace) -> int:
    if args.command == "scheduler":
        return _scheduler_main(args)
    if args.command == "campaign":
        return _campaign_main(args)
    if args.command == "run":
        store = RunStore(args.run_store)
        if args.run_command == "status":
            payload = run_status(store, args.run_id, args.sample_id)
            print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
            return 0 if payload["run"] is not None else 1
        if args.run_command == "set-status":
            store.set_run_status(args.run_id, args.status)
            print(
                json.dumps(
                    {"run_id": args.run_id, "status": args.status},
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return 0
        artifacts = ArtifactStore(args.artifact_root)
        try:
            if args.run_command == "accept-sample":
                completed = accept_completed_sample(
                    store,
                    artifacts,
                    args.run_id,
                    args.sample_id,
                    args.sample_attempt,
                    args.output_dir,
                )
            elif args.run_command == "verify":
                payload = verify_completed_run(
                    store,
                    artifacts,
                    args.run_id,
                    _read_expected_samples(args.expected_samples),
                )
                print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
                return 0 if payload["ok"] else 1
            else:
                completed = export_completed_sample(
                    store,
                    artifacts,
                    args.run_id,
                    args.sample_id,
                    args.output_dir,
                )
        except SampleBlocked as exc:
            print(str(exc), file=sys.stderr)
            return 11
        except SamplePendingVerification as exc:
            print(
                json.dumps(
                    {
                        "sample_attempt": exc.sample_attempt,
                        "stage_execution_id": exc.stage_execution_id,
                        "status": "pending_verification",
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return 12
        except SampleNotComplete as exc:
            print(str(exc), file=sys.stderr)
            return 10
        print(
            json.dumps(
                {
                    "sample_id": completed.sample_id,
                    "sample_attempt": completed.sample_attempt,
                    "stage_execution_id": completed.stage_execution_id,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    if args.command == "doctor":
        report = RunDoctor(
            RunStore(args.run_store), ArtifactStore(args.artifact_root)
        ).diagnose(args.run_id, repair_projection=args.repair_projection)
        print(json.dumps(asdict(report), ensure_ascii=False, indent=2, sort_keys=True))
        return 0 if report.ok else 1

    roots = _memory_store_roots(args.root)
    if args.memory_command == "list":
        payload = _memory_store_inventory(roots)
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    store, lifecycle, record = _find_memory_store(roots, args.id)
    consumer_stores = tuple(item[1] for item in _run_store_roots(roots))
    with open_memory_store_backends(record.allocation) as backends:
        result = lifecycle.delete(
            record.allocation,
            redis_client=backends.redis_client,
            elasticsearch_client=backends.elasticsearch_client,
            milvus_client=backends.milvus_client,
            consumer_stores=consumer_stores,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


def main() -> int:
    args = _parser().parse_args()
    try:
        if args.command != "gateway":
            return _resource_main(args)
        providers = load_gateway_manifest(args.manifest)
        if args.gateway_command == "status":
            targets = _provider_names(args.provider)
            if args.revision is not None:
                if len(targets) != 1:
                    raise ConfigError("--revision requires one provider")
                if args.wait_seconds <= 0:
                    raise ConfigError("--revision requires --wait-seconds > 0")
                health = _wait_for_revision(
                    providers[targets[0]],
                    args.revision,
                    args.wait_seconds,
                )
                payload: dict[str, Any] = {
                    targets[0]: {"health": health, "revision_applied": True}
                }
            else:
                payload = gateway_status(providers, targets)
            print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
            return 0 if all("error" not in item for item in payload.values()) else 1

        if args.gateway_command == "config":
            if args.wait_seconds <= 0:
                raise ConfigError("config publication requires --wait-seconds > 0")
            revision, _raw = publish_provider_config(
                providers[args.provider],
                args.file,
            )
            health = _wait_for_revision(
                providers[args.provider],
                revision,
                args.wait_seconds,
            )
            print(
                json.dumps(
                    {
                        "provider": args.provider,
                        "revision": revision,
                        "revision_applied": True,
                        "health": health,
                    },
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0

        if args.gateway_command == "scale":
            if args.wait_seconds <= 0:
                raise ConfigError("scale requires --wait-seconds > 0")
            revision, config = scale_provider_concurrency(
                providers[args.provider],
                args.max_upstream_concurrency,
            )
            health = _wait_for_revision(
                providers[args.provider],
                revision,
                args.wait_seconds,
            )
            print(
                json.dumps(
                    {
                        "provider": args.provider,
                        "revision": revision,
                        "revision_applied": True,
                        "max_upstream_concurrency": config[
                            "max_upstream_concurrency"
                        ],
                        "health": health,
                    },
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0

        if args.timeout_seconds <= 0:
            raise ConfigError("drain requires --timeout-seconds > 0")
        results = drain_gateways(
            providers,
            _provider_names(args.target),
            args.timeout_seconds,
        )
        print(json.dumps(results, ensure_ascii=False, indent=2, sort_keys=True))
        return 0 if all(item.get("ok") is True for item in results.values()) else 1
    except (
        ConfigError,
        MemoryStoreLifecycleError,
        OSError,
        RunStoreError,
        ValueError,
    ) as exc:
        print(f"evalctl error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
