"""Environment, dataset, repository, and service reachability preflight checks."""

from __future__ import annotations

import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from mem_eval_workbench.daily.backend_container import check_ephemeral_docker_ready
from mem_eval_workbench.daily.response_transport import is_loopback_url, should_trust_env
from mem_eval_workbench.daily.suite_config import REPO_ROOT, SuiteConfig, TargetConfig

_EXTENDED_CATALOG_SOURCES = frozenset(
    {
        "groupmembench",
        "halumem",
        "lifebench_zh",
        "perltqa_zh",
        "timlmembench_zh",
    }
)
_CATALOG_REQUIRED_FILES = (
    "daily-v1-manifest.json",
    "daily-v1-queries.csv",
    "daily-v1-query-details.jsonl",
    "daily-v1-histories.csv",
)


def tcp_reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    """Return True when a TCP connection to ``(host, port)`` succeeds within ``timeout``."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def parse_endpoint_host_port(url: str, *, default_port: int) -> tuple[str, int, str]:
    """Parse ``(host, port, addr)`` respecting default HTTP(80)/HTTPS(443) ports."""
    raw = url.strip()
    if not raw:
        raise ValueError("empty endpoint URL")
    has_scheme = "://" in raw
    parsed = urllib.parse.urlparse(raw if has_scheme else f"//{raw}")
    host = parsed.hostname
    if not host:
        raise ValueError(f"missing host in endpoint URL: {raw!r}")
    port = parsed.port
    if port is None:
        if has_scheme and parsed.scheme == "https":
            port = 443
        elif has_scheme and parsed.scheme == "http":
            port = 80
        else:
            port = default_port
    return host, int(port), f"{host}:{port}"


def endpoint_tcp_reachable(url: str, *, default_port: int) -> tuple[bool, str, str]:
    """Check TCP reachability for ``url`` returning ``(ok, addr, detail)``."""
    try:
        host, port, addr = parse_endpoint_host_port(url, default_port=default_port)
    except ValueError as exc:
        return False, url.strip() or "invalid", f"invalid endpoint URL ({exc})"
    return tcp_reachable(host, port), addr, url


def probe_embedding_endpoint(url: str) -> tuple[bool, str, str]:
    """Check embedding service reachability (TCP for loopback; HTTP probe for remote APIs)."""
    try:
        host, port, addr = parse_endpoint_host_port(url, default_port=11434)
    except ValueError as exc:
        return False, url.strip() or "invalid", f"invalid endpoint URL ({exc})"
    if is_loopback_url(url):
        return tcp_reachable(host, port), addr, url

    probe_url = url.rstrip("/") + "/models"
    embed_key = os.getenv("EMBED_API_KEY", "").strip()
    headers = {"Authorization": f"Bearer {embed_key}"} if embed_key else {}
    trust_env = should_trust_env(url)
    try:
        import httpx

        with httpx.Client(timeout=5.0, trust_env=trust_env, follow_redirects=False) as client:
            code = int(client.get(probe_url, headers=headers).status_code)
    except ImportError:
        req = urllib.request.Request(probe_url, headers=headers, method="GET")
        opener = (
            urllib.request.build_opener()
            if trust_env
            else urllib.request.build_opener(urllib.request.ProxyHandler({}))
        )
        try:
            with opener.open(req, timeout=5.0) as resp:
                code = int(resp.status)
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
        except Exception as exc:  # noqa: BLE001
            return False, addr, f"{url} ({type(exc).__name__}: {exc})"
    except Exception as exc:  # noqa: BLE001
        return False, addr, f"{url} ({type(exc).__name__}: {exc})"

    if code in {401, 403}:
        return False, addr, f"{url} (HTTP {code}: check EMBED_API_KEY)"
    if code < 500:
        return True, addr, f"{url} (HTTP {code})"
    return False, addr, f"{url} (HTTP {code})"


def required_dataset_files(sampling_path: Path) -> tuple[list[tuple[str, Path]], str | None]:
    """Return ``(required_relative_paths, parse_error)`` for a sampling YAML."""
    mapping: dict[str, list[Path]] = {
        "longmemeval": [Path("longmemeval_s_cleaned.json")],
        "locomo_refined": [
            Path("locomo/data/public/questions.jsonl"),
            Path("locomo/data/public/conversations.jsonl"),
        ],
        "personamem": [Path("personamem/benchmark/text/benchmark.csv")],
        "beam": [Path("beam/data/100K-00000-of-00001.parquet")],
    }
    if not sampling_path.is_file():
        return [], None
    try:
        doc = yaml.safe_load(sampling_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return [], f"failed to parse sampling YAML: {type(exc).__name__}: {exc}"
    if not isinstance(doc, dict):
        return [], "sampling YAML root must be a mapping"
    sampling_section = doc.get("sampling")
    if not isinstance(sampling_section, dict):
        return [], "sampling YAML missing 'sampling' mapping"
    sources = sampling_section.get("sources")
    if not isinstance(sources, dict) or not sources:
        return [], "sampling YAML missing non-empty 'sampling.sources' mapping"
    needed: list[tuple[str, Path]] = []
    for src in sorted(sources):
        for rel in mapping.get(str(src), ()):
            needed.append((str(src), rel))
    return needed, None


def _count_provider_keys() -> int:
    key_count = 0
    keys_file = os.getenv("MINI8_PROVIDER_KEYS_FILE", "").strip()
    if keys_file and Path(keys_file).is_file():
        key_count += sum(
            1
            for line in Path(keys_file).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        )
    raw_multi = os.getenv("MINI8_PROVIDER_KEYS", "").strip()
    if raw_multi:
        key_count += sum(
            1
            for chunk in raw_multi.replace("\n", ",").split(",")
            if chunk.strip() and not chunk.strip().startswith("#")
        )
    api_key = (os.getenv("API_KEY") or os.getenv("MINI8_PROVIDER_KEY") or "").strip()
    if api_key and key_count == 0:
        key_count = 1
    return key_count


def _check_services_block(
    targets: Sequence[TargetConfig],
    add_check: Any,
) -> None:
    for ep in sorted({target.embedding.endpoint for target in targets}):
        ok, addr, detail = probe_embedding_endpoint(ep)
        add_check(f"service:embedding:{addr}", ok, detail)
    if not any(target.subject_type == "agent_memory" for target in targets):
        return
    backend_mode = os.getenv("MINI8_BACKEND_MODE", "").strip().lower()
    if backend_mode == "ephemeral-docker":
        ok_docker, detail_docker = check_ephemeral_docker_ready()
        add_check("service:ephemeral-docker", ok_docker, detail_docker)
        return
    redis_port_raw = os.getenv("REDIS_PORT", "").strip() or "16483"
    try:
        redis_port = int(redis_port_raw)
        if not 1 <= redis_port <= 65535:
            raise ValueError("port out of range")
        add_check(
            f"service:redis:127.0.0.1:{redis_port}",
            tcp_reachable("127.0.0.1", redis_port),
            f"127.0.0.1:{redis_port}",
        )
    except ValueError:
        add_check("service:redis", False, f"invalid REDIS_PORT={redis_port_raw!r}")
    es_raw = (
        os.getenv("ES_HOSTS", "").strip()
        or os.getenv("ES_URL", "").strip()
        or "http://127.0.0.1:19200"
    )
    es_hosts = [item.strip() for item in es_raw.split(",") if item.strip()]
    if not es_hosts:
        add_check("service:elasticsearch", False, f"invalid ES_HOSTS={es_raw!r}")
    for es_url in es_hosts:
        ok, addr, detail = endpoint_tcp_reachable(es_url, default_port=9200)
        add_check(f"service:elasticsearch:{addr}", ok, detail)
    milvus_low = os.getenv("MILVUS_LOW", "").strip() or "http://127.0.0.1:19539"
    milvus_high = os.getenv("MILVUS_HIGH", "").strip() or milvus_low
    for milvus_url in dict.fromkeys((milvus_low, milvus_high)):
        ok, addr, detail = endpoint_tcp_reachable(milvus_url, default_port=19530)
        add_check(f"service:milvus:{addr}", ok, detail)


def _needs_daily_v1_catalog(targets: Sequence[TargetConfig]) -> bool:
    for target in targets:
        if not target.sampling_config.is_file():
            continue
        try:
            doc = yaml.safe_load(target.sampling_config.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        srcs = (doc or {}).get("sampling", {}).get("sources", {})
        if isinstance(srcs, dict) and any(src in _EXTENDED_CATALOG_SOURCES for src in srcs):
            return True
    return False


def _check_sampling_and_datasets(
    targets: Sequence[TargetConfig],
    data_dir: Path | None,
    add_check: Any,
) -> None:
    required_files: dict[tuple[str, Path], None] = {}
    for target in targets:
        add_check(
            f"sampling:{target.id}", target.sampling_config.is_file(), str(target.sampling_config)
        )
        if not target.sampling_config.is_file():
            continue
        items, parse_err = required_dataset_files(target.sampling_config)
        if parse_err is not None:
            add_check(
                f"sampling_valid:{target.id}", False, f"{target.sampling_config}: {parse_err}"
            )
        else:
            for item in items:
                required_files[item] = None

    if data_dir and data_dir.is_dir():
        for src, rel in required_files:
            full = data_dir / rel
            add_check(f"dataset_file:{src}:{rel.name}", full.is_file(), str(full))

    if _needs_daily_v1_catalog(targets):
        kit_dir = Path(os.getenv("MINI8_KIT", str(REPO_ROOT))).resolve()
        cat_override = os.getenv("MINI8_DAILY_V1_CATALOG", "").strip()
        cat_dir = (
            Path(cat_override).resolve() if cat_override else (kit_dir / "datasets" / "daily-v1")
        )
        for fname in _CATALOG_REQUIRED_FILES:
            fpath = cat_dir / fname
            add_check(f"dataset_file:daily_v1_catalog:{fname}", fpath.is_file(), str(fpath))


def run_preflight(
    suite: SuiteConfig,
    targets: Sequence[TargetConfig],
    *,
    check_services: bool = False,
) -> dict[str, Any]:
    """Run offline environment/dataset/repo checks and optional service probes."""
    del suite
    checks: list[dict[str, Any]] = []

    def _add(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})

    key_count = _count_provider_keys()
    key_detail = (
        f"present ({key_count} key{'s' if key_count != 1 else ''})"
        if key_count > 0
        else "missing API_KEY / MINI8_PROVIDER_KEY / MINI8_PROVIDER_KEYS_FILE"
    )
    _add("provider_key", key_count > 0, key_detail)

    data_raw = os.getenv("MINI8_DATA", "").strip()
    data_dir = Path(data_raw) if data_raw else None
    _add("datasets_dir", bool(data_dir and data_dir.is_dir()), str(data_dir or "MINI8_DATA unset"))

    cache_raw = os.getenv("MINI8_CACHE_DIR", "").strip()
    _add("cache_dir_configured", bool(cache_raw), cache_raw or "MINI8_CACHE_DIR unset")

    _check_sampling_and_datasets(targets, data_dir, _add)

    if any(target.subject_type == "agent_memory" for target in targets):
        sut_raw = os.getenv("MINI8_SUT", "").strip()
        sut_dir = Path(sut_raw) if sut_raw else None
        _add("sut_dir", bool(sut_dir and sut_dir.is_dir()), str(sut_dir or "MINI8_SUT unset"))

    bench_root = Path(os.getenv("DAILY_BENCH_ROOT", "/Volumes/data1/agent-memory-daily-bench"))
    work_raw = os.getenv("MINI8_WORK", "").strip()
    work_dir = Path(work_raw) if work_raw else (bench_root / "env")
    for target in targets:
        if target.subject_type != "competitor":
            continue
        adapter_name = str(target.system_params.get("adapter") or target.subject_name)
        repo_dir = work_dir / adapter_name
        _add(f"competitor_repo:{target.id}", repo_dir.is_dir(), str(repo_dir))

    if check_services:
        _check_services_block(targets, _add)

    return {"ok": all(item["ok"] for item in checks), "checks": checks}


__all__ = [
    "endpoint_tcp_reachable",
    "parse_endpoint_host_port",
    "probe_embedding_endpoint",
    "required_dataset_files",
    "run_preflight",
    "tcp_reachable",
]
