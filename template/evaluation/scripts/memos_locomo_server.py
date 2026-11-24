#!/usr/bin/env python3
"""Run the server LoCoMo Gateway entry with only its memory backend replaced by MemOS."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import sys
import urllib.parse

from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

try:
    from gateway.shared import atomic_write_json
except ModuleNotFoundError as exc:
    if exc.name != "gateway":
        raise
    from template.gateway.shared import atomic_write_json

try:
    from locomo.gateway_runtime import LocomoGatewaySettings
except ModuleNotFoundError as exc:
    if exc.name != "locomo":
        raise
    from template.locomo.gateway_runtime import LocomoGatewaySettings

try:
    from evaluation.sut.memos_api import MemOSAPI
    from evaluation.sut.memos_locomo import MemOSLoCoMoBridge
except ModuleNotFoundError as exc:
    if exc.name != "evaluation":
        raise
    from template.evaluation.sut.memos_api import MemOSAPI
    from template.evaluation.sut.memos_locomo import MemOSLoCoMoBridge


MAX_CONCURRENCY = 20
MODEL = "GLM-5.2"
EMBEDDING_MODEL = "BAAI/bge-m3"
DEFAULT_SERVER_ROOT = "/home/agent-memory/benchmark/locomo/agent-memory"
DEFAULT_SERVER_SCRIPT = "locomo/test_locomo_gateway_v1.py"
DEFAULT_BASE_SCRIPT = "locomo/test_locomo_v5.py"
DEFAULT_CONFIG_SCRIPT = "locomo/config.locomo_gateway.yml"
SERVER_FILE_SHA256 = {
    "evaluation/model_access/common_call.py": (
        "630cb93cca3d1d7e7fc30634d78c883436cb572f9f13b83f00d4239542565b90"
    ),
    "evaluation/model_access/locomo_qa.py": (
        "d254eb170114acaa0f3b917d35b2cd19c4b12a477c87d74d6d4119be2eb74689"
    ),
    "evaluation/model_access/llm_adapter.py": (
        "29ecccaad57b7cd2173a99d8d497c18d635d6d1ed4532486822734f45f198410"
    ),
    "evaluation/model_access/llm_stage.py": (
        "241a46e974f83e3c99733434bc65956bcca90050ea37b363c5dcae0e2e6ba434"
    ),
    "gateway/cache_profiles.py": (
        "ad881591c66021541018b9f6b918299696fe2842460e50742d4a7f0136c6fd06"
    ),
    "gateway/config.py": (
        "bee7ac7c4b98c31209eb0a275c121fbec14f2a35e46f374183a0bd1f50332b30"
    ),
    "gateway/runtime.py": (
        "744f5d798a1810a6d99ce020234266bba1bd0eca23955cfa2ea2a8d45fa7d8fe"
    ),
    "gateway/shared.py": (
        "420267f378b387bab2344d236e5ed6f17feeed14086fccfd44d272448b03be3a"
    ),
    "gateway/uuid_normalization.py": (
        "5b9a09a53a6fc41ebbb09fc708989cab2d7922dcf8b63b61d41fb3438c9cfd9c"
    ),
    "locomo/test_locomo_gateway_v1.py": (
        "cfc4cb7c03af84956b7f96bbccba7dc1e42b154dc54d15db2a5cc03a048b816a"
    ),
    "locomo/test_locomo_v5.py": (
        "164ede8a43c96fc8447769ec16ddce731a294f8ad0ea240abb99c45f503fa417"
    ),
    "locomo/config.locomo_gateway.yml": (
        "469ec1755ed849241442790fdea9da2fd2e129fdcecfeb587289c4a381424732"
    ),
    "locomo/runner.py": (
        "9a9ca6e1b562278a49aaf771e53ba92c2a0e0bf388bbbfc846e799b36325619c"
    ),
    "locomo/gateway_runtime.py": (
        "72cd542b60942179a0279d42ded59a0486769d58ccd24732215f28fc089a3a72"
    ),
    "locomo/prompts.py": (
        "163327b67f771e88ee43defb7347cc9fdfad50dc4743690553d6f42044ef1066"
    ),
}


def verify_server_files(server_root: Path) -> dict[str, str]:
    actual: dict[str, str] = {}
    for relative, expected in SERVER_FILE_SHA256.items():
        path = server_root / relative
        if not path.is_file():
            raise FileNotFoundError(f"LoCoMo server file does not exist: {path}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != expected:
            raise ValueError(
                f"LoCoMo server file hash mismatch for {path}: "
                f"expected {expected}, found {digest}"
            )
        actual[relative] = digest
    return actual


def build_server_environment(environment: Mapping[str, str] | None = None) -> dict[str, str]:
    values = dict(os.environ if environment is None else environment)
    source_root = Path(
        values.get("LOCOMO_SERVER_ROOT", DEFAULT_SERVER_ROOT)
    ).expanduser().resolve()
    script_path = _server_file(
        values.get("LOCOMO_SERVER_SCRIPT", DEFAULT_SERVER_SCRIPT),
        source_root,
    )
    config_path = _server_file(
        values.get("LOCOMO_GATEWAY_CONFIG", DEFAULT_CONFIG_SCRIPT),
        source_root,
        script_path.parent,
    )

    output_raw = values.get("OUTPUT_DIR", "").strip()
    if not output_raw:
        raise ValueError("OUTPUT_DIR is required")
    output_dir = Path(output_raw).expanduser().resolve()

    run_tag = values.get("RUN_TAG", "").strip()
    if not run_tag:
        raise ValueError("RUN_TAG is required")
    scope_tag = values.get("SCOPE_TAG", "").strip() or run_tag
    concurrency = _bounded_int(values, "CONCURRENCY", 10, minimum=1, maximum=20)
    for name in ("MAX_TURNS", "MAX_SESSIONS", "MAX_QA", "START_CONV"):
        _nonnegative_int(values, name, _default_count(name))
    _require_full_history_scope(values)
    recall_top_k = _positive_int(values, "RECALL_TOP_K", 200)
    cutoffs = _cutoffs(values.get("CUTOFFS", "10,20,50,100,200"), recall_top_k)

    values.update(
        {
            "MEMOS_URL": _memos_url(values.get("MEMOS_URL", "")),
            "LOCOMO_SERVER_ROOT": str(source_root),
            "LOCOMO_SERVER_SCRIPT": str(script_path),
            "LOCOMO_GATEWAY_CONFIG": str(config_path),
            "OUTPUT_DIR": str(output_dir),
            "RUN_TAG": run_tag,
            "SCOPE_TAG": scope_tag,
            "CONCURRENCY": str(concurrency),
            "MAX_TURNS": values.get("MAX_TURNS", "0").strip() or "0",
            "MAX_SESSIONS": values.get("MAX_SESSIONS", "0").strip() or "0",
            "MAX_QA": values.get("MAX_QA", "0").strip() or "0",
            "START_CONV": values.get("START_CONV", "0").strip() or "0",
            "RECALL_TOP_K": str(recall_top_k),
            "CUTOFFS": cutoffs,
            "RESUME": values.get("RESUME", "0").strip() or "0",
            "RAW_FALLBACK": "0",
            "RAW_ALWAYS": "0",
            "DATE_PREFIX": "0",
            "SKIP_WRITE": values.get("SKIP_WRITE", "0").strip() or "0",
            "MODEL_NAME": MODEL,
            "LLM_MODEL": MODEL,
            "EMBED_MODEL_NAME": EMBEDDING_MODEL,
            "LOCOMO_LLM_MODEL": MODEL,
            "LOCOMO_EMBED_MODEL": EMBEDDING_MODEL,
            "EXTRACT_REASONING_EFFORT": "",
            "EXTRACT_THINKING_ENABLED": "false",
            "ANSWER_JUDGE_REASONING_EFFORT": "",
            "ANSWER_JUDGE_THINKING_ENABLED": "false",
            "MEMOS_SEARCH_MODE": values.get(
                "MEMOS_SEARCH_MODE", "fast"
            ).strip()
            or "fast",
            "PYTHONUTF8": "1",
        }
    )
    return values


def preflight(environment: Mapping[str, str] | None = None) -> dict[str, Any]:
    values = build_server_environment(environment)
    source_root = Path(values["LOCOMO_SERVER_ROOT"])
    script_path = Path(values["LOCOMO_SERVER_SCRIPT"])
    if not script_path.is_file():
        raise FileNotFoundError(f"LoCoMo Gateway script does not exist: {script_path}")
    base_script = script_path.with_name("test_locomo_v5.py")
    if not base_script.is_file():
        raise FileNotFoundError(f"LoCoMo base script does not exist: {base_script}")
    config_path = Path(values["LOCOMO_GATEWAY_CONFIG"])
    if not config_path.is_file():
        raise FileNotFoundError(f"LoCoMo Gateway config does not exist: {config_path}")
    data_path = _input_data_path(values, source_root, script_path)
    if not data_path.is_file():
        raise FileNotFoundError(f"LoCoMo dataset does not exist: {data_path}")
    server_files = verify_server_files(source_root)
    settings = LocomoGatewaySettings.from_environment(values)
    effective_models = validate_effective_models(values)
    return {
        "status": "preflight_passed",
        "server_root": str(source_root),
        "server_script": str(script_path),
        "base_script": str(base_script),
        "gateway_config": str(config_path),
        "data_file": str(data_path),
        "server_file_hashes": server_files,
        "output_dir": values["OUTPUT_DIR"],
        "run_tag": values["RUN_TAG"],
        "scope_tag": values["SCOPE_TAG"],
        "concurrency": int(values["CONCURRENCY"]),
        "max_turns": int(values["MAX_TURNS"]),
        "max_sessions": int(values["MAX_SESSIONS"]),
        "max_qa": int(values["MAX_QA"]),
        "full_history_required": _config_bool(
            values.get("MEMOS_FULL_HISTORY_REQUIRED", "0"),
            "MEMOS_FULL_HISTORY_REQUIRED",
        ),
        "expected_memory_writes": _expected_write_count(values, data_path),
        "cutoffs": [int(value) for value in values["CUTOFFS"].split(",")],
        "recall_top_k": int(values["RECALL_TOP_K"]),
        "llm_model": MODEL,
        "embedding_model": EMBEDDING_MODEL,
        "server_effective_models": effective_models,
        "extract_thinking_enabled": False,
        "extract_reasoning_effort": None,
        "answer_judge_thinking_enabled": False,
        "answer_judge_reasoning_effort": None,
        "memos_url": values["MEMOS_URL"],
        "gateway": {
            "llm_upstream_url": settings.llm_endpoint,
            "embedding_upstream_url": settings.embedding_endpoint,
            "llm_concurrency": settings.llm_concurrency,
            "embedding_concurrency": settings.embedding_concurrency,
            "cache_mode": settings.cache_mode,
            "cache_path": settings.cache_path,
        },
    }


def validate_effective_models(
    environment: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Expand the real server YAML and require the fixed evaluation models."""

    values = build_server_environment(environment)
    config_path = Path(values["LOCOMO_GATEWAY_CONFIG"])
    previous = {name: os.environ.get(name) for name in values}
    os.environ.update(values)
    try:
        from jiuwen_memory_entry.core.config_loader import load_layer

        layer = load_layer(str(config_path))
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    payload = layer.get("memory_api", layer)
    if not isinstance(payload, Mapping):
        raise ValueError("LoCoMo memory_api config must be a mapping")
    globals_config = payload.get("globals")
    if not isinstance(globals_config, Mapping):
        raise ValueError("LoCoMo memory_api.globals must be a mapping")
    effective = {
        "llm_model": str(globals_config.get("llm_model", "")).strip(),
        "embedding_model": str(
            globals_config.get("embedder_model", "")
        ).strip(),
        "extract_thinking_enabled": _config_bool(
            globals_config.get("llm_thinking_enabled"),
            "llm_thinking_enabled",
        ),
        "extract_reasoning_effort": _optional_config_text(
            globals_config.get("llm_reasoning_effort")
        ),
    }
    expected = {
        "llm_model": MODEL,
        "embedding_model": EMBEDDING_MODEL,
        "extract_thinking_enabled": False,
        "extract_reasoning_effort": None,
    }
    if effective != expected:
        raise ValueError(
            f"LoCoMo effective configuration must be {expected!r}; "
            f"found {effective!r}"
        )
    return effective


