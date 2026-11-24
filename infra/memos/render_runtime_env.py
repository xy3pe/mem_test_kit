#!/usr/bin/env python3
"""Render a private MemOS runtime env from server Gateway artifacts."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import stat
import tempfile

from pathlib import Path
from typing import Mapping


LLM_MODEL = "GLM-5.2"
EMBED_MODEL = "BAAI/bge-m3"
LLM_KEY_COUNT = 4
GATEWAY_RUNTIME_UID = 10001
GATEWAY_RUNTIME_GID = 10001
LONGMEMEVAL_KEY_ROOT = (
    "/home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit/work/secrets"
)
SERVER_EMBED_KEY_FILE = "/home/agent-memory/.config/memory_eval/locomo/embedding.keys"


REQUIRED_FIELDS = (
    "MEMOS_SOURCE_DIR",
    "MEMOS_BUILD_CONTEXT",
    "MEMOS_RESULTS_DIR",
    "MEMOS_RELEASE_ROOT",
    "MEMOS_GATEWAY_RUNTIME_DIR",
    "MEMOS_API_IMAGE",
    "MEMOS_RUNTIME_ENV_FILE",
    "MEMOS_LLM_UPSTREAM_URL",
    "MEMOS_LLM_MODEL",
    "MEMOS_EMBED_MODEL",
    "MEMOS_LLM_TOKEN",
    "MEMOS_EMBED_TOKEN",
    "NEO4J_PASSWORD",
    "LOCOMO_SERVER_ROOT",
    "LOCOMO_SERVER_SCRIPT",
    "LOCOMO_GATEWAY_CONFIG",
    "LOCOMO_PYTHON",
    "LOCOMO_LLM_UPSTREAM_URL",
    "LOCOMO_LLM_GATEWAY_URL",
    "LOCOMO_LLM_GATEWAY_MANIFEST",
    "LOCOMO_EMBED_UPSTREAM_URL",
    "LOCOMO_LLM_KEY_FILE",
    "LOCOMO_EMBED_KEY_FILE",
    "LOCOMO_LLM_MODEL",
    "LOCOMO_EMBED_MODEL",
    "LOCOMO_CACHE_DIR",
    "LOCOMO_LLM_GLOBAL_CONCURRENCY",
    "LOCOMO_LLM_MAX_INFLIGHT_PER_KEY",
    "LOCOMO_LLM_RPM_LIMIT",
    "LOCOMO_LLM_RATE_LIMIT_COOLDOWN_SECONDS",
    "LOCOMO_LLM_QUOTA_RESET_TIME",
    "LOCOMO_LLM_QUOTA_RESET_TIMEZONE",
    "LOCOMO_LLM_QUOTA_FALLBACK_PROBE_INTERVAL_SECONDS",
    "LOCOMO_EMBED_GLOBAL_CONCURRENCY",
    "LOCOMO_EMBED_MAX_INFLIGHT_PER_KEY",
    "LOCOMO_EMBED_RPM_LIMIT",
    "LOCOMO_EMBED_TPM_LIMIT",
    "LOCOMO_EMBED_RATE_LIMIT_SCOPE",
    "LOCOMO_EMBED_RATE_LIMIT_COOLDOWN_SECONDS",
    "LOCOMO_CACHE_MODE",
    "LOCOMO_CACHE_PATH",
    "LOCOMO_CACHE_READER_CONNECTIONS",
    "LOCOMO_CACHE_WRITER_QUEUE_SIZE",
    "LOCOMO_CACHE_ZLIB_LEVEL",
    "LOCOMO_CACHE_BUSY_TIMEOUT_MS",
    "LOCOMO_CACHE_WRITE_WAIT_SECONDS",
)

OPTIONAL_FIELDS = (
    "COMPOSE_PROJECT_NAME",
    "MEMOS_API_BIND",
    "MEMOS_API_PORT",
    "MEMOS_GATEWAY_NETWORK",
    "MEMOS_SCHEDULER_WORKERS",
    "LOCOMO_LLM_GATEWAY_PORT",
    "LOCOMO_EMBED_GATEWAY_PORT",
)

_LLM_POLICY_FIELDS = {
    "max_upstream_concurrency": "LOCOMO_LLM_GLOBAL_CONCURRENCY",
    "max_inflight_per_key": "LOCOMO_LLM_MAX_INFLIGHT_PER_KEY",
    "rpm_limit": "LOCOMO_LLM_RPM_LIMIT",
    "rate_limit_cooldown_seconds": "LOCOMO_LLM_RATE_LIMIT_COOLDOWN_SECONDS",
    "quota_reset_time": "LOCOMO_LLM_QUOTA_RESET_TIME",
    "quota_reset_timezone": "LOCOMO_LLM_QUOTA_RESET_TIMEZONE",
    "quota_fallback_probe_interval_seconds": (
        "LOCOMO_LLM_QUOTA_FALLBACK_PROBE_INTERVAL_SECONDS"
    ),
    "cache_mode": "LOCOMO_CACHE_MODE",
    "cache_reader_connections": "LOCOMO_CACHE_READER_CONNECTIONS",
    "cache_writer_queue_size": "LOCOMO_CACHE_WRITER_QUEUE_SIZE",
    "cache_zlib_level": "LOCOMO_CACHE_ZLIB_LEVEL",
    "cache_busy_timeout_ms": "LOCOMO_CACHE_BUSY_TIMEOUT_MS",
    "cache_write_wait_seconds": "LOCOMO_CACHE_WRITE_WAIT_SECONDS",
}

_EMBEDDING_POLICY_FIELDS = {
    "max_upstream_concurrency": "LOCOMO_EMBED_GLOBAL_CONCURRENCY",
    "max_inflight_per_key": "LOCOMO_EMBED_MAX_INFLIGHT_PER_KEY",
    "rpm_limit": "LOCOMO_EMBED_RPM_LIMIT",
    "tpm_limit": "LOCOMO_EMBED_TPM_LIMIT",
    "rate_limit_scope": "LOCOMO_EMBED_RATE_LIMIT_SCOPE",
    "rate_limit_cooldown_seconds": (
        "LOCOMO_EMBED_RATE_LIMIT_COOLDOWN_SECONDS"
    ),
}


def _provider_token(manifest: Mapping[str, object], provider: str) -> str:
    providers = manifest.get("providers")
    if not isinstance(providers, Mapping):
        raise ValueError("Gateway manifest providers must be a mapping")
    selected = providers.get(provider)
    if not isinstance(selected, Mapping):
        raise ValueError(f"Gateway manifest is missing provider {provider!r}")
    tokens = selected.get("local_tokens")
    if not isinstance(tokens, list) or not tokens:
        raise ValueError(f"Gateway provider {provider!r} has no local token")
    token = tokens[0]
    if not isinstance(token, str) or not token.strip():
        raise ValueError(f"Gateway provider {provider!r} has an invalid local token")
    return token.strip()


_LLM_INT_FIELDS = {
    "max_upstream_concurrency",
    "max_inflight_per_key",
    "rpm_limit",
    "cache_reader_connections",
    "cache_writer_queue_size",
    "cache_zlib_level",
    "cache_busy_timeout_ms",
}
_LLM_FLOAT_FIELDS = {
    "rate_limit_cooldown_seconds",
    "quota_fallback_probe_interval_seconds",
    "cache_write_wait_seconds",
}


def _gateway_policy(
    path: Path,
    fields: Mapping[str, str],
    schema_version: int,
) -> dict[str, str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read Gateway policy: {path}") from exc
    if (
        not isinstance(payload, Mapping)
        or payload.get("schema_version") != schema_version
    ):
        raise ValueError(f"unsupported Gateway policy schema: {path}")
    result: dict[str, str] = {}
    for source, destination in fields.items():
        value = payload.get(source)
        if value is None and source == "max_inflight_per_key":
            credentials = payload.get("credentials")
            limits = (
                {
                    item.get("max_inflight")
                    for item in credentials
                    if isinstance(item, Mapping)
                }
                if isinstance(credentials, list)
                else set()
            )
            if len(limits) == 1:
                value = next(iter(limits))
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError(f"Gateway policy {path} is missing {source!r}")
        text = str(value).strip()
        if not text:
            raise ValueError(f"Gateway policy {path} has empty {source!r}")
        result[destination] = text
    return result


def _read_llm_keys(path: Path) -> list[str]:
    try:
        mode = path.stat().st_mode
    except OSError as exc:
        raise ValueError(f"cannot read LLM key file: {path}") from exc
    if not stat.S_ISREG(mode):
        raise ValueError(f"LLM key file must be a regular file: {path}")
    if stat.S_IMODE(mode) != 0o600:
        raise ValueError(f"LLM key file must have mode 0600: {path}")
    keys = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if len(keys) != LLM_KEY_COUNT:
        raise ValueError(
            f"LLM key file must contain exactly {LLM_KEY_COUNT} keys: {path}"
        )
    if len(keys) != len(set(keys)):
        raise ValueError(f"LLM key file contains duplicate keys: {path}")
    return keys


def _llm_gateway_config(
    policy: Mapping[str, str],
    *,
    keys: list[str],
    cache_path: str,
    upstream_url: str,
    model: str,
    canonical_model_id: str,
    request_timeout_seconds: float,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": 3,
        "revision": 1,
        "model_routes": {model: canonical_model_id},
        "upstreams": [
            {
                "id": "primary",
                "url": upstream_url.rstrip("/") + "/chat/completions",
                "model": model,
                "canonical_model_id": canonical_model_id,
                "request_timeout_seconds": request_timeout_seconds,
            }
        ],
        "credentials": [
            {
                "id": "key-" + hashlib.sha256(secret.encode()).hexdigest()[:16],
                "api_key": secret,
                "upstream_id": "primary",
                "max_inflight": int(
                    policy[_LLM_POLICY_FIELDS["max_inflight_per_key"]]
                ),
            }
            for secret in keys
        ],
        "request_timeout_seconds": request_timeout_seconds,
        "cache_path": cache_path,
    }
    for name in _LLM_INT_FIELDS | _LLM_FLOAT_FIELDS:
        value = policy.get(_LLM_POLICY_FIELDS[name])
        if value is None:
            raise ValueError(f"LLM policy is missing {name}")
        if name == "max_inflight_per_key":
            continue
        if name in _LLM_INT_FIELDS:
            payload[name] = int(value)
        else:
            payload[name] = float(value)
    for name in (
        "quota_reset_time",
        "quota_reset_timezone",
        "cache_mode",
    ):
        value = policy.get(_LLM_POLICY_FIELDS[name])
        if not value:
            raise ValueError(f"LLM policy is missing {name}")
        payload[name] = value
    return payload


def write_gateway_runtime(
    directory: Path,
    *,
    policy: Mapping[str, str],
    keys: list[str],
    local_token: str,
    cache_path: str,
    upstream_url: str,
    model: str,
    canonical_model_id: str,
    request_timeout_seconds: float,
) -> dict[str, Path]:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    config = directory / "llm-gateway.json"
    manifest = directory / "gateway-manifest.json"
    probe = directory / "llm-quota-probe.json"
    config_payload = _llm_gateway_config(
        policy,
        keys=keys,
        cache_path=cache_path,
        upstream_url=upstream_url,
        model=model,
        canonical_model_id=canonical_model_id,
        request_timeout_seconds=request_timeout_seconds,
    )
    local_tokens = list(dict.fromkeys([local_token, "mem2-extract", "mem2-qa"]))
    manifest_payload = {
        "schema_version": 1,
        "providers": {
            "llm": {
                "config_file": "/app/gateway-runtime/llm-gateway.json",
                "url": "http://127.0.0.1:8000",
                "pid_file": "/app/gateway-runtime/llm_gateway.pid",
                "log_file": "/app/gateway-runtime/llm_gateway.log",
                "local_tokens": local_tokens,
            },
            "embedding": {
                "config_file": "/app/gateway-runtime/embedding-gateway.json",
                "url": "http://127.0.0.1:8000",
                "pid_file": "/app/gateway-runtime/embedding_gateway.pid",
                "log_file": "/app/gateway-runtime/embedding_gateway.log",
                "local_tokens": ["mem2-local"],
            },
        },
    }
    probe_payload = {
        "model": LLM_MODEL,
        "messages": [{"role": "user", "content": "Reply with OK."}],
        "max_tokens": 1,
        "temperature": 0,
    }
    write_private(config, json.dumps(config_payload, indent=2, sort_keys=True) + "\n")
    write_private(manifest, json.dumps(manifest_payload, indent=2, sort_keys=True) + "\n")
    write_private(probe, json.dumps(probe_payload, indent=2, sort_keys=True) + "\n")
    _hand_runtime_files_to_gateway_user(directory, (config, manifest, probe))
    return {"config": config, "manifest": manifest, "probe": probe}


def _hand_runtime_files_to_gateway_user(
    directory: Path,
    files: tuple[Path, ...],
) -> None:
    """Keep secrets private while allowing the non-root Gateway image to read them."""
    if os.geteuid() != 0:
        return
    os.chown(directory, GATEWAY_RUNTIME_UID, GATEWAY_RUNTIME_GID)
    directory.chmod(0o700)
    for path in files:
        os.chown(path, GATEWAY_RUNTIME_UID, GATEWAY_RUNTIME_GID)
        path.chmod(0o600)


def render(values: Mapping[str, str]) -> str:
    missing = [name for name in REQUIRED_FIELDS if not values.get(name, "").strip()]
    if missing:
        raise ValueError("missing runtime values: " + ", ".join(missing))
    lines = ["# Generated private MemOS runtime configuration. Do not commit."]
    for name in REQUIRED_FIELDS:
        lines.append(f"{name}={values[name].strip()}")
    for name in OPTIONAL_FIELDS:
        value = values.get(name, "").strip()
        if value:
            lines.append(f"{name}={value}")
    return "\n".join(lines) + "\n"


def write_private(path: Path, content: str) -> None:
    if path.exists():
        raise FileExistsError(f"runtime env already exists: {path}")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        path.chmod(0o600)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--llm-gateway-config", required=True)
    parser.add_argument("--embedding-gateway-config", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument(
        "--source-dir",
        default="/home/agent-memory/benchmark/locomo/MemOS",
    )
    parser.add_argument(
        "--results-dir",
        default="/home/agent-memory/benchmark/locomo/memos-runs/d326a641",
    )
    parser.add_argument(
        "--server-root",
        default="/home/agent-memory/benchmark/locomo/agent-memory",
    )
    parser.add_argument(
        "--python",
        default="/home/agent-memory/benchmark/locomo/agent-memory/.venv/bin/python",
    )
    parser.add_argument("--api-image", default="local/memos-locomo-api:d326a641")
    parser.add_argument("--gateway-network", default="aml-commercial-v1_default")
    parser.add_argument("--gateway-runtime-dir", default="")
    parser.add_argument("--llm-model", default=LLM_MODEL)
    parser.add_argument("--llm-canonical-model-id", default="")
    parser.add_argument("--llm-request-timeout-seconds", type=float, default=1800)
    parser.add_argument("--embed-model", default=EMBED_MODEL)
    parser.add_argument(
        "--llm-upstream-url", default="http://113.46.219.251:8080/v1"
    )
    parser.add_argument(
        "--embedding-upstream-url", default="https://api.siliconflow.cn/v1"
    )
    parser.add_argument(
        "--llm-key-file",
        default=f"{LONGMEMEVAL_KEY_ROOT}/chat_api_keys_current_manual3.txt",
    )
    parser.add_argument(
        "--embedding-key-file",
        default=SERVER_EMBED_KEY_FILE,
    )
    parser.add_argument("--api-port", default="8000")
    parser.add_argument(
        "--cache-path",
        default=(
            "/home/agent-memory/cache/memory_eval/locomo/"
            "llm-response-v1/cache.sqlite3"
        ),
    )
    args = parser.parse_args()

    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    output = Path(args.output).resolve()
    if output.exists():
        raise FileExistsError(f"runtime env already exists: {output}")
    gateway_runtime_dir = (
        Path(args.gateway_runtime_dir).expanduser().resolve()
        if args.gateway_runtime_dir.strip()
        else output.parent / "gateway-runtime"
    )
    llm_policy = _gateway_policy(
        Path(args.llm_gateway_config),
        _LLM_POLICY_FIELDS,
        schema_version=3,
    )
    embedding_policy = _gateway_policy(
        Path(args.embedding_gateway_config),
        _EMBEDDING_POLICY_FIELDS,
        schema_version=1,
    )
    server_root = Path(args.server_root)
    llm_keys = _read_llm_keys(Path(args.llm_key_file).expanduser())
    local_token = _provider_token(manifest, "llm")
    cache_path = Path(args.cache_path).expanduser().resolve()
    cache_dir = cache_path.parent
    cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.geteuid() == 0:
        os.chown(cache_dir, GATEWAY_RUNTIME_UID, GATEWAY_RUNTIME_GID)
        cache_dir.chmod(0o700)
    if not os.access(cache_dir, os.W_OK):
        raise ValueError(f"LoCoMo cache directory is not writable: {cache_dir}")
    gateway_ports = {"llm": "18959", "embedding": "18960"}
    write_gateway_runtime(
        gateway_runtime_dir,
        policy=llm_policy,
        keys=llm_keys,
        local_token=local_token,
        cache_path=f"/cache/{cache_path.name}",
        upstream_url=args.llm_upstream_url,
        model=args.llm_model,
        canonical_model_id=args.llm_canonical_model_id or args.llm_model,
        request_timeout_seconds=args.llm_request_timeout_seconds,
    )
    values = {
        "COMPOSE_PROJECT_NAME": "memos-locomo-d326",
        "MEMOS_RELEASE_ROOT": str(Path(__file__).resolve().parents[2]),
        "MEMOS_GATEWAY_RUNTIME_DIR": str(gateway_runtime_dir),
        "MEMOS_SOURCE_DIR": args.source_dir,
        "MEMOS_BUILD_CONTEXT": str(output.parent / "build-context"),
        "MEMOS_RESULTS_DIR": args.results_dir,
        "MEMOS_API_IMAGE": args.api_image,
        "MEMOS_RUNTIME_ENV_FILE": str(output),
        "MEMOS_LLM_UPSTREAM_URL": args.llm_upstream_url,
        "MEMOS_LLM_TOKEN": local_token,
        "MEMOS_EMBED_TOKEN": _provider_token(manifest, "embedding"),
        "NEO4J_PASSWORD": secrets.token_hex(16),
        "LOCOMO_LLM_MODEL": args.llm_model,
        "LOCOMO_EMBED_MODEL": args.embed_model,
        "LOCOMO_SERVER_ROOT": args.server_root,
        "LOCOMO_SERVER_SCRIPT": str(
            server_root / "locomo/test_locomo_gateway_v1.py"
        ),
        "LOCOMO_GATEWAY_CONFIG": str(
            server_root / "locomo/config.locomo_gateway.yml"
        ),
        "LOCOMO_PYTHON": args.python,
        "LOCOMO_LLM_UPSTREAM_URL": args.llm_upstream_url,
        "LOCOMO_LLM_GATEWAY_URL": "http://127.0.0.1:18959",
        "LOCOMO_LLM_GATEWAY_MANIFEST": str(
            gateway_runtime_dir / "gateway-manifest.json"
        ),
        "LOCOMO_EMBED_UPSTREAM_URL": args.embedding_upstream_url,
        "LOCOMO_LLM_KEY_FILE": args.llm_key_file,
        "LOCOMO_EMBED_KEY_FILE": args.embedding_key_file,
        "MEMOS_API_BIND": "127.0.0.1",
        "MEMOS_API_PORT": args.api_port,
        "MEMOS_GATEWAY_NETWORK": args.gateway_network,
        "MEMOS_LLM_MODEL": args.llm_model,
        "MEMOS_EMBED_MODEL": args.embed_model,
        "MEMOS_SCHEDULER_WORKERS": "10",
        "LOCOMO_LLM_GATEWAY_PORT": gateway_ports["llm"],
        "LOCOMO_EMBED_GATEWAY_PORT": gateway_ports["embedding"],
        "LOCOMO_CACHE_PATH": args.cache_path,
        "LOCOMO_CACHE_DIR": str(cache_dir),
        **llm_policy,
        **embedding_policy,
    }
    write_private(output, render(values))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
