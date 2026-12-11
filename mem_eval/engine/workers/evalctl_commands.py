"""CLI parser and command dispatcher for Mem Eval evaluation control operations."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from mem_eval.common.errors import ConfigError
from mem_eval.engine import campaign as campaign_mod
from mem_eval.engine import run_status as run_status_mod
from mem_eval.engine.doctor import RunDoctor
from mem_eval.engine.finalize import (
    FinalizeExperimentRequest,
    GatewayMetricsConfig,
    finalize_experiment,
)
from mem_eval.engine.lifecycle import MemoryStoreLifecycleError
from mem_eval.engine.scheduler import EnqueueOptions, Scheduler, SchedulerPolicy
from mem_eval.engine.workers import evalctl_ops as ops
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore, RunStoreError, SchedulerJob


def _print_json(payload: Any, *, indent: int | None = 2) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=indent, sort_keys=True))


def _add_run_args(parser: argparse.ArgumentParser, *, with_artifacts: bool = False) -> None:
    parser.add_argument("--run-store", required=True)
    if with_artifacts:
        parser.add_argument("--artifact-root", required=True)
    parser.add_argument("--run-id", required=True)


def _add_req_flags(parser: argparse.ArgumentParser, flags: Sequence[str]) -> None:
    for flag in flags:
        parser.add_argument(flag, required=True)


def _add_gateway_parser(resources: Any) -> None:
    commands = resources.add_parser("gateway").add_subparsers(dest="gateway_command", required=True)
    status = commands.add_parser("status")
    status.add_argument("--manifest", required=True)
    status.add_argument("--provider", choices=("llm", "embedding", "all"), default="all")
    status.add_argument("--wait-seconds", type=float, default=0.0)
    status.add_argument("--revision", type=int)

    for cmd_name, extra in (("config", "--file"), ("scale", "--max-upstream-concurrency")):
        sub = commands.add_parser(cmd_name)
        sub.add_argument("provider", choices=("llm", "embedding"))
        sub.add_argument("--manifest", required=True)
        sub.add_argument(extra, required=True, type=int if cmd_name == "scale" else str)
        sub.add_argument("--wait-seconds", type=float, default=10.0)

    drain = commands.add_parser("drain")
    drain.add_argument("target", choices=("llm", "embedding", "all"))
    drain.add_argument("--manifest", required=True)
    drain.add_argument("--timeout-seconds", type=float, default=30.0)


def _add_run_parser(resources: Any) -> None:
    commands = resources.add_parser("run").add_subparsers(dest="run_command", required=True)
    status = commands.add_parser("status")
    _add_run_args(status)
    status.add_argument("--sample-id", type=int)

    set_status = commands.add_parser("set-status")
    _add_run_args(set_status)
    set_status.add_argument(
        "--status", choices=("pending", "running", "completed", "failed", "paused"), required=True
    )

    for name in ("export-sample", "accept-sample"):
        sub = commands.add_parser(name)
        _add_run_args(sub, with_artifacts=True)
        sub.add_argument("--sample-id", type=int, required=True)
        if name == "accept-sample":
            sub.add_argument("--sample-attempt", type=int, required=True)
        sub.add_argument("--output-dir", required=True)

    verify = commands.add_parser("verify")
    _add_run_args(verify, with_artifacts=True)
    verify.add_argument("--expected-samples", required=True)


def _add_scheduler_finalize_parser(commands: Any) -> None:
    fin = commands.add_parser("finalize")
    _add_run_args(fin, with_artifacts=True)
    _add_req_flags(
        fin,
        (
            "--expected-samples",
            "--experiment-root",
            "--dataset",
            "--state",
            "--commit",
            "--deployment",
        ),
    )
    fin.add_argument("--workers", type=int, required=True)
    for flag in (
        "--llm-metrics-url",
        "--llm-metrics-token",
        "--embedding-metrics-url",
        "--embedding-metrics-token",
    ):
        fin.add_argument(flag, default="")
    fin.add_argument(
        "--required-cache-mode",
        choices=("", "bypass", "read-only", "read-write", "read-write-required"),
        default="",
    )
    fin.add_argument("--auto-publish", action="store_true")
    fin.add_argument("--publish-script")
    fin.add_argument("--poll-seconds", type=float, default=60.0)
    fin.add_argument("--cache-wait-seconds", type=float, default=300.0)


def _add_scheduler_parser(resources: Any) -> None:
    commands = resources.add_parser("scheduler").add_subparsers(
        dest="scheduler_command", required=True
    )
    for name in ("init", "configure"):
        sub = commands.add_parser(name)
        _add_run_args(sub)
        if name == "init":
            _add_req_flags(sub, ("--method-fingerprint", "--deployment-id", "--run-attempt-id"))
        for flag in ("--max-workers", "--queue-limit", "--max-attempts"):
            sub.add_argument(flag, type=int, required=True)
        sub.add_argument("--priority", type=int, default=100)

    enqueued = commands.add_parser("enqueue")
    _add_run_args(enqueued)
    _add_req_flags(enqueued, ("--data", "--samples-file", "--scope-org"))
    enqueued.add_argument("--tail-samples", default="")

    claim = commands.add_parser("claim")
    _add_run_args(claim)
    claim.add_argument("--worker-id", required=True)
    claim.add_argument("--lease-seconds", type=float, required=True)

    finished = commands.add_parser("finish")
    finished.add_argument("--run-store", required=True)
    finished.add_argument("--run-id", default="")
    finished.add_argument("--job-file", required=True)
    finished.add_argument(
        "--status", choices=("succeeded", "failed", "blocked", "cancelled"), required=True
    )
    finished.add_argument("--failure-class", default="")

    for cmd in ("pause", "drain", "cancel", "resume", "status", "recover"):
        _add_run_args(commands.add_parser(cmd))
    _add_scheduler_finalize_parser(commands)


def _add_campaign_and_misc_parsers(resources: Any) -> None:
    camp = resources.add_parser("campaign").add_subparsers(dest="campaign_command", required=True)
    planned = camp.add_parser("plan")
    planned.add_argument("--runs-file", required=True)
    planned.add_argument("--max-active-runs", type=int, required=True)
    planned.add_argument("--total-workers", type=int, required=True)
    applied = camp.add_parser("apply")
    applied.add_argument("--plan-file", required=True)
    applied.add_argument(
        "--run-store", action="append", default=[], required=True, metavar="RUN_ID=PATH"
    )

    doctor = resources.add_parser("doctor")
    _add_run_args(doctor, with_artifacts=True)
    doctor.add_argument("--repair-projection", action="store_true")

    mem = resources.add_parser("memory-stores").add_subparsers(dest="memory_command", required=True)
    mem.add_parser("list").add_argument("--root", action="append")
    deleted = mem.add_parser("delete")
    deleted.add_argument("--id", required=True)
    deleted.add_argument("--root", action="append")


def build_parser() -> argparse.ArgumentParser:
    """Build the full ``evalctl`` CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Operational CLI for Mem Eval runs, scheduler, memory stores, and gateways."
    )
    resources = parser.add_subparsers(dest="command", required=True)
    _add_gateway_parser(resources)
    _add_run_parser(resources)
    _add_scheduler_parser(resources)
    _add_campaign_and_misc_parsers(resources)
    return parser


