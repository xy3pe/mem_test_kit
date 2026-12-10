"""Low-level identity constants, config loaders, env parsers, and hashing primitives."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.specs import ContractError, canonical_sha256
from mem_eval.common.hashing import sha256_file

IDENTITY_SCHEMA_VERSION = 1

DEPLOYMENT_CONTRACT_PATH = "configs/deployment_contract.json"
LEGACY_DEPLOYMENT_CONTRACT_PATH = "template/evaluation/configs/deployment_contract.json"

METHOD_SOURCES_PATH = "configs/suites/method_sources.txt"
LEGACY_METHOD_SOURCES_PATH = "template/evaluation/configs/method_sources.txt"

DEPLOYMENT_METHOD_SOURCES_PATH = "configs/suites/method_sources.txt"
LEGACY_DEPLOYMENT_METHOD_SOURCES_PATH = "evaluation/configs/method_sources.txt"

METHOD_CONFIG_PATH = "configs/suites/longmemeval_0804.yml"
LEGACY_METHOD_CONFIG_PATH = "evaluation/configs/longmemeval_0804.yml"

DISTRIBUTION_ROOTS: tuple[str, ...] = (
    "mem_eval",
    "mem_eval_gateway",
    "configs",
    "evaluation",
    "gateway",
    "runtime_tools_nightly_lme500",
    "bootstrap/bootstrap",
)

MUTABLE_OVERLAY_FILES: set[str] = {
    "evaluation/benchmark/data",
    "mem_eval/benchmark/data",
    "runtime_tools_nightly_lme500/run.env",
}

KEY_POOL_HMAC_LABEL = b"mem2-lme-runtime-policy-v1"

_RUNTIME_GLOBAL_PREFIXES: tuple[str, ...] = (
    "construction_llm_",
    "qa_llm_",
    "embedding_",
    "empty_output_",
)

_RUNTIME_GLOBAL_NAMES: frozenset[str] = frozenset(
    {
        "embedder_api_key",
        "embedder_base_url",
        "embedder_max_batch",
        "embedder_ssl_verify",
        "llm_api_key",
        "llm_base_url",
    }
)

_SHA256_HEX_LEN = 64


class IdentityError(ContractError):
    """The run identity cannot be built or verified."""


def read_json(path: str | Path) -> Any:
    """Read and parse a UTF-8 JSON file, wrapping I/O or parse errors as ``IdentityError``."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IdentityError(f"cannot read JSON from {path}: {exc}") from exc


def write_json_atomic(path: str | Path, payload: Mapping[str, Any]) -> None:
    """Atomically write ``payload`` as deterministic sorted UTF-8 JSON with mode ``0o644``."""
    atomic_write_json(path, payload, indent=2, sort_keys=True, mode=0o644)


def resolve_relative_path(
    root: str | Path,
    primary: str,
    *fallbacks: str,
) -> str:
    """Return the first existing relative path under ``root``, or ``primary`` if none exist."""
    base = Path(root)
    for candidate in (primary, *fallbacks):
        if (base / candidate).exists():
            return candidate
    return primary


def resolve_method_sources_rel(deployment_root: str | Path) -> str:
    """Resolve the method-sources allowlist relative path under ``deployment_root``."""
    return resolve_relative_path(
        deployment_root,
        DEPLOYMENT_METHOD_SOURCES_PATH,
        LEGACY_DEPLOYMENT_METHOD_SOURCES_PATH,
    )


def resolve_method_config_rel(deployment_root: str | Path) -> str:
    """Resolve the method config YAML relative path under ``deployment_root``."""
    return resolve_relative_path(
        deployment_root,
        METHOD_CONFIG_PATH,
        LEGACY_METHOD_CONFIG_PATH,
    )


