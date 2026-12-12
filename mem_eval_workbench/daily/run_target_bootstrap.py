"""Selection freezing, storage/embedding readiness, and target memory config assembly."""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import yaml

from mem_eval.benchmark.registry import (
    extract_targeted_query_ids,
    materialize_sampling_config,
    parse_sampling_config,
)
from mem_eval.common.atomic_io import atomic_write_bytes
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.common.hashing import sha256_file
from mem_eval.engine.launcher import (
    CanonicalSourcePaths,
    build_daily_source_registry,
    query_manifest_sha256,
    selection_digest,
)
from mem_eval.engine.method_profile import apply_engine
from mem_eval_workbench.daily.response_transport import (
    init_vectors,
    is_loopback_url,
    llm_store,
    load_llm_api_keys,
    should_trust_env,
)
from mem_eval_workbench.daily.suite_config import REPO_ROOT, TargetConfig


def write_immutable(path: Path, value: object) -> None:
    """Publish canonical JSON using hard-link exclusivity so existing mismatches fail closed."""
    data = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        handle.write(data)
        handle.flush()
    try:
        os.link(tmp, path)
    except FileExistsError as exc:
        if path.read_bytes() != data:
            raise SystemExit(
                f"Frozen settings differ at {path}. Use a new output directory."
            ) from exc
    finally:
        tmp.unlink(missing_ok=True)


