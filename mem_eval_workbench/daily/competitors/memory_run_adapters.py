"""Competitor adapter builders (Resurface, mnemotree) and embedding digest helpers."""

from __future__ import annotations

import hashlib
import inspect
import os
import site
import subprocess
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from mem_eval_workbench.daily.response_transport import (
    CachedEmbeddingProxy,
    is_loopback_url,
    should_trust_env,
)
from mem_eval_workbench.daily.suite_config import TargetConfig


@dataclass(frozen=True)
class CompetitorAppHandle:
    """Mounted ASGI app and API path prefix for one competitor adapter."""

    app: Any
    prefix: str


def git_rev_if_present(repo_dir: Path) -> str:
    """Return ``HEAD`` commit SHA if ``repo_dir`` is a git repository, else ``""``."""
    if not (repo_dir / ".git").exists():
        return ""
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True
        ).strip()
    except subprocess.SubprocessError:
        return ""


def setup_mnemotree_tokenizer(env_dir: Path, cache_dir: Path) -> None:
    """Populate offline ``tiktoken`` cache from the bundled mnemotree CI fixture if available."""
    fixture = env_dir / "mnemotree/benchmarks/ci/fixtures/open-model-v1.zip"
    if not fixture.is_file():
        return
    with zipfile.ZipFile(fixture) as archive:
        data = archive.read("tokenizer.tiktoken")
    cache_dir.mkdir(parents=True, exist_ok=True)
    url = "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
    (cache_dir / hashlib.sha1(url.encode(), usedforsecurity=False).hexdigest()).write_bytes(data)
    os.environ["TIKTOKEN_CACHE_DIR"] = str(cache_dir)


def resolve_embedding_digest(embed_base_url: str, model_name: str) -> str:
    """Resolve immutable embedding model digest from env or Ollama ``/api/tags``."""
    digest = os.getenv("MINI8_EMBED_DIGEST", "").strip()
    if digest:
        return digest
    root_url = embed_base_url.rstrip("/").removesuffix("/v1")
    embed_key = os.getenv("EMBED_API_KEY", "").strip()
    headers = {"Authorization": f"Bearer {embed_key}"} if embed_key else {}
    try:
        with httpx.Client(
            timeout=15, trust_env=should_trust_env(root_url), headers=headers
        ) as client:
            resp = client.get(root_url + "/api/tags")
            if resp.status_code == 200:
                payload = resp.json()
                models = payload.get("models") if isinstance(payload, dict) else None
                if isinstance(models, list):
                    matched = next(
                        (
                            item
                            for item in models
                            if isinstance(item, dict) and item.get("name") == model_name
                        ),
                        None,
                    )
                    if matched is None:
                        if is_loopback_url(root_url):
                            raise RuntimeError(
                                f"Embedding model {model_name!r} not found at {root_url}/api/tags"
                            )
                    elif matched.get("digest"):
                        return str(matched["digest"])
                    elif is_loopback_url(root_url):
                        raise RuntimeError(
                            f"Embedding model {model_name!r} missing digest at {root_url}/api/tags"
                        )
            elif is_loopback_url(root_url):
                resp.raise_for_status()
    except (httpx.HTTPError, ValueError):
        if is_loopback_url(root_url):
            raise
    return f"remote:{embed_base_url.rstrip('/')}|{model_name}"


