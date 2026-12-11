"""Worker transports backed by shared SQLite LLM response and embedding vector caches."""

from __future__ import annotations

import hashlib
import os
import struct
import time
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from mem_eval.model_access.common_call import HttpResponse, TransportFailure
from mem_eval.model_access.embedding_call import parse_vectors
from mem_eval.model_access.llm_stage import LLMStage, protocol_issue
from mem_eval_gateway.cache import (
    CACHE_KEY_VERSION,
    CacheProfileError,
    CacheResponseInvalid,
    CacheWriteMetadata,
    canonical_json_bytes,
    normalize_logical_model_id,
    prepare_cache_request,
    sha256_bytes,
    validate_cache_response,
)
from mem_eval_workbench.daily.embedding_proxy import (
    CachedEmbeddingProxy as _BaseEmbeddingProxy,
)
from mem_eval_workbench.daily.embedding_proxy import CachedEmbeddingProxyOptions
from mem_eval_workbench.daily.response_cache_db import (
    acquire_llm_key_slot,
    admission,
    borrow_vector_reader,
    cache_dir,
    cache_mode,
    close_llm_stores,
    close_vector_readers,
    delete_corrupt_vectors,
    init_vectors,
    llm_store,
    load_llm_api_keys,
    resolve_llm_cache_namespace,
    write_vectors,
)
from mem_eval_workbench.daily.telemetry_scope import (
    attach_scope_fields,
    current_telemetry_scope,
    record_cache_metric,
    telemetry_scope,
)
from mem_eval_workbench.daily.transport_helpers import (
    RoutedHttpxTransport,
    build_embedding_response,
    error_response,
    has_reasoning,
    is_loopback_url,
    read_cached_vectors,
    resolve_llm_cache_state,
    should_trust_env,
    tagged,
)

MODEL = "DeepSeek-V4.1-Flash-1017"
MAX_OUTPUT = 65536
NO_THINKING = {
    "thinking": {"type": "disabled"},
    "chat_template_kwargs": {"thinking": False, "enable_thinking": False},
}

metric = record_cache_metric


def _add_elapsed_ms(row: dict[str, Any], key: str, started: float) -> None:
    prev = float(row.get(key) or 0.0)
    row[key] = round(prev + (time.perf_counter() - started) * 1000.0, 3)


def _resolve_embed_cache_namespace(payload: Mapping[str, Any]) -> str:
    explicit = os.getenv("MINI8_EMBED_CACHE_MODEL_ID", "").strip()
    if explicit:
        return explicit
    raw_model = str(payload.get("model") or "").strip()
    if not raw_model:
        return "default-embedding"
    return normalize_logical_model_id(raw_model, allow_legacy_url_prefix=True)


def _resolve_daily_llm_cache_state(
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    *,
    mode: str,
    row: dict[str, Any],
) -> tuple[Any, str, str, HttpResponse | None]:
    explicit = os.getenv("MINI8_CACHE_MODEL_ID", "").strip()
    if not explicit.lower().startswith(("http://", "https://")):
        return resolve_llm_cache_state(headers, payload, mode=mode, row=row)
    _, action, _, err = resolve_llm_cache_state(headers, payload, mode="bypass", row=row)
    profile = str(headers.get("X-MemEval-Cache-Profile") or "").strip()
    cache_enabled = bool(profile) and action != "bypass" and mode != "bypass"
    if err is not None or not cache_enabled:
        return None, action, "", err
    row["bypass"] = 0
    try:
        raw_model = payload.get("model") if isinstance(payload, Mapping) else None
        if not isinstance(raw_model, str) or not raw_model.strip():
            raise CacheProfileError("cacheable request must contain a non-empty string model")
        raw_str = raw_model.strip()
        namespace = resolve_llm_cache_namespace(raw_str)
        logical_model = normalize_logical_model_id(raw_str, allow_legacy_url_prefix=True)
        base = prepare_cache_request(
            profile, canonical_json_bytes(payload), logical_model_id=logical_model
        )
        legacy = {**base.canonical_payload, "model": namespace}
        sem = {k: v for k, v in legacy.items() if k != "messages"}
        key_doc = {
            "cache_key_version": CACHE_KEY_VERSION,
            "profile_id": base.profile.profile_id,
            "request": legacy,
        }
        identity = replace(
            base,
            canonical_model_id=namespace,
            cache_namespace=namespace,
            canonical_payload=legacy,
            cache_key=sha256_bytes(canonical_json_bytes(key_doc)),
            request_semantics_sha256=sha256_bytes(canonical_json_bytes(sem)),
        )
        row["cache_key_sha256"] = identity.cache_key.hex()
        return identity, action, raw_str, None
    except CacheProfileError as exc:
        row["bypass"] = 1
        err_resp = tagged(
            error_response("invalid_cache_request", status_code=400, message=str(exc)),
            "bypass",
            cache_action=action,
        )
        return None, action, "", err_resp