def load_campaign_runs(path: str | Path) -> tuple[campaign_mod.CampaignRun, ...]:
    """Load candidate ``CampaignRun`` entries from a JSON file."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    items = raw.get("runs") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError("campaign runs file must contain a runs list")
    runs: list[campaign_mod.CampaignRun] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("campaign run entries must be JSON objects")
        try:
            cache_hit = item.get("cache_hit_estimate")
            runs.append(
                campaign_mod.CampaignRun(
                    run_id=str(item["run_id"]),
                    priority=int(item["priority"]),
                    requested_workers=int(item["requested_workers"]),
                    cache_ready=bool(item["cache_ready"]),
                    cache_hit_estimate=None if cache_hit is None else float(cache_hit),
                    cold_cache_authorized=bool(item.get("cold_cache_authorized", False)),
                    llm_gateway_url=str(item["llm_gateway_url"]),
                    embedding_gateway_url=str(item["embedding_gateway_url"]),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid campaign run entry: {exc}") from exc
    return tuple(runs)


def load_campaign_plan(path: str | Path) -> campaign_mod.CampaignPlan:
    """Load a serialized ``CampaignPlan`` JSON file."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("campaign plan must be a JSON object")
    return campaign_mod.CampaignPlan(
        admitted=tuple(campaign_mod.CampaignRun(**item) for item in raw.get("admitted", [])),
        rejected=tuple(campaign_mod.CampaignRejection(**item) for item in raw.get("rejected", [])),
        per_run_workers=raw["per_run_workers"],
        total_workers=int(raw["total_workers"]),
        gateways=raw["gateways"],
    )


