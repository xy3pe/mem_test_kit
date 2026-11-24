#!/usr/bin/env python3
"""Operate the fixed MemOS LoCoMo stack without changing the server evaluation flow."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


FIXED_COMMIT = "d326a6419467c2205041b58533b0ebfdf4f38173"
MAX_CONCURRENCY = 20
MIN_AVAILABLE_BYTES = int(12.5 * 1024**3)
MIN_RUNNING_AVAILABLE_BYTES = 4 * 1024**3
MIN_DISK_BYTES = 20 * 1024**3
MIN_CPUS = 8
LLM_MODEL = "GLM-5.2"
EMBED_MODEL = "BAAI/bge-m3"
LONGMEMEVAL_KEY_ROOT = (
    "/home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit/work/secrets"
)
LONGMEMEVAL_LLM_KEY_FILE = f"{LONGMEMEVAL_KEY_ROOT}/chat_api_keys_current_manual3.txt"
SERVER_EMBED_KEY_FILE = "/home/agent-memory/.config/memory_eval/locomo/embedding.keys"
MINIMUM_LLM_KEYS = 4
SCHEDULER_REDIS_HOST = "memos-scheduler-redis"
_MEMOS_LLM_MODEL_FIELDS = (
    "MOS_CHAT_MODEL",
    "MEMRADER_MODEL",
    "MEMREADER_GENERAL_MODEL",
    "MEMSCHEDULER_MODEL",
    "PREFERENCE_EXTRACTOR_MODEL",
    "FEEDBACK_MODEL",
    "SUGGESTION_MODEL",
    "DOCUMENT_PARSER_MODEL",
    "IMAGE_PARSER_MODEL",
    "QWEN_MODEL",
)
_MEMOS_DISABLED_MODEL_SOURCES = {
    "CHAT_MODEL_LIST": "[]",
    "PLAYGROUND_CHAT_MODEL_LIST": "[]",
    "MEMREADER_ENABLE_BACKUP": "false",
    "QWEN_API_KEY": "",
    "MOS_EMBEDDER_BACKUP_CLIENT": "false",
    "MOS_EMBEDDER_BACKUP_MODEL": EMBED_MODEL,
}
DEFAULT_NETWORK = "aml-commercial-v1_default"
SERVER_SCRIPT = "locomo/test_locomo_gateway_v1.py"
BASE_SCRIPT = "locomo/test_locomo_v5.py"
GATEWAY_CONFIG = "locomo/config.locomo_gateway.yml"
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
REFERENCE_GATEWAY_RUNTIME = (
    "/home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit/"
    "work/results/20261029_subset0-baseline_r1/runtime"
)
_WORKLOAD_TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class PreflightError(RuntimeError):
    """The deployment cannot safely proceed."""


def _read_env(path: Path) -> dict[str, str]:
    _require_private_file(path, "runtime env")
    values: dict[str, str] = {}
    for line_number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise PreflightError(f"{path}:{line_number}: expected KEY=VALUE")
        name, value = line.split("=", 1)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise PreflightError(f"{path}:{line_number}: invalid variable name")
        values[name] = value.strip()
    return values


def _require_private_file(path: Path, label: str) -> None:
    if not path.is_file():
        raise PreflightError(f"{label} does not exist: {path}")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode != 0o600:
        raise PreflightError(f"{label} must have mode 0600: {path} (found {mode:o})")
    if path.stat().st_size <= 0:
        raise PreflightError(f"{label} is empty: {path}")


def _required(values: Mapping[str, str], name: str) -> str:
    value = values.get(name, "").strip()
    if not value:
        raise PreflightError(f"runtime env is missing {name}")
    return value


def _port(values: Mapping[str, str], name: str, default: int) -> int:
    raw = values.get(name, str(default)).strip() or str(default)
    try:
        value = int(raw)
    except ValueError as exc:
        raise PreflightError(f"{name} must be an integer") from exc
    if not 1 <= value <= 65535:
        raise PreflightError(f"{name} must be between 1 and 65535")
    return value


def _positive_int(values: Mapping[str, str], name: str, default: int) -> int:
    raw = values.get(name, str(default)).strip() or str(default)
    try:
        value = int(raw)
    except ValueError as exc:
        raise PreflightError(f"{name} must be an integer") from exc
    if value <= 0:
        raise PreflightError(f"{name} must be positive")
    return value


def _nearest_existing(path: Path) -> Path:
    current = path.resolve()
    while not current.exists():
        if current.parent == current:
            raise PreflightError(f"no existing parent for {path}")
        current = current.parent
    return current


def _available_memory_bytes(meminfo: Path = Path("/proc/meminfo")) -> int:
    try:
        lines = meminfo.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise PreflightError(f"cannot read memory information: {meminfo}") from exc
    for line in lines:
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2:
                return int(parts[1]) * 1024
    raise PreflightError("MemAvailable is missing from /proc/meminfo")


def _run(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        list(command),
        cwd=cwd,
        text=True,
        capture_output=capture,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        if len(detail) > 2000:
            detail = detail[-2000:]
        suffix = f": {detail}" if detail else ""
        raise PreflightError(
            f"command failed ({result.returncode}): {' '.join(command)}{suffix}"
        )
    return result


def compose_command(
    *,
    compose_file: Path,
    env_file: Path,
    arguments: Sequence[str],
) -> list[str]:
    return [
        "docker",
        "compose",
        "--project-directory",
        str(compose_file.parent),
        "--env-file",
        str(env_file),
        "-f",
        str(compose_file),
        *arguments,
    ]


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _check_key_pool(path: Path, label: str, *, minimum_keys: int) -> int:
    _require_private_file(path, label)
    keys = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if len(keys) != minimum_keys:
        raise PreflightError(
            f"{label} must contain exactly {minimum_keys} keys; found {len(keys)}"
        )
    if len(keys) != len(set(keys)):
        raise PreflightError(f"{label} contains duplicate keys")
    return len(keys)


def _check_server_files(server_root: Path) -> dict[str, str]:
    actual: dict[str, str] = {}
    for relative, expected in SERVER_FILE_SHA256.items():
        path = server_root / relative
        if not path.is_file():
            raise PreflightError(f"LoCoMo server file does not exist: {path}")
        digest = _file_sha256(path)
        if digest != expected:
            raise PreflightError(
                f"LoCoMo server file hash mismatch for {path}: "
                f"expected {expected}, found {digest}"
            )
        actual[relative] = digest
    return actual


def _check_shared_llm_gateway(values: Mapping[str, str]) -> dict[str, Any]:
    runtime_dir = Path(
        _required(values, "MEMOS_GATEWAY_RUNTIME_DIR")
    ).expanduser().resolve()
    config_path = runtime_dir / "llm-gateway.json"
    manifest_path = runtime_dir / "gateway-manifest.json"
    _require_private_file(config_path, "llm-gateway.json")
    _require_private_file(manifest_path, "gateway-manifest.json")
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PreflightError("cannot parse shared LLM Gateway runtime") from exc
    if not isinstance(config, Mapping) or not isinstance(manifest, Mapping):
        raise PreflightError("shared LLM Gateway runtime must contain JSON objects")
    if config.get("schema_version") != 3:
        raise PreflightError("shared LLM Gateway config must use schema_version 3")
    key_path = Path(_required(values, "LOCOMO_LLM_KEY_FILE")).expanduser()
    keys = [
        line.strip()
        for line in key_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    credentials = config.get("credentials")
    configured_keys = (
        [item.get("api_key") for item in credentials]
        if isinstance(credentials, list)
        and all(isinstance(item, Mapping) for item in credentials)
        else None
    )
    if not isinstance(configured_keys, list) or configured_keys != keys:
        raise PreflightError(
            "shared LLM Gateway keys must match LOCOMO_LLM_KEY_FILE "
            "in the same order"
        )
    providers = manifest.get("providers")
    llm_provider = providers.get("llm") if isinstance(providers, Mapping) else None
    tokens = (
        llm_provider.get("local_tokens")
        if isinstance(llm_provider, Mapping)
        else None
    )
    local_token = _required(values, "MEMOS_LLM_TOKEN")
    if not isinstance(tokens, list) or local_token not in tokens:
        raise PreflightError("shared LLM Gateway manifest is missing MEMOS_LLM_TOKEN")
    port = _port(values, "LOCOMO_LLM_GATEWAY_PORT", 18959)
    expected_gateway_url = f"http://127.0.0.1:{port}"
    if _required(values, "LOCOMO_LLM_GATEWAY_URL").rstrip("/") != expected_gateway_url:
        raise PreflightError(
            f"LOCOMO_LLM_GATEWAY_URL must be {expected_gateway_url}"
        )
    expected_manifest = Path(
        _required(values, "LOCOMO_LLM_GATEWAY_MANIFEST")
    ).expanduser().resolve()
    if expected_manifest != manifest_path:
        raise PreflightError(
            "LOCOMO_LLM_GATEWAY_MANIFEST must point to the shared Gateway manifest"
        )
    expected_policy = {
        "max_upstream_concurrency": _positive_int(
            values, "LOCOMO_LLM_GLOBAL_CONCURRENCY", 40
        ),
        "max_inflight_per_key": _positive_int(
            values, "LOCOMO_LLM_MAX_INFLIGHT_PER_KEY", 10
        ),
        "rpm_limit": _positive_int(values, "LOCOMO_LLM_RPM_LIMIT", 60),
        "cache_mode": _required(values, "LOCOMO_CACHE_MODE"),
    }
    credentials = config.get("credentials")
    credential_limits = (
        {
            item.get("max_inflight")
            for item in credentials
            if isinstance(item, Mapping)
        }
        if isinstance(credentials, list)
        else set()
    )
    actual_policy = {
        "max_upstream_concurrency": config.get("max_upstream_concurrency"),
        "max_inflight_per_key": (
            next(iter(credential_limits))
            if len(credential_limits) == 1
            else None
        ),
        "rpm_limit": config.get("rpm_limit"),
        "cache_mode": config.get("cache_mode"),
    }
    if actual_policy != expected_policy:
        raise PreflightError(
            f"shared LLM Gateway policy must be {expected_policy!r}; "
            f"found {actual_policy!r}"
        )
    expected_cache_path = "/cache/" + Path(
        _required(values, "LOCOMO_CACHE_PATH")
    ).name
    if config.get("cache_path") != expected_cache_path:
        raise PreflightError(
            f"shared LLM Gateway cache_path must be {expected_cache_path}"
        )
    upstream = _required(values, "MEMOS_LLM_UPSTREAM_URL")
    locomo_upstream = _required(values, "LOCOMO_LLM_UPSTREAM_URL")
    if upstream.rstrip("/") != locomo_upstream.rstrip("/"):
        raise PreflightError(
            "MemOS and LoCoMo LLM upstream URLs must be identical"
        )
    return {
        "config_path": str(config_path),
        "manifest_path": str(manifest_path),
        "gateway_url": expected_gateway_url,
        "upstream_url": upstream,
        "key_count": len(configured_keys),
    }


def _check_fixed_source(values: Mapping[str, str]) -> str:
    source = Path(_required(values, "MEMOS_SOURCE_DIR")).expanduser().resolve()
    if not source.is_dir():
        raise PreflightError(f"MemOS source directory does not exist: {source}")
    commit = _run(
        ["git", "-C", str(source), "rev-parse", "HEAD"],
        capture=True,
    ).stdout.strip()
    if commit != FIXED_COMMIT:
        raise PreflightError(
            f"MemOS source commit is {commit}, expected {FIXED_COMMIT}"
        )
    dirty = _run(
        ["git", "-C", str(source), "status", "--porcelain"],
        capture=True,
    ).stdout.strip()
    if dirty:
        raise PreflightError("MemOS source tree must be clean before deployment")
    return commit


def _check_models(values: Mapping[str, str]) -> None:
    expected = {
        "MEMOS_LLM_MODEL": LLM_MODEL,
        "LOCOMO_LLM_MODEL": LLM_MODEL,
        "MEMOS_EMBED_MODEL": EMBED_MODEL,
        "LOCOMO_EMBED_MODEL": EMBED_MODEL,
    }
    for name, model in expected.items():
        actual = _required(values, name)
        if actual != model:
            raise PreflightError(f"{name} must be {model!r} (found {actual!r})")


def _check_compose_models(
    *,
    compose_file: Path,
    env_file: Path,
    expected_build_context: Path,
) -> dict[str, str]:
    rendered = _run(
        compose_command(
            compose_file=compose_file,
            env_file=env_file,
            arguments=["config", "--format", "json"],
        ),
        cwd=compose_file.parent,
        capture=True,
    )
    try:
        payload = json.loads(rendered.stdout)
    except json.JSONDecodeError as exc:
        raise PreflightError("cannot parse rendered Docker Compose config") from exc
    services = payload.get("services") if isinstance(payload, Mapping) else None
    memos = services.get("memos") if isinstance(services, Mapping) else None
    raw_environment = memos.get("environment") if isinstance(memos, Mapping) else None
    build = memos.get("build") if isinstance(memos, Mapping) else None
    if not isinstance(build, Mapping):
        raise PreflightError("rendered Docker Compose config has no MemOS build")
    build_context = Path(str(build.get("context", ""))).resolve()
    if build_context != expected_build_context.resolve():
        raise PreflightError(
            f"MemOS build context must be {expected_build_context.resolve()}; "
            f"found {build_context}"
        )
    if build.get("dockerfile") != "Dockerfile":
        raise PreflightError("MemOS build must use the release Dockerfile")
    for relative in (
        "Dockerfile",
        "patches/force_glm52_no_thinking.py",
        "patches/disable_bge_m3_dimensions.py",
        "patches/preserve_retrieval_scores.py",
    ):
        if not (compose_file.parent / relative).is_file():
            raise PreflightError(f"MemOS build artifact is missing: {relative}")
    if isinstance(raw_environment, list):
        environment = {}
        for item in raw_environment:
            name, separator, value = str(item).partition("=")
            if separator:
                environment[name] = value
    elif isinstance(raw_environment, Mapping):
        environment = {str(name): str(value) for name, value in raw_environment.items()}
    else:
        raise PreflightError("rendered Docker Compose config has no memos environment")
    expected = {
        **{name: LLM_MODEL for name in _MEMOS_LLM_MODEL_FIELDS},
        "OPENAI_API_BASE": "http://llm-gateway:8000/v1",
        "MEMRADER_API_BASE": "http://llm-gateway:8000/v1",
        "MOS_EMBEDDER_MODEL": EMBED_MODEL,
        "MEMSCHEDULER_REDIS_HOST": SCHEDULER_REDIS_HOST,
        "MOS_EMBEDDER_HEADERS_EXTRA": '{"X-Mem2-Stage":"memory_build.embedding"}',
        "MOS_RERANKER_BACKEND": "noop",
        **_MEMOS_DISABLED_MODEL_SOURCES,
    }
    llm_gateway = services.get("llm-gateway") if isinstance(services, Mapping) else None
    if not isinstance(llm_gateway, Mapping):
        raise PreflightError("rendered Docker Compose config has no llm-gateway service")
    redis = services.get("redis") if isinstance(services, Mapping) else None
    networks = redis.get("networks") if isinstance(redis, Mapping) else None
    memos_network = (
        networks.get("memos") if isinstance(networks, Mapping) else None
    )
    aliases = (
        memos_network.get("aliases")
        if isinstance(memos_network, Mapping)
        else None
    )
    if not isinstance(aliases, list) or SCHEDULER_REDIS_HOST not in aliases:
        raise PreflightError(
            "MemOS Redis must expose the dedicated network alias "
            f"{SCHEDULER_REDIS_HOST!r}"
        )
    actual = {name: environment.get(name, "") for name in expected}
    if actual != expected:
        raise PreflightError(
            f"rendered MemOS model settings must be {expected!r}; found {actual!r}"
        )
    return actual


def _check_server(values: Mapping[str, str]) -> dict[str, Any]:
    server_root = Path(_required(values, "LOCOMO_SERVER_ROOT")).expanduser().resolve()
    script = server_root / SERVER_SCRIPT
    if not script.is_file():
        raise PreflightError(f"LoCoMo Gateway script does not exist: {script}")
    base_script = server_root / BASE_SCRIPT
    if not base_script.is_file():
        raise PreflightError(f"LoCoMo base script does not exist: {base_script}")
    config = server_root / GATEWAY_CONFIG
    if not config.is_file():
        raise PreflightError(f"LoCoMo Gateway config does not exist: {config}")
    file_hashes = _check_server_files(server_root)
    for name, expected in (
        ("LOCOMO_SERVER_SCRIPT", script),
        ("LOCOMO_GATEWAY_CONFIG", config),
    ):
        configured = values.get(name, "").strip()
        if configured and Path(configured).expanduser().resolve() != expected.resolve():
            raise PreflightError(f"{name} must point to {expected}")
    python = Path(_required(values, "LOCOMO_PYTHON")).expanduser().resolve()
    if not python.is_file() or not os.access(python, os.X_OK):
        raise PreflightError(f"LoCoMo Python is not executable: {python}")
    python_launcher = Path(_required(values, "LOCOMO_PYTHON")).expanduser().absolute()
    data_raw = values.get("INPUT_DATA_FILE", "").strip()
    data = Path(data_raw).expanduser() if data_raw else script.parent / "locomo10.json"
    if not data.is_absolute():
        data = script.parent / data
    data = data.resolve()
    if not data.is_file():
        raise PreflightError(f"LoCoMo dataset does not exist: {data}")
    return {
        "server_root": str(server_root),
        "server_script": str(script),
        "base_script": str(base_script),
        "gateway_config": str(config),
        "data_file": str(data),
        "python": str(python_launcher),
        "file_hashes": file_hashes,
    }


def _check_cache(values: Mapping[str, str]) -> str:
    path = Path(_required(values, "LOCOMO_CACHE_PATH")).expanduser().resolve()
    parent = _nearest_existing(path.parent)
    if not os.access(parent, os.W_OK):
        raise PreflightError(f"LoCoMo cache parent is not writable: {parent}")
    return str(path)


def _network_aliases(network: str) -> set[str]:
    inspected = _run(
        ["docker", "network", "inspect", network, "--format", "{{json .Containers}}"],
        capture=True,
    )
    try:
        containers = json.loads(inspected.stdout)
    except json.JSONDecodeError as exc:
        raise PreflightError(f"cannot parse Docker network {network}") from exc
    if not isinstance(containers, Mapping):
        raise PreflightError(f"Docker network {network} has no containers")
    container_ids = [str(value) for value in containers]
    if not container_ids:
        raise PreflightError(f"Docker network {network} has no attached containers")
    detailed = _run(
        [
            "docker",
            "inspect",
            *container_ids,
            "--format",
            "{{.Name}}\t{{json .NetworkSettings.Networks}}",
        ],
        capture=True,
    )
    aliases: set[str] = set()
    for line in detailed.stdout.splitlines():
        _, separator, payload = line.partition("\t")
        if not separator:
            continue
        try:
            network_data = json.loads(payload)
        except json.JSONDecodeError:
            continue
        selected = network_data.get(network)
        if isinstance(selected, Mapping):
            raw_aliases = selected.get("Aliases")
            if isinstance(raw_aliases, list):
                aliases.update(str(alias) for alias in raw_aliases)
    return aliases


def _check_gateway_aliases(network: str) -> None:
    aliases = _network_aliases(network)
    missing = sorted({"embedding-proxy"} - aliases)
    if missing:
        raise PreflightError(
            f"Gateway network {network} is missing aliases: {', '.join(missing)}"
        )


def _check_port(host: str, port: int) -> None:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((host, port))
        except OSError as exc:
            raise PreflightError(
                f"MemOS API port is already in use: {host}:{port}"
            ) from exc


def _check_resources(
    values: Mapping[str, str],
    meminfo: Path,
    *,
    minimum_available_bytes: int = MIN_AVAILABLE_BYTES,
) -> dict[str, object]:
    available = _available_memory_bytes(meminfo)
    if available < minimum_available_bytes:
        raise PreflightError(
            f"available memory {available / 1024**3:.1f} GiB is below "
            f"{minimum_available_bytes / 1024**3:.1f} GiB"
        )
    results = Path(_required(values, "MEMOS_RESULTS_DIR")).expanduser().resolve()
    disk = shutil.disk_usage(_nearest_existing(results.parent))
    if disk.free < MIN_DISK_BYTES:
        raise PreflightError(
            f"free disk {disk.free / 1024**3:.1f} GiB is below "
            f"{MIN_DISK_BYTES / 1024**3:.1f} GiB"
        )
    cpus = os.cpu_count() or 0
    if cpus < MIN_CPUS:
        raise PreflightError(f"host exposes {cpus} CPUs, expected at least {MIN_CPUS}")
    return {
        "available_memory_bytes": available,
        "free_disk_bytes": disk.free,
        "cpus": cpus,
        "minimum_available_memory_bytes": minimum_available_bytes,
        "minimum_free_disk_bytes": MIN_DISK_BYTES,
    }


def validate_runtime(
    values: Mapping[str, str],
    *,
    compose_file: Path,
    env_file: Path,
    check_port: bool,
    minimum_available_bytes: int = MIN_AVAILABLE_BYTES,
    meminfo: Path = Path("/proc/meminfo"),
) -> dict[str, Any]:
    _require_private_file(env_file, "runtime env")
    _check_models(values)
    server = _check_server(values)
    cache_path = _check_cache(values)
    shared_llm_gateway = _check_shared_llm_gateway(values)
    llm_key_count = _check_key_pool(
        Path(_required(values, "LOCOMO_LLM_KEY_FILE")).expanduser(),
        "LOCOMO_LLM_KEY_FILE",
        minimum_keys=MINIMUM_LLM_KEYS,
    )
    embed_key_count = _check_key_pool(
        Path(_required(values, "LOCOMO_EMBED_KEY_FILE")).expanduser(),
        "LOCOMO_EMBED_KEY_FILE",
        minimum_keys=1,
    )
    for name in ("LOCOMO_LLM_UPSTREAM_URL", "LOCOMO_EMBED_UPSTREAM_URL"):
        upstream = _required(values, name)
        if not upstream.startswith(("http://", "https://")):
            raise PreflightError(f"{name} must be an HTTP(S) URL")
    memos_upstream = _required(values, "MEMOS_LLM_UPSTREAM_URL")
    if not memos_upstream.startswith(("http://", "https://")):
        raise PreflightError("MEMOS_LLM_UPSTREAM_URL must be an HTTP(S) URL")
    scheduler_workers = _positive_int(values, "MEMOS_SCHEDULER_WORKERS", 10)
    if scheduler_workers > MAX_CONCURRENCY:
        raise PreflightError(
            f"MEMOS_SCHEDULER_WORKERS cannot exceed {MAX_CONCURRENCY}"
        )
    bind = values.get("MEMOS_API_BIND", "127.0.0.1").strip() or "127.0.0.1"
    if bind not in {"127.0.0.1", "localhost", "::1"}:
        raise PreflightError("MEMOS_API_BIND must be loopback")
    api_port = _port(values, "MEMOS_API_PORT", 8000)
    commit = _check_fixed_source(values)
    network = values.get("MEMOS_GATEWAY_NETWORK", DEFAULT_NETWORK).strip()
    _check_gateway_aliases(network)
    compose_models = _check_compose_models(
        compose_file=compose_file,
        env_file=env_file,
        expected_build_context=Path(
            _required(values, "MEMOS_BUILD_CONTEXT")
        ).expanduser(),
    )
    if check_port:
        _check_port(bind, api_port)
    resources = _check_resources(
        values,
        meminfo,
        minimum_available_bytes=minimum_available_bytes,
    )
    return {
        "status": "passed",
        "memos_commit": commit,
        "memos_models": {
            "llm": LLM_MODEL,
            "locomo_llm": LLM_MODEL,
            "embedding": EMBED_MODEL,
        },
        "shared_llm_gateway": shared_llm_gateway,
        "key_pool_sizes": {
            "llm": llm_key_count,
            "embedding": embed_key_count,
        },
        "compose_models": compose_models,
        "server": server,
        "cache_path": cache_path,
        "gateway_network": network,
        "api_bind": bind,
        "api_port": api_port,
        "scheduler_workers": scheduler_workers,
        "scheduler_redis_host": SCHEDULER_REDIS_HOST,
        **resources,
    }


def server_environment(
    values: Mapping[str, str],
    *,
    repo_root: Path,
    output_dir: Path,
    run_tag: str,
    mode: str,
    concurrency: int,
) -> dict[str, str]:
    if mode not in {"smoke", "full"}:
        raise ValueError("mode must be smoke or full")
    if not _WORKLOAD_TAG.fullmatch(run_tag):
        raise ValueError("run_tag contains unsupported characters")
    if not 1 <= concurrency <= MAX_CONCURRENCY:
        raise ValueError(f"concurrency must be between 1 and {MAX_CONCURRENCY}")
    environment = dict(os.environ)
    environment.update(values)
    existing_pythonpath = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(repo_root), existing_pythonpath) if part
    )
    environment.update(
        {
            "MEMOS_URL": (
                f"http://127.0.0.1:{_port(values, 'MEMOS_API_PORT', 8000)}"
            ),
            "OUTPUT_DIR": str(output_dir),
            "RUN_TAG": run_tag,
            "SCOPE_TAG": run_tag,
            "CONCURRENCY": str(concurrency),
            "RECALL_TOP_K": "200",
            "CUTOFFS": "10,20,50,100,200",
            "MAX_TURNS": "0",
            "MAX_SESSIONS": "0",
            "MAX_QA": "0",
            "START_CONV": "0",
            "RESUME": "0",
            "RAW_FALLBACK": "0",
            "RAW_ALWAYS": "0",
            "DATE_PREFIX": "0",
            "SKIP_WRITE": "0",
            "MEMOS_FULL_HISTORY_REQUIRED": "1",
            "EXTRACT_REASONING_EFFORT": "",
            "EXTRACT_THINKING_ENABLED": "false",
            "ANSWER_JUDGE_REASONING_EFFORT": "",
            "ANSWER_JUDGE_THINKING_ENABLED": "false",
            "PYTHONUTF8": "1",
        }
    )
    environment.pop("CONV_IDS", None)
    if mode == "smoke":
        environment.update(
            {
                "CONV_IDS": "0",
                "CONCURRENCY": "1",
                "MAX_TURNS": "5",
                "MAX_SESSIONS": "1",
                "MAX_QA": "1",
                "CUTOFFS": "10",
                "MEMOS_FULL_HISTORY_REQUIRED": "0",
            }
        )
    return environment


def _health(url: str, *, timeout_seconds: float = 5.0) -> dict[str, Any]:
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            body = response.read(4096).decode("utf-8", errors="replace")
            status = response.status
    except (OSError, urllib.error.URLError) as exc:
        raise PreflightError(f"MemOS health check failed: {url}: {exc}") from exc
    if status < 200 or status >= 300:
        raise PreflightError(f"MemOS health check returned HTTP {status}")
    return {"status": status, "body": body[:1000]}


def _render(args: argparse.Namespace) -> int:
    renderer = Path(__file__).with_name("render_runtime_env.py")
    command = [
        sys.executable,
        str(renderer),
        "--manifest",
        args.manifest,
        "--llm-gateway-config",
        args.llm_gateway_config,
        "--embedding-gateway-config",
        args.embedding_gateway_config,
        "--output",
        args.output,
        "--source-dir",
        args.source_dir,
        "--results-dir",
        args.results_dir,
        "--server-root",
        args.server_root,
        "--python",
        args.python,
        "--llm-model",
        args.llm_model,
        "--embed-model",
        args.embed_model,
    ]
    _run(command)
    print(json.dumps({"status": "rendered", "output": args.output}, sort_keys=True))
    return 0


def _preflight(args: argparse.Namespace, *, check_port: bool) -> dict[str, Any]:
    values = _read_env(args.env_file)
    return validate_runtime(
        values,
        compose_file=args.compose_file,
        env_file=args.env_file,
        check_port=check_port,
    )


def _prepare_build_context(
    values: Mapping[str, str],
    release_infra: Path,
) -> Path:
    source = Path(_required(values, "MEMOS_SOURCE_DIR")).expanduser().resolve()
    target = Path(_required(values, "MEMOS_BUILD_CONTEXT")).expanduser().resolve()
    if target == source or source in target.parents:
        raise PreflightError("MEMOS_BUILD_CONTEXT must be outside MEMOS_SOURCE_DIR")
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, mode=0o700)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache")
    for name in ("docker", "src"):
        shutil.copytree(source / name, target / name, ignore=ignore)
    shutil.copy2(release_infra / "Dockerfile", target / "Dockerfile")
    shutil.copytree(
        release_infra / "patches",
        target / "patches",
        ignore=ignore,
    )
    return target


def _build_stack(args: argparse.Namespace) -> None:
    values = _read_env(args.env_file)
    _prepare_build_context(values, args.compose_file.parent)
    _run(
        compose_command(
            compose_file=args.compose_file,
            env_file=args.env_file,
            arguments=["build", "memos"],
        ),
        cwd=args.compose_file.parent,
    )


def _start_stack(args: argparse.Namespace) -> None:
    _run(
        compose_command(
            compose_file=args.compose_file,
            env_file=args.env_file,
            arguments=["up", "-d", "--wait", "--wait-timeout", "600"],
        ),
        cwd=args.compose_file.parent,
    )


def _status(args: argparse.Namespace) -> dict[str, Any]:
    values = _read_env(args.env_file)
    port = _port(values, "MEMOS_API_PORT", 8000)
    health = _health(f"http://127.0.0.1:{port}/health")
    compose = _run(
        compose_command(
            compose_file=args.compose_file,
            env_file=args.env_file,
            arguments=["ps", "--format", "json"],
        ),
        cwd=args.compose_file.parent,
        capture=True,
    )
    return {"health": health, "containers": compose.stdout.strip()}


def _simulate(args: argparse.Namespace) -> int:
    values = _read_env(args.env_file)
    _check_models(values)
    server = _check_server(values)
    python = Path(server["python"])
    script = Path(__file__).with_name("memos_simulation.py")
    if not script.is_file():
        raise PreflightError(f"MemOS simulation script does not exist: {script}")
    tag = args.run_tag.strip() or (
        f"offline-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    )
    if not _WORKLOAD_TAG.fullmatch(tag):
        raise PreflightError("--run-tag contains unsupported characters")
    results_root = Path(_required(values, "MEMOS_RESULTS_DIR")).expanduser()
    output = (
        args.output_dir.expanduser()
        if args.output_dir is not None
        else results_root / "simulations" / tag
    ).resolve()
    if output.exists():
        raise PreflightError(f"simulation output already exists: {output}")
    environment = dict(os.environ)
    environment.update(values)
    existing_pythonpath = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(args.repo_root.resolve()), existing_pythonpath) if part
    )
    environment.update(
        {
            "LOCOMO_SERVER_ROOT": server["server_root"],
            "LOCOMO_SERVER_SCRIPT": server["server_script"],
            "LOCOMO_GATEWAY_CONFIG": server["gateway_config"],
            "PYTHONUTF8": "1",
        }
    )
    completed = subprocess.run(
        [
            str(python),
            str(script),
            "--output-dir",
            str(output),
            "--server-root",
            server["server_root"],
            "--run-tag",
            tag,
        ],
        cwd=args.repo_root.resolve(),
        env=environment,
        check=False,
    )
    return int(completed.returncode)


def _workload(
    args: argparse.Namespace,
    *,
    mode: str,
) -> int:
    values = _read_env(args.env_file)
    validation = validate_runtime(
        values,
        compose_file=args.compose_file,
        env_file=args.env_file,
        check_port=False,
        minimum_available_bytes=MIN_RUNNING_AVAILABLE_BYTES,
    )
    port = int(validation["api_port"])
    _health(f"http://127.0.0.1:{port}/health")
    tag = args.run_tag.strip() or (
        f"memos-{mode}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    )
    results_root = Path(_required(values, "MEMOS_RESULTS_DIR")).expanduser()
    output_dir = (results_root / mode / tag).resolve()
    if output_dir.exists():
        raise PreflightError(f"{mode} output already exists: {output_dir}")
    concurrency = 1 if mode == "smoke" else args.concurrency
    environment = server_environment(
        values,
        repo_root=args.repo_root.resolve(),
        output_dir=output_dir,
        run_tag=tag,
        mode=mode,
        concurrency=concurrency,
    )
    python = Path(_required(values, "LOCOMO_PYTHON")).expanduser()
    wrapper = args.repo_root.resolve() / "template/evaluation/scripts/memos_locomo_server.py"
    if not wrapper.is_file():
        raise PreflightError(f"MemOS LoCoMo wrapper does not exist: {wrapper}")
    completed = subprocess.run(
        [str(python), str(wrapper)],
        cwd=args.repo_root.resolve(),
        env=environment,
        check=False,
    )
    return int(completed.returncode)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path(__file__).with_name("runtime.env"),
    )
    parser.add_argument(
        "--compose-file",
        type=Path,
        default=Path(__file__).with_name("compose.yml"),
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[2],
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    render = subparsers.add_parser("render")
    render.add_argument("--manifest", required=True)
    render.add_argument(
        "--llm-gateway-config",
        default=f"{REFERENCE_GATEWAY_RUNTIME}/llm-gateway.json",
    )
    render.add_argument(
        "--embedding-gateway-config",
        default=f"{REFERENCE_GATEWAY_RUNTIME}/embedding-gateway.json",
    )
    render.add_argument("--output", required=True)
    render.add_argument(
        "--source-dir",
        default="/home/agent-memory/benchmark/locomo/MemOS",
    )
    render.add_argument(
        "--results-dir",
        default="/home/agent-memory/benchmark/locomo/memos-runs/d326a641",
    )
    render.add_argument(
        "--server-root",
        default="/home/agent-memory/benchmark/locomo/agent-memory",
    )
    render.add_argument(
        "--python",
        default="/home/agent-memory/benchmark/locomo/agent-memory/.venv/bin/python",
    )
    render.add_argument("--llm-model", default=LLM_MODEL)
    render.add_argument("--embed-model", default=EMBED_MODEL)

    subparsers.add_parser("preflight")
    up = subparsers.add_parser("up")
    up.add_argument("--confirm", action="store_true")
    for name in ("build", "start", "stop"):
        action = subparsers.add_parser(name)
        action.add_argument("--confirm", action="store_true")
    subparsers.add_parser("status")
    simulate = subparsers.add_parser("simulate")
    simulate.add_argument("--run-tag", default="")
    simulate.add_argument("--output-dir", type=Path, default=None)
    smoke = subparsers.add_parser("smoke")
    smoke.add_argument("--run-tag", default="")
    smoke.add_argument("--confirm", action="store_true")
    run = subparsers.add_parser("run")
    run.add_argument("--run-tag", default="")
    run.add_argument("--concurrency", type=int, default=20)
    run.add_argument("--confirm", action="store_true")
    for action in subparsers.choices.values():
        action.add_argument("--env-file", type=Path, default=argparse.SUPPRESS)
        action.add_argument("--compose-file", type=Path, default=argparse.SUPPRESS)
        action.add_argument("--repo-root", type=Path, default=argparse.SUPPRESS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "render":
        return _render(args)
    if args.command == "preflight":
        print(json.dumps(_preflight(args, check_port=True), indent=2, sort_keys=True))
        return 0
    if args.command == "simulate":
        return _simulate(args)
    if args.command == "status":
        print(json.dumps(_status(args), indent=2, sort_keys=True))
        return 0
    if args.command == "smoke":
        if not args.confirm:
            raise PreflightError("smoke requires --confirm")
        return _workload(args, mode="smoke")
    if args.command == "run":
        if not args.confirm:
            raise PreflightError("run requires --confirm")
        if not 1 <= args.concurrency <= MAX_CONCURRENCY:
            raise PreflightError(
                f"--concurrency must be between 1 and {MAX_CONCURRENCY}"
            )
        return _workload(args, mode="full")
    if args.command in {"build", "start", "stop"} and not args.confirm:
        raise PreflightError(f"{args.command} requires --confirm")
    if args.command == "up":
        if not args.confirm:
            raise PreflightError("up requires --confirm")
        _preflight(args, check_port=True)
        _build_stack(args)
        _start_stack(args)
        print(json.dumps(_status(args), indent=2, sort_keys=True))
        return 0
    if args.command == "build":
        _preflight(args, check_port=True)
        _build_stack(args)
        return 0
    if args.command == "start":
        _preflight(args, check_port=True)
        _start_stack(args)
        return 0
    if args.command == "stop":
        _run(
            compose_command(
                compose_file=args.compose_file,
                env_file=args.env_file,
                arguments=["down"],
            ),
            cwd=args.compose_file.parent,
        )
        return 0
    raise AssertionError(f"unhandled command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