@dataclass(frozen=True)
class LocalTransportOptions:
    """Optional configuration overrides for ``LocalTransport``."""

    event_log_path: Path | None = None
    llm_cache_mode: str | None = None
    embedding_cache_mode: str | None = None
    embedding_dimensions: int | None = None
    allow_thinking: bool | None = None


class LocalTransport:
    """Worker HTTP transport integrating SQLite LLM response cache and embedding vector cache."""

    def __init__(
        self,
        upstream: Any = None,
        response_check: Callable[[str], str] | None = None,
        *,
        options: LocalTransportOptions | None = None,
        **kwargs: Any,
    ) -> None:
        opts = options if options is not None else LocalTransportOptions(**kwargs)
        self.upstream = upstream or RoutedHttpxTransport()
        self.response_check = response_check
        self.event_log_path = opts.event_log_path
        self._llm_cache_mode = opts.llm_cache_mode
        self._embedding_cache_mode = opts.embedding_cache_mode
        self._embedding_dimensions = opts.embedding_dimensions
        self._allow_thinking = opts.allow_thinking

    def _effective_llm_cache_mode(self) -> str:
        return self._llm_cache_mode or cache_mode("MINI8_LLM_CACHE_MODE", "read-write")

    def _effective_embedding_cache_mode(self) -> str:
        return self._embedding_cache_mode or cache_mode("MINI8_EMBED_CACHE_MODE", "read-write")

    def _effective_embedding_dimensions(self) -> int:
        val = self._embedding_dimensions
        return val if val is not None else int(os.getenv("MINI8_EMBED_DIMENSIONS", "1024"))

    def _effective_allow_thinking(self) -> bool:
        if self._allow_thinking is not None:
            return self._allow_thinking
        return os.getenv("MINI8_ALLOW_THINKING", "false").strip().lower() == "true"

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> HttpResponse:
        """Dispatch one LLM or embedding JSON request with telemetry recording."""
        stage = headers["X-MemEval-Stage"]
        row: dict[str, Any] = {
            "stage": stage,
            "upstream": 0,
            "lookups": 0,
            "hits": 0,
            "misses": 0,
            "bypass": 0,
            "admission_wait_ms": 0.0,
            "upstream_http_ms": 0.0,
            "status": "error",
            "correlation": headers.get("X-MemEval-Correlation-Id", ""),
        }
        attach_scope_fields(row, stage)
        started = time.perf_counter()
        try:
            dispatch = self.embedding if stage == "embedding" else self.llm
            response = dispatch(url, headers, payload, timeout=timeout, row=row)
            row["status"] = response.status_code
            row["cache_status"] = response.header("X-MemEval-Cache-Status", "unknown")
            return response
        finally:
            row["wall_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
            record_cache_metric(row, target_path=self.event_log_path)

    def send(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        *,
        timeout: float,
        row: dict[str, Any],
    ) -> HttpResponse:
        """Send one upstream HTTP request with shared key-pool pacing and 429 cooldown."""
        selected_key = ""
        slot_id: str | None = None
        if row["stage"] != "embedding":
            deadline = time.monotonic() + timeout
            adm_started = time.perf_counter()
            try:
                selected_key, slot_id = acquire_llm_key_slot(deadline=deadline)
            finally:
                _add_elapsed_ms(row, "admission_wait_ms", adm_started)
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise TransportFailure("Shared upstream admission exhausted the attempt time")

        row["upstream"] += 1
        clean = {k: v for k, v in headers.items() if k in {"Authorization", "Content-Type"}}
        if selected_key and row["stage"] != "embedding":
            clean["Authorization"] = f"Bearer {selected_key}"
        http_started = time.perf_counter()
        try:
            response = self.upstream.post_json(url, headers=clean, payload=payload, timeout=timeout)
        finally:
            _add_elapsed_ms(row, "upstream_http_ms", http_started)
        if response.status_code == 429 and row["stage"] != "embedding":
            try:
                delay = float(response.header("retry-after", "60"))
            except ValueError:
                delay = 60.0
            admission(delay=max(2.0, min(120.0, delay)), slot_key=slot_id)
        try:
            parsed = response.json()
            usage = parsed.get("usage") if isinstance(parsed, Mapping) else None
            if isinstance(usage, dict):
                row["usage"] = usage
        except ValueError:
            pass
        return response

    def _lookup_cached_llm(
        self,
        identity: Any,
        *,
        mode: str,
        cache_action: str,
        row: dict[str, Any],
    ) -> HttpResponse | None:
        key_hex = str(row.get("cache_key_sha256") or "")
        row["lookups"] = 1
        store = llm_store(read_only=(mode == "read-only"))
        cached = store.lookup(
            identity.cache_key,
            expected_source_count=identity.source_count,
            allow_self_heal=(mode == "read-write"),
        )
        if cached is None:
            row["misses"] = 1
            return None
        hit = HttpResponse(200, {}, cached.body)
        try:
            cached_doc = hit.json()
        except ValueError:
            if mode == "read-write":
                store.evict_corrupt_row(identity.cache_key)
            row["misses"] = 1
            return None
        row["hits"] = 1
        if not self._effective_allow_thinking() and has_reasoning(cached_doc):
            row["reasoning_violation"] = True
            err = error_response("thinking_mode_active")
            return tagged(err, "hit", cache_action=cache_action, cache_key_sha256=key_hex)
        cached_usage = (cached_doc.get("usage") if isinstance(cached_doc, Mapping) else None) or {}
        if isinstance(cached_usage, dict) and cached_usage:
            row["cached_usage"] = cached_usage
        row["prompt_length"] = (
            cached_usage.get("prompt_tokens") if isinstance(cached_usage, Mapping) else None
        )
        return tagged(hit, "hit", cache_action=cache_action, cache_key_sha256=key_hex)

    def _store_llm_response(
        self,
        identity: Any,
        response: HttpResponse,
        *,
        context: Mapping[str, Any],
        row: dict[str, Any],
    ) -> None:
        doc = context["doc"]
        stage: LLMStage = context["stage"]
        try:
            validated = validate_cache_response(
                identity, status_code=response.status_code, body=response.body
            )
            content = doc["choices"][0]["message"]["content"] if isinstance(doc, Mapping) else ""
            issue = protocol_issue(stage, content) or (
                self.response_check(content) if self.response_check else ""
            )
            if issue:
                row["cache_write_rejected"] = f"protocol_issue:{issue}"
                return
            meta = CacheWriteMetadata(
                replace=(context["cache_action"] == "refresh"),
                upstream_id=str(context["url"]),
                upstream_url=str(context["url"]),
                provider_model=str(context["raw_model"]),
                orig_upstream_elapsed_ms=row.get("upstream_http_ms"),
            )
            if not llm_store().put_sync(identity, validated, metadata=meta):
                row["cache_write_rejected"] = "cache_write_dropped"
        except CacheResponseInvalid as exc:
            row["cache_write_rejected"] = exc.reason

    def llm(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        *,
        timeout: float,
        row: dict[str, Any],
    ) -> HttpResponse:
        """Handle one chat-completion request with exact-chat-v1 endpoint-agnostic caching."""
        mode = self._effective_llm_cache_mode()
        stage = LLMStage(headers["X-MemEval-Stage"])
        identity, cache_action, raw_model_str, err_resp = _resolve_daily_llm_cache_state(
            headers, payload, mode=mode, row=row
        )
        if err_resp is not None:
            return err_resp
        key_hex = str(row.get("cache_key_sha256") or "")
        if identity is not None:
            if cache_action == "default":
                hit_resp = self._lookup_cached_llm(
                    identity, mode=mode, cache_action=cache_action, row=row
                )
                if hit_resp is not None:
                    return hit_resp
            elif mode == "read-only":
                row["bypass"] = 1
            else:
                row["misses"] = 1

        response = self.send(url, headers, payload, timeout=timeout, row=row)
        usage = row.get("usage")
        row["prompt_length"] = usage.get("prompt_tokens") if isinstance(usage, Mapping) else None
        can_write_refresh = not (cache_action == "refresh" and mode == "read-only")
        status = "miss" if (identity and can_write_refresh) else "bypass"
        doc: Any = None
        if 200 <= response.status_code < 300:
            try:
                doc = response.json()
            except ValueError:
                doc = None
            if not self._effective_allow_thinking() and has_reasoning(doc):
                row["reasoning_violation"] = True
                if identity and mode == "read-write":
                    row["cache_write_rejected"] = "thinking_mode_active"
                err = error_response("thinking_mode_active")
                return tagged(err, status, cache_action=cache_action, cache_key_sha256=key_hex)
        if identity and mode == "read-write":
            ctx = {
                "doc": doc,
                "stage": stage,
                "url": url,
                "raw_model": raw_model_str,
                "cache_action": cache_action,
            }
            self._store_llm_response(identity, response, context=ctx, row=row)
        return tagged(response, status, cache_action=cache_action, cache_key_sha256=key_hex)

    def _embedding_bypass(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        *,
        meta: Mapping[str, Any],
    ) -> HttpResponse:
        texts, dimension, timeout, row = (
            meta["texts"],
            meta["dimension"],
            meta["timeout"],
            meta["row"],
        )
        row.update(
            lookups=0,
            hits=0,
            misses=0,
            bypass=len(texts),
            input_items=len(texts),
            upstream_items=len(texts),
        )
        response = self.send(url, headers, {**payload, "input": texts}, timeout=timeout, row=row)
        if response.status_code != 200:
            return tagged(response, "bypass")
        values = parse_vectors(
            response.json(), expected_count=len(texts), expected_dimension=dimension
        )
        return build_embedding_response(payload["model"], values, row.get("usage", {}), "bypass")

    def embedding(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        *,
        timeout: float,
        row: dict[str, Any],
    ) -> HttpResponse:
        """Handle one embedding batch with per-input SQLite vector caching."""
        raw_input = payload["input"]
        texts = [raw_input] if isinstance(raw_input, str) else list(raw_input)
        dimension = self._effective_embedding_dimensions()
        mode = self._effective_embedding_cache_mode()
        if mode == "bypass":
            meta = {"texts": texts, "dimension": dimension, "timeout": timeout, "row": row}
            return self._embedding_bypass(url, headers, payload, meta=meta)

        settings = {k: v for k, v in payload.items() if k != "input"}
        embed_ns = _resolve_embed_cache_namespace(payload)
        prefix = canonical_json_bytes(
            [embed_ns, os.environ["MINI8_EMBED_DIGEST"], dimension, settings]
        )
        keys = [hashlib.sha256(prefix + b"\0" + text.encode()).digest() for text in texts]
        by_key = dict(zip(keys, texts, strict=True))
        layout = struct.Struct(f"<{dimension}d")
        read_only = mode == "read-only"
        db_path = init_vectors(read_only=read_only)
        vectors, corrupt_pairs = read_cached_vectors(
            db_path, list(by_key.keys()), layout, read_only=read_only, row=row
        )
        if corrupt_pairs and mode == "read-write" and db_path is not None:
            delete_corrupt_vectors(db_path, corrupt_pairs)

        missing = [key for key in by_key if key not in vectors]
        hit_count = sum(key in vectors for key in keys)
        row.update(
            lookups=len(keys),
            hits=hit_count,
            misses=len(keys) - hit_count,
            input_items=len(keys),
            upstream_items=len(missing),
        )
        status = "hit" if not missing else "miss"
        if missing:
            response = self.send(
                url,
                headers,
                {**payload, "input": [by_key[k] for k in missing]},
                timeout=timeout,
                row=row,
            )
            if response.status_code != 200:
                return tagged(response, status)
            values = parse_vectors(
                response.json(), expected_count=len(missing), expected_dimension=dimension
            )
            for key, vector in zip(missing, values, strict=True):
                vectors[key] = tuple(vector)
            if mode == "read-write" and db_path is not None:
                rows_to_write = [
                    (key, zlib.compress(layout.pack(*vec), 1))
                    for key, vec in zip(missing, values, strict=True)
                ]
                err = write_vectors(db_path, rows_to_write)
                if err:
                    row["vector_write_error"] = err

        ordered_vectors = [vectors[key] for key in keys]
        return build_embedding_response(
            payload["model"], ordered_vectors, row.get("usage", {}), status
        )


class CachedEmbeddingProxy(_BaseEmbeddingProxy):
    """Loopback ``/v1/embeddings`` proxy wired directly to ``LocalTransport``."""

    def __init__(
        self, *, options: CachedEmbeddingProxyOptions | None = None, **kwargs: Any
    ) -> None:
        super().__init__(transport_factory=LocalTransport, options=options, **kwargs)


__all__ = [
    "MAX_OUTPUT",
    "MODEL",
    "NO_THINKING",
    "CachedEmbeddingProxy",
    "CachedEmbeddingProxyOptions",
    "LocalTransport",
    "LocalTransportOptions",
    "acquire_llm_key_slot",
    "admission",
    "borrow_vector_reader",
    "cache_dir",
    "cache_mode",
    "close_llm_stores",
    "close_vector_readers",
    "current_telemetry_scope",
    "error_response",
    "has_reasoning",
    "init_vectors",
    "is_loopback_url",
    "llm_store",
    "load_llm_api_keys",
    "metric",
    "resolve_llm_cache_namespace",
    "should_trust_env",
    "tagged",
    "telemetry_scope",
]
