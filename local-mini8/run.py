"""Prepare or run one Agent Memory evaluation target with config-group settings and fixed daily reporting."""

from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from daily_report import generate_report_for_run
from suite_config import TargetConfig, load_suite_config

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_SUITE = HERE / "daily_suite.yml"
DEFAULT_SAMPLING = HERE / "sampling.yml"


def sha(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def write_immutable(path: Path, value: object) -> None:
    data = (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        handle.write(data)
        handle.flush()
    try:
        os.link(tmp, path)
    except FileExistsError:
        if path.read_bytes() != data:
            raise SystemExit(
                f"Frozen settings differ at {path}. Use a new output directory."
            )
    finally:
        tmp.unlink(missing_ok=True)


def commit_run_spec(path: Path, run_spec: dict) -> None:
    """Persist run-spec.json while allowing run mode to backfill empty prepare-time digest/cache_dir."""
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
        raise SystemExit(
            f"Frozen settings differ at {path}. Use a new output directory."
        )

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
        raise SystemExit(
            f"Frozen settings differ at {path}. Use a new output directory."
        )

    data = (
        json.dumps(merged, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def git_revision(root: Path, expected: str = "") -> str:
    if not (root / ".git").exists():
        return expected or "unknown"
    actual = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    if expected and actual != expected:
        raise SystemExit(f"{root}: expected {expected}, found {actual}")
    return actual


def persona_hashes(root: Path) -> dict[str, str]:
    table = root / "benchmark/text/benchmark.csv"
    with table.open(encoding="utf-8", newline="") as handle:
        histories = {row["chat_history_32k_link"] for row in csv.DictReader(handle)}
    files: dict[str, str] = {}
    for name in sorted(histories | {"benchmark/text/benchmark.csv"}):
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError(f"PersonaMem path outside snapshot: {name}")
        files[name] = sha(root / name)
    return files


def freeze_selection(
    paths,
    manifest_path: Path,
    *,
    sampling_path: Path = DEFAULT_SAMPLING,
    granularity: str = "turn",
) -> dict:
    from evaluation.benchmark.source import parse_sampling_config
    from evaluation.contracts.specs import canonical_sha256
    from evaluation.control.canonical_launcher import (
        build_daily_source_registry,
        query_manifest_sha256,
        selection_digest,
    )

    cfg = yaml.safe_load(sampling_path.read_text(encoding="utf-8"))
    raw: dict[str, object] = {}
    if paths.longmemeval_data and paths.longmemeval_data.exists():
        raw["longmemeval"] = {
            "longmemeval_s_cleaned_sha256": sha(paths.longmemeval_data)
        }
    if (
        paths.locomo_questions
        and paths.locomo_questions.exists()
        and paths.locomo_conversations
        and paths.locomo_conversations.exists()
    ):
        raw["locomo_refined"] = {
            "questions_sha256": sha(paths.locomo_questions),
            "conversations_sha256": sha(paths.locomo_conversations),
        }
    if paths.beam_parquet and paths.beam_parquet.exists():
        raw["beam"] = {"100k_parquet_sha256": sha(paths.beam_parquet)}
    if paths.personamem_root and paths.personamem_root.exists():
        raw["personamem"] = persona_hashes(paths.personamem_root)
    if paths.daily_v1_catalog_root and paths.daily_v1_catalog_root.is_dir():
        cat = paths.daily_v1_catalog_root
        manifest_file = cat / "daily-v1-manifest.json"
        details_file = cat / "daily-v1-query-details.jsonl"
        if manifest_file.is_file() and details_file.is_file():
            cat_hash = {
                "manifest_sha256": sha(manifest_file),
                "query_details_sha256": sha(details_file),
            }
            for src in parse_sampling_config(cfg):
                if src not in raw:
                    raw[src] = dict(cat_hash)

    registry = build_daily_source_registry(
        paths, raw, longmemeval_granularity=granularity
    )
    selections = {
        src: registry.create(src).materialize(req)
        for src, req in parse_sampling_config(cfg).items()
    }
    targeted_qids = cfg.get("sampling", {}).get("targeted_query_ids")
    if isinstance(targeted_qids, list) and targeted_qids:
        from dataclasses import replace

        wanted = {str(q).strip() for q in targeted_qids if str(q).strip()}
        filtered_selections = {}
        for src, bundle in selections.items():
            kept_queries = tuple(q for q in bundle.queries if q.query_id in wanted)
            if not kept_queries:
                continue
            needed_hids = {q.history_id for q in kept_queries}
            kept_histories = tuple(h for h in bundle.histories if h.history_id in needed_hids)
            filtered_selections[src] = replace(
                bundle,
                histories=kept_histories,
                queries=kept_queries,
            )
        if not filtered_selections:
            raise SystemExit("Targeted query_ids matched zero queries in canonical pool.")
        selections = filtered_selections
    if not selections:
        raise SystemExit("Sampling config selected zero sources.")
    if "beam" in selections:
        for query in selections["beam"].queries:
            if not query.evaluation.rubric_items:
                raise SystemExit(
                    f"BEAM input lacks the scoring rubric for {query.query_id}."
                )
    sources = {}
    for src, bundle in sorted(selections.items()):
        sources[src] = {
            "bundle_sha256": canonical_sha256(bundle),
            "history_count": len(bundle.histories),
            "query_count": len(bundle.queries),
            "query_ids": [q.query_id for q in bundle.queries],
        }
        print(
            f"{src}: {len(bundle.queries)} queries, {len(bundle.histories)} histories",
            flush=True,
        )
    manifest = {
        "selection_key": cfg["sampling"]["selection_key"],
        "config_sha256": sha(sampling_path),
        "longmemeval_granularity": granularity,
        "selection_digest": selection_digest(selections),
        "query_manifest_sha256": query_manifest_sha256(selections),
        "raw_inputs": raw,
        "sources": sources,
    }
    if cfg.get("sampling", {}).get("selection_kind") == "targeted":
        manifest["selection_kind"] = "targeted"
        manifest["is_smoke"] = True
        manifest["targeted_query_ids"] = list(targeted_qids or [])
    write_immutable(manifest_path, manifest)
    return manifest


def ensure_storage_ready() -> None:
    if os.getenv("MINI8_SKIP_BACKEND_UP", "false").strip().lower() == "true":
        check_storage()
        return
    mode = os.getenv("MINI8_BACKEND_MODE", "auto").strip().lower() or "auto"
    if mode not in {"auto", "colima", "external"}:
        raise ValueError(
            f"Invalid MINI8_BACKEND_MODE={mode!r}; expected auto, colima, or external"
        )
    if mode == "external":
        check_storage()
        return
    if mode == "colima":
        subprocess.run(["bash", str(HERE / "backend-up.sh")], check=True)
        check_storage()
        return
    # mode == "auto": reuse already-running backends on any OS (Linux/macOS);
    # fall back to local Colima container only on macOS.
    try:
        check_storage()
        return
    except (KeyError, ValueError, ImportError, ModuleNotFoundError):
        raise
    except Exception as exc:
        if sys.platform == "darwin":
            subprocess.run(["bash", str(HERE / "backend-up.sh")], check=True)
            check_storage()
            return
        raise RuntimeError(
            "Redis/Elasticsearch/Milvus are unreachable on non-macOS host "
            f"({type(exc).__name__}: {exc}). "
            "Start external storage services first (e.g. ./infra.sh) and set MINI8_BACKEND_MODE=external."
        ) from exc


def _storage_defaults() -> tuple[str, int, list[str], tuple[str, ...]]:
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
    from elasticsearch import Elasticsearch
    from pymilvus import MilvusClient
    from redis import Redis

    redis_host, redis_port, es_hosts, milvus_uris = _storage_defaults()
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


def _managed_embedding_service(base_url: str) -> bool:
    from response_transport import is_loopback_url
    from urllib.parse import urlsplit

    return is_loopback_url(base_url) and (
        os.getenv("MINI8_SDK_PROFILE") != "1" or urlsplit(base_url).port == 11434
    )


def ensure_embedding(out: Path, *, expected_dimensions: int = 1024) -> None:
    if (
        os.getenv("MINI8_EMBED_CACHE_MODE", "read-write").strip().lower()
        == "read-only"
        or os.getenv("MINI8_SKIP_EMBED_PROBE", "").strip().lower()
        in {"1", "true", "yes", "on"}
    ):
        return
    import httpx
    from response_transport import should_trust_env

    endpoint = os.environ["EMBED_BASE_URL"].rstrip("/")
    managed = _managed_embedding_service(endpoint)
    embed_key = os.getenv("EMBED_API_KEY", "").strip()
    headers = {"Authorization": f"Bearer {embed_key}"} if embed_key else {}
    with httpx.Client(
        timeout=10, trust_env=should_trust_env(endpoint), headers=headers
    ) as client:
        try:
            models_resp = client.get(endpoint + "/models")
            if models_resp.status_code not in {404, 405} or managed:
                models_resp.raise_for_status()
        except httpx.ConnectError:
            launcher_path = Path(
                os.getenv(
                    "MINI8_EMBED_LAUNCHER",
                    "/Volumes/data1/agent-memory/bin/start-embedding",
                )
            )
            if managed and launcher_path.is_file():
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
            else:
                raise
        probe = client.post(
            endpoint + "/embeddings",
            json={
                "model": os.environ["EMBED_MODEL_NAME"],
                "input": ["embedding readiness"],
            },
            timeout=120,
        )
        probe.raise_for_status()
        if len(probe.json()["data"][0]["embedding"]) != expected_dimensions:
            raise RuntimeError(
                f"Embedding model returned unexpected dimension (expected {expected_dimensions})"
            )


def configure_cache() -> str:
    import httpx
    from response_transport import (
        init_vectors,
        llm_store,
        should_trust_env,
    )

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
                    models = (
                        payload.get("models") if isinstance(payload, dict) else None
                    )
                    if isinstance(models, list):
                        matched = next(
                            (
                                row
                                for row in models
                                if isinstance(row, dict)
                                and row.get("name") == model_name
                            ),
                            None,
                        )
                        if matched is None:
                            if managed:
                                raise RuntimeError(
                                    f"Embedding model {model_name!r} not found at {endpoint}/api/tags"
                                )
                        elif matched.get("digest"):
                            digest = str(matched["digest"])
                        elif managed:
                            raise RuntimeError(
                                f"Embedding model {model_name!r} missing digest at {endpoint}/api/tags"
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


def _parse_bool_param(value: object, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value in (0, 1):
            return bool(value)
        raise ValueError(f"Invalid boolean parameter value: {value!r}")
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"Invalid boolean parameter value: {value!r}")


def _apply_target_memory_config(
    base_config: dict,
    target: TargetConfig,
) -> dict:
    config = json.loads(json.dumps(base_config))
    globals_cfg = config.setdefault("memory_api", {}).setdefault("globals", {})
    globals_cfg["add_infer"] = _parse_bool_param(
        target.system_params.get("infer"), default=True
    )
    globals_cfg["llm_token_limit_enabled"] = True
    globals_cfg["llm_max_tokens"] = target.llm.max_tokens
    schema_temporal_enabled = _parse_bool_param(
        target.system_params.get("schema_temporal_enabled"), default=False
    )
    globals_cfg["schema_temporal_enabled"] = schema_temporal_enabled
    if "schema_enabled" in target.system_params:
        globals_cfg["schema_enabled"] = _parse_bool_param(
            target.system_params.get("schema_enabled"),
            default=schema_temporal_enabled,
        )
    elif schema_temporal_enabled:
        globals_cfg["schema_enabled"] = True
    for group in ("construction_llm", "qa_llm"):
        globals_cfg[group + "_max_attempts"] = target.llm.max_attempts
        globals_cfg[group + "_attempt_timeout_seconds"] = (
            target.llm.attempt_timeout_seconds
        )
        globals_cfg[group + "_deadline_seconds"] = target.llm.deadline_seconds
    globals_cfg["embedding_max_attempts"] = target.embedding.max_attempts
    globals_cfg["embedding_attempt_timeout_seconds"] = (
        target.embedding.attempt_timeout_seconds
    )
    globals_cfg["embedding_deadline_seconds"] = target.embedding.deadline_seconds

    classifier = str(target.system_params.get("classifier", "llm")).strip().lower()
    if classifier == "keyword":
        config["memory_api"].setdefault("classifier", {})["default"] = {
            "target": "keyword",
            "params": {},
        }
    rewrite_enabled = _parse_bool_param(
        target.system_params.get("query_rewrite_enabled"), default=False
    )
    query_parser = config["memory_api"].get("query_parser")
    if isinstance(query_parser, dict):
        for parser_cfg in query_parser.values():
            if not isinstance(parser_cfg, dict):
                continue
            params = parser_cfg.get("params")
            if params is None:
                params = {}
                parser_cfg["params"] = params
            if isinstance(params, dict):
                params["rewrite_enabled"] = rewrite_enabled
    if "engine" in target.system_params:
        from evaluation.control.memory_overrides import apply_engine

        apply_engine(config["memory_api"], target.system_params["engine"])
    if target.system_params.get("memory_overrides"):
        from evaluation.control.memory_overrides import apply_overrides

        apply_overrides(config["memory_api"], target.system_params["memory_overrides"])
    return config


def _load_provider_keys() -> tuple[str, ...]:
    keys: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        token = raw.strip()
        if not token or token.startswith("#") or token in seen:
            return
        seen.add(token)
        keys.append(token)

    keys_file = os.getenv("MINI8_PROVIDER_KEYS_FILE", "").strip()
    if keys_file:
        path = Path(keys_file)
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                _add(line)
    raw_multi = os.getenv("MINI8_PROVIDER_KEYS", "").strip()
    if raw_multi:
        for chunk in raw_multi.replace("\n", ",").split(","):
            _add(chunk)
    for var in ("API_KEY", "MINI8_PROVIDER_KEY", "JUDGE_API_KEY"):
        _add(os.getenv(var, ""))
    return tuple(keys)


def _apply_target_env(target: TargetConfig) -> None:
    os.environ["MODEL_NAME"] = target.llm.model
    os.environ["ANSWER_JUDGE_MODEL"] = target.llm.model
    os.environ["API_BASE"] = target.llm.endpoint
    os.environ["JUDGE_BASE_URL"] = target.llm.endpoint
    os.environ["EMBED_MODEL_NAME"] = target.embedding.model
    os.environ["EMBED_BASE_URL"] = target.embedding.endpoint
    os.environ["MINI8_EMBED_DIMENSIONS"] = str(target.embedding.dimensions)
    os.environ["MINI8_CUTOFFS"] = ",".join(str(c) for c in target.cutoffs)
    os.environ["MINI8_MAX_TOKENS"] = str(target.llm.max_tokens)
    os.environ["ANSWER_MAX_TOKENS"] = str(target.llm.max_tokens)
    os.environ["JUDGE_MAX_TOKENS"] = str(target.llm.max_tokens)
    os.environ["MINI8_THINKING_ENABLED"] = (
        "true" if target.llm.thinking_enabled else "false"
    )
    os.environ["MINI8_ALLOW_THINKING"] = (
        "true" if target.llm.thinking_enabled else "false"
    )
    os.environ["EXTRACT_THINKING_ENABLED"] = (
        "true" if target.llm.thinking_enabled else "false"
    )
    os.environ["ANSWER_JUDGE_THINKING_ENABLED"] = (
        "true" if target.llm.thinking_enabled else "false"
    )
    os.environ["EXTRACT_REASONING_EFFORT"] = target.llm.reasoning_effort
    os.environ["ANSWER_JUDGE_REASONING_EFFORT"] = target.llm.reasoning_effort
    os.environ["CANONICAL_LLM_TIMEOUT_SECONDS"] = str(target.llm.qa_timeout_seconds)
    os.environ["MINI8_LLM_RPM"] = str(target.llm.rpm)
    os.environ["MINI8_LLM_CACHE_MODE"] = target.cache.llm_cache_mode
    os.environ["MINI8_EMBED_CACHE_MODE"] = target.cache.embedding_cache_mode

    infer_val = _parse_bool_param(target.system_params.get("infer"), default=True)
    os.environ["MINI8_INFER_ENABLED"] = "true" if infer_val else "false"
    os.environ["MINI8_CLASSIFIER"] = str(target.system_params.get("classifier", "llm"))
    rewrite_val = _parse_bool_param(
        target.system_params.get("query_rewrite_enabled"), default=False
    )
    os.environ["QUERY_REWRITE_ENABLED"] = "true" if rewrite_val else "false"
    os.environ["CANONICAL_FEATURE_ARM"] = str(
        target.system_params.get("feature_arm", target.config_group)
    )
    provider_keys = _load_provider_keys()
    provider_key = provider_keys[0] if provider_keys else ""
    if provider_key:
        os.environ["API_KEY"] = provider_key
        os.environ["JUDGE_API_KEY"] = os.getenv("JUDGE_API_KEY") or provider_key
    _storage_defaults()


def _terminate_process_group(
    proc: subprocess.Popen[bytes] | subprocess.Popen[str],
    *,
    grace_seconds: float = 5.0,
    kill_wait_seconds: float = 2.0,
) -> None:
    """Terminate a child started with start_new_session=True along with all descendants."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except PermissionError:
        proc.terminate()
    try:
        proc.wait(timeout=max(0.5, grace_seconds))
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except PermissionError:
        proc.kill()
    try:
        proc.wait(timeout=max(0.5, kill_wait_seconds))
    except subprocess.TimeoutExpired:
        pass


def _run_launcher_with_timebox(
    cmd: list[str],
    cwd: Path,
    *,
    hard_deadline_epoch: float | None = None,
    on_interrupt=None,
) -> tuple[int, bool]:
    """Run launcher in its own process group so interrupts and time-boxes leave zero orphans."""
    proc = subprocess.Popen(cmd, cwd=cwd, start_new_session=True)
    prev_sigterm = None
    interrupted = False

    def _on_sigterm(_signum: int, _frame: object) -> None:
        nonlocal interrupted
        interrupted = True
        if on_interrupt is not None:
            try:
                on_interrupt()
            except Exception:
                pass
        _terminate_process_group(proc, grace_seconds=5.0, kill_wait_seconds=2.0)
        raise KeyboardInterrupt("Received SIGTERM")

    try:
        if signal.getsignal(signal.SIGTERM) is not None:
            prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
    except ValueError:
        prev_sigterm = None

    time_boxed = False
    try:
        if hard_deadline_epoch is not None:
            remaining = max(0.0, hard_deadline_epoch - time.time())
            try:
                rc = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                time_boxed = True
                _terminate_process_group(proc)
                rc = 3
        else:
            rc = proc.wait()
        if rc == 3:
            time_boxed = True
        return int(rc), time_boxed
    finally:
        if proc.poll() is None:
            _terminate_process_group(proc)
        if prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except ValueError:
                pass


def run_with_report(
    cmd: list[str],
    out: Path,
    manifest: dict,
    target: TargetConfig,
    *,
    run_spec_base: dict,
    hard_deadline_epoch: float | None = None,
    time_limit_seconds: float | None = None,
) -> int:
    state = {
        "started_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "steps": [],
        "state": "preflight",
        "note": "",
        "completion_reason": "running",
        "time_limit_seconds": time_limit_seconds,
    }
    status_path = out / "run-status.md"
    status_json_path = out / "run-status.json"
    sources = manifest["sources"]
    expected = sum(item["query_count"] for item in sources.values())
    expected_cutoffs = expected * len(target.cutoffs)

    def record() -> None:
        thinking_label = "开启" if target.llm.thinking_enabled else "关闭"
        cutoffs_label = ", ".join(f"Top {c}" for c in target.cutoffs)
        updated_at = datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")
        lines = [
            f"# 每日评测运行记录 — {target.subject_name}（{target.config_group}）",
            "",
            f"开始时间  {state['started_at']}",
            f"运行状态  {state['state']}",
            f"LLM 模型  {target.llm.model}（最大输出 Token：{target.llm.max_tokens}，深度思考：{thinking_label}）",
            f"检索深度  {cutoffs_label}（主评 Top {target.primary_cutoff}）",
            "",
            "| 数据集 | 已选题数 | 历史数 |",
            "|---|---:|---:|",
            *[
                f"| {name} | {entry['query_count']} | {entry['history_count']} |"
                for name, entry in sorted(sources.items())
            ],
            "",
            *["- " + msg for msg in state["steps"]],
            "",
            state["note"],
            "",
            "更新时间  " + updated_at,
        ]
        with tempfile.NamedTemporaryFile(
            dir=out, mode="w", encoding="utf-8", delete=False
        ) as handle:
            handle.write("\n".join(lines) + "\n")
            tmp_md = handle.name
        os.chmod(tmp_md, 0o644)
        os.replace(tmp_md, status_path)

        status_doc = {
            "started_at": state["started_at"],
            "updated_at": updated_at,
            "state": state["state"],
            "completion_reason": state["completion_reason"],
            "time_limit_seconds": state["time_limit_seconds"],
            "note": state["note"],
        }
        with tempfile.NamedTemporaryFile(
            dir=out, mode="w", encoding="utf-8", delete=False
        ) as handle:
            handle.write(
                json.dumps(status_doc, ensure_ascii=False, indent=2) + "\n"
            )
            tmp_js = handle.name
        os.chmod(tmp_js, 0o644)
        os.replace(tmp_js, status_json_path)

    with (out / ".daily-run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("This experiment is already running")
        exit_code = 1
        try:
            record()
            ensure_storage_ready()
            state["steps"].append("Redis、Elasticsearch、Milvus 健康检查通过。")
            ensure_embedding(out, expected_dimensions=target.embedding.dimensions)
            state["steps"].append(f"Embedding ({target.embedding.model}) 探测通过。")
            record()
            if not _load_provider_keys():
                raise ValueError(
                    "Missing API_KEY / MINI8_PROVIDER_KEY / MINI8_PROVIDER_KEYS_FILE"
                )
            embed_digest = configure_cache()
            state["steps"].append("LLM 与 Embedding SQLite 缓存已就绪。")
            cache_dep = {
                "endpoint": target.llm.endpoint,
                "model": target.llm.model,
                "max_tokens": target.llm.max_tokens,
                "thinking": "enabled" if target.llm.thinking_enabled else "disabled",
                "embedding_digest": embed_digest,
                "cache_dir": os.environ["MINI8_CACHE_DIR"],
            }
            write_immutable(out / "cache-deployment.json", cache_dep)
            run_spec = json.loads(json.dumps(run_spec_base))
            run_spec["config_group"]["embedding"]["digest"] = embed_digest
            run_spec["config_group"]["cache_policy"]["cache_dir"] = os.environ[
                "MINI8_CACHE_DIR"
            ]
            commit_run_spec(out / "run-spec.json", run_spec)

            state["state"] = "running"
            record()

            def _mark_interrupted() -> None:
                state.update(
                    state="interrupted",
                    completion_reason="interrupted",
                    note="评测进程已中断；保留本次运行产物。",
                )
                record()

            launcher_rc, time_boxed = _run_launcher_with_timebox(
                cmd,
                out,
                hard_deadline_epoch=hard_deadline_epoch,
                on_interrupt=_mark_interrupted,
            )
            report_path = out / "report.json"
            if time_boxed:
                limit_note = (
                    f"（上限 {time_limit_seconds / 3600.0:.2f}h）"
                    if time_limit_seconds
                    else ""
                )
                state.update(
                    state="time_boxed",
                    completion_reason="time_boxed",
                    note=f"已达时限提前优雅收尾{limit_note}，已完成题项报告见 [daily_eval_report.html](daily_eval_report.html) / [daily_eval_report.md](daily_eval_report.md)。",
                )
                exit_code = 3
            elif report_path.is_file():
                native_report = json.loads(report_path.read_text(encoding="utf-8"))
                if (
                    (out / "EXPERIMENT_COMPLETE").is_file()
                    and native_report["query_count"] == expected
                    and set(native_report["source_ids"]) == set(sources)
                    and native_report["query_cutoff_count"] == expected_cutoffs
                    and native_report["status_counts"]
                    == {"succeeded": expected_cutoffs}
                ):
                    state.update(
                        state="completed",
                        completion_reason="completed",
                        note="完整评测报告见 [daily_eval_report.html](daily_eval_report.html) / [daily_eval_report.md](daily_eval_report.md)。",
                    )
                    exit_code = 0
                else:
                    state.update(
                        state="completed_with_errors",
                        completion_reason="completed_with_errors",
                        note="评测已结束，存在失败或未完成题项，详见 [daily_eval_report.md](daily_eval_report.md)。",
                    )
                    exit_code = 1
            elif not (out / "runtime/canonical-launcher.json").is_file():
                raise RuntimeError(
                    f"Launcher did not finish (exit {launcher_rc})"
                )
        except KeyboardInterrupt:
            state.update(
                state="interrupted",
                completion_reason="interrupted",
                note="评测进程已中断；保留本次运行产物。",
            )
            raise
        except SystemExit as exc:
            if exc.code not in (None, 0):
                preflight = state["state"] == "preflight"
                state.update(
                    state="blocked" if preflight else "failed",
                    completion_reason="blocked" if preflight else "failed",
                    note=str(exc.code) + ("（止于运行前检查）" if preflight else ""),
                )
            raise
        except Exception as exc:
            preflight = state["state"] == "preflight"
            state.update(
                state="blocked" if preflight else "failed",
                completion_reason="blocked" if preflight else "failed",
                note=str(exc) + ("（止于运行前检查）" if preflight else ""),
            )
            raise
        finally:
            record()
            if (out / "artifacts/canonical/histories").is_dir():
                generate_report_for_run(out, subject_type="agent_memory")
        return exit_code


def _resolve_target(args: argparse.Namespace) -> TargetConfig:
    suite = load_suite_config(args.suite_config)
    selected = suite.select_targets(
        target_ids=(args.target,) if args.target else (),
        subjects=("agent_memory",),
        config_groups=(args.config_group,) if args.config_group else (),
        include_disabled=True,
    )
    if not selected:
        raise SystemExit(
            f"No agent_memory target matched target={args.target!r}, config_group={args.config_group!r}"
        )
    if len(selected) > 1 and not args.target and not args.config_group:
        return selected[0]
    if len(selected) != 1:
        raise SystemExit(f"Ambiguous target selection: {[t.id for t in selected]}")
    return selected[0]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "run", "fingerprint"))
    parser.add_argument("out", type=Path)
    parser.add_argument("--suite-config", type=Path, default=DEFAULT_SUITE)
    parser.add_argument("--target", default=None, help="Target id in daily_suite.yml")
    parser.add_argument(
        "--config-group", default=None, help="Config group name in daily_suite.yml"
    )
    parser.add_argument(
        "--run-date", default=None, help="YYYY-MM-DD (defaults to Asia/Shanghai today)"
    )
    parser.add_argument(
        "--deadline-epoch",
        type=float,
        default=None,
        help="Soft Unix epoch deadline after which scheduler stops claiming new jobs",
    )
    parser.add_argument(
        "--hard-deadline-epoch",
        type=float,
        default=None,
        help="Hard Unix epoch deadline after which launcher process group is gracefully terminated",
    )
    parser.add_argument(
        "--time-limit-seconds",
        type=float,
        default=None,
        help="Configured wall-clock budget in seconds (recorded in run-status.json)",
    )
    args = parser.parse_args(argv)

    target = _resolve_target(args)
    _apply_target_env(target)

    kit = Path(os.environ.get("MINI8_KIT", str(HERE.parent))).resolve()
    sut = Path(os.environ["MINI8_SUT"]).resolve()
    data = Path(os.environ["MINI8_DATA"]).resolve()
    kit_rev = git_revision(kit, expected=os.getenv("MINI8_KIT_REV", ""))
    sut_rev = git_revision(sut, expected=os.getenv("MINI8_SUT_REV", ""))

    template = kit / "template"
    os.environ["PYTHONPATH"] = os.pathsep.join(map(str, (HERE, template, sut)))
    sys.path[:0] = [str(HERE), str(template), str(sut)]
    os.environ["SUT_COMMIT"] = sut_rev

    from evaluation.contracts.specs import canonical_sha256
    from evaluation.control.canonical_launcher import CanonicalSourcePaths

    catalog_override = os.getenv("MINI8_DAILY_V1_CATALOG", "").strip()
    catalog_candidate = (
        Path(catalog_override).resolve()
        if catalog_override
        else (kit / "datasets" / "daily-v1")
    )
    paths = CanonicalSourcePaths(
        longmemeval_data=(
            data / "longmemeval_s_cleaned.json"
            if (data / "longmemeval_s_cleaned.json").exists()
            else None
        ),
        locomo_questions=(
            data / "locomo/data/public/questions.jsonl"
            if (data / "locomo/data/public/questions.jsonl").exists()
            else None
        ),
        locomo_conversations=(
            data / "locomo/data/public/conversations.jsonl"
            if (data / "locomo/data/public/conversations.jsonl").exists()
            else None
        ),
        personamem_root=(
            data / "personamem" if (data / "personamem").exists() else None
        ),
        beam_parquet=(
            data / "beam/data/100K-00000-of-00001.parquet"
            if (data / "beam/data/100K-00000-of-00001.parquet").exists()
            else None
        ),
        daily_v1_catalog_root=(
            catalog_candidate if catalog_candidate.is_dir() else None
        ),
    )
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    manifest_path = out / "mini8-selection-manifest.json"
    identity_path = out / "mini8-run.json"
    if args.mode in ("prepare", "fingerprint") or not manifest_path.exists():
        freeze_selection(
            paths,
            manifest_path,
            sampling_path=target.sampling_config,
            granularity=target.longmemeval_granularity,
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if args.mode == "run" and "personamem" in manifest.get("raw_inputs", {}):
        if (
            persona_hashes(paths.personamem_root)
            != manifest["raw_inputs"]["personamem"]
        ):
            raise SystemExit("PersonaMem input differs from the prepared run.")

    base_config = yaml.safe_load(
        (template / "evaluation/configs/longmemeval_0804.yml").read_text(
            encoding="utf-8"
        )
    )
    resolved_memory_cfg = _apply_target_memory_config(base_config, target)
    method_params = dict(target.system_params)
    access_mode = method_params.get("access_mode", "sdk")
    if access_mode not in ("sdk", "mcp") or (access_mode == "mcp" and "sdk_profile_digest" not in method_params):
        raise ValueError("MCP 运行需要冻结的画布配置和有效接入方式")
    os.environ["MINI8_ACCESS_MODE"] = access_mode
    if access_mode == "mcp":
        method_params["mcp_adapter"] = sha(template / "evaluation/sut/mcp_client.py")
    sdk_doc = None
    if "canonical_profile" in method_params and "sdk_profile_digest" not in method_params:
        from evaluation.control import canonical_method_profile as cmp_mod

        canon_doc = method_params["canonical_profile"]
        compiled_canon = cmp_mod.compile_canonical_to_memory_api(
            resolved_memory_cfg["memory_api"],
            canon_doc,
            sut=sut,
            embedding_dimensions=target.embedding.dimensions,
        )
        resolved_memory_cfg = {"memory_api": compiled_canon["memory_api"]}
        method_params["canonical_config_fingerprint"] = compiled_canon["config_fingerprint"]
        if compiled_canon.get("entity_schema_sha256"):
            method_params["schema_sha256"] = compiled_canon["entity_schema_sha256"]
    if "sdk_profile_digest" in method_params:
        from evaluation.control import console_sdk_profile as sdk
        prof_file = str(method_params.pop("sdk_profile_file", None) or "sdk-profile.json")
        if not prof_file or prof_file in {".", ".."} or Path(prof_file).name != prof_file:
            raise ValueError(f"非法的 SDK 配置文件名: {prof_file!r}")
        public = json.loads((Path(args.suite_config).resolve().parent / prof_file).read_text(encoding="utf-8"))
        if sdk.digest(public) != method_params.pop("sdk_profile_digest"):
            raise ValueError("冻结的 SDK 配置校验失败")
        sdk_doc = sdk.validate(public["profile"])
        bindings = public["bindings"]
        if os.getenv("MINI8_EPHEMERAL_BACKEND") == "1":
            ephem_storage = dict(bindings.get("storage") or {})
            if os.getenv("REDIS_PORT"):
                redis_host = os.getenv("REDIS_HOST", "").strip() or "127.0.0.1"
                ephem_storage["REDIS_URL"] = f"redis://{redis_host}:{os.environ['REDIS_PORT']}"
            if os.getenv("ES_HOSTS") or os.getenv("ES_URL"):
                ephem_storage["ES_HOSTS"] = os.getenv("ES_HOSTS") or os.environ["ES_URL"]
            if os.getenv("MILVUS_LOW"):
                ephem_storage["MEM2_MILVUS_URI"] = os.environ["MILVUS_LOW"]
            bindings = {**bindings, "storage": ephem_storage}
        resolved_memory_cfg = sdk.assemble(resolved_memory_cfg["memory_api"], sdk_doc, bindings, target, sut)
        storage = bindings["storage"]
        os.environ.update(MINI8_SDK_REDIS=storage["REDIS_URL"], ES_HOSTS=storage["ES_HOSTS"],
                          ES_URL=storage["ES_HOSTS"], MILVUS_LOW=storage["MEM2_MILVUS_URI"],
                          MILVUS_HIGH=storage["MEM2_MILVUS_URI"], MINI8_SDK_PROFILE="1",
                          MINI8_SDK_UNCAPPED=str(sdk_doc["globals"]["llm_max_tokens"] is None).lower())
        for var, value in bindings["prefixes"].items():
            os.environ["MINI8_PREFIX_" + var] = value
        method_params.update(sdk_profile=sdk.method_fields(sdk_doc), reranker_model=bindings["rank"]["reranker_model"],
                             schema_sha256=resolved_memory_cfg["entity_schema_sha256"])
    from evaluation.control import native_profiles
    selected_profile = bool(target.profile_metadata.get("config_snapshot"))
    snapshot, document = native_profiles.target_snapshot(
        target, out, resolved_memory_cfg["memory_api"],
        copy_from=Path(args.suite_config).resolve().parent / "snapshots" / target.id,
    )
    target = replace(target, profile_metadata={**target.profile_metadata, "config_snapshot": snapshot})
    if selected_profile:
        resolved_memory_cfg["memory_api"] = native_profiles.bind_for_evaluation(
            document, resolved_memory_cfg["memory_api"], sut)
    native_profiles.validate_evaluation_memory_bindings(resolved_memory_cfg["memory_api"])
    if args.mode == "fingerprint":
        from backend_container import DEFAULT_BACKEND_IMAGE
        from evaluation.control.history_store_cache import (
            compute_construction_fingerprint,
            is_construction_eligible_for_snapshot,
        )

        eligible, reason = is_construction_eligible_for_snapshot(
            resolved_memory_cfg["memory_api"],
            access_mode=access_mode,
        )
        backend_image = (
            os.getenv("MINI8_BACKEND_IMAGE", "").strip() or DEFAULT_BACKEND_IMAGE
        )
        history_ids = sorted(
            {
                str(hid)
                for src in (manifest.get("sources") or {}).values()
                for hid in (src.get("history_ids") or ())
                if str(hid)
            }
        )
        if not history_ids:
            # Fall back to canonical selection materialization when manifest omits explicit history_ids.
            from evaluation.control.canonical_launcher import (
                build_daily_source_registry,
                materialize_daily_selection,
            )

            reg = build_daily_source_registry(
                paths,
                manifest["raw_inputs"],
                longmemeval_granularity=manifest["longmemeval_granularity"],
            )
            sels = materialize_daily_selection(
                sampling_config=yaml.safe_load(
                    target.sampling_config.read_text(encoding="utf-8")
                ),
                source_registry=reg,
                frozen_manifest=manifest,
            )
            history_ids = sorted(
                {h.history_id for b in sels.values() for h in b.histories}
            )
        construction_fp = compute_construction_fingerprint(
            memory_api=resolved_memory_cfg["memory_api"],
            sut_commit=sut_rev,
            selection_manifest_sha256=sha(manifest_path),
            backend_image=backend_image,
            construction_llm={
                "model": target.llm.model,
                "max_tokens": target.llm.max_tokens,
                "thinking_enabled": target.llm.thinking_enabled,
                "reasoning_effort": target.llm.reasoning_effort,
                "temperature": target.llm.temperature,
            },
            embedding={
                "model": target.embedding.model,
                "dimensions": target.embedding.dimensions,
            },
            infer_enabled=os.getenv("MINI8_INFER_ENABLED", "true").lower() == "true",
            classifier=os.getenv("MINI8_CLASSIFIER", "llm"),
            access_mode=access_mode,
            sdk_uncapped=os.getenv("MINI8_SDK_UNCAPPED", "false").lower() == "true",
            schema_sha256=str(method_params.get("schema_sha256") or ""),
            code_hashes={
                "message_visibility": sha(template / "evaluation/sut/message_visibility.py"),
                "evolver_adapter": sha(template / "evaluation/model_access/evolver_adapter.py"),
                "worker": sha(HERE / "deepseek_worker.py"),
            },
        )
        print(
            json.dumps(
                {
                    "construction_fingerprint": construction_fp,
                    "eligible": eligible,
                    "ineligible_reason": reason,
                    "sut_commit": sut_rev,
                    "backend_image": backend_image,
                    "history_ids": history_ids,
                    "llm_cache_mode": target.cache.llm_cache_mode,
                },
                ensure_ascii=False,
            )
        )
        return 0
    memory_config = out / "mini8-memory.json"
    write_immutable(memory_config, resolved_memory_cfg)
    from evaluation.control.canvas_features import split_launch_identity

    method_params, method_memory, component_deployment = split_launch_identity(method_params, resolved_memory_cfg)
    memory_digest = sha(memory_config)
    if method_memory != resolved_memory_cfg:
        method_bytes = json.dumps(method_memory, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        memory_digest = hashlib.sha256(method_bytes.encode()).hexdigest()

    launcher_script = HERE / "launch.py"
    worker_script = HERE / "deepseek_worker.py"
    method = canonical_sha256(
        {
            "target_id": target.id,
            "config_group": target.config_group,
            "cutoffs": list(target.cutoffs),
            "system_params": method_params,
            "launcher": sha(launcher_script),
            "worker": sha(worker_script),
            "query": sha(HERE / "daily_query.py"),
            "message_visibility": sha(template / "evaluation/sut/message_visibility.py"),
            "cache_transport": sha(HERE / "response_transport.py"),
            "kit": kit_rev,
            "sut": sut_rev,
            "memory_config": (native_profiles.method_digest(document) if selected_profile else
                              memory_digest if sdk_doc is None else canonical_sha256(method_params)),
            "manifest": sha(manifest_path),
            "llm": {
                "model": target.llm.model,
                "max_tokens": target.llm.max_tokens,
                "thinking_enabled": target.llm.thinking_enabled,
                "reasoning_effort": target.llm.reasoning_effort,
                "temperature": target.llm.temperature,
            },
            "embedding": {
                "model": target.embedding.model,
                "dimensions": target.embedding.dimensions,
            },
        }
    )
    deployment = canonical_sha256(
        {
            k: os.environ.get(k, "")
            for k in (
                "API_BASE",
                "JUDGE_BASE_URL",
                "EMBED_BASE_URL",
                "REDIS_HOST",
                "REDIS_PORT",
                "ES_HOSTS",
                "MILVUS_LOW",
                "MILVUS_HIGH",
            )
        }
    )
    if sdk_doc is not None:
        deployment = canonical_sha256([deployment, bindings, target.system_params["sdk_profile_digest"]])
    if component_deployment:
        deployment = canonical_sha256([deployment, component_deployment])
    run_date = args.run_date or datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
    if target.judge_llm is not None:
        os.environ["JUDGE_MODEL"] = target.judge_llm.model
        os.environ["JUDGE_BASE_URL"] = target.judge_llm.endpoint
    if target.qa_llm is not None:
        os.environ["QA_MODEL_NAME"] = target.qa_llm.model
        os.environ["QA_BASE_URL"] = target.qa_llm.endpoint

    if not identity_path.exists():
        identity_doc = {
            "run_id": f"daily-{target.subject_id}-{target.config_group}-{uuid.uuid4().hex[:12]}",
            "method_fingerprint": method,
            "deployment_id": deployment,
        }
        if target.profile_metadata:
            identity_doc["profile_metadata"] = dict(target.profile_metadata)
        write_immutable(identity_path, identity_doc)
    identity = json.loads(identity_path.read_text(encoding="utf-8"))
    if (
        method != identity["method_fingerprint"]
        or deployment != identity["deployment_id"]
    ):
        raise SystemExit(
            "The method or endpoints changed after prepare. Use a fresh output directory."
        )

    run_spec_base = target.to_run_spec(
        run_date=run_date,
        run_id=identity["run_id"],
        kit_commit=kit_rev,
        subject_commit=sut_rev,
        method_fingerprint=method,
        deployment_id=deployment,
        selection_digest=manifest["selection_digest"],
        selection_key=manifest["selection_key"],
        cache_dir=os.environ.get("MINI8_CACHE_DIR", ""),
    )
    sut_repo_override = os.getenv("MINI8_SUT_REPO", "").strip()
    sut_ref_override = os.getenv("MINI8_SUT_REF", "").strip()
    sut_branch_override = os.getenv("MINI8_SUT_BRANCH_LABEL", "").strip()
    sut_mr_override = os.getenv("MINI8_SUT_MR", "").strip()
    sut_non_primary = os.getenv("MINI8_SUT_NON_PRIMARY", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if sut_repo_override:
        run_spec_base["subject"]["repository"] = sut_repo_override
        run_spec_base["subject"]["sut_repo"] = sut_repo_override
    if sut_ref_override:
        run_spec_base["subject"]["ref"] = sut_ref_override
    if sut_branch_override:
        run_spec_base["subject"]["sut_branch"] = sut_branch_override
    if sut_mr_override:
        run_spec_base["subject"]["sut_mr"] = sut_mr_override
    if sut_non_primary:
        run_spec_base["subject"]["is_custom_branch"] = True
        run_spec_base["subject"]["is_official_main"] = False
    elif sut_repo_override or sut_ref_override:
        run_spec_base["subject"]["is_official_main"] = True

    cmd = [
        sys.executable,
        str(launcher_script),
        "--exp",
        str(out),
        "--run-store",
        str(out / "runtime/run_store.sqlite3"),
        "--artifact-root",
        str(out / "artifacts"),
        "--run-id",
        identity["run_id"],
        "--attempt-id",
        "1",
        "--method-fingerprint",
        method,
        "--deployment-id",
        deployment,
        "--sampling-config",
        str(target.sampling_config),
        "--selection-manifest",
        str(manifest_path),
        "--memory-config",
        str(memory_config),
        "--workers",
        str(target.workers),
    ]
    for flag, value in (
        ("--longmemeval-data", paths.longmemeval_data),
        ("--locomo-questions", paths.locomo_questions),
        ("--locomo-conversations", paths.locomo_conversations),
        ("--personamem-root", paths.personamem_root),
        ("--beam-parquet", paths.beam_parquet),
        ("--daily-v1-catalog", paths.daily_v1_catalog_root),
    ):
        if value is not None:
            cmd.extend([flag, str(value)])
    if args.deadline_epoch is not None:
        cmd.extend(["--deadline-epoch", str(args.deadline_epoch)])
    reused_store_dir = os.getenv("MINI8_REUSED_HISTORY_STORE_DIR", "").strip()
    if reused_store_dir:
        cmd.extend(["--reused-history-store", reused_store_dir])
        run_spec_base["history_store_reuse"] = {
            "enabled": True,
            "snapshot_dir": reused_store_dir,
        }
    if args.mode == "prepare":
        commit_run_spec(out / "run-spec.json", run_spec_base)
        cmd.append("--prepare-only")
        subprocess.run(cmd, cwd=out, check=True)
        return 0
    return run_with_report(
        cmd,
        out,
        manifest,
        target,
        run_spec_base=run_spec_base,
        hard_deadline_epoch=args.hard_deadline_epoch,
        time_limit_seconds=args.time_limit_seconds,
    )


if __name__ == "__main__":
    raise SystemExit(main())
