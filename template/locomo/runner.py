"""Composition and preflight for the LoCoMo Gateway runner."""

from __future__ import annotations

import json
import math
import os
import time
import urllib.request
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from jiuwen_memory_entry.core.config_loader import load_layer

try:
    from gateway.shared import atomic_write_json
except ModuleNotFoundError as exc:
    if exc.name != "gateway":
        raise
    from template.gateway.shared import atomic_write_json

try:
    from evaluation.model_access.locomo_qa import LoCoMoQAFacade
except ModuleNotFoundError as exc:
    if exc.name != "evaluation":
        raise
    from template.evaluation.model_access.locomo_qa import LoCoMoQAFacade

try:
    from locomo.gateway_runtime import LocomoGatewayRuntime
    from locomo.cache_probe import add_warm_probe_to_summary, probe_cached_extraction
except ModuleNotFoundError as exc:
    if exc.name != "locomo":
        raise
    from template.locomo.cache_probe import (
        add_warm_probe_to_summary,
        probe_cached_extraction,
    )
    from template.locomo.gateway_runtime import LocomoGatewayRuntime


_LLM_STAGE_MAP = {
    "default": "extract",
    "extract": "extract",
    "abstract": "extract",
    "associate": "extract",
    "classify": "extract",
    "dedup": "dedup.single",
    "dedup_batch": "dedup.batch",
    "merge": "merge",
    "rewrite": "query_rewrite",
}
_OPERATOR_ATTEMPTS = {
    ("extractor", "default", "extractor_max_attempts"),
    ("abstractor", "default", "abstractor_max_attempts"),
    ("associator", "default", "associator_max_attempts"),
    ("classifier", "default", "classifier_max_attempts"),
}


def validate_locomo_gateway_config(
    config_path: str | Path,
    *,
    llm_gateway_url: str,
    embedding_gateway_url: str,
) -> dict[str, Any]:
    """Fail closed when stage, retry, or local Gateway wiring drifts."""

    layer = load_layer(str(config_path))
    payload = layer.get("memory_api", layer)
    if not isinstance(payload, Mapping):
        raise ValueError("LoCoMo config memory_api must be a mapping")
    globals_config = payload.get("globals")
    if not isinstance(globals_config, Mapping):
        raise ValueError("LoCoMo config globals must be a mapping")

    _require_local_url(globals_config, "llm_base_url", llm_gateway_url)
    _require_local_url(globals_config, "embedder_base_url", embedding_gateway_url)
    if globals_config.get("llm_api_key") != "mem2-extract":
        raise ValueError("llm_api_key must use the local mem2-extract token")
    if globals_config.get("embedder_api_key") != "mem2-local":
        raise ValueError("embedder_api_key must use the local mem2-local token")
    if int(globals_config.get("llm_max_retries", -1)) != 0:
        raise ValueError("llm_max_retries must be 0")
    if int(globals_config.get("embedder_max_retries", -1)) != 0:
        raise ValueError("embedder_max_retries must be 0")

    llm = payload.get("llm")
    if not isinstance(llm, Mapping):
        raise ValueError("LoCoMo config llm namespace is required")
    stages: dict[str, str] = {}
    for name, expected_stage in _LLM_STAGE_MAP.items():
        item = llm.get(name)
        if not isinstance(item, Mapping):
            raise ValueError(f"missing LoCoMo llm.{name}")
        if item.get("target") != "evaluation_llm":
            raise ValueError(f"llm.{name}.target must be evaluation_llm")
        params = item.get("params")
        if not isinstance(params, Mapping) or params.get("stage") != expected_stage:
            raise ValueError(
                f"llm.{name}.params.stage must be {expected_stage}"
            )
        stages[name] = expected_stage

    embedder = payload.get("embedder")
    default_embedder = embedder.get("default") if isinstance(embedder, Mapping) else None
    if (
        not isinstance(default_embedder, Mapping)
        or default_embedder.get("target") != "evaluation_embedding"
    ):
        raise ValueError("embedder.default.target must be evaluation_embedding")

    evolver = payload.get("evolver")
    default_evolver = evolver.get("default") if isinstance(evolver, Mapping) else None
    if (
        not isinstance(default_evolver, Mapping)
        or default_evolver.get("target") != "orchestrating_evaluation"
    ):
        raise ValueError("evolver.default.target must be orchestrating_evaluation")
    evolver_params = default_evolver.get("params")
    if not isinstance(evolver_params, Mapping):
        raise ValueError("evolver.default.params must be a mapping")
    expected_deps = {
        "dedup_single_llm": "dedup",
        "dedup_batch_llm": "dedup_batch",
        "merge_llm": "merge",
    }
    for key, value in expected_deps.items():
        if evolver_params.get(key) != value:
            raise ValueError(f"evolver.default.params.{key} must be {value}")

    for namespace, instance, field in _OPERATOR_ATTEMPTS:
        item = payload.get(namespace)
        selected = item.get(instance) if isinstance(item, Mapping) else None
        params = selected.get("params") if isinstance(selected, Mapping) else None
        if not isinstance(params, Mapping) or int(params.get(field, 0)) != 1:
            raise ValueError(f"{namespace}.{instance}.params.{field} must be 1")

    if "layer_annotator" in payload:
        _require_attempt(payload, "layer_annotator", "layer_annotator_max_attempts")
    if "router" in payload:
        _require_attempt(payload, "router", "router_max_attempts")

    return {
        "llm_stages": stages,
        "embedding_cache": "unsupported",
        "evolver": "orchestrating_evaluation",
        "operator_attempts": 1,
        "sdk_retries": 0,
    }