def campaign_plan_payload(plan: campaign_mod.CampaignPlan) -> dict[str, Any]:
    """Serialize a ``CampaignPlan`` to a plain JSON-compatible dictionary."""
    return {
        "admitted": [asdict(item) for item in plan.admitted],
        "rejected": [asdict(item) for item in plan.rejected],
        "per_run_workers": dict(plan.per_run_workers),
        "total_workers": plan.total_workers,
        "gateways": dict(plan.gateways),
    }


def parse_run_store_bindings(entries: Sequence[str]) -> dict[str, RunStore]:
    """Parse ``RUN_ID=PATH`` CLI options into a mapping of ``RunStore`` instances."""
    stores: dict[str, RunStore] = {}
    for value in entries:
        run_id, separator, path = value.partition("=")
        if not separator or not run_id or not path:
            raise ValueError("--run-store must be RUN_ID=PATH")
        if run_id in stores:
            raise ValueError(f"duplicate --run-store for {run_id}")
        stores[run_id] = RunStore(path)
    return stores


def _handle_gateway_status(
    providers: dict[str, ops.GatewayManifestProvider], args: argparse.Namespace
) -> int:
    targets = ops.provider_names(args.provider)
    if args.revision is not None:
        if len(targets) != 1:
            raise ConfigError("--revision requires one provider")
        if args.wait_seconds <= 0:
            raise ConfigError("--revision requires --wait-seconds > 0")
        health = ops.wait_for_revision(providers[targets[0]], args.revision, args.wait_seconds)
        payload: dict[str, Any] = {targets[0]: {"health": health, "revision_applied": True}}
    else:
        payload = ops.gateway_status(providers, targets)
    _print_json(payload)
    return 0 if all("error" not in item for item in payload.values()) else 1


def _handle_gateway(args: argparse.Namespace) -> int:
    providers = ops.load_gateway_manifest(args.manifest)
    if args.gateway_command == "status":
        return _handle_gateway_status(providers, args)
    if args.gateway_command in {"config", "scale"}:
        if args.wait_seconds <= 0:
            label = "config publication" if args.gateway_command == "config" else "scale"
            raise ConfigError(f"{label} requires --wait-seconds > 0")
        provider = providers[args.provider]
        if args.gateway_command == "config":
            revision, config = ops.publish_provider_config(provider, args.file)
        else:
            revision, config = ops.scale_provider_concurrency(
                provider, args.max_upstream_concurrency
            )
        health = ops.wait_for_revision(provider, revision, args.wait_seconds)
        payload: dict[str, Any] = {
            "provider": args.provider,
            "revision": revision,
            "revision_applied": True,
            "health": health,
        }
        if args.gateway_command == "scale":
            payload["max_upstream_concurrency"] = config["max_upstream_concurrency"]
        _print_json(payload)
        return 0
    if args.timeout_seconds <= 0:
        raise ConfigError("drain requires --timeout-seconds > 0")
    results = ops.drain_gateways(providers, ops.provider_names(args.target), args.timeout_seconds)
    _print_json(results)
    return 0 if all(item.get("ok") is True for item in results.values()) else 1