def _build_resurface_app(
    target: TargetConfig,
    context: dict[str, Any],
    stack: ExitStack,
) -> CompetitorAppHandle:
    adapter_repo: Path = context["adapter_repo"]
    out_dir: Path = context["out_dir"]
    proxy: CachedEmbeddingProxy = context["proxy"]
    service_key: str = context["service_key"]
    embed_api_key: str = context["embed_api_key"]
    if adapter_repo.is_dir():
        site.addsitedir(str(adapter_repo))
    from app import main as resurface
    from core.embedder import HttpEmbedder

    recall_paths = tuple(target.system_params.get("recall_paths") or ("keyword", "dense"))
    settings = replace(
        resurface.load(),
        db_path=str(out_dir / "memory.sqlite"),
        api_key=service_key,
        recall_paths=recall_paths,
        rerank_enabled=bool(target.system_params.get("rerank_enabled", False)),
        stem_english=bool(target.system_params.get("stem_english", False)),
        neighbour_candidates=bool(target.system_params.get("neighbour_candidates", True)),
        embed_max_concurrency=int(target.system_params.get("embed_max_concurrency", 64)),
    )
    embedder_kwargs: dict[str, Any] = {
        "base_url": proxy.base_url,
        "batch": 10,
        "timeout_s": int(target.embedding.attempt_timeout_seconds),
        "max_tokens": settings.dashscope_max_tokens,
    }
    if "api_key" in inspect.signature(HttpEmbedder).parameters:
        embedder_kwargs["api_key"] = embed_api_key
    embedder = HttpEmbedder(
        target.embedding.model,
        target.embedding.dimensions,
        **embedder_kwargs,
    )
    stack.enter_context(patch.object(resurface, "_build_embedder", return_value=embedder))
    return CompetitorAppHandle(app=resurface.make_app(settings), prefix="")


def _build_mnemotree_app(
    target: TargetConfig,
    context: dict[str, Any],
    stack: ExitStack,
) -> CompetitorAppHandle:
    adapter_repo: Path = context["adapter_repo"]
    env_dir: Path = context["env_dir"]
    out_dir: Path = context["out_dir"]
    proxy: CachedEmbeddingProxy = context["proxy"]
    service_key: str = context["service_key"]
    embed_api_key: str = context["embed_api_key"]
    embed_digest: str = context["embed_digest"]
    for candidate in (adapter_repo / "src", adapter_repo):
        if candidate.is_dir():
            site.addsitedir(str(candidate))
    setup_mnemotree_tokenizer(env_dir, out_dir / "tokenizer")
    from mnemotree.engine import EvidenceEngine
    from mnemotree.providers.embeddings import OpenAIEmbedder
    from mnemotree.retrieval.packing import TiktokenCounter
    from mnemotree.service.app import create_app

    embedding = OpenAIEmbedder(
        model=target.embedding.model,
        dimensions=target.embedding.dimensions,
        revision=embed_digest,
        base_url=target.embedding.endpoint.rstrip("/"),
        api_key=embed_api_key or "ollama",
        batch_size=10,
        timeout=int(target.embedding.attempt_timeout_seconds),
        max_attempts=target.embedding.max_attempts,
    )
    embedding.base_url = proxy.base_url
    engine = stack.enter_context(
        EvidenceEngine(
            out_dir / "memory.sqlite",
            embedder=embedding,
            chunk_size=int(target.system_params.get("chunk_size", 1200)),
            chunk_overlap=int(target.system_params.get("chunk_overlap", 200)),
            token_counter=TiktokenCounter(str(target.system_params.get("tokenizer", "o200k_base"))),
        )
    )
    app = create_app(engine, api_key=service_key, request_log=out_dir / "service.jsonl")
    return CompetitorAppHandle(app=app, prefix="/v1/memories")


def build_competitor_app(
    adapter_name: str,
    target: TargetConfig,
    *,
    context: dict[str, Any],
    stack: ExitStack,
) -> CompetitorAppHandle:
    """Instantiate the ASGI app for a configured competitor adapter."""
    lowered = adapter_name.lower()
    if lowered == "resurface":
        return _build_resurface_app(target, context, stack)
    if lowered == "mnemotree":
        return _build_mnemotree_app(target, context, stack)
    raise ValueError(f"Unsupported competitor adapter: {adapter_name!r}")


__all__ = [
    "CompetitorAppHandle",
    "build_competitor_app",
    "git_rev_if_present",
    "resolve_embedding_digest",
    "setup_mnemotree_tokenizer",
]