def load_server_module(environment: Mapping[str, str]) -> ModuleType:
    script_path = Path(environment["LOCOMO_SERVER_SCRIPT"]).resolve()
    test_dir = script_path.parent
    project_root = test_dir.parent
    for path in (str(test_dir), str(project_root)):
        if path not in sys.path:
            sys.path.insert(0, path)

    import dotenv

    original_load_dotenv = dotenv.load_dotenv
    dotenv.load_dotenv = lambda *args, **kwargs: False  # type: ignore[assignment]
    digest = hashlib.sha256(str(script_path).encode("utf-8")).hexdigest()[:12]
    module_name = f"_memos_locomo_gateway_{digest}"
    try:
        spec = importlib.util.spec_from_file_location(module_name, script_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load LoCoMo Gateway script: {script_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        dotenv.load_dotenv = original_load_dotenv  # type: ignore[assignment]


def install_server_adapter(
    gateway_module: ModuleType,
    *,
    api: MemOSAPI,
    scope_tag: str,
    task_visibility_timeout_seconds: float = 30.0,
) -> MemOSLoCoMoBridge:
    base_module = getattr(gateway_module, "base", None)
    if base_module is None:
        raise AttributeError("LoCoMo Gateway script does not expose its base module")
    bridge = MemOSLoCoMoBridge(
        api=api,
        scope_tag=scope_tag,
        search_mode=os.getenv("MEMOS_SEARCH_MODE", "fast").strip() or "fast",
        task_visibility_timeout_seconds=task_visibility_timeout_seconds,
        allow_preexisting=_config_bool(
            os.getenv("SKIP_WRITE", "0"),
            "SKIP_WRITE",
        ),
    )

    def assemble(*, config: Any) -> MemOSLoCoMoBridge:
        del config
        return bridge

    base_module.assemble = assemble
    return bridge


def run(environment: Mapping[str, str] | None = None) -> int:
    values = build_server_environment(environment)
    preflight_result = preflight(values)
    os.environ.update(values)
    output_dir = Path(values["OUTPUT_DIR"])
    output_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    bridge: MemOSLoCoMoBridge | None = None
    failure: dict[str, str] | None = None
    evaluation_summary_path: Path | None = None
    evaluation_summary_error: dict[str, str] | None = None
    exit_code = 1
    try:
        gateway_module = load_server_module(values)
        bridge = install_server_adapter(
            gateway_module,
            api=MemOSAPI(
                values["MEMOS_URL"],
                api_key=values.get("MEMOS_KEY", ""),
            ),
            scope_tag=values["SCOPE_TAG"],
            task_visibility_timeout_seconds=float(
                values.get("MEMOS_TASK_VISIBILITY_TIMEOUT_SECONDS", "30")
            ),
        )
        exit_code = int(gateway_module.main())
    except Exception as exc:
        failure = {"type": type(exc).__name__, "message": str(exc)[:1000]}
        raise
    finally:
        base_script = Path(values["LOCOMO_SERVER_SCRIPT"]).with_name(
            DEFAULT_BASE_SCRIPT.rsplit("/", 1)[-1]
        )
        bridge_snapshot = bridge.snapshot() if bridge is not None else None
        history_coverage = _history_coverage(
            values,
            bridge_snapshot,
            Path(preflight_result["data_file"]),
        )
        if (
            _config_bool(
                values.get("MEMOS_FULL_HISTORY_REQUIRED", "0"),
                "MEMOS_FULL_HISTORY_REQUIRED",
            )
            and not history_coverage["complete"]
        ):
            exit_code = 1
            if failure is None:
                failure = {
                    "type": "IncompleteHistoryError",
                    "message": (
                        "MemOS full-history run did not submit every LoCoMo message: "
                        f"{history_coverage['submitted_writes']}/"
                        f"{history_coverage['expected_writes']}"
                    ),
                }
        try:
            evaluation_summary_path = _write_evaluation_summary(
                output_dir,
                bridge_snapshot=bridge_snapshot,
                history_coverage=history_coverage,
            )
        except Exception as exc:
            evaluation_summary_error = {
                "type": type(exc).__name__,
                "message": str(exc)[:500],
            }
        metadata = {
            "schema_version": 1,
            "server_script": values["LOCOMO_SERVER_SCRIPT"],
            "base_script": str(base_script),
            "gateway_config": values["LOCOMO_GATEWAY_CONFIG"],
            "server_file_hashes": preflight_result["server_file_hashes"],
            "run_tag": values["RUN_TAG"],
            "scope_tag": values["SCOPE_TAG"],
            "concurrency": int(values["CONCURRENCY"]),
            "max_turns": int(values["MAX_TURNS"]),
            "max_sessions": int(values["MAX_SESSIONS"]),
            "max_qa": int(values["MAX_QA"]),
            "cutoffs": [
                int(value) for value in values["CUTOFFS"].split(",")
            ],
            "recall_top_k": int(values["RECALL_TOP_K"]),
            "full_history_required": _config_bool(
                values.get("MEMOS_FULL_HISTORY_REQUIRED", "0"),
                "MEMOS_FULL_HISTORY_REQUIRED",
            ),
            "history_coverage": history_coverage,
            "llm_model": MODEL,
            "embedding_model": EMBEDDING_MODEL,
            "extract_thinking_enabled": False,
            "extract_reasoning_effort": None,
            "answer_judge_thinking_enabled": False,
            "answer_judge_reasoning_effort": None,
            "bridge": bridge_snapshot,
            "gateway_metrics_collected": (
                output_dir / "gateway_run_summary.json"
            ).is_file(),
            "evaluation_summary_path": (
                str(evaluation_summary_path)
                if evaluation_summary_path is not None
                else None
            ),
            "evaluation_summary_error": evaluation_summary_error,
            "failure": failure,
        }
        atomic_write_json(output_dir / "memos_run_meta.json", metadata, mode=0o600)
    return exit_code


def _write_evaluation_summary(
    output_dir: Path,
    *,
    bridge_snapshot: Mapping[str, Any] | None,
    history_coverage: Mapping[str, Any],
) -> Path:
    """Publish the token, latency, and cutoff view requested by the operator."""

    phase_metrics = _read_json_object(output_dir / "test_metrics_v5.json")
    result = _read_last_json_object(output_dir / "test_result_v5.json")
    run_meta = _read_json_object(output_dir / "run_meta.json")
    gateway = run_meta.get("gateway")
    gateway = gateway if isinstance(gateway, Mapping) else {}
    gateway_metrics = gateway.get("gateway_stage_metrics")
    gateway_metrics = (
        gateway_metrics if isinstance(gateway_metrics, Mapping) else {}
    )
    llm_phases = gateway_metrics.get("phases")
    llm_phases = llm_phases if isinstance(llm_phases, Mapping) else {}
    bridge = bridge_snapshot if isinstance(bridge_snapshot, Mapping) else {}
    bridge_latency = bridge.get("latency_summary")
    bridge_latency = (
        bridge_latency if isinstance(bridge_latency, Mapping) else {}
    )
    build_seconds, search_seconds = _bridge_latency_totals(bridge)
    overall = phase_metrics.get("overall")
    overall = overall if isinstance(overall, Mapping) else {}
    cutoff_results = result.get("overall_by_cutoff")
    cutoff_results = (
        cutoff_results if isinstance(cutoff_results, Mapping) else {}
    )
    payload = {
        "schema_version": 1,
        "run_tag": run_meta.get("run_tag"),
        "history_coverage": dict(history_coverage),
        "scope_tag": run_meta.get("effective", {}).get("SCOPE_TAG"),
        "accuracy_by_cutoff": dict(cutoff_results),
        "latency": {
            "memory_build": {
                "summed_conversation_seconds": round(build_seconds, 6),
                "add_enqueue_latency": bridge_latency.get(
                    "add_enqueue", _empty_latency_stats()
                ),
                "scheduler_wait_latency": bridge_latency.get(
                    "scheduler_wait", _empty_latency_stats()
                ),
            },
            "memory_search": {
                "summed_request_seconds": round(search_seconds, 6),
                "latency": bridge_latency.get(
                    "search", _empty_latency_stats()
                ),
                "result_count": bridge.get("search_result_count", {}),
                "phase_metrics": overall.get("search"),
            },
            "answer": {"phase_metrics": overall.get("generate")},
            "judge": {"phase_metrics": overall.get("validate")},
        },
        "tokens": {
            "memory_build": llm_phases.get(
                "memory_build", _empty_phase_tokens()
            ),
            "memory_qa": llm_phases.get(
                "memory_qa", _empty_phase_tokens()
            ),
            "query_rewrite": llm_phases.get(
                "query_rewrite", _empty_phase_tokens()
            ),
        },
        "llm_stage_metrics": dict(gateway_metrics),
        "business_audit": gateway.get("business_audit"),
        "bridge": bridge,
    }
    path = output_dir / "memos_evaluation_summary.json"
    atomic_write_json(path, payload, mode=0o600)
    return path


def _bridge_latency_totals(bridge: Mapping[str, Any]) -> tuple[float, float]:
    users = bridge.get("users")
    users = users if isinstance(users, Mapping) else {}
    build_seconds = 0.0
    search_seconds = 0.0
    for user in users.values():
        if not isinstance(user, Mapping):
            continue
        build_seconds += float(user.get("memory_build_elapsed_seconds", 0) or 0)
        search_seconds += float(user.get("search_elapsed_seconds", 0) or 0)
    return build_seconds, search_seconds


def _empty_latency_stats() -> dict[str, float | int]:
    return {
        "sample_count": 0,
        "sum_seconds": 0.0,
        "p50_seconds": 0.0,
        "p95_seconds": 0.0,
        "max_seconds": 0.0,
    }


def _empty_phase_tokens() -> dict[str, Any]:
    usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    return {
        "logical_calls": 0,
        "upstream_requests": 0,
        "cache_hits": 0,
        "logical_usage": dict(usage),
        "upstream_usage": dict(usage),
        "cache_saved_tokens": 0,
    }


def _read_json_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _read_last_json_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    last: dict[str, Any] | None = None
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                last = value
    return last or {}


def _require_full_history_scope(values: Mapping[str, str]) -> None:
    required = _config_bool(
        values.get("MEMOS_FULL_HISTORY_REQUIRED", "0"),
        "MEMOS_FULL_HISTORY_REQUIRED",
    )
    if not required:
        return
    invalid = [
        name
        for name in ("MAX_TURNS", "MAX_SESSIONS", "MAX_QA")
        if _nonnegative_int(values, name, 0) != 0
    ]
    if invalid:
        raise ValueError(
            "full-history MemOS run requires zero-unlimited limits; got "
            + ", ".join(
                f"{name}={values.get(name, '0')}" for name in invalid
            )
        )
    if _nonnegative_int(values, "START_CONV", 0) != 0:
        raise ValueError("full-history MemOS run requires START_CONV=0")
    if values.get("CONV_IDS", "").strip():
        raise ValueError("full-history MemOS run must cover every conversation")
    if _config_bool(values.get("SKIP_WRITE", "0"), "SKIP_WRITE"):
        raise ValueError("full-history MemOS run cannot skip writes")


def _expected_write_count(values: Mapping[str, str], data_path: Path) -> int:
    conversations = json.loads(data_path.read_text(encoding="utf-8"))
    if not isinstance(conversations, list):
        raise ValueError("LoCoMo dataset must be a JSON list")
    configured_ids = values.get("CONV_IDS", "").strip()
    if configured_ids:
        conversation_ids = [
            int(value.strip())
            for value in configured_ids.split(",")
            if value.strip()
        ]
    else:
        start = _nonnegative_int(values, "START_CONV", 0)
        conversation_ids = list(range(start, len(conversations)))
    max_sessions = _nonnegative_int(values, "MAX_SESSIONS", 0)
    max_turns = _nonnegative_int(values, "MAX_TURNS", 0)
    expected = 0
    for conversation_id in conversation_ids:
        if not 0 <= conversation_id < len(conversations):
            raise ValueError(f"CONV_IDS contains out-of-range id {conversation_id}")
        conversation = conversations[conversation_id]
        if not isinstance(conversation, Mapping):
            raise ValueError(f"LoCoMo conversation {conversation_id} must be an object")
        messages = conversation.get("conversation")
        if not isinstance(messages, Mapping):
            raise ValueError(
                f"LoCoMo conversation {conversation_id} has no conversation object"
            )
        session_keys = sorted(
            (
                key
                for key in messages
                if key.startswith("session_") and not key.endswith("_date_time")
            ),
            key=_session_number,
        )
        if max_sessions > 0:
            session_keys = session_keys[:max_sessions]
        for session_key in session_keys:
            turns = messages[session_key]
            if not isinstance(turns, list):
                continue
            if max_turns > 0:
                turns = turns[:max_turns]
            for turn in turns:
                if not isinstance(turn, Mapping):
                    continue
                text = str(turn.get("text", ""))
                caption = turn.get("blip_caption")
                if caption:
                    text += f"(image caption: {caption})"
                if text.strip():
                    expected += 1
    return expected


def _history_coverage(
    values: Mapping[str, str],
    bridge: Mapping[str, Any] | None,
    data_path: Path,
) -> dict[str, Any]:
    expected = _expected_write_count(values, data_path)
    submitted = 0
    records = 0
    errors: list[str] = []
    users = bridge.get("users") if isinstance(bridge, Mapping) else None
    if isinstance(users, Mapping):
        for user in users.values():
            if not isinstance(user, Mapping):
                continue
            submitted += int(user.get("add_calls", 0) or 0)
            records += int(user.get("added_records", 0) or 0)
            user_errors = user.get("errors", [])
            if isinstance(user_errors, list):
                errors.extend(str(error) for error in user_errors)
    return {
        "expected_writes": expected,
        "submitted_writes": submitted,
        "added_records": records,
        "add_errors": errors,
        "complete": submitted == expected and not errors,
    }


def _session_number(key: str) -> int:
    return int(key.rsplit("_", 1)[1])


def _input_data_path(
    values: Mapping[str, str],
    source_root: Path,
    script_path: Path,
) -> Path:
    configured = values.get("INPUT_DATA_FILE", "").strip()
    if configured:
        path = Path(configured).expanduser()
        return path.resolve() if path.is_absolute() else (script_path.parent / path).resolve()
    del source_root
    return script_path.parent / "locomo10.json"


def _server_file(raw: str, source_root: Path, script_dir: Path | None = None) -> Path:
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path.resolve()
    if script_dir is not None:
        candidate = script_dir / path
        if candidate.exists():
            return candidate.resolve()
    return (source_root / path).resolve()


def _memos_url(raw: str) -> str:
    value = raw.strip().rstrip("/")
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("MEMOS_URL must be an HTTP(S) URL")
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("MEMOS_URL must use loopback; MemOS API is not exposed remotely")
    return value


def _cutoffs(raw: str, recall_top_k: int) -> str:
    values = []
    for item in raw.split(","):
        if not item.strip():
            continue
        value = int(item)
        if value <= 0:
            raise ValueError("CUTOFFS values must be positive")
        values.append(value)
    if not values:
        raise ValueError("CUTOFFS must contain at least one positive integer")
    if max(values) > recall_top_k:
        raise ValueError("CUTOFFS cannot exceed RECALL_TOP_K")
    return ",".join(str(value) for value in values)


def _default_count(name: str) -> int:
    del name
    return 0


def _nonnegative_int(values: Mapping[str, str], name: str, default: int) -> int:
    raw = values.get(name, str(default)).strip()
    if not raw:
        return default
    value = int(raw)
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _positive_int(values: Mapping[str, str], name: str, default: int) -> int:
    value = _nonnegative_int(values, name, default)
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _bounded_int(
    values: Mapping[str, str],
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    value = _positive_int(values, name, default)
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _config_bool(value: object, name: str) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean, got {value!r}")


def _optional_config_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="validate the server scripts, data, and Gateway settings without a run",
    )
    args = parser.parse_args(argv)
    if args.preflight:
        print(json.dumps(preflight(), ensure_ascii=False, indent=2))
        return 0
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