class LoCoMoQAFactory:
    """Factory assigned to the baseline module's in-memory OpenAILLM symbol."""

    def __init__(
        self,
        *,
        config_path: str | Path,
        phase_getter: Callable[[], str | None],
        result_observer: Callable[[Any], None] | None = None,
    ) -> None:
        self._config_path = str(config_path)
        self._phase_getter = phase_getter
        self._result_observer = result_observer
        self.last_facade: LoCoMoQAFacade | None = None

    def __call__(
        self,
        *,
        model_name: str = "",
        base_url: str = "",
        api_key: str = "",
        default_temperature: float = 0.01,
        default_max_tokens: int = 4096,
        **_: object,
    ) -> LoCoMoQAFacade:
        # api_key is the baseline's direct-provider secret. It is deliberately
        # ignored; adapters use the local token from the effective YAML config.
        del api_key
        facade = LoCoMoQAFacade.from_config(
            config_path=self._config_path,
            phase_getter=self._phase_getter,
            result_observer=self._result_observer,
            model_name=model_name,
            base_url=base_url,
            default_temperature=default_temperature,
            default_max_tokens=default_max_tokens,
        )
        self.last_facade = facade
        return facade


def restore_explicit_baseline_environment(
    base_module: Any,
    environment: Mapping[str, str],
) -> None:
    """Keep launcher inputs authoritative after the base loads .env with override."""

    os.environ.update(environment)
    for field in (
        "RUN_TAG",
        "SCOPE_TAG",
        "EXTRACT_REASONING_EFFORT",
        "ANSWER_JUDGE_REASONING_EFFORT",
    ):
        if field in environment:
            setattr(base_module, field, environment[field].strip())

    for field in (
        "RESUME",
        "SKIP_WRITE",
        "RAW_FALLBACK",
        "RAW_ALWAYS",
        "DATE_PREFIX",
    ):
        if field in environment:
            setattr(base_module, field, _enabled(environment[field]))

    for field in (
        "MAX_QA",
        "MAX_TURNS",
        "MAX_SESSIONS",
        "CONCURRENCY",
        "RECALL_TOP_K",
    ):
        if field in environment:
            setattr(base_module, field, int(environment[field]))

    if "CUTOFFS" in environment:
        base_module.CUTOFFS = [
            int(value.strip())
            for value in environment["CUTOFFS"].split(",")
            if value.strip()
        ]
    if "LLM_TIMEOUT" in environment:
        base_module.LLM_TIMEOUT = float(environment["LLM_TIMEOUT"])