def commit_run_spec(path: Path, run_spec: dict[str, Any]) -> None:
    """Persist ``run-spec.json`` while allowing run mode to backfill empty digest/cache_dir."""
    if not path.exists():
        write_immutable(path, run_spec)
        return
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Unreadable run-spec at {path}: {exc}") from exc
    if existing == run_spec:
        return
    if not isinstance(existing, dict):
        raise SystemExit(f"Frozen settings differ at {path}. Use a new output directory.")

    merged = json.loads(json.dumps(run_spec))
    expected_existing = json.loads(json.dumps(existing))
    for section, key in (("embedding", "digest"), ("cache_policy", "cache_dir")):
        old_cg = expected_existing.get("config_group")
        new_cg = merged.get("config_group")
        if not isinstance(old_cg, dict) or not isinstance(new_cg, dict):
            continue
        old_sec = old_cg.get(section)
        new_sec = new_cg.get(section)
        if not isinstance(old_sec, dict) or not isinstance(new_sec, dict):
            continue
        old_val = str(old_sec.get(key) or "")
        new_val = str(new_sec.get(key) or "")
        if old_val and new_val and old_val != new_val:
            raise SystemExit(
                f"Frozen settings differ at {path} ({section}.{key}: {old_val!r} != {new_val!r}). "
                "Use a new output directory."
            )
        resolved = old_val or new_val
        old_sec[key] = resolved
        new_sec[key] = resolved

    if expected_existing != merged:
        raise SystemExit(f"Frozen settings differ at {path}. Use a new output directory.")

    data = (json.dumps(merged, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, data, mode=0o644)


def git_revision(root: Path, expected: str = "") -> str:
    """Return ``HEAD`` commit SHA of ``root`` and optionally verify against ``expected``."""
    if not (root / ".git").exists():
        return expected or "unknown"
    actual = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    if expected and actual != expected:
        raise SystemExit(f"{root}: expected {expected}, found {actual}")
    return actual


def persona_hashes(root: Path) -> dict[str, str]:
    """Compute SHA-256 digests of PersonaMem benchmark CSV and referenced history files."""
    table = root / "benchmark/text/benchmark.csv"
    with table.open(encoding="utf-8", newline="") as handle:
        histories = {row["chat_history_32k_link"] for row in csv.DictReader(handle)}
    files: dict[str, str] = {}
    for name in sorted(histories | {"benchmark/text/benchmark.csv"}):
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError(f"PersonaMem path outside snapshot: {name}")
        files[name] = sha256_file(root / name)
    return files


def _collect_raw_input_hashes(
    paths: CanonicalSourcePaths, cfg: Mapping[str, Any]
) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    if paths.longmemeval_data and paths.longmemeval_data.exists():
        raw["longmemeval"] = {"longmemeval_s_cleaned_sha256": sha256_file(paths.longmemeval_data)}
    has_locomo = (
        paths.locomo_questions
        and paths.locomo_questions.exists()
        and paths.locomo_conversations
        and paths.locomo_conversations.exists()
    )
    if has_locomo and paths.locomo_questions and paths.locomo_conversations:
        raw["locomo_refined"] = {
            "questions_sha256": sha256_file(paths.locomo_questions),
            "conversations_sha256": sha256_file(paths.locomo_conversations),
        }
    if paths.beam_parquet and paths.beam_parquet.exists():
        raw["beam"] = {"100k_parquet_sha256": sha256_file(paths.beam_parquet)}
    if paths.personamem_root and paths.personamem_root.exists():
        raw["personamem"] = persona_hashes(paths.personamem_root)
    if paths.daily_v1_catalog_root and paths.daily_v1_catalog_root.is_dir():
        cat = paths.daily_v1_catalog_root
        manifest_file = cat / "daily-v1-manifest.json"
        details_file = cat / "daily-v1-query-details.jsonl"
        if manifest_file.is_file() and details_file.is_file():
            cat_hash = {
                "manifest_sha256": sha256_file(manifest_file),
                "query_details_sha256": sha256_file(details_file),
            }
            for src in parse_sampling_config(cfg):
                if src not in raw:
                    raw[src] = dict(cat_hash)
    return raw


def freeze_selection(
    paths: CanonicalSourcePaths,
    manifest_path: Path,
    *,
    sampling_path: Path,
    granularity: str = "turn",
) -> dict[str, Any]:
    """Materialize and freeze canonical dataset selection into ``manifest_path``."""
    cfg = yaml.safe_load(sampling_path.read_text(encoding="utf-8"))
    raw = _collect_raw_input_hashes(paths, cfg)
    if granularity not in {"turn", "session", "dialogue_turn"}:
        raise ValueError("Invalid LongMemEval granularity")
    registry = build_daily_source_registry(
        paths,
        raw,
        longmemeval_granularity=cast(Literal["turn", "dialogue_turn", "session"], granularity),
    )
    selections = materialize_sampling_config(cfg, registry)
    targeted_qids = extract_targeted_query_ids(cfg)
    if not selections:
        raise SystemExit("Sampling config selected zero sources.")
    if "beam" in selections:
        for query in selections["beam"].queries:
            if not query.evaluation.rubric_items:
                raise SystemExit(f"BEAM input lacks the scoring rubric for {query.query_id}.")
    sources: dict[str, Any] = {}
    for src, bundle in sorted(selections.items()):
        sources[src] = {
            "bundle_sha256": canonical_sha256(bundle),
            "history_count": len(bundle.histories),
            "query_count": len(bundle.queries),
            "query_ids": [q.query_id for q in bundle.queries],
            "history_ids": [h.history_id for h in bundle.histories],
        }
    manifest: dict[str, Any] = {
        "selection_key": cfg["sampling"]["selection_key"],
        "config_sha256": sha256_file(sampling_path),
        "longmemeval_granularity": granularity,
        "selection_digest": selection_digest(selections),
        "query_manifest_sha256": query_manifest_sha256(selections),
        "raw_inputs": raw,
        "sources": sources,
    }
    if cfg.get("sampling", {}).get("selection_kind") == "targeted" or targeted_qids:
        manifest["selection_kind"] = "targeted"
        manifest["is_smoke"] = True
        manifest["targeted_query_ids"] = list(targeted_qids)
    write_immutable(manifest_path, manifest)
    return manifest


def storage_defaults() -> tuple[str, int, list[str], tuple[str, ...]]:
    """Populate default Redis, Elasticsearch, and Milvus env vars if unset."""
    redis_host = os.getenv("REDIS_HOST", "").strip() or "127.0.0.1"
    redis_port_raw = os.getenv("REDIS_PORT", "").strip() or "16483"
    es_raw = (
        os.getenv("ES_HOSTS", "").strip()
        or os.getenv("ES_URL", "").strip()
        or "http://127.0.0.1:19200"
    )
    es_hosts = [item.strip() for item in es_raw.split(",") if item.strip()]
    if not es_hosts:
        raise ValueError(f"Invalid ES_HOSTS: {es_raw!r}")
    milvus_low = os.getenv("MILVUS_LOW", "").strip() or "http://127.0.0.1:19539"
    milvus_high = os.getenv("MILVUS_HIGH", "").strip() or milvus_low

    for key, value in (
        ("REDIS_HOST", redis_host),
        ("REDIS_PORT", redis_port_raw),
        ("ES_URL", es_hosts[0]),
        ("ES_HOSTS", ",".join(es_hosts)),
        ("MILVUS_LOW", milvus_low),
        ("MILVUS_HIGH", milvus_high),
    ):
        if not os.environ.get(key, "").strip():
            os.environ[key] = value
    return (
        redis_host,
        int(redis_port_raw),
        es_hosts,
        tuple(dict.fromkeys((milvus_low, milvus_high))),
    )


def check_storage() -> None:
    """Ping Redis, Elasticsearch, and Milvus backends."""
    from elasticsearch import Elasticsearch
    from pymilvus import MilvusClient
    from redis import Redis

    redis_host, redis_port, es_hosts, milvus_uris = storage_defaults()
    redis_url = os.getenv("MINI8_SDK_REDIS") or f"redis://{redis_host}:{redis_port}"
    with Redis.from_url(redis_url, socket_timeout=5) as redis:
        redis.ping()
    with Elasticsearch(es_hosts, request_timeout=5) as es:
        es.info()
    for uri in milvus_uris:
        client = MilvusClient(uri=uri, timeout=10)
        try:
            client.get_server_version()
        finally:
            client.close()


def ensure_storage_ready() -> None:
    """Verify storage readiness according to ``MINI8_BACKEND_MODE``."""
    if os.getenv("MINI8_SKIP_BACKEND_UP", "false").strip().lower() == "true":
        check_storage()
        return
    mode = os.getenv("MINI8_BACKEND_MODE", "auto").strip().lower() or "auto"
    if mode not in {"auto", "colima", "external"}:
        raise ValueError(f"Invalid MINI8_BACKEND_MODE={mode!r}; expected auto, colima, or external")
    if mode == "external":
        check_storage()
        return
    backend_up_script = REPO_ROOT / "deploy" / "backend" / "backend-up.sh"
    if mode == "colima":
        subprocess.run(["bash", str(backend_up_script)], check=True)
        check_storage()
        return
    try:
        check_storage()
        return
    except (KeyError, ValueError, ImportError, ModuleNotFoundError):
        raise
    except Exception as exc:
        if sys.platform == "darwin" and backend_up_script.is_file():
            subprocess.run(["bash", str(backend_up_script)], check=True)
            check_storage()
            return
        raise RuntimeError(
            "Redis/Elasticsearch/Milvus are unreachable on non-macOS host "
            f"({type(exc).__name__}: {exc}). Start external storage services first "
            "and set MINI8_BACKEND_MODE=external."
        ) from exc


def _managed_embedding_service(base_url: str) -> bool:
    return is_loopback_url(base_url) and (
        os.getenv("MINI8_SDK_PROFILE") != "1" or urlsplit(base_url).port == 11434
    )


def ensure_embedding(out: Path, *, expected_dimensions: int = 1024) -> None:
    """Verify embedding service readiness and output vector dimensionality."""
    cache_ro = os.getenv("MINI8_EMBED_CACHE_MODE", "read-write").strip().lower() == "read-only"
    skip_probe = os.getenv("MINI8_SKIP_EMBED_PROBE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if cache_ro or skip_probe:
        return
    import httpx

    endpoint = os.environ["EMBED_BASE_URL"].rstrip("/")
    managed = _managed_embedding_service(endpoint)
    embed_key = os.getenv("EMBED_API_KEY", "").strip()
    headers = {"Authorization": f"Bearer {embed_key}"} if embed_key else {}
    with httpx.Client(timeout=10, trust_env=should_trust_env(endpoint), headers=headers) as client:
        try:
            models_resp = client.get(endpoint + "/models")
            if models_resp.status_code not in {404, 405} or managed:
                models_resp.raise_for_status()
        except httpx.ConnectError:
            launcher_path = Path(
                os.getenv("MINI8_EMBED_LAUNCHER", "/Volumes/data1/agent-memory/bin/start-embedding")
            )
            if not (managed and launcher_path.is_file()):
                raise
            with (out / "embedding-service.log").open("ab") as log:
                subprocess.Popen(
                    [str(launcher_path)],
                    stdout=log,
                    stderr=log,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
            for _ in range(30):
                time.sleep(1)
                try:
                    client.get(endpoint + "/models").raise_for_status()
                    break
                except httpx.ConnectError:
                    continue
        probe = client.post(
            endpoint + "/embeddings",
            json={"model": os.environ["EMBED_MODEL_NAME"], "input": ["embedding readiness"]},
            timeout=120,
        )
        probe.raise_for_status()
        if len(probe.json()["data"][0]["embedding"]) != expected_dimensions:
            raise RuntimeError(
                f"Embedding model returned unexpected dimension (expected {expected_dimensions})"
            )


def configure_cache() -> str:
    """Resolve embedding digest and initialize LLM and embedding SQLite caches."""
    import httpx

    embed_base = os.environ["EMBED_BASE_URL"].rstrip("/")
    endpoint = embed_base.removesuffix("/v1")
    managed = _managed_embedding_service(endpoint)
    model_name = os.environ["EMBED_MODEL_NAME"]
    digest = os.getenv("MINI8_EMBED_DIGEST", "").strip()
    if not digest:
        embed_key = os.getenv("EMBED_API_KEY", "").strip()
        headers = {"Authorization": f"Bearer {embed_key}"} if embed_key else {}
        try:
            with httpx.Client(
                timeout=12, trust_env=should_trust_env(endpoint), headers=headers
            ) as client:
                tags = client.get(endpoint + "/api/tags")
                if tags.status_code == 200:
                    payload = tags.json()
                    models = payload.get("models") if isinstance(payload, dict) else None
                    if isinstance(models, list):
                        matched = next(
                            (
                                row
                                for row in models
                                if isinstance(row, dict) and row.get("name") == model_name
                            ),
                            None,
                        )
                        if matched is None and managed:
                            raise RuntimeError(
                                f"Embedding model {model_name!r} not found at {endpoint}/api/tags"
                            )
                        if matched is not None and matched.get("digest"):
                            digest = str(matched["digest"])
                        elif matched is not None and managed:
                            raise RuntimeError(
                                f"Embedding model {model_name!r} missing digest "
                                f"at {endpoint}/api/tags"
                            )
                elif managed:
                    tags.raise_for_status()
        except (httpx.HTTPError, ValueError):
            if managed:
                raise
        if not digest:
            digest = f"remote:{embed_base}|{model_name}"
    os.environ["MINI8_EMBED_DIGEST"] = digest
    init_vectors()
    llm_store()
    return digest


def parse_bool_param(value: object, *, default: bool = False) -> bool:
    """Strictly parse a boolean target parameter from YAML/env values."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value in (0, 1):
            return bool(value)
        raise ValueError(f"Invalid boolean parameter value: {value!r}")
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"Invalid boolean parameter value: {value!r}")


def apply_target_memory_config(base_config: dict[str, Any], target: TargetConfig) -> dict[str, Any]:
    """Overlay ``target`` LLM, embedding, classifier, rewrite, and engine settings."""
    config = json.loads(json.dumps(base_config))
    globals_cfg = config.setdefault("memory_api", {}).setdefault("globals", {})
    globals_cfg["add_infer"] = parse_bool_param(target.system_params.get("infer"), default=True)
    globals_cfg["llm_token_limit_enabled"] = True
    globals_cfg["llm_max_tokens"] = target.llm.max_tokens
    schema_temporal = parse_bool_param(
        target.system_params.get("schema_temporal_enabled"), default=False
    )
    globals_cfg["schema_temporal_enabled"] = schema_temporal
    if "schema_enabled" in target.system_params:
        globals_cfg["schema_enabled"] = parse_bool_param(
            target.system_params.get("schema_enabled"), default=schema_temporal
        )
    elif schema_temporal:
        globals_cfg["schema_enabled"] = True
    for group in ("construction_llm", "qa_llm"):
        globals_cfg[f"{group}_max_attempts"] = target.llm.max_attempts
        globals_cfg[f"{group}_attempt_timeout_seconds"] = target.llm.attempt_timeout_seconds
        globals_cfg[f"{group}_deadline_seconds"] = target.llm.deadline_seconds
    globals_cfg["embedding_max_attempts"] = target.embedding.max_attempts
    globals_cfg["embedding_attempt_timeout_seconds"] = target.embedding.attempt_timeout_seconds
    globals_cfg["embedding_deadline_seconds"] = target.embedding.deadline_seconds

    classifier = str(target.system_params.get("classifier", "llm")).strip().lower()
    if classifier == "keyword":
        config["memory_api"].setdefault("classifier", {})["default"] = {
            "target": "keyword",
            "params": {},
        }
    rewrite_enabled = parse_bool_param(
        target.system_params.get("query_rewrite_enabled"), default=False
    )
    query_parser = config["memory_api"].get("query_parser")
    if isinstance(query_parser, dict):
        for parser_cfg in query_parser.values():
            if not isinstance(parser_cfg, dict):
                continue
            params = parser_cfg.setdefault("params", {})
            if isinstance(params, dict):
                params["rewrite_enabled"] = rewrite_enabled
    if "engine" in target.system_params:
        apply_engine(config["memory_api"], str(target.system_params["engine"]))
    return config


def apply_target_env(target: TargetConfig) -> None:
    """Export target LLM, embedding, cache, and method parameters into ``os.environ``."""
    thinking = "true" if target.llm.thinking_enabled else "false"
    infer_val = parse_bool_param(target.system_params.get("infer"), default=True)
    rewrite_val = parse_bool_param(target.system_params.get("query_rewrite_enabled"), default=False)
    os.environ.update(
        MODEL_NAME=target.llm.model,
        ANSWER_JUDGE_MODEL=target.llm.model,
        API_BASE=target.llm.endpoint,
        JUDGE_BASE_URL=target.llm.endpoint,
        EMBED_MODEL_NAME=target.embedding.model,
        EMBED_BASE_URL=target.embedding.endpoint,
        MINI8_EMBED_DIMENSIONS=str(target.embedding.dimensions),
        MINI8_CUTOFFS=",".join(str(c) for c in target.cutoffs),
        MINI8_MAX_TOKENS=str(target.llm.max_tokens),
        ANSWER_MAX_TOKENS=str(target.llm.max_tokens),
        JUDGE_MAX_TOKENS=str(target.llm.max_tokens),
        MINI8_THINKING_ENABLED=thinking,
        MINI8_ALLOW_THINKING=thinking,
        EXTRACT_THINKING_ENABLED=thinking,
        ANSWER_JUDGE_THINKING_ENABLED=thinking,
        EXTRACT_REASONING_EFFORT=target.llm.reasoning_effort,
        ANSWER_JUDGE_REASONING_EFFORT=target.llm.reasoning_effort,
        CANONICAL_LLM_TIMEOUT_SECONDS=str(target.llm.qa_timeout_seconds),
        MINI8_LLM_RPM=str(target.llm.rpm),
        MINI8_LLM_CACHE_MODE=target.cache.llm_cache_mode,
        MINI8_EMBED_CACHE_MODE=target.cache.embedding_cache_mode,
        MINI8_INFER_ENABLED="true" if infer_val else "false",
        MINI8_CLASSIFIER=str(target.system_params.get("classifier", "llm")),
        QUERY_REWRITE_ENABLED="true" if rewrite_val else "false",
        CANONICAL_FEATURE_ARM=str(target.system_params.get("feature_arm", target.config_group)),
    )
    provider_keys = load_llm_api_keys()
    if provider_keys:
        os.environ["API_KEY"] = provider_keys[0]
        os.environ["JUDGE_API_KEY"] = os.getenv("JUDGE_API_KEY") or provider_keys[0]
    storage_defaults()


__all__ = [
    "apply_target_env",
    "apply_target_memory_config",
    "check_storage",
    "commit_run_spec",
    "configure_cache",
    "ensure_embedding",
    "ensure_storage_ready",
    "freeze_selection",
    "git_revision",
    "parse_bool_param",
    "persona_hashes",
    "storage_defaults",
    "write_immutable",
]