def read_method_sources(path: str | Path) -> tuple[str, ...]:
    """Read and validate the non-empty, duplicate-free method source allowlist."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise IdentityError(f"cannot read method source allowlist: {exc}") from exc
    sources: list[str] = []
    for line in lines:
        value = line.split("#", 1)[0].strip()
        if value:
            sources.append(value)
    if not sources:
        raise IdentityError("method source allowlist cannot be empty")
    if len(sources) != len(set(sources)):
        raise IdentityError("method source allowlist contains duplicates")
    return tuple(sources)


def is_mutable_overlay_path(relative_path: str) -> bool:
    """Return True when ``relative_path`` is a mutable runtime file excluded from overlay hash."""
    if relative_path in MUTABLE_OVERLAY_FILES:
        return True
    if any(relative_path.startswith(root + "/") for root in MUTABLE_OVERLAY_FILES):
        return True
    path_obj = Path(relative_path)
    name = path_obj.name
    return (
        name.endswith((".pid", ".log", ".pyc"))
        or name == ".DS_Store"
        or "__pycache__" in path_obj.parts
    )


def materialize_distribution(
    deployment_root: str | Path,
    roots: tuple[str, ...] = DISTRIBUTION_ROOTS,
) -> dict[str, str]:
    """Hash every immutable overlay source while excluding run-generated files."""
    root = Path(deployment_root).resolve()
    if not root.is_dir():
        raise IdentityError(f"deployment root does not exist: {deployment_root}")
    hashes: dict[str, str] = {}
    for relative_root in roots:
        candidate_root = root / relative_root
        if not candidate_root.exists():
            continue
        if candidate_root.is_symlink():
            raise IdentityError(f"distribution root cannot be a symlink: {relative_root}")
        for candidate in sorted(candidate_root.rglob("*")):
            if not candidate.is_file():
                continue
            if candidate.is_symlink():
                raise IdentityError(
                    f"distribution source cannot be a symlink: {candidate.relative_to(root)}"
                )
            relative_path = candidate.relative_to(root).as_posix()
            if is_mutable_overlay_path(relative_path):
                continue
            hashes[relative_path] = f"sha256:{sha256_file(candidate)}"
    if not hashes:
        raise IdentityError("deployment distribution contains no source files")
    return hashes


def method_config_sha256(path: str | Path) -> str:
    """Hash method semantics while excluding mutable runtime policy values."""
    try:
        payload = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise IdentityError(f"cannot read method config from {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise IdentityError("method config must be a mapping")
    memory_api = payload.get("memory_api", payload)
    if not isinstance(memory_api, dict):
        raise IdentityError("method config memory_api must be a mapping")
    globals_config = memory_api.get("globals")
    if not isinstance(globals_config, dict):
        raise IdentityError("method config globals must be a mapping")
    for name in tuple(globals_config):
        if name in _RUNTIME_GLOBAL_NAMES or name.startswith(_RUNTIME_GLOBAL_PREFIXES):
            globals_config.pop(name)
    return canonical_sha256(payload)


_method_config_sha256 = method_config_sha256


def key_pool_revision(path: str | Path) -> str:
    """Compute an opaque keyed HMAC revision over sorted non-empty API key lines."""
    try:
        keys = [
            line.strip()
            for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except OSError as exc:
        raise IdentityError(f"cannot read key file for opaque policy revision: {exc}") from exc
    if not keys:
        raise IdentityError(f"key file is empty: {path}")
    return hmac.new(
        KEY_POOL_HMAC_LABEL,
        "\0".join(sorted(keys)).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def git_output(deployment_root: Path, *args: str) -> str:
    """Run ``git *args`` inside ``deployment_root`` and return stripped stdout."""
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=deployment_root,
            capture_output=True,
            check=False,
            text=True,
        )
    except OSError as exc:
        raise IdentityError(f"cannot execute git in deployment: {exc}") from exc
    if result.returncode != 0:
        raise IdentityError(result.stderr.strip() or "git command failed")
    return result.stdout.strip()


def validate_sha256_digest(digest: str, label: str) -> None:
    """Ensure ``digest`` is a lowercase 64-character hexadecimal SHA-256 string."""
    if len(digest) != _SHA256_HEX_LEN or digest.lower() != digest:
        raise IdentityError(f"{label} must be a lowercase 64-character digest")
    try:
        int(digest, 16)
    except ValueError as exc:
        raise IdentityError(f"{label} must be hexadecimal") from exc


def required_env(env: Mapping[str, str], name: str) -> str:
    """Return stripped non-empty value for required environment variable ``name``."""
    value = env.get(name, "").strip()
    if not value:
        raise IdentityError(f"missing required configuration: {name}")
    return value


def optional_text_env(env: Mapping[str, str], name: str) -> str | None:
    """Return stripped text or ``None`` when empty; fail if ``name`` is absent."""
    if name not in env:
        raise IdentityError(f"missing required configuration: {name}")
    value = env.get(name, "").strip()
    return value or None


def required_int(env: Mapping[str, str], name: str, minimum: int = 1) -> int:
    """Parse required integer env variable enforcing ``minimum``."""
    raw = required_env(env, name)
    try:
        value = int(raw)
    except ValueError as exc:
        raise IdentityError(f"{name} must be an integer") from exc
    if value < minimum:
        raise IdentityError(f"{name} must be at least {minimum}")
    return value


def int_with_default(
    env: Mapping[str, str],
    name: str,
    default: int,
    minimum: int = 1,
) -> int:
    """Parse optional integer env variable with ``default`` and ``minimum``."""
    raw = env.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise IdentityError(f"{name} must be an integer") from exc
    if value < minimum:
        raise IdentityError(f"{name} must be at least {minimum}")
    return value


def float_with_default(
    env: Mapping[str, str],
    name: str,
    default: float,
    minimum: float = 0.0,
) -> float:
    """Parse optional float env variable with ``default`` and ``minimum``."""
    raw = env.get(name, str(default)).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise IdentityError(f"{name} must be a number") from exc
    if value < minimum:
        raise IdentityError(f"{name} must be at least {minimum}")
    return value


def bool_env(env: Mapping[str, str], name: str) -> bool:
    """Parse required strict ``true``/``false`` env variable."""
    value = required_env(env, name)
    if value not in {"true", "false"}:
        raise IdentityError(f"{name} must be true or false")
    return value == "true"


def bool_with_default(env: Mapping[str, str], name: str, default: bool) -> bool:
    """Parse optional strict ``true``/``false`` env variable with ``default``."""
    raw = env.get(name)
    if raw is None:
        return default
    value = raw.strip()
    if value not in {"true", "false"}:
        raise IdentityError(f"{name} must be true or false")
    return value == "true"


def positive_attempt(value: Any, name: str) -> int:
    """Validate that ``value`` is a positive non-boolean integer."""
    if isinstance(value, bool):
        raise IdentityError(f"{name} must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise IdentityError(f"{name} must be a positive integer") from exc
    if parsed <= 0:
        raise IdentityError(f"{name} must be a positive integer")
    return parsed


__all__ = [
    "DEPLOYMENT_CONTRACT_PATH",
    "DEPLOYMENT_METHOD_SOURCES_PATH",
    "DISTRIBUTION_ROOTS",
    "IDENTITY_SCHEMA_VERSION",
    "KEY_POOL_HMAC_LABEL",
    "LEGACY_DEPLOYMENT_CONTRACT_PATH",
    "LEGACY_DEPLOYMENT_METHOD_SOURCES_PATH",
    "LEGACY_METHOD_CONFIG_PATH",
    "LEGACY_METHOD_SOURCES_PATH",
    "METHOD_CONFIG_PATH",
    "METHOD_SOURCES_PATH",
    "MUTABLE_OVERLAY_FILES",
    "IdentityError",
    "_method_config_sha256",
    "bool_env",
    "bool_with_default",
    "float_with_default",
    "git_output",
    "int_with_default",
    "is_mutable_overlay_path",
    "key_pool_revision",
    "materialize_distribution",
    "method_config_sha256",
    "optional_text_env",
    "positive_attempt",
    "read_json",
    "read_method_sources",
    "required_env",
    "required_int",
    "resolve_method_config_rel",
    "resolve_method_sources_rel",
    "resolve_relative_path",
    "validate_sha256_digest",
    "write_json_atomic",
]
