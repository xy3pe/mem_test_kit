"""Run one isolated LoCoMo full-chain simulation without deleting state."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping

try:
    from gateway.shared import atomic_write_json
except ModuleNotFoundError as exc:
    if exc.name != "gateway":
        raise
    from template.gateway.shared import atomic_write_json

try:
    from locomo.gateway_runtime import LocomoGatewaySettings
    from locomo.runner import validate_locomo_gateway_config
except ModuleNotFoundError as exc:
    if exc.name != "locomo":
        raise
    from template.locomo.gateway_runtime import LocomoGatewaySettings
    from template.locomo.runner import validate_locomo_gateway_config


SIMULATION_PREFIX = "gateway-sim-"
_REQUIRED_STAGES = {"extract", "answer", "judge"}
_TAG_PATTERN = re.compile(r"^gateway-sim-[A-Za-z0-9._-]+$")


def build_simulation_environment(
    environment: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return the explicit one-turn environment used by the full-chain smoke."""

    values = dict(os.environ if environment is None else environment)
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    run_tag = values.get("RUN_TAG", "").strip()
    if not run_tag:
        run_tag = f"{SIMULATION_PREFIX}{timestamp}-{uuid.uuid4().hex[:8]}"
    if not _TAG_PATTERN.fullmatch(run_tag):
        raise ValueError(
            "RUN_TAG must match gateway-sim-[A-Za-z0-9._-]+"
        )
    scope_tag = values.get("SCOPE_TAG", "").strip() or run_tag
    if scope_tag != run_tag:
        raise ValueError("simulation SCOPE_TAG must equal RUN_TAG")
    if values.get("OUTPUT_DIR", "").strip():
        raise ValueError(
            "OUTPUT_DIR is controlled by the simulation launcher"
        )
    cache_mode = values.get(
        "LOCOMO_CACHE_MODE", "read-write-required"
    ).strip()
    if cache_mode not in {"read-write", "read-write-required"}:
        raise ValueError(
            "simulation requires LOCOMO_CACHE_MODE=read-write or "
            "read-write-required"
        )

    runs_root = Path(
        values.get(
            "SIMULATION_RUNS_ROOT",
            str(Path(__file__).resolve().parent / "runs"),
        )
    ).expanduser().resolve()
    output_dir = runs_root / f"{timestamp}_{run_tag}"
    cache_path = output_dir / "cache" / "llm-response-v1" / "cache.sqlite3"
    if output_dir.exists():
        raise FileExistsError(f"simulation output already exists: {output_dir}")

    values.update(
        {
            "RUN_TAG": run_tag,
            "SCOPE_TAG": scope_tag,
            "OUTPUT_DIR": str(output_dir),
            "LOCOMO_CACHE_PATH": str(cache_path),
            "CONV_IDS": "0",
            "MAX_SESSIONS": "1",
            "MAX_TURNS": "5",
            "MAX_QA": "1",
            "CUTOFFS": "10",
            "CONCURRENCY": "1",
            "RESUME": "0",
            "RAW_FALLBACK": "0",
            "RAW_ALWAYS": "0",
            "DATE_PREFIX": "0",
            "SKIP_WRITE": "0",
            "LOCOMO_CACHE_MODE": cache_mode,
            "LOCOMO_WARM_PROBE_ENABLED": "true",
            "MODEL_IO_CAPTURE_ENABLED": "true",
            "MODEL_IO_CAPTURE_STAGES": "extract",
            "MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE": "1",
            "PYTHONUTF8": "1",
        }
    )
    return values


