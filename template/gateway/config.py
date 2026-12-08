"""Strict provider configuration, independent hot reload, and runtime bootstrap."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .shared import atomic_write_json, read_json_file


class ConfigError(ValueError):
    pass


DEFAULT_CACHE_PATH = (
    "/home/agent-memory/cache/memory_eval/longmemeval/llm-response-v1/cache.sqlite3"
)
CACHE_MODES = {"bypass", "read-only", "read-write", "read-write-required"}

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_VERSION_ANCHOR_RE = re.compile(
    r"(?:^|[-_.@/])(?:v\d+|\d+(?:\.\d+)+|\d{4,8})(?:$|[-_.@/])",
    re.IGNORECASE,
)


def canonical_model_id_has_version_anchor(canonical_model_id: str) -> bool:
    """Return True if canonical_model_id includes an explicit version/date anchor."""
    text = str(canonical_model_id or "").strip()
    if not text:
        return False
    return _VERSION_ANCHOR_RE.search(text) is not None

@dataclass(frozen=True)
class LLMUpstream:
    id: str
    url: str
    model: str
    canonical_model_id: str
    request_timeout_seconds: float


@dataclass(frozen=True)
class LLMCredential:
    id: str
    api_key: str
    upstream: LLMUpstream
    max_inflight: int

@dataclass(frozen=True)
class LLMGatewayConfig:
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
    equivalent_provider_models: Mapping[str, tuple[str, ...]] = field(
        default_factory=dict
    )


@dataclass(frozen=True)
class EmbeddingGatewayConfig:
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
    name: str
    config_file: Path
    url: str
    pid_file: Path
    log_file: Path
    local_tokens: tuple[str, ...]


def _strict_object(
    raw: Any,
    allowed: set[str],
    name: str,
    *,
    optional: set[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{name} config must be a JSON object")
    opt = optional or set()
    unknown = set(raw) - (allowed | opt)
    missing = allowed - set(raw)
    if unknown:
        raise ConfigError(f"unknown {name} config field: {sorted(unknown)[0]}")
    if missing:
        raise ConfigError(f"missing {name} config field: {sorted(missing)[0]}")
    return raw


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{name} must be a positive integer")
    return value


def _bounded_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise ConfigError(f"{name} must be between {minimum} and {maximum}")
    return value


def _nonempty_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be a non-empty string")
    return value.strip()


def _nonnegative_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ConfigError(f"{name} must be a non-negative number")
    return float(value)


def _positive_float(value: Any, name: str) -> float:
    parsed = _nonnegative_float(value, name)
    if parsed <= 0:
        raise ConfigError(f"{name} must be positive")
    return parsed


def _api_keys(value: Any) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(item, str) or not item.strip() for item in value)
    ):
        raise ConfigError("api_keys must be a non-empty string array")
    keys = tuple(item.strip() for item in value)
    if len(keys) != len(set(keys)):
        raise ConfigError("api_keys contains duplicates")
    return keys


def _safe_id(value: Any, name: str) -> str:
    parsed = _nonempty_string(value, name)
    if not _SAFE_ID.fullmatch(parsed):
        raise ConfigError(f"{name} must contain only letters, digits, '.', '_', or '-'" )
    return parsed


def _llm_url(value: Any, name: str) -> str:
    parsed = _nonempty_string(value, name)
    split = urlsplit(parsed)
    if split.scheme not in {"http", "https"} or not split.netloc:
        raise ConfigError(f"{name} must be an http or https URL")
    if not split.path.rstrip("/").endswith("/chat/completions"):
        raise ConfigError(f"{name} must end with /chat/completions")
    if split.fragment or split.query:
        raise ConfigError(f"{name} must not contain query or fragment")
    return parsed.rstrip("/")


def _llm_upstreams(value: Any) -> tuple[LLMUpstream, ...]:
    if not isinstance(value, list) or not value:
        raise ConfigError("llm.upstreams must be a non-empty array")
    upstreams: list[LLMUpstream] = []
    ids: set[str] = set()
    aliases: dict[str, str] = {}
    for index, raw in enumerate(value):
        item = _strict_object(
            raw,
            {"id", "url", "model", "canonical_model_id", "request_timeout_seconds"},
            f"llm.upstreams[{index}]",
        )
        upstream_id = _safe_id(item["id"], f"llm.upstreams[{index}].id")
        if upstream_id in ids:
            raise ConfigError(f"llm.upstreams id is duplicated: {upstream_id}")
        ids.add(upstream_id)
        alias = _nonempty_string(item["model"], f"llm.upstreams[{index}].model")
        canonical = _nonempty_string(
            item["canonical_model_id"],
            f"llm.upstreams[{index}].canonical_model_id",
        )
        if any(ch.isspace() or ord(ch) < 32 for ch in canonical):
            raise ConfigError(
                f"llm.upstreams[{index}].canonical_model_id must not contain whitespace or control characters"
            )
        existing = aliases.get(alias)
        if existing is not None and existing != canonical:
            raise ConfigError(
                f"llm model alias {alias!r} maps to multiple canonical models"
            )
        aliases[alias] = canonical
        upstreams.append(
            LLMUpstream(
                id=upstream_id,
                url=_llm_url(item["url"], f"llm.upstreams[{index}].url"),
                model=alias,
                canonical_model_id=canonical,
                request_timeout_seconds=_positive_float(
                    item["request_timeout_seconds"],
                    f"llm.upstreams[{index}].request_timeout_seconds",
                ),
            )
        )
    return tuple(upstreams)


def _llm_credentials(
    value: Any, upstreams: tuple[LLMUpstream, ...]
) -> tuple[LLMCredential, ...]:
    if not isinstance(value, list) or not value:
        raise ConfigError("llm.credentials must be a non-empty array")
    by_id = {upstream.id: upstream for upstream in upstreams}
    credentials: list[LLMCredential] = []
    ids: set[str] = set()
    bindings: set[tuple[str, str]] = set()
    for index, raw in enumerate(value):
        item = _strict_object(
            raw,
            {"id", "api_key", "upstream_id", "max_inflight"},
            f"llm.credentials[{index}]",
        )
        credential_id = _safe_id(
            item["id"], f"llm.credentials[{index}].id"
        )
        if credential_id in ids:
            raise ConfigError(f"llm credential id is duplicated: {credential_id}")
        ids.add(credential_id)
        api_key = _nonempty_string(
            item["api_key"], f"llm.credentials[{index}].api_key"
        )
        upstream_id = _safe_id(
            item["upstream_id"], f"llm.credentials[{index}].upstream_id"
        )
        binding = (api_key, upstream_id)
        if binding in bindings:
            raise ConfigError(
                "llm.credentials contains duplicate api_key values for one upstream"
            )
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
                max_inflight=_positive_int(
                    item["max_inflight"],
                    f"llm.credentials[{index}].max_inflight",
                ),
            )
        )
    used_upstreams = {credential.upstream.id for credential in credentials}
    unused = sorted(set(by_id) - used_upstreams)
    if unused:
        raise ConfigError(f"llm upstream has no credential: {unused[0]}")
    return tuple(credentials)


def _llm_model_routes(
    value: Any, upstreams: tuple[LLMUpstream, ...]
) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise ConfigError("llm.model_routes must be a non-empty object")
    canonical_ids = {upstream.canonical_model_id for upstream in upstreams}
    routes: dict[str, str] = {}
    for raw_alias, raw_canonical in value.items():
        alias = _nonempty_string(raw_alias, "llm.model_routes alias")
        canonical = _nonempty_string(
            raw_canonical, f"llm.model_routes[{alias!r}]"
        )
        if canonical not in canonical_ids:
            raise ConfigError(
                f"llm.model_routes[{alias!r}] references unknown canonical model"
            )
        routes[alias] = canonical
    routed = set(routes.values())
    unrouted = sorted(canonical_ids - routed)
    if unrouted:
        raise ConfigError(
            f"llm upstream canonical model has no request route: {unrouted[0]}"
        )
    return routes

def _reset_time(value: Any) -> str:
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        raise ConfigError("quota_reset_time must use HH:MM")
    try:
        hour, minute = (int(part) for part in value.split(":"))
    except ValueError as exc:
        raise ConfigError("quota_reset_time must use HH:MM") from exc
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ConfigError("quota_reset_time must be a valid wall-clock time")
    return value


def _equivalent_provider_models(
    value: Any,
    upstreams: tuple[LLMUpstream, ...],
) -> dict[str, tuple[str, ...]]:
    declared: dict[str, tuple[str, ...]] = {}
    if value is not None:
        if not isinstance(value, dict):
            raise ConfigError(
                "llm.equivalent_provider_models must be a JSON object"
            )
        for raw_canonical, raw_models in value.items():
            canonical = _nonempty_string(
                raw_canonical, "llm.equivalent_provider_models key"
            )
            if not isinstance(raw_models, list) or len(raw_models) < 2:
                raise ConfigError(
                    f"llm.equivalent_provider_models[{canonical!r}] must list at least two provider models"
                )
            parsed_models: list[str] = []
            for item in raw_models:
                model_name = _nonempty_string(
                    item, f"llm.equivalent_provider_models[{canonical!r}]"
                )
                if model_name not in parsed_models:
                    parsed_models.append(model_name)
            if len(parsed_models) < 2:
                raise ConfigError(
                    f"llm.equivalent_provider_models[{canonical!r}] must contain at least two distinct provider models"
                )
            declared[canonical] = tuple(parsed_models)

    by_canonical: dict[str, set[str]] = {}
    for upstream in upstreams:
        by_canonical.setdefault(upstream.canonical_model_id, set()).add(
            upstream.model
        )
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
    value = _strict_object(
        raw, allowed, "llm", optional={"equivalent_provider_models"}
    )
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
        value.get("equivalent_provider_models"), upstreams
    )
    credentials = _llm_credentials(value["credentials"], upstreams)
    model_routes = _llm_model_routes(value["model_routes"], upstreams)
    max_upstream_concurrency = _positive_int(
        value["max_upstream_concurrency"],
        "llm.max_upstream_concurrency",
    )
    return LLMGatewayConfig(
        schema_version=3,
        revision=_positive_int(value["revision"], "llm.revision"),
        model_routes=model_routes,
        upstreams=upstreams,
        credentials=credentials,
        max_upstream_concurrency=max_upstream_concurrency,
        rpm_limit=_positive_int(value["rpm_limit"], "llm.rpm_limit"),
        rate_limit_cooldown_seconds=_nonnegative_float(
            value["rate_limit_cooldown_seconds"],
            "llm.rate_limit_cooldown_seconds",
        ),
        request_timeout_seconds=_positive_float(
            value["request_timeout_seconds"], "llm.request_timeout_seconds"
        ),
        quota_reset_time=_reset_time(value["quota_reset_time"]),
        quota_reset_timezone=timezone,
        quota_fallback_probe_interval_seconds=_positive_float(
            value["quota_fallback_probe_interval_seconds"],
            "llm.quota_fallback_probe_interval_seconds",
        ),
        cache_mode=cache_mode,
        cache_path=_nonempty_string(value["cache_path"], "llm.cache_path"),
        cache_reader_connections=_bounded_int(
            value["cache_reader_connections"],
            "llm.cache_reader_connections",
            1,
            32,
        ),
        cache_writer_queue_size=_positive_int(
            value["cache_writer_queue_size"],
            "llm.cache_writer_queue_size",
        ),
        cache_zlib_level=_bounded_int(
            value["cache_zlib_level"],
            "llm.cache_zlib_level",
            0,
            9,
        ),
        cache_busy_timeout_ms=_positive_int(
            value["cache_busy_timeout_ms"],
            "llm.cache_busy_timeout_ms",
        ),
        cache_write_wait_seconds=_nonnegative_float(
            value["cache_write_wait_seconds"],
            "llm.cache_write_wait_seconds",
        ),
        equivalent_provider_models=equivalent_provider_models,
    )


def parse_embedding_config(raw: Any) -> EmbeddingGatewayConfig:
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
    value = _strict_object(raw, allowed, "embedding")
    if value["schema_version"] != 1:
        raise ConfigError("embedding.schema_version must be 1")
    scope = value["rate_limit_scope"]
    if scope not in {"shared", "per_token"}:
        raise ConfigError("embedding.rate_limit_scope must be shared or per_token")
    return EmbeddingGatewayConfig(
        schema_version=1,
        revision=_positive_int(value["revision"], "embedding.revision"),
        api_keys=_api_keys(value["api_keys"]),
        max_upstream_concurrency=_positive_int(
            value["max_upstream_concurrency"],
            "embedding.max_upstream_concurrency",
        ),
        max_inflight_per_key=_positive_int(
            value["max_inflight_per_key"],
            "embedding.max_inflight_per_key",
        ),
        rpm_limit=_positive_int(value["rpm_limit"], "embedding.rpm_limit"),
        tpm_limit=_positive_int(value["tpm_limit"], "embedding.tpm_limit"),
        rate_limit_scope=scope,
        rate_limit_cooldown_seconds=_nonnegative_float(
            value["rate_limit_cooldown_seconds"],
            "embedding.rate_limit_cooldown_seconds",
        ),
    )


def load_llm_config(path: str | Path) -> LLMGatewayConfig:
    try:
        return parse_llm_config(read_json_file(path))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read LLM gateway config: {exc}") from exc


def load_embedding_config(path: str | Path) -> EmbeddingGatewayConfig:
    try:
        return parse_embedding_config(read_json_file(path))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read embedding gateway config: {exc}") from exc


def load_gateway_manifest(path: str | Path) -> dict[str, GatewayManifestProvider]:
    try:
        raw = read_json_file(path)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read gateway manifest: {exc}") from exc
    value = _strict_object(raw, {"schema_version", "providers"}, "gateway manifest")
    if value["schema_version"] != 1:
        raise ConfigError("gateway manifest schema_version must be 1")
    providers = value["providers"]
    if not isinstance(providers, dict):
        raise ConfigError("gateway manifest providers must be an object")
    if not {"llm", "embedding"}.issubset(providers):
        raise ConfigError("gateway manifest must contain llm and embedding providers")
    if set(providers) - {"llm", "embedding", "rerank"}:
        raise ConfigError("gateway manifest contains an unknown provider")
    result: dict[str, GatewayManifestProvider] = {}
    fields = {
        "config_file",
        "url",
        "pid_file",
        "log_file",
        "local_tokens",
    }
    for name in providers:
        item = _strict_object(providers[name], fields, f"gateway manifest {name}")
        paths: dict[str, Path] = {}
        for field in ("config_file", "pid_file", "log_file"):
            raw_path = item[field]
            if not isinstance(raw_path, str) or not raw_path:
                raise ConfigError(f"gateway manifest {name}.{field} must be a path")
            paths[field] = Path(raw_path)
        url = item["url"]
        tokens = item["local_tokens"]
        if not isinstance(url, str) or not url.startswith("http://127.0.0.1:"):
            raise ConfigError(f"gateway manifest {name}.url must be a loopback URL")
        if (
            not isinstance(tokens, list)
            or not tokens
            or any(not isinstance(token, str) or not token for token in tokens)
            or len(tokens) != len(set(tokens))
        ):
            raise ConfigError(
                f"gateway manifest {name}.local_tokens must be unique non-empty strings"
            )
        result[name] = GatewayManifestProvider(
            name=name,
            config_file=paths["config_file"],
            url=url.rstrip("/"),
            pid_file=paths["pid_file"],
            log_file=paths["log_file"],
            local_tokens=tuple(tokens),
        )
    return result


class HotReloadWatcher:
    def __init__(
        self,
        path: str | Path,
        loader: Callable[[str | Path], Any],
        on_change: Callable[[Any], None],
        stop_event: threading.Event,
        *,
        interval_seconds: float = 5.0,
    ) -> None:
        self.path = Path(path)
        self.loader = loader
        self.on_change = on_change
        self.stop_event = stop_event
        self.interval_seconds = interval_seconds
        self.applied_revision = 0
        self.reload_successes = 0
        self.reload_failures = 0
        self.last_error: str | None = None
        self.last_reload_at: float | None = None
        self._last_signature: tuple[int, int] | None = None

    def poll_once(self) -> bool:
        try:
            stat = self.path.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
            if signature == self._last_signature:
                return False
            config = self.loader(self.path)
            if config.revision <= self.applied_revision:
                raise ConfigError("config revision must strictly increase")
            self.on_change(config)
            self.applied_revision = config.revision
            self.reload_successes += 1
            self.last_reload_at = time.time()
            self.last_error = None
            self._last_signature = signature
            return True
        except Exception as exc:
            self.reload_failures += 1
            self.last_error = str(exc)
            return False

    def run(self) -> None:
        while not self.stop_event.wait(self.interval_seconds):
            self.poll_once()

    def snapshot(self) -> dict[str, Any]:
        return {
            "applied_revision": self.applied_revision,
            "reload_successes": self.reload_successes,
            "reload_failures": self.reload_failures,
            "last_reload_at": self.last_reload_at,
            "last_error": self.last_error,
        }


def _read_keys(path: str | Path) -> list[str]:
    try:
        values = [
            line.strip()
            for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except OSError as exc:
        raise ConfigError(f"cannot read key file: {exc}") from exc
    if not values:
        raise ConfigError(f"key file is empty: {path}")
    if len(values) != len(set(values)):
        raise ConfigError(f"key file contains duplicates: {path}")
    return values


def _credential_id(secret: str) -> str:
    digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]
    return f"key-{digest}"

def _manifest_provider_payload(
    provider: GatewayManifestProvider,
) -> dict[str, Any]:
    return {
        "config_file": str(provider.config_file),
        "url": provider.url,
        "pid_file": str(provider.pid_file),
        "log_file": str(provider.log_file),
        "local_tokens": list(provider.local_tokens),
    }


def initialize_runtime(
    *,
    runtime_dir: str | Path,
    llm_key_file: str | Path,
    embedding_key_file: str | Path,
    llm_port: int,
    embedding_port: int,
    llm_concurrency: int,
    llm_max_inflight_per_key: int,
    llm_rpm_limit: int,
    llm_rate_limit_cooldown_seconds: float,
    llm_upstream_url: str,
    llm_canonical_model_id: str,
    llm_request_timeout_seconds: float,
    llm_quota_reset_time: str,
    llm_quota_reset_timezone: str,
    llm_quota_fallback_probe_interval_seconds: float,
    embedding_concurrency: int,
    embedding_max_inflight_per_key: int,
    embedding_rpm_limit: int,
    embedding_tpm_limit: int,
    embedding_rate_limit_scope: str,
    embedding_rate_limit_cooldown_seconds: float,
    llm_model: str,
    cache_mode: str = "read-write",
    cache_path: str = DEFAULT_CACHE_PATH,
    cache_reader_connections: int = 2,
    cache_writer_queue_size: int = 2048,
    cache_zlib_level: int = 3,
    cache_busy_timeout_ms: int = 5000,
    cache_write_wait_seconds: float = 5.0,
    shared_llm_manifest: str | Path | None = None,
) -> dict[str, Any]:
    root = Path(runtime_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    files = {
        "llm": root / "llm-gateway.json",
        "embedding": root / "embedding-gateway.json",
        "manifest": root / "gateway-manifest.json",
        "probe": root / "llm-quota-probe.json",
    }
    owned_files = [
        path
        for name, path in files.items()
        if shared_llm_manifest is None or name != "llm"
    ]
    existing = [str(path) for path in owned_files if path.exists()]
    if existing:
        raise ConfigError(f"gateway runtime already initialized: {existing[0]}")

    llm_keys = _read_keys(llm_key_file)
    llm_model_name = _nonempty_string(llm_model, "llm_model")
    llm_payload = {
        "schema_version": 3,
        "revision": 1,
        "model_routes": {
            llm_model_name: _nonempty_string(
                llm_canonical_model_id, "llm_canonical_model_id"
            )
        },
        "upstreams": [
            {
                "id": "primary",
                "url": _llm_url(llm_upstream_url, "llm_upstream_url"),
                "model": llm_model_name,
                "canonical_model_id": _nonempty_string(
                    llm_canonical_model_id, "llm_canonical_model_id"
                ),
                "request_timeout_seconds": _positive_float(
                    llm_request_timeout_seconds, "llm_request_timeout_seconds"
                ),
            }
        ],
        "credentials": [
            {
                "id": _credential_id(secret),
                "api_key": secret,
                "upstream_id": "primary",
                "max_inflight": _positive_int(
                    llm_max_inflight_per_key, "llm_max_inflight_per_key"
                ),
            }
            for secret in llm_keys
        ],
        "max_upstream_concurrency": _positive_int(
            llm_concurrency, "llm_concurrency"
        ),
        "rpm_limit": _positive_int(llm_rpm_limit, "llm_rpm_limit"),
        "rate_limit_cooldown_seconds": _nonnegative_float(
            llm_rate_limit_cooldown_seconds,
            "llm_rate_limit_cooldown_seconds",
        ),
        "request_timeout_seconds": _positive_float(
            llm_request_timeout_seconds, "llm_request_timeout_seconds"
        ),
        "quota_reset_time": _reset_time(llm_quota_reset_time),
        "quota_reset_timezone": llm_quota_reset_timezone,
        "quota_fallback_probe_interval_seconds": _positive_float(
            llm_quota_fallback_probe_interval_seconds,
            "llm_quota_fallback_probe_interval_seconds",
        ),
        "cache_mode": cache_mode,
        "cache_path": _nonempty_string(cache_path, "llm_cache_path"),
        "cache_reader_connections": _bounded_int(
            cache_reader_connections,
            "llm_cache_reader_connections",
            1,
            32,
        ),
        "cache_writer_queue_size": _positive_int(
            cache_writer_queue_size,
            "llm_cache_writer_queue_size",
        ),
        "cache_zlib_level": _bounded_int(
            cache_zlib_level,
            "llm_cache_zlib_level",
            0,
            9,
        ),
        "cache_busy_timeout_ms": _positive_int(
            cache_busy_timeout_ms,
            "llm_cache_busy_timeout_ms",
        ),
        "cache_write_wait_seconds": _nonnegative_float(
            cache_write_wait_seconds,
            "llm_cache_write_wait_seconds",
        ),
    }
    embedding_payload = {
        "schema_version": 1,
        "revision": 1,
        "api_keys": _read_keys(embedding_key_file),
        "max_upstream_concurrency": _positive_int(
            embedding_concurrency, "embedding_concurrency"
        ),
        "max_inflight_per_key": _positive_int(
            embedding_max_inflight_per_key,
            "embedding_max_inflight_per_key",
        ),
        "rpm_limit": _positive_int(embedding_rpm_limit, "embedding_rpm_limit"),
        "tpm_limit": _positive_int(embedding_tpm_limit, "embedding_tpm_limit"),
        "rate_limit_scope": embedding_rate_limit_scope,
        "rate_limit_cooldown_seconds": _nonnegative_float(
            embedding_rate_limit_cooldown_seconds,
            "embedding_rate_limit_cooldown_seconds",
        ),
    }
    if shared_llm_manifest is None:
        parse_llm_config(llm_payload)
    parse_embedding_config(embedding_payload)

    manifest = {
        "schema_version": 1,
        "providers": {
            "llm": (
                _manifest_provider_payload(
                    load_gateway_manifest(shared_llm_manifest)["llm"]
                )
                if shared_llm_manifest is not None
                else {
                    "config_file": str(files["llm"]),
                    "url": f"http://127.0.0.1:{int(llm_port)}",
                    "pid_file": str(root / "llm_gateway.pid"),
                    "log_file": str(root / "llm_gateway.log"),
                    "local_tokens": ["mem2-extract", "mem2-qa"],
                }
            ),
            "embedding": {
                "config_file": str(files["embedding"]),
                "url": f"http://127.0.0.1:{int(embedding_port)}",
                "pid_file": str(root / "embedding_gateway.pid"),
                "log_file": str(root / "embedding_gateway.log"),
                "local_tokens": ["mem2-local"],
            },
        },
    }
    probe_payload = {
        "model": llm_model_name,
        "messages": [{"role": "user", "content": "Reply with OK."}],
        "max_tokens": 1,
        "temperature": 0,
    }
    if shared_llm_manifest is None:
        atomic_write_json(files["llm"], llm_payload)
    atomic_write_json(files["embedding"], embedding_payload)
    atomic_write_json(files["probe"], probe_payload)
    atomic_write_json(files["manifest"], manifest)
    return manifest


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    init = subparsers.add_parser("init")
    init.add_argument("--runtime-dir", required=True)
    init.add_argument("--llm-key-file", required=True)
    init.add_argument("--embedding-key-file", required=True)
    init.add_argument("--llm-port", type=int, required=True)
    init.add_argument("--embedding-port", type=int, required=True)
    init.add_argument("--llm-concurrency", type=int, required=True)
    init.add_argument("--llm-max-inflight-per-key", type=int, required=True)
    init.add_argument("--llm-rpm-limit", type=int, required=True)
    init.add_argument("--llm-rate-limit-cooldown-seconds", type=float, required=True)
    init.add_argument("--llm-upstream-url", required=True)
    init.add_argument("--llm-canonical-model-id", required=True)
    init.add_argument("--llm-request-timeout-seconds", type=float, required=True)
    init.add_argument("--llm-quota-reset-time", required=True)
    init.add_argument("--llm-quota-reset-timezone", required=True)
    init.add_argument(
        "--llm-quota-fallback-probe-interval-seconds", type=float, required=True
    )
    init.add_argument("--llm-model", required=True)
    init.add_argument("--cache-mode", default="read-write")
    init.add_argument("--cache-path", default=DEFAULT_CACHE_PATH)
    init.add_argument("--cache-reader-connections", type=int, default=2)
    init.add_argument("--cache-writer-queue-size", type=int, default=2048)
    init.add_argument("--cache-zlib-level", type=int, default=3)
    init.add_argument("--cache-busy-timeout-ms", type=int, default=5000)
    init.add_argument("--cache-write-wait-seconds", type=float, default=5.0)
    init.add_argument("--embedding-concurrency", type=int, required=True)
    init.add_argument("--embedding-max-inflight-per-key", type=int, required=True)
    init.add_argument("--embedding-rpm-limit", type=int, required=True)
    init.add_argument("--embedding-tpm-limit", type=int, required=True)
    init.add_argument("--embedding-rate-limit-scope", required=True)
    init.add_argument(
        "--embedding-rate-limit-cooldown-seconds", type=float, required=True
    )
    return parser


def main() -> int:
    args = _parser().parse_args()
    try:
        if args.command == "init":
            initialize_runtime(
                runtime_dir=args.runtime_dir,
                llm_key_file=args.llm_key_file,
                embedding_key_file=args.embedding_key_file,
                llm_port=args.llm_port,
                embedding_port=args.embedding_port,
                llm_concurrency=args.llm_concurrency,
                llm_max_inflight_per_key=args.llm_max_inflight_per_key,
                llm_rpm_limit=args.llm_rpm_limit,
                llm_rate_limit_cooldown_seconds=args.llm_rate_limit_cooldown_seconds,
                llm_upstream_url=args.llm_upstream_url,
                llm_canonical_model_id=args.llm_canonical_model_id,
                llm_request_timeout_seconds=args.llm_request_timeout_seconds,
                llm_quota_reset_time=args.llm_quota_reset_time,
                llm_quota_reset_timezone=args.llm_quota_reset_timezone,
                llm_quota_fallback_probe_interval_seconds=(
                    args.llm_quota_fallback_probe_interval_seconds
                ),
                llm_model=args.llm_model,
                cache_mode=args.cache_mode,
                cache_path=args.cache_path,
                cache_reader_connections=args.cache_reader_connections,
                cache_writer_queue_size=args.cache_writer_queue_size,
                cache_zlib_level=args.cache_zlib_level,
                cache_busy_timeout_ms=args.cache_busy_timeout_ms,
                cache_write_wait_seconds=args.cache_write_wait_seconds,
                embedding_concurrency=args.embedding_concurrency,
                embedding_max_inflight_per_key=(
                    args.embedding_max_inflight_per_key
                ),
                embedding_rpm_limit=args.embedding_rpm_limit,
                embedding_tpm_limit=args.embedding_tpm_limit,
                embedding_rate_limit_scope=args.embedding_rate_limit_scope,
                embedding_rate_limit_cooldown_seconds=(
                    args.embedding_rate_limit_cooldown_seconds
                ),
            )
            print("INITIALIZED gateway runtime config")
            return 0
    except ConfigError as exc:
        print(f"gateway config error: {exc}")
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
