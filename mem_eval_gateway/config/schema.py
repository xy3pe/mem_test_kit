"""Strict Gateway provider configuration dataclasses and schema parsers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .validators import (
    CACHE_MODES,
    DEFAULT_CACHE_PATH,
    ConfigError,
    bounded_int,
    canonical_model_id_has_version_anchor,
    nonempty_string,
    nonnegative_float,
    positive_float,
    positive_int,
    safe_id,
    strict_object,
    validate_api_keys,
    validate_llm_url,
    validate_logical_model_id,
    validate_reset_time,
)


@dataclass(frozen=True)
class LLMUpstream:
    """Validated LLM upstream definition binding physical URL to logical model identity."""

    id: str
    url: str
    model: str
    canonical_model_id: str
    request_timeout_seconds: float
    logical_model_id: str | None = None

    @property
    def cache_namespace(self) -> str:
        """Return endpoint-agnostic logical model namespace used for response caching."""
        return self.logical_model_id or self.canonical_model_id


@dataclass(frozen=True)
class LLMCredential:
    """Validated LLM API key bound to one upstream and per-key inflight cap."""

    id: str
    api_key: str
    upstream: LLMUpstream
    max_inflight: int


@dataclass(frozen=True)
class LLMGatewayConfig:
    """Strict schema-3 LLM Gateway configuration."""

    schema_version: int
    revision: int
    model_routes: Mapping[str, str]
    upstreams: tuple[LLMUpstream, ...]
    credentials: tuple[LLMCredential, ...]
    max_upstream_concurrency: int
    rpm_limit: int
    rate_limit_cooldown_seconds: float
    request_timeout_seconds: float
    quota_reset_time: str
    quota_reset_timezone: str
    quota_fallback_probe_interval_seconds: float
    cache_mode: str
    cache_path: str
    cache_reader_connections: int
    cache_writer_queue_size: int
    cache_zlib_level: int
    cache_busy_timeout_ms: int
    cache_write_wait_seconds: float
    equivalent_provider_models: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class EmbeddingGatewayConfig:
    """Strict schema-1 embedding / rerank Gateway configuration."""

    schema_version: int
    revision: int
    api_keys: tuple[str, ...]
    max_upstream_concurrency: int
    max_inflight_per_key: int
    rpm_limit: int
    tpm_limit: int
    rate_limit_scope: str
    rate_limit_cooldown_seconds: float


@dataclass(frozen=True)
class GatewayManifestProvider:
    """One provider entry in gateway-manifest.json."""

    name: str
    config_file: Path
    url: str
    pid_file: Path
    log_file: Path
    local_tokens: tuple[str, ...]


@dataclass(frozen=True)
class LLMInitOptions:
    """LLM-specific options for bootstrapping a new Gateway runtime directory."""

    key_file: str | Path
    port: int
    concurrency: int
    max_inflight_per_key: int
    rpm_limit: int
    rate_limit_cooldown_seconds: float
    upstream_url: str
    canonical_model_id: str
    request_timeout_seconds: float
    quota_reset_time: str
    quota_reset_timezone: str
    quota_fallback_probe_interval_seconds: float
    model: str
    shared_manifest: str | Path | None = None


@dataclass(frozen=True)
class EmbeddingInitOptions:
    """Embedding-specific options for bootstrapping a new Gateway runtime directory."""

    key_file: str | Path
    port: int
    concurrency: int
    max_inflight_per_key: int
    rpm_limit: int
    tpm_limit: int
    rate_limit_scope: str
    rate_limit_cooldown_seconds: float


@dataclass(frozen=True)
class CacheInitOptions:
    """Response cache options for bootstrapping a new LLM Gateway runtime."""

    mode: str = "read-write"
    path: str = DEFAULT_CACHE_PATH
    reader_connections: int = 2
    writer_queue_size: int = 2048
    zlib_level: int = 3
    busy_timeout_ms: int = 5000
    write_wait_seconds: float = 5.0


@dataclass(frozen=True)
class RuntimeInitSpec:
    """Full parameter bundle for initialize_runtime."""

    runtime_dir: str | Path
    llm: LLMInitOptions
    embedding: EmbeddingInitOptions
    cache: CacheInitOptions = field(default_factory=CacheInitOptions)


def _parse_single_upstream(
    raw: Any,
    index: int,
    seen_ids: set[str],
    alias_map: dict[str, str],
) -> LLMUpstream:
    item = strict_object(
        raw,
        {"id", "url", "model", "canonical_model_id", "request_timeout_seconds"},
        f"llm.upstreams[{index}]",
        optional={"logical_model_id", "cache_namespace"},
    )
    upstream_id = safe_id(item["id"], f"llm.upstreams[{index}].id")
    if upstream_id in seen_ids:
        raise ConfigError(f"llm.upstreams id is duplicated: {upstream_id}")
    seen_ids.add(upstream_id)
    alias = nonempty_string(item["model"], f"llm.upstreams[{index}].model")
    canonical = validate_logical_model_id(
        item["canonical_model_id"],
        f"llm.upstreams[{index}].canonical_model_id",
    )
    logical_raw = item.get("logical_model_id") or item.get("cache_namespace")
    logical = (
        validate_logical_model_id(logical_raw, f"llm.upstreams[{index}].logical_model_id")
        if logical_raw is not None
        else None
    )
    existing = alias_map.get(alias)
    if existing is not None and existing != canonical:
        raise ConfigError(f"llm model alias {alias!r} maps to multiple canonical models")
    alias_map[alias] = canonical
    return LLMUpstream(
        id=upstream_id,
        url=validate_llm_url(item["url"], f"llm.upstreams[{index}].url"),
        model=alias,
        canonical_model_id=canonical,
        request_timeout_seconds=positive_float(
            item["request_timeout_seconds"],
            f"llm.upstreams[{index}].request_timeout_seconds",
        ),
        logical_model_id=logical,
    )


def _llm_upstreams(value: Any) -> tuple[LLMUpstream, ...]:
    if not isinstance(value, list) or not value:
        raise ConfigError("llm.upstreams must be a non-empty array")
    ids: set[str] = set()
    aliases: dict[str, str] = {}
    return tuple(
        _parse_single_upstream(raw, index, ids, aliases) for index, raw in enumerate(value)
    )


def _llm_credentials(value: Any, upstreams: tuple[LLMUpstream, ...]) -> tuple[LLMCredential, ...]:
    if not isinstance(value, list) or not value:
        raise ConfigError("llm.credentials must be a non-empty array")
    by_id = {upstream.id: upstream for upstream in upstreams}
    credentials: list[LLMCredential] = []
    ids: set[str] = set()
    bindings: set[tuple[str, str]] = set()
    for index, raw in enumerate(value):
        item = strict_object(
            raw,
            {"id", "api_key", "upstream_id", "max_inflight"},
            f"llm.credentials[{index}]",
        )
        credential_id = safe_id(item["id"], f"llm.credentials[{index}].id")
        if credential_id in ids:
            raise ConfigError(f"llm credential id is duplicated: {credential_id}")
        ids.add(credential_id)
        api_key = nonempty_string(item["api_key"], f"llm.credentials[{index}].api_key")
        upstream_id = safe_id(item["upstream_id"], f"llm.credentials[{index}].upstream_id")
        binding = (api_key, upstream_id)
        if binding in bindings:
            raise ConfigError("llm.credentials contains duplicate api_key values for one upstream")
        bindings.add(binding)
        try:
            upstream = by_id[upstream_id]
        except KeyError as exc:
            raise ConfigError(
                f"llm.credentials[{index}] references unknown upstream {upstream_id!r}"
            ) from exc
        credentials.append(
            LLMCredential(
                id=credential_id,
                api_key=api_key,
                upstream=upstream,
                max_inflight=positive_int(
                    item["max_inflight"],
                    f"llm.credentials[{index}].max_inflight",
                ),
            )
        )
    unused = sorted(set(by_id) - {credential.upstream.id for credential in credentials})
    if unused:
        raise ConfigError(f"llm upstream has no credential: {unused[0]}")
    return tuple(credentials)


def _llm_model_routes(value: Any, upstreams: tuple[LLMUpstream, ...]) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise ConfigError("llm.model_routes must be a non-empty object")
    canonical_ids = {upstream.canonical_model_id for upstream in upstreams}
    routes: dict[str, str] = {}
    for raw_alias, raw_canonical in value.items():
        alias = nonempty_string(raw_alias, "llm.model_routes alias")
        canonical = nonempty_string(raw_canonical, f"llm.model_routes[{alias!r}]")
        if canonical not in canonical_ids:
            raise ConfigError(f"llm.model_routes[{alias!r}] references unknown canonical model")
        routes[alias] = canonical
    unrouted = sorted(canonical_ids - set(routes.values()))
    if unrouted:
        raise ConfigError(f"llm upstream canonical model has no request route: {unrouted[0]}")
    return routes


def _parse_declared_equivalences(value: Any) -> dict[str, tuple[str, ...]]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError("llm.equivalent_provider_models must be a JSON object")
    declared: dict[str, tuple[str, ...]] = {}
    for raw_canonical, raw_models in value.items():
        canonical = nonempty_string(raw_canonical, "llm.equivalent_provider_models key")
        if not isinstance(raw_models, list) or len(raw_models) < 2:
            raise ConfigError(
                f"llm.equivalent_provider_models[{canonical!r}] "
                "must list at least two provider models"
            )
        parsed_models: list[str] = []
        for item in raw_models:
            model_name = nonempty_string(item, f"llm.equivalent_provider_models[{canonical!r}]")
            if model_name not in parsed_models:
                parsed_models.append(model_name)
        if len(parsed_models) < 2:
            raise ConfigError(
                f"llm.equivalent_provider_models[{canonical!r}] "
                "must contain at least two distinct provider models"
            )
        declared[canonical] = tuple(parsed_models)
    return declared


def _equivalent_provider_models(
    value: Any,
    upstreams: tuple[LLMUpstream, ...],
) -> dict[str, tuple[str, ...]]:
    declared = _parse_declared_equivalences(value)
    by_canonical: dict[str, set[str]] = {}
    for upstream in upstreams:
        by_canonical.setdefault(upstream.canonical_model_id, set()).add(upstream.model)
    for canonical, models in sorted(by_canonical.items()):
        if len(models) > 1:
            allowed_models = set(declared.get(canonical, ()))
            if not models.issubset(allowed_models):
                missing = sorted(models - allowed_models)
                raise ConfigError(
                    f"multiple distinct provider models {sorted(models)} map to "
                    f"canonical_model_id {canonical!r} without explicit "
                    f"equivalent_provider_models declaration (missing: {missing})"
                )
    return declared


def parse_llm_config(raw: Any) -> LLMGatewayConfig:
    """Validate and parse a schema-3 LLM Gateway JSON configuration object."""
    allowed = {
        "schema_version",
        "revision",
        "model_routes",
        "upstreams",
        "credentials",
        "max_upstream_concurrency",
        "rpm_limit",
        "rate_limit_cooldown_seconds",
        "request_timeout_seconds",
        "quota_reset_time",
        "quota_reset_timezone",
        "quota_fallback_probe_interval_seconds",
        "cache_mode",
        "cache_path",
        "cache_reader_connections",
        "cache_writer_queue_size",
        "cache_zlib_level",
        "cache_busy_timeout_ms",
        "cache_write_wait_seconds",
    }
    value = strict_object(raw, allowed, "llm", optional={"equivalent_provider_models"})
    if value["schema_version"] != 3:
        raise ConfigError("llm.schema_version must be 3")
    timezone = value["quota_reset_timezone"]
    if not isinstance(timezone, str) or not timezone:
        raise ConfigError("quota_reset_timezone must be non-empty")
    try:
        ZoneInfo(timezone)
    except Exception as exc:
        raise ConfigError(f"invalid quota_reset_timezone: {timezone}") from exc
    cache_mode = value["cache_mode"]
    if cache_mode not in CACHE_MODES:
        raise ConfigError(
            "llm.cache_mode must be bypass, read-only, read-write, or read-write-required"
        )
    upstreams = _llm_upstreams(value["upstreams"])
    equivalent_provider_models = _equivalent_provider_models(
        value.get("equivalent_provider_models"),
        upstreams,
    )
    credentials = _llm_credentials(value["credentials"], upstreams)
    model_routes = _llm_model_routes(value["model_routes"], upstreams)
    return LLMGatewayConfig(
        schema_version=3,
        revision=positive_int(value["revision"], "llm.revision"),
        model_routes=model_routes,
        upstreams=upstreams,
        credentials=credentials,
        max_upstream_concurrency=positive_int(
            value["max_upstream_concurrency"],
            "llm.max_upstream_concurrency",
        ),
        rpm_limit=positive_int(value["rpm_limit"], "llm.rpm_limit"),
        rate_limit_cooldown_seconds=nonnegative_float(
            value["rate_limit_cooldown_seconds"],
            "llm.rate_limit_cooldown_seconds",
        ),
        request_timeout_seconds=positive_float(
            value["request_timeout_seconds"],
            "llm.request_timeout_seconds",
        ),
        quota_reset_time=validate_reset_time(value["quota_reset_time"]),
        quota_reset_timezone=timezone,
        quota_fallback_probe_interval_seconds=positive_float(
            value["quota_fallback_probe_interval_seconds"],
            "llm.quota_fallback_probe_interval_seconds",
        ),
        cache_mode=cache_mode,
        cache_path=nonempty_string(value["cache_path"], "llm.cache_path"),
        cache_reader_connections=bounded_int(
            value["cache_reader_connections"],
            "llm.cache_reader_connections",
            1,
            32,
        ),
        cache_writer_queue_size=positive_int(
            value["cache_writer_queue_size"],
            "llm.cache_writer_queue_size",
        ),
        cache_zlib_level=bounded_int(
            value["cache_zlib_level"],
            "llm.cache_zlib_level",
            0,
            9,
        ),
        cache_busy_timeout_ms=positive_int(
            value["cache_busy_timeout_ms"],
            "llm.cache_busy_timeout_ms",
        ),
        cache_write_wait_seconds=nonnegative_float(
            value["cache_write_wait_seconds"],
            "llm.cache_write_wait_seconds",
        ),
        equivalent_provider_models=equivalent_provider_models,
    )


def parse_embedding_config(raw: Any) -> EmbeddingGatewayConfig:
    """Validate and parse a schema-1 embedding / rerank Gateway configuration object."""
    allowed = {
        "schema_version",
        "revision",
        "api_keys",
        "max_upstream_concurrency",
        "max_inflight_per_key",
        "rpm_limit",
        "tpm_limit",
        "rate_limit_scope",
        "rate_limit_cooldown_seconds",
    }
    value = strict_object(raw, allowed, "embedding")
    if value["schema_version"] != 1:
        raise ConfigError("embedding.schema_version must be 1")
    scope = value["rate_limit_scope"]
    if scope not in {"shared", "per_token"}:
        raise ConfigError("embedding.rate_limit_scope must be shared or per_token")
    return EmbeddingGatewayConfig(
        schema_version=1,
        revision=positive_int(value["revision"], "embedding.revision"),
        api_keys=validate_api_keys(value["api_keys"]),
        max_upstream_concurrency=positive_int(
            value["max_upstream_concurrency"],
            "embedding.max_upstream_concurrency",
        ),
        max_inflight_per_key=positive_int(
            value["max_inflight_per_key"],
            "embedding.max_inflight_per_key",
        ),
        rpm_limit=positive_int(value["rpm_limit"], "embedding.rpm_limit"),
        tpm_limit=positive_int(value["tpm_limit"], "embedding.tpm_limit"),
        rate_limit_scope=scope,
        rate_limit_cooldown_seconds=nonnegative_float(
            value["rate_limit_cooldown_seconds"],
            "embedding.rate_limit_cooldown_seconds",
        ),
    )


def _validate_manifest_tokens(tokens: Any, name: str) -> tuple[str, ...]:
    if not isinstance(tokens, list) or not tokens:
        raise ConfigError(f"gateway manifest {name}.local_tokens must be unique non-empty strings")
    if any(not isinstance(token, str) or not token for token in tokens):
        raise ConfigError(f"gateway manifest {name}.local_tokens must be unique non-empty strings")
    if len(tokens) != len(set(tokens)):
        raise ConfigError(f"gateway manifest {name}.local_tokens must be unique non-empty strings")
    return tuple(tokens)


def _parse_manifest_provider(name: str, raw_provider: Any) -> GatewayManifestProvider:
    fields = {"config_file", "url", "pid_file", "log_file", "local_tokens"}
    item = strict_object(raw_provider, fields, f"gateway manifest {name}")
    paths: dict[str, Path] = {}
    for path_field in ("config_file", "pid_file", "log_file"):
        raw_path = item[path_field]
        if not isinstance(raw_path, str) or not raw_path:
            raise ConfigError(f"gateway manifest {name}.{path_field} must be a path")
        paths[path_field] = Path(raw_path)
    url = item["url"]
    if not isinstance(url, str) or not url.startswith("http://127.0.0.1:"):
        raise ConfigError(f"gateway manifest {name}.url must be a loopback URL")
    validated_tokens = _validate_manifest_tokens(item["local_tokens"], name)
    return GatewayManifestProvider(
        name=name,
        config_file=paths["config_file"],
        url=url.rstrip("/"),
        pid_file=paths["pid_file"],
        log_file=paths["log_file"],
        local_tokens=validated_tokens,
    )


def parse_gateway_manifest(raw: Any) -> dict[str, GatewayManifestProvider]:
    """Validate and parse gateway-manifest.json into provider descriptors."""
    value = strict_object(raw, {"schema_version", "providers"}, "gateway manifest")
    if value["schema_version"] != 1:
        raise ConfigError("gateway manifest schema_version must be 1")
    providers = value["providers"]
    if not isinstance(providers, dict):
        raise ConfigError("gateway manifest providers must be an object")
    if not {"llm", "embedding"}.issubset(providers):
        raise ConfigError("gateway manifest must contain llm and embedding providers")
    if set(providers) - {"llm", "embedding", "rerank"}:
        raise ConfigError("gateway manifest contains an unknown provider")
    return {name: _parse_manifest_provider(name, item) for name, item in providers.items()}


__all__ = [
    "CACHE_MODES",
    "DEFAULT_CACHE_PATH",
    "CacheInitOptions",
    "ConfigError",
    "EmbeddingGatewayConfig",
    "EmbeddingInitOptions",
    "GatewayManifestProvider",
    "LLMCredential",
    "LLMGatewayConfig",
    "LLMInitOptions",
    "LLMUpstream",
    "RuntimeInitSpec",
    "bounded_int",
    "canonical_model_id_has_version_anchor",
    "nonempty_string",
    "nonnegative_float",
    "parse_embedding_config",
    "parse_gateway_manifest",
    "parse_llm_config",
    "positive_float",
    "positive_int",
    "validate_llm_url",
    "validate_reset_time",
]
