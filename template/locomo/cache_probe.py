"""Cache warm-probe helpers for isolated LoCoMo simulation."""

from __future__ import annotations

import json
import time
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

try:
    from gateway.shared import atomic_write_json
except ModuleNotFoundError as exc:
    if exc.name != "gateway":
        raise
    from template.gateway.shared import atomic_write_json

try:
    from locomo.gateway_runtime import LocomoGatewayRuntime
except ModuleNotFoundError as exc:
    if exc.name != "locomo":
        raise
    from template.locomo.gateway_runtime import LocomoGatewayRuntime


def probe_cached_extraction(
    *,
    run_dir: Path,
    runtime: LocomoGatewayRuntime,
) -> dict[str, Any]:
    """Replay one captured extraction request and require a warm cache hit."""

    capture_path = run_dir / "diagnostics" / "model_io_capture.jsonl"
    request_payload = _first_extraction_request(capture_path)
    _wait_for_cache_idle(runtime)
    upstream_before = int(
        runtime.metrics()["llm"].get("upstream_requests", 0) or 0
    )
    body = json.dumps(
        request_payload,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    request = urllib.request.Request(
        runtime.settings.llm_gateway_url + "/v1/chat/completions",
        data=body,
        headers={
            "Authorization": "Bearer mem2-extract",
            "Content-Type": "application/json",
            "X-Mem2-Cache-Profile": "exact-chat-v1",
            "X-Mem2-Correlation-Id": "locomo-warm-probe",
            "X-Mem2-Request-Timeout-Ms": "60000",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=65) as response:
        cache_status = response.headers.get("X-Mem2-Cache-Status", "")
        response.read()
        if cache_status != "hit":
            raise RuntimeError(
                f"warm extraction probe expected cache hit, got {cache_status!r}"
            )
        upstream_after = int(
            runtime.collect_metrics()["llm"].get("upstream_requests", 0) or 0
        )
        upstream_requests_delta = upstream_after - upstream_before
        if upstream_requests_delta != 0:
            raise RuntimeError(
                "warm extraction probe reached the upstream provider"
            )
        return {
            "enabled": True,
            "cache_status": cache_status,
            "http_status": response.status,
            "upstream_requests_delta": upstream_requests_delta,
        }


def add_warm_probe_to_summary(
    path: Path,
    warm_probe: Mapping[str, Any],
) -> None:
    if not warm_probe or not path.exists():
        return
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["warm_probe"] = dict(warm_probe)
    atomic_write_json(path, payload, mode=0o600)


def _first_extraction_request(path: Path) -> dict[str, Any]:
    if path.is_file():
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (
                    isinstance(row, Mapping)
                    and row.get("stage") == "extract"
                    and isinstance(row.get("request"), Mapping)
                ):
                    return dict(row["request"])
    raise RuntimeError("warm probe requires one captured extraction request")


def _wait_for_cache_idle(runtime: LocomoGatewayRuntime) -> None:
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        cache = runtime.collect_metrics()["llm"].get("cache", {})
        if cache.get("pending_writes") == 0 and cache.get("balanced") is True:
            return
        time.sleep(0.05)
    raise RuntimeError("LLM response cache did not drain before warm probe")