def preflight_simulation(
    environment: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate provider/key/cache/stage wiring without contacting a provider."""

    values = build_simulation_environment(environment)
    return _preflight_values(values)


def _preflight_values(values: Mapping[str, str]) -> dict[str, Any]:
    settings = LocomoGatewaySettings.from_environment(values)
    config_path = _config_path(values)
    with _temporary_environment(
        {
            "LOCOMO_LLM_GATEWAY_PORT": str(settings.llm_port),
            "LOCOMO_EMBED_GATEWAY_PORT": str(settings.embedding_port),
        }
    ):
        stage_contract = validate_locomo_gateway_config(
            config_path,
            llm_gateway_url=settings.llm_gateway_url + "/v1",
            embedding_gateway_url=settings.embedding_gateway_url + "/v1",
        )
    return {
        "run_tag": values["RUN_TAG"],
        "scope_tag": values["SCOPE_TAG"],
        "output_dir": values["OUTPUT_DIR"],
        "cache_path": settings.cache_path,
        "cache_mode": settings.cache_mode,
        "llm_model": settings.llm_model,
        "embedding_model": settings.embedding_model,
        "llm_global_concurrency": settings.llm_concurrency,
        "embedding_global_concurrency": settings.embedding_concurrency,
        "state_retention": "retain",
        "stage_contract": stage_contract,
    }


def verify_simulation_artifacts(output_dir: str | Path) -> dict[str, Any]:
    """Fail closed when the one-turn chain did not exercise every required path."""

    root = Path(output_dir).resolve()
    summary_path = root / "gateway_run_summary.json"
    meta_path = root / "run_meta.json"
    if not summary_path.is_file() or not meta_path.is_file():
        raise RuntimeError(
            "simulation did not produce gateway_run_summary.json and run_meta.json"
        )
    summary = _read_json(summary_path)
    run_meta = _read_json(meta_path)
    gateway_meta = run_meta.get("gateway")
    if not isinstance(gateway_meta, Mapping):
        raise RuntimeError("run_meta.json is missing the gateway section")
    effective = run_meta.get("effective")
    effective = effective if isinstance(effective, Mapping) else {}
    if effective.get("RESUME") is not False:
        raise RuntimeError("simulation did not enforce RESUME=0")
    if gateway_meta.get("failure") is not None:
        raise RuntimeError("LoCoMo runner recorded a failure")
    if gateway_meta.get("cleanup_errors"):
        raise RuntimeError("LoCoMo runner recorded Gateway cleanup errors")

    audit = gateway_meta.get("business_audit")
    audit = audit if isinstance(audit, Mapping) else {}
    stages = audit.get("stages")
    stages = stages if isinstance(stages, Mapping) else {}
    missing_stages = sorted(_REQUIRED_STAGES - set(stages))
    if missing_stages:
        raise RuntimeError(
            "simulation audit is missing stages: " + ", ".join(missing_stages)
        )

    stage_cache_status = audit.get("stage_cache_status")
    stage_cache_status = (
        stage_cache_status if isinstance(stage_cache_status, Mapping) else {}
    )
    extract_cache_status = stage_cache_status.get("extract")
    extract_cache_status = (
        extract_cache_status
        if isinstance(extract_cache_status, Mapping)
        else {}
    )
    if int(extract_cache_status.get("miss", 0) or 0) <= 0:
        raise RuntimeError("simulation audit has no cold extraction miss")

    extraction_rows = _read_jsonl(root / "test_mem_extract_v50.jsonl")
    derived_memories = sum(
        int(row.get("derived_count", 0) or 0)
        for row in extraction_rows
    )
    if derived_memories <= 0:
        raise RuntimeError("simulation extracted no derived memories")
    recall_rows = _read_jsonl(root / "test_recall_v50.jsonl")
    recalled_memories = sum(
        int(row.get("recall_count", 0) or 0)
        for row in recall_rows
    )
    if recalled_memories <= 0:
        raise RuntimeError("simulation recalled no memories")

    warm_probe = summary.get("warm_probe")
    warm_probe = warm_probe if isinstance(warm_probe, Mapping) else {}
    if warm_probe.get("cache_status") != "hit":
        raise RuntimeError("extraction warm probe did not produce a cache hit")
    if int(warm_probe.get("upstream_requests_delta", -1)) != 0:
        raise RuntimeError("warm extraction probe reached the upstream provider")

    llm = summary.get("llm")
    llm = llm if isinstance(llm, Mapping) else {}
    llm_metrics = llm.get("metrics")
    llm_metrics = llm_metrics if isinstance(llm_metrics, Mapping) else {}
    llm_upstream_requests = int(llm_metrics.get("upstream_requests", 0) or 0)
    if llm_upstream_requests <= 0:
        raise RuntimeError("LLM Gateway received no upstream request")
    embedding = summary.get("embedding")
    embedding = embedding if isinstance(embedding, Mapping) else {}
    embedding_metrics = embedding.get("metrics")
    embedding_metrics = (
        embedding_metrics if isinstance(embedding_metrics, Mapping) else {}
    )
    upstream_embedding_requests = int(
        embedding_metrics.get("upstream_requests", 0) or 0
    )
    if upstream_embedding_requests <= 0:
        raise RuntimeError("Embedding Gateway received no upstream request")

    return {
        "status": "passed",
        "run_dir": str(root),
        "run_tag": run_meta.get("run_tag"),
        "scope_tag": run_meta.get("effective", {}).get("SCOPE_TAG"),
        "stages": dict(stages),
        "stage_cache_status": {
            str(stage): dict(statuses)
            for stage, statuses in stage_cache_status.items()
            if isinstance(statuses, Mapping)
        },
        "llm_cache": llm_metrics.get("cache"),
        "llm_upstream_requests": llm_upstream_requests,
        "embedding_upstream_requests": upstream_embedding_requests,
        "warm_probe": dict(warm_probe),
        "state_retention": "retain",
        "derived_memories": derived_memories,
        "recalled_memories": recalled_memories,
    }


def run_simulation(
    environment: Mapping[str, str] | None = None,
    *,
    preflight_only: bool = False,
) -> dict[str, Any]:
    values = build_simulation_environment(environment)
    preflight = _preflight_values(values)
    if preflight_only:
        return {"status": "preflight_passed", **preflight}

    output_dir = Path(values["OUTPUT_DIR"])
    if not output_dir.exists():
        output_dir.mkdir(parents=True, mode=0o700)
    entrypoint = Path(__file__).resolve().parent / "test_locomo_gateway_v1.py"
    completed = subprocess.run(
        [sys.executable, str(entrypoint)],
        cwd=entrypoint.parent.parent,
        env=values,
        check=False,
    )
    output_dir = Path(values["OUTPUT_DIR"])
    if completed.returncode != 0:
        result = {
            "status": "failed",
            "run_dir": str(output_dir),
            "returncode": completed.returncode,
            "state_retention": "retain",
        }
    else:
        try:
            result = verify_simulation_artifacts(output_dir)
        except Exception as exc:
            result = {
                "status": "failed",
                "run_dir": str(output_dir),
                "returncode": completed.returncode,
                "error": f"{type(exc).__name__}: {str(exc)[:1000]}",
                "state_retention": "retain",
            }
        else:
            result["returncode"] = completed.returncode
    atomic_write_json(
        output_dir / "simulation_manifest.json",
        {
            "schema_version": 1,
            "preflight": preflight,
            "result": result,
        },
        mode=0o600,
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="validate environment, secrets, config, and stages without a run",
    )
    args = parser.parse_args(argv)
    result = run_simulation(preflight_only=args.preflight)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") in {"preflight_passed", "passed"} else 1


def _config_path(environment: Mapping[str, str]) -> Path:
    raw = environment.get("LOCOMO_GATEWAY_CONFIG", "config.locomo_gateway.yml")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    return path.resolve()


def _read_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return payload


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise RuntimeError(f"simulation artifact is missing: {path.name}")
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError(f"{path.name} must contain JSON objects")
        rows.append(row)
    return rows


@contextmanager
def _temporary_environment(values: Mapping[str, str]) -> Iterator[None]:
    previous = {key: os.environ.get(key) for key in values}
    try:
        os.environ.update(values)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


if __name__ == "__main__":
    raise SystemExit(main())