def run_with_gateways(
    base_module: Any,
    *,
    config_path: str | Path,
    runtime: LocomoGatewayRuntime,
) -> int:
    """Start isolated Gateways, run the unchanged baseline, and retain evidence."""

    run_dir = Path(base_module._out_dir).resolve()
    audit_path = run_dir / "model_access_api_audit.jsonl"
    config_path = Path(config_path).resolve()
    preflight: dict[str, Any] = {}
    metrics: dict[str, dict[str, Any]] = {}
    warm_probe: dict[str, Any] = {}
    cleanup_errors: list[dict[str, str]] = []
    failure: dict[str, str] | None = None
    llm_audit_path = getattr(runtime.settings, "llm_audit_path", None)
    gateway_audit_start = _audit_size(llm_audit_path)
    gateway_stage_metrics: dict[str, Any] = {}
    started = False
    exit_code = 1
    try:
        _set_runtime_environment(
            runtime_settings=runtime.settings,
            audit_path=audit_path,
            run_dir=run_dir,
        )
        preflight = validate_locomo_gateway_config(
            config_path,
            llm_gateway_url=runtime.settings.llm_gateway_url + "/v1",
            embedding_gateway_url=runtime.settings.embedding_gateway_url + "/v1",
        )
        runtime.start()
        started = True
        factory = LoCoMoQAFactory(
            config_path=config_path,
            phase_getter=lambda: base_module._current_phase_ctx.get(),
            result_observer=lambda result: _record_usage(base_module, result),
        )
        original_factory = base_module.OpenAILLM
        base_module.OpenAILLM = factory
        try:
            exit_code = int(base_module.main())
            if _enabled(os.getenv("LOCOMO_WARM_PROBE_ENABLED", "false")):
                warm_probe = probe_cached_extraction(
                    run_dir=run_dir,
                    runtime=runtime,
                )
        finally:
            base_module.OpenAILLM = original_factory
    except BaseException as exc:
        failure = {
            "type": type(exc).__name__,
            "message": str(exc)[:1000],
        }
        raise
    finally:
        try:
            gateway_stage_metrics = summarize_gateway_audit(
                llm_audit_path,
                start_offset=gateway_audit_start,
            )
        except Exception as exc:
            gateway_stage_metrics = _empty_gateway_metrics("error")
            gateway_stage_metrics["error"] = {
                "type": type(exc).__name__,
                "message": str(exc)[:500],
            }
        if started:
            try:
                metrics = runtime.collect_metrics()
            except Exception as exc:
                cleanup_errors.append(_cleanup_error("collect_metrics", exc))
            try:
                runtime.stop()
            except Exception as exc:
                cleanup_errors.append(_cleanup_error("stop", exc))
            try:
                runtime.write_summary(run_dir / "gateway_run_summary.json")
                if warm_probe:
                    add_warm_probe_to_summary(
                        run_dir / "gateway_run_summary.json",
                        warm_probe,
                    )
            except Exception as exc:
                cleanup_errors.append(_cleanup_error("write_summary", exc))
        try:
            _write_gateway_metadata(
                run_dir=run_dir,
                runtime=runtime,
                metrics=metrics,
                audit_path=audit_path,
                preflight=preflight,
                warm_probe=warm_probe,
                failure=failure,
                cleanup_errors=cleanup_errors,
                gateway_stage_metrics=gateway_stage_metrics,
            )
        except Exception as exc:
            cleanup_errors.append(_cleanup_error("write_metadata", exc))
    return exit_code


def _set_runtime_environment(
    *,
    runtime_settings: Any,
    audit_path: Path,
    run_dir: Path,
) -> None:
    os.environ["LOCOMO_LLM_GATEWAY_PORT"] = str(runtime_settings.llm_port)
    os.environ["LOCOMO_EMBED_GATEWAY_PORT"] = str(runtime_settings.embedding_port)
    os.environ["LME_CLIENT_API_AUDIT_PATH"] = str(audit_path)
    os.environ.setdefault("RUN_ID", run_dir.name)


def _record_usage(base_module: Any, result: Any) -> None:
    conv_id = base_module._current_conv_ctx.get()
    phase = base_module._current_phase_ctx.get()
    if conv_id is None or phase not in base_module._PHASE_FIELDS:
        return
    usage = result.usage if isinstance(result.usage, Mapping) else {}
    input_tokens = int(usage.get("prompt_tokens", 0) or 0)
    output_tokens = int(usage.get("completion_tokens", 0) or 0)
    total_tokens = int(
        usage.get("total_tokens", input_tokens + output_tokens) or 0
    )
    with base_module._metrics_lock:
        block = base_module.phase_metrics.setdefault(
            conv_id, base_module._new_block()
        )[phase]
        block[2] += input_tokens
        block[3] += output_tokens
        block[4] += total_tokens