def _ensure_scheduler_run(store: RunStore, args: argparse.Namespace) -> None:
    existing = store.get_run(args.run_id)
    if existing is None:
        store.register_run(
            args.run_id, args.method_fingerprint, args.deployment_id, args.run_attempt_id
        )
        return
    identity_differs = (
        existing.method_fingerprint != args.method_fingerprint
        or existing.deployment_id != args.deployment_id
        or existing.attempt_id != args.run_attempt_id
    )
    if identity_differs:
        raise ValueError("scheduler run identity differs from RunStore")


def _handle_scheduler_finish(store: RunStore, args: argparse.Namespace) -> dict[str, Any]:
    raw = json.loads(Path(args.job_file).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("job file must contain a JSON object")
    job = SchedulerJob(**raw)
    if args.run_id and job.run_id != args.run_id:
        raise ValueError("job run_id does not match --run-id")
    result = Scheduler(store, job.run_id).finish(
        job, status=args.status, failure_class=args.failure_class
    )
    return asdict(result)


def _handle_scheduler_finalize(store: RunStore, args: argparse.Namespace) -> dict[str, Any]:
    request = FinalizeExperimentRequest(
        run_id=args.run_id,
        expected_sample_ids=ops.read_expected_samples(args.expected_samples),
        experiment_root=args.experiment_root,
        dataset_path=args.dataset,
        state_path=args.state,
        commit=args.commit,
        deployment=args.deployment,
        workers=args.workers,
        gateway_metrics=GatewayMetricsConfig(
            llm_metrics_url=args.llm_metrics_url,
            llm_metrics_token=args.llm_metrics_token,
            embedding_metrics_url=args.embedding_metrics_url,
            embedding_metrics_token=args.embedding_metrics_token,
            cache_metrics_url=args.llm_metrics_url,
            cache_metrics_token=args.llm_metrics_token,
            required_cache_mode=args.required_cache_mode,
            cache_wait_seconds=args.cache_wait_seconds,
        ),
        auto_publish=args.auto_publish,
        publish_script=args.publish_script,
        poll_seconds=args.poll_seconds,
    )
    return dict(finalize_experiment(store, ArtifactStore(args.artifact_root), request))


def _handle_scheduler(args: argparse.Namespace) -> int:
    store = RunStore(args.run_store)
    cmd = args.scheduler_command
    if cmd == "finish":
        _print_json(_handle_scheduler_finish(store, args))
        return 0
    if cmd == "init":
        _ensure_scheduler_run(store, args)
    scheduler = Scheduler(store, args.run_id)
    if cmd in {"init", "configure"}:
        scheduler.configure(
            SchedulerPolicy(
                max_workers=args.max_workers,
                queue_limit=args.queue_limit,
                priority=args.priority,
                max_attempts=args.max_attempts,
            )
        )
        payload: dict[str, Any] = ops.scheduler_payload(scheduler)
    elif cmd == "enqueue":
        sample_ids = ops.read_expected_samples(args.samples_file)
        result = scheduler.enqueue(
            sample_ids,
            payload_sha256=ops.sample_payload_hashes(args.data, sample_ids, args.scope_org),
            options=EnqueueOptions(tail_sample_ids=ops.parse_sample_list(args.tail_samples)),
        )
        payload = {"created": result.created}
    elif cmd == "claim":
        job = scheduler.claim(args.worker_id, lease_seconds=args.lease_seconds)
        print(json.dumps(None if job is None else asdict(job), sort_keys=True))
        return 0 if job is not None else 1
    elif cmd == "finalize":
        payload = _handle_scheduler_finalize(store, args)
    elif cmd == "recover":
        payload = {"recovered": scheduler.recover_expired()}
    elif cmd in {"pause", "drain", "cancel", "resume", "status"}:
        if cmd != "status":
            getattr(scheduler, cmd)()
        payload = ops.scheduler_payload(scheduler)
    else:
        raise ValueError(f"unknown scheduler command: {cmd}")
    _print_json(payload)
    return 0


def _handle_campaign(args: argparse.Namespace) -> int:
    if args.campaign_command == "plan":
        policy = campaign_mod.CampaignPolicy(
            max_active_runs=args.max_active_runs, total_workers=args.total_workers
        )
        plan = campaign_mod.plan_campaign(load_campaign_runs(args.runs_file), policy)
        _print_json(campaign_plan_payload(plan))
        return 0
    plan = load_campaign_plan(args.plan_file)
    campaign_mod.apply_campaign_plan(plan, parse_run_store_bindings(args.run_store))
    _print_json(
        {
            "applied": True,
            "per_run_workers": dict(plan.per_run_workers),
            "total_workers": plan.total_workers,
        }
    )
    return 0


def _handle_run(args: argparse.Namespace) -> int:
    store = RunStore(args.run_store)
    if args.run_command == "status":
        payload = run_status_mod.run_status(store, args.run_id, args.sample_id)
        _print_json(payload)
        return 0 if payload["run"] is not None else 1
    if args.run_command == "set-status":
        store.set_run_status(args.run_id, args.status)
        _print_json({"run_id": args.run_id, "status": args.status}, indent=None)
        return 0
    artifacts = ArtifactStore(args.artifact_root)
    if args.run_command == "verify":
        expected = ops.read_expected_samples(args.expected_samples)
        payload = run_status_mod.verify_completed_run(store, artifacts, args.run_id, expected)
        _print_json(payload)
        return 0 if payload["ok"] else 1
    try:
        if args.run_command == "accept-sample":
            ref = run_status_mod.SampleAttemptRef(args.run_id, args.sample_id, args.sample_attempt)
            done = run_status_mod.accept_completed_sample(store, artifacts, ref, args.output_dir)
        else:
            done = run_status_mod.export_completed_sample(
                store, artifacts, args.run_id, args.sample_id, args.output_dir
            )
    except run_status_mod.SampleBlocked as exc:
        print(str(exc), file=sys.stderr)
        return 11
    except run_status_mod.SamplePendingVerification as exc:
        _print_json(
            {
                "sample_attempt": exc.sample_attempt,
                "stage_execution_id": exc.stage_execution_id,
                "status": "pending_verification",
            },
            indent=None,
        )
        return 12
    except run_status_mod.SampleNotComplete as exc:
        print(str(exc), file=sys.stderr)
        return 10
    _print_json(
        {
            "sample_id": done.sample_id,
            "sample_attempt": done.sample_attempt,
            "stage_execution_id": done.stage_execution_id,
        }
    )
    return 0


def _handle_doctor(args: argparse.Namespace) -> int:
    report = RunDoctor(RunStore(args.run_store), ArtifactStore(args.artifact_root)).diagnose(
        args.run_id, repair_projection=args.repair_projection
    )
    _print_json(asdict(report))
    return 0 if report.ok else 1


def _handle_memory_stores(args: argparse.Namespace) -> int:
    roots = ops.memory_store_roots(args.root)
    if args.memory_command == "list":
        _print_json(ops.memory_store_inventory(roots))
        return 0
    result = ops.delete_memory_store_by_id(roots, args.id)
    _print_json(result)
    return 0 if result["ok"] else 1


def run_command(args: argparse.Namespace) -> int:
    """Dispatch parsed ``evalctl`` arguments and convert domain errors to exit code 2."""
    handlers = {
        "gateway": _handle_gateway,
        "scheduler": _handle_scheduler,
        "campaign": _handle_campaign,
        "run": _handle_run,
        "doctor": _handle_doctor,
        "memory-stores": _handle_memory_stores,
    }
    try:
        handler = handlers.get(args.command)
        if handler is None:
            raise ValueError(f"unknown command: {args.command}")
        return handler(args)
    except (
        ConfigError,
        KeyError,
        MemoryStoreLifecycleError,
        OSError,
        RunStoreError,
        ValueError,
    ) as exc:
        print(f"evalctl error: {exc}", file=sys.stderr)
        return 2


def main(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments and run the requested ``evalctl`` subcommand."""
    return run_command(build_parser().parse_args(argv))


__all__ = [
    "build_parser",
    "campaign_plan_payload",
    "load_campaign_plan",
    "load_campaign_runs",
    "main",
    "parse_run_store_bindings",
    "run_command",
]

if __name__ == "__main__":
    raise SystemExit(main())