def summarize_business_audit(path: str | Path) -> dict[str, Any]:
    stages: Counter[str] = Counter()
    cache_statuses: Counter[str] = Counter()
    stage_cache_statuses: dict[str, Counter[str]] = {}
    attempts = 0
    rows = 0
    errors: Counter[str] = Counter()
    audit = Path(path)
    if not audit.exists():
        return {
            "rows": 0,
            "business_attempts": 0,
            "stages": {},
            "cache_status": {},
            "stage_cache_status": {},
            "errors": {},
        }
    with audit.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                errors["invalid_json"] += 1
                continue
            if not isinstance(row, Mapping):
                errors["invalid_row"] += 1
                continue
            rows += 1
            if row.get("event") != "model_call_attempt":
                continue
            stages[str(row.get("stage", ""))] += 1
            cache_statuses[str(row.get("cache_status", ""))] += 1
            stage = str(row.get("stage", ""))
            cache_status = str(row.get("cache_status", ""))
            stage_cache_statuses.setdefault(stage, Counter())[cache_status] += 1
            attempts += 1
            failure = row.get("failure_class") or row.get("error_class")
            if failure:
                errors[str(failure)] += 1
    return {
        "rows": rows,
        "business_attempts": attempts,
        "stages": dict(sorted(stages.items())),
        "cache_status": dict(sorted(cache_statuses.items())),
        "stage_cache_status": {
            stage: dict(sorted(statuses.items()))
            for stage, statuses in sorted(stage_cache_statuses.items())
        },
        "errors": dict(sorted(errors.items())),
    }


def summarize_gateway_audit(
    path: str | Path | None,
    *,
    start_offset: int = 0,
) -> dict[str, Any]:
    """Aggregate provider usage and latency without reading prompts or responses."""

    if path is None:
        return _empty_gateway_metrics("unavailable")
    audit = Path(path)
    if not audit.exists():
        return _empty_gateway_metrics("unavailable")
    if start_offset < 0:
        raise ValueError("start_offset must be non-negative")
    stage_rows: dict[str, list[dict[str, Any]]] = {}
    errors: Counter[str] = Counter()
    rows = 0
    with audit.open("rb") as handle:
        handle.seek(start_offset)
        for raw in handle:
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                errors["invalid_json"] += 1
                continue
            if not isinstance(row, Mapping):
                errors["invalid_row"] += 1
                continue
            rows += 1
            event = str(row.get("event", ""))
            if event in {"proxy_error", "proxy_unexpected_error"}:
                errors[event] += 1
            if event not in {"proxy_request", "proxy_cache_hit"}:
                continue
            stage = str(row.get("stage", "")).strip() or "unspecified"
            stage_rows.setdefault(stage, []).append(dict(row))
    stages = {
        stage: _summarize_stage_rows(stage_rows_for_stage)
        for stage, stage_rows_for_stage in sorted(stage_rows.items())
    }
    return {
        "status": "available",
        "rows": rows,
        "errors": dict(sorted(errors.items())),
        "stages": stages,
        "phases": {
            "memory_build": _phase_summary(stages, ("memory_build",)),
            "memory_qa": _phase_summary(stages, ("answer", "judge")),
            "query_rewrite": _phase_summary(stages, ("query_rewrite",)),
        },
    }


def _summarize_stage_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    upstream_rows = [
        row for row in rows if str(row.get("cache_status", "")) != "hit"
    ]
    cache_hits = len(rows) - len(upstream_rows)
    logical = _usage_totals(rows)
    upstream = _usage_totals(upstream_rows)
    upstream_latencies = [
        float(row.get("upstream_elapsed_ms", 0.0) or 0.0)
        for row in upstream_rows
    ]
    admission_latencies = [
        float(row.get("admission_wait_ms", 0.0) or 0.0)
        for row in upstream_rows
    ]
    end_to_end_latencies = [
        actual + admission
        for actual, admission in zip(upstream_latencies, admission_latencies)
    ]
    return {
        "logical_calls": len(rows),
        "upstream_requests": len(upstream_rows),
        "cache_hits": cache_hits,
        "logical_usage": logical,
        "upstream_usage": upstream,
        "cache_saved_tokens": max(0, logical["total_tokens"] - upstream["total_tokens"]),
        "upstream_latency_ms": _latency_summary(upstream_latencies),
        "end_to_end_latency_ms": _latency_summary(end_to_end_latencies),
    }


def _usage_totals(rows: list[Mapping[str, Any]]) -> dict[str, int]:
    totals = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    for row in rows:
        usage = row.get("usage")
        usage = usage if isinstance(usage, Mapping) else {}
        input_tokens = int(usage.get("prompt_tokens", 0) or 0)
        output_tokens = int(usage.get("completion_tokens", 0) or 0)
        totals["input_tokens"] += input_tokens
        totals["output_tokens"] += output_tokens
        totals["total_tokens"] += int(
            usage.get("total_tokens", input_tokens + output_tokens) or 0
        )
    return totals


def _latency_summary(values: list[float]) -> dict[str, Any]:
    if not values:
        return {
            "sample_count": 0,
            "sum_ms": 0.0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "max_ms": 0.0,
        }
    ordered = sorted(values)
    return {
        "sample_count": len(ordered),
        "sum_ms": round(sum(ordered), 3),
        "p50_ms": round(_nearest_rank(ordered, 50), 3),
        "p95_ms": round(_nearest_rank(ordered, 95), 3),
        "max_ms": round(ordered[-1], 3),
    }


def _nearest_rank(ordered: list[float], percentile: float) -> float:
    rank = max(1, math.ceil(percentile / 100.0 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def _phase_summary(
    stages: Mapping[str, Mapping[str, Any]],
    names: tuple[str, ...],
) -> dict[str, Any]:
    selected = [stages[name] for name in names if name in stages]
    usage_fields = ("input_tokens", "output_tokens", "total_tokens")
    return {
        "logical_calls": sum(int(item["logical_calls"]) for item in selected),
        "upstream_requests": sum(int(item["upstream_requests"]) for item in selected),
        "cache_hits": sum(int(item["cache_hits"]) for item in selected),
        "logical_usage": {
            field: sum(int(item["logical_usage"][field]) for item in selected)
            for field in usage_fields
        },
        "upstream_usage": {
            field: sum(int(item["upstream_usage"][field]) for item in selected)
            for field in usage_fields
        },
        "cache_saved_tokens": sum(
            int(item["cache_saved_tokens"]) for item in selected
        ),
    }


def _empty_gateway_metrics(status: str) -> dict[str, Any]:
    return {
        "status": status,
        "rows": 0,
        "errors": {},
        "stages": {},
        "phases": {
            name: _phase_summary({}, ())
            for name in ("memory_build", "memory_qa", "query_rewrite")
        },
    }


def _audit_size(path: Path | None) -> int:
    if path is None:
        return 0
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _write_gateway_metadata(
    *,
    run_dir: Path,
    runtime: LocomoGatewayRuntime,
    metrics: Mapping[str, Any],
    audit_path: Path,
    preflight: Mapping[str, Any],
    warm_probe: Mapping[str, Any],
    failure: Mapping[str, str] | None,
    cleanup_errors: list[dict[str, str]],
    gateway_stage_metrics: Mapping[str, Any],
) -> None:
    if not run_dir.exists():
        return
    run_meta_path = run_dir / "run_meta.json"
    run_meta: dict[str, Any] = {}
    if run_meta_path.exists():
        try:
            loaded = json.loads(run_meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                run_meta = loaded
        except (OSError, json.JSONDecodeError):
            run_meta = {}
    settings = runtime.settings
    effective = run_meta.get("effective")
    effective = effective if isinstance(effective, Mapping) else {}
    run_meta["gateway"] = {
        "schema_version": 1,
        "preflight": dict(preflight),
        "conversation_concurrency": effective.get("CONCURRENCY"),
        "llm_global_concurrency": settings.llm_concurrency,
        "embedding_global_concurrency": settings.embedding_concurrency,
        "llm_model": settings.llm_model,
        "embedding_model": settings.embedding_model,
        "cache_mode": settings.cache_mode,
        "cache_path": settings.cache_path,
        "metrics_collected": bool(metrics),
        "business_audit": summarize_business_audit(audit_path),
        "gateway_stage_metrics": dict(gateway_stage_metrics),
        "audit_path": str(audit_path),
        "warm_probe": dict(warm_probe),
        "failure": dict(failure) if failure is not None else None,
        "cleanup_errors": list(cleanup_errors),
    }
    atomic_write_json(run_meta_path, run_meta, mode=0o600)


def _require_local_url(
    globals_config: Mapping[str, Any],
    field: str,
    expected_prefix: str,
) -> None:
    value = globals_config.get(field)
    if not isinstance(value, str) or not value.rstrip("/").startswith(
        expected_prefix.rstrip("/")
    ):
        raise ValueError(f"{field} must target {expected_prefix}")


def _require_attempt(
    payload: Mapping[str, Any],
    namespace: str,
    field: str,
) -> None:
    namespace_config = payload.get(namespace)
    default = (
        namespace_config.get("default")
        if isinstance(namespace_config, Mapping)
        else None
    )
    params = default.get("params") if isinstance(default, Mapping) else None
    if not isinstance(params, Mapping) or int(params.get(field, 0)) != 1:
        raise ValueError(f"{namespace}.default.params.{field} must be 1")


def _cleanup_error(operation: str, exc: Exception) -> dict[str, str]:
    return {
        "operation": operation,
        "type": type(exc).__name__,
        "message": str(exc)[:500],
    }


def _enabled(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}
