"""Fixed upstream engines; only public input/output and provider seams are adapted."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.native_suts import COMMITS, REPOSITORIES
from mem_eval.model_access.common_call import CallPolicy
from mem_eval.model_access.sut_embedding import OpenAIEmbeddingSeam, OpenAIEmbeddingSeamConfig


def verify_source(kind: str, root: Path) -> None:
    """Verify clean frozen commit checkout and prepend its source root to import path."""
    revision = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        text=True,
    ).strip()
    dirty = subprocess.check_output(
        ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
        text=True,
    )
    if revision != COMMITS[kind] or dirty:
        raise ValueError("native source must be clean and at the frozen commit")
    subpath = "src" if kind == "mnemotree" else "service" if kind == "starwing" else ""
    target = str(root / subpath)
    sys.path = [target, *(entry for entry in sys.path if entry != target)]


def timestamp_ms(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None  # Same parse boundary as the A/B/C canonical worker.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp() * 1000)


def native_message(event: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "role": event["role"],
        "content": event["content"],
        "timestamp": timestamp_ms(event.get("timestamp")),
    }


def _make_seam(
    semantics: Mapping[str, Any],
    provider: Mapping[str, str],
    observe: Callable[..., Any],
) -> OpenAIEmbeddingSeam:
    return OpenAIEmbeddingSeam(
        OpenAIEmbeddingSeamConfig(
            model=semantics["embedding_model"],
            dimensions=semantics["embedding_dimensions"],
            endpoint=provider["base_url"],
            token=provider["token"],
            policy=CallPolicy(3, 300, 60),
        ),
        observe=observe,
    )


class ResurfaceNative:
    """Adapter around the frozen Resurface upstream engine."""

    def __init__(
        self,
        directory: Path,
        semantics: Mapping[str, Any],
        provider: Mapping[str, str],
        observe: Callable[..., Any],
    ) -> None:
        from core import Core, CoreConfig, Record
        from core.embedder import HttpEmbedder

        self._record_cls = Record
        seam = _make_seam(semantics, provider, observe)
        embedder = HttpEmbedder(
            base_url=provider["base_url"],
            model=seam.model,
            dim=seam.dim,
            api_key=provider["token"],
            transport=seam.native_transport,
        )
        self.core = Core.build(
            CoreConfig(
                db_path=str(directory / "native.sqlite3"),
                paths=("keyword", "dense"),
                embedder=embedder,
                context_before=1,
                context_after=1,
                embed_max_concurrency=64,
            )
        )
        self.observe = observe

    def add(self, store_id: str, request_id: str, event: Mapping[str, Any]) -> list[str]:
        # Same native /add normalization: blank input is accepted but not indexed.
        from app.main import normalize_message

        normalized = normalize_message(native_message(event))
        if normalized is None:
            self.core.write([], space_id=store_id, batch_id=request_id)
            return []
        role, timestamp, content = normalized
        native_id = f"{request_id}#0"
        self.core.write(
            [
                self._record_cls(
                    record_id=native_id,
                    session_id=event["session_id"],
                    text=content,
                    speaker=role,
                    ts=timestamp.isoformat() if timestamp is not None else None,
                    created_at=(
                        timestamp.isoformat()
                        if timestamp is not None
                        else datetime.now(UTC).isoformat()
                    ),
                )
            ],
            space_id=store_id,
            batch_id=request_id,
        )
        return [native_id]

    def complete(self, store_id: str) -> dict[str, Any]:
        missing = len(self.core.missing_vector_records(store_id))
        return {
            "degraded": bool(missing),
            "missing_vectors": missing,
            "completion_semantics": "native_write_returned_and_vector_coverage_checked",
        }

    def search(self, store_id: str, question: str, top_n: int) -> dict[str, Any]:
        started = time.perf_counter()
        hits = self.core.search(
            question,
            space_id=store_id,
            top_k=top_n,
            context_before=1,
            context_after=1,
        )
        native_wall = (time.perf_counter() - started) * 1000
        self.observe(
            work_kind="native_retrieval",
            state="succeeded",
            duration_ms=native_wall,
            usage_status="not_applicable",
            usage={},
            metadata={"span_only": True},
        )

        def render(hit: Any) -> str:
            if hit.ts:
                return f"[{hit.ts[:16].replace('T', ' ')}] {hit.speaker or 'unknown'}: {hit.text}"
            return f"[{hit.speaker or 'unknown'}] {hit.text}"

        data = [
            {
                "id": hit.record_id,
                "content": render(hit),
                "score": float(hit.score),
                "source_ids": [hit.record_id],
            }
            for hit in hits
        ]
        seen = {hit.record_id for hit in hits}
        for hit in hits:
            for neighbor in list(hit.neighbors_before) + list(hit.neighbors_after):
                if len(data) >= top_n:
                    break
                if neighbor.record_id in seen:
                    continue
                seen.add(neighbor.record_id)
                data.append(
                    {
                        "id": f"{hit.record_id}#nb{neighbor.record_id}",
                        "content": render(neighbor),
                        "score": 0.0,
                        "source_ids": [neighbor.record_id],
                    }
                )
        return {"data": data[:top_n], **self.complete(store_id)}

    @staticmethod
    def close() -> None:
        return None


class MnemotreeNative:
    """Adapter around the frozen Mnemotree upstream engine."""

    def __init__(
        self,
        directory: Path,
        semantics: Mapping[str, Any],
        provider: Mapping[str, str],
        observe: Callable[..., Any],
    ) -> None:
        from mnemotree.core.models import EmbeddingSpec, Message
        from mnemotree.engine import EvidenceEngine
        from mnemotree.service.presets import aml_options

        self._message_cls = Message
        seam = _make_seam(semantics, provider, observe)

        class _Embedder:
            spec = EmbeddingSpec(
                provider="mem-eval-gateway",
                model=seam.model,
                dimensions=seam.dim,
                revision="mem-eval-v1",
            )

            @staticmethod
            async def embed_documents(texts: Sequence[str]) -> list[list[float]]:
                limit = asyncio.Semaphore(8)

                async def batch(values: Sequence[str]) -> list[list[float]]:
                    async with limit:
                        return await asyncio.to_thread(seam.embed, values)

                async with asyncio.TaskGroup() as group:
                    tasks = [
                        group.create_task(batch(texts[start : start + 10]))
                        for start in range(0, len(texts), 10)
                    ]
                return [vector for task in tasks for vector in task.result()]

            async def embed_query(self, text: str) -> list[float]:
                return (await self.embed_documents([text]))[0]

        self.engine = EvidenceEngine(directory / "native.sqlite3", embedder=_Embedder())
        self.options = aml_options(self.engine)
        self.observe = observe

    def add(self, store_id: str, request_id: str, event: Mapping[str, Any]) -> list[str]:
        if not event["content"].strip():
            return []  # Native HTTP accepts blank turns without ingesting them.
        ms = timestamp_ms(event.get("timestamp"))
        message = self._message_cls(
            content=event["content"],
            role=event["role"],
            timestamp=datetime.fromtimestamp(ms / 1000, UTC) if ms is not None else None,
        )
        receipt = asyncio.run(
            self.engine.add(
                store_id,
                [message],
                request_id=request_id,
                session_id=event["session_id"],
            )
        )
        return list(receipt.source_ids)

    @staticmethod
    def complete(store_id: str) -> dict[str, Any]:
        del store_id
        return {"degraded": False, "completion_semantics": "native_atomic_ingest_returned"}

    def search(self, store_id: str, question: str, top_n: int) -> dict[str, Any]:
        from mnemotree.service.app import response_item

        options = self.options.model_copy(
            update={"limit": top_n, "candidate_limit": max(self.options.candidate_limit, top_n)}
        )
        result = asyncio.run(self.engine.search(store_id, question, options=options))
        for stage, duration in result.trace.timings_ms.items():
            self.observe(
                work_kind=f"native_{stage}",
                state="succeeded",
                duration_ms=duration,
                usage_status="not_applicable",
                usage={},
                metadata={"span_only": True},
            )
        return {
            "data": [response_item(item) for item in result.evidence],
            "trace": result.trace.model_dump(mode="json"),
            "storage_recall_wall_ms": result.trace.timings_ms["retrieval"],
            "degraded": False,
        }

    def close(self) -> None:
        self.engine.close()


class StarwingNative:
    """The textual core with the published server settings and provider transport."""

    def __init__(
        self,
        directory: Path,
        semantics: Mapping[str, Any],
        provider: Mapping[str, str],
        observe: Callable[..., Any],
    ) -> None:
        # The native module constructs its client/cache once, before memsys imports it.
        os.environ["DASHSCOPE_API_KEY"] = provider["token"]
        os.environ["AML_CACHE"] = str(directory.parent / "embedding-cache.sqlite3")
        os.environ["AML_EMB_USAGE_LOG"] = str(directory.parent / "embedding-usage.log")
        self.ds = importlib.import_module("dashscope")
        seam = _make_seam(semantics, provider, observe)
        vars(self.ds).update(EMB_MODEL=seam.model, EMB_DIM=seam.dim)
        self._install_dashscope_hooks(seam, observe)
        module = importlib.import_module("memsys")
        self.store = module.MemoryStore(
            module.Config(
                pack="fill",
                budget=16000,
                clean_query=True,
                time_boost=1.0,
                future_penalty=3.0,
                time_annot=True,
                w_session=0.5,
                header_auto=True,
                route={"advice": {"digest_k": 20}},
                stream_fb="drop",
                max_indexed=200000,
            )
        )
        self.observe = observe
        self.directory = directory
        self.add_file = directory / "native-adds.jsonl"
        if self.add_file.exists():
            for line in self.add_file.read_text(encoding="utf-8").splitlines():
                self.store.add(json.loads(line))

    def _install_dashscope_hooks(
        self,
        seam: OpenAIEmbeddingSeam,
        observe: Callable[..., Any],
    ) -> None:
        def embed_batch(texts: Sequence[str], kind: str) -> list[tuple[Any, dict[str, Any]]]:
            del kind
            import numpy as np

            vectors: list[tuple[Any, dict[str, Any]]] = []
            for value in seam.embed(texts):
                vector = np.asarray(value, dtype=np.float32)
                norm = float(np.linalg.norm(vector))
                if not norm:
                    raise ValueError("zero BGE embedding")
                vectors.append((vector / (norm + 1e-9), {}))
            return vectors

        # pylint: disable=protected-access
        vars(self.ds)["_embed_batch"] = embed_batch
        original_embed = getattr(self.ds, "_mem_eval_original_embed", self.ds.embed)
        vars(self.ds)["_mem_eval_original_embed"] = original_embed

        def embed(texts: Sequence[str], kind: str = "document", workers: int = 8) -> Any:
            clipped = [text[:24000] if text.strip() else "(empty)" for text in texts]
            keys = [self.ds.CACHE.key(text, kind) for text in clipped]
            cached = self.ds.CACHE.get(list(set(keys)))
            started = time.perf_counter()
            try:
                return original_embed(texts, kind, workers)
            finally:
                observe(
                    work_kind="native_embedding_cache",
                    state="completed",
                    duration_ms=(time.perf_counter() - started) * 1000,
                    usage_status="not_applicable",
                    usage={},
                    metadata={
                        "input_count": len(keys),
                        "hit_count": sum(key in cached for key in keys),
                        "miss_count": sum(key not in cached for key in keys),
                    },
                )

        vars(self.ds)["embed"] = embed

    def add(self, store_id: str, request_id: str, event: Mapping[str, Any]) -> list[str]:
        req = {
            "request_id": request_id,
            "user_id": store_id,
            "session_id": event["session_id"],
            "messages": [native_message(event)],
        }
        module = importlib.import_module("memsys")
        content = module.feedback_view(event["content"], self.store.cfg.stream_fb)
        if content is not None:
            self.ds.embed(
                [f"{event['role']}: {passage}" for passage in module.passages(content)],
                "document",
            )
        user = self.store.user(store_id)
        start = len(user.msgs)
        with self.add_file.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(req, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.store.add(req)
        return [str(index) for index in range(start, len(user.msgs))]

    def complete(self, store_id: str) -> dict[str, Any]:
        user = self.store.user(store_id)
        started = time.perf_counter()
        with user.lock:
            if user.dirty:
                user.rebuild()
        self.observe(
            work_kind="native_index_build",
            state="completed",
            duration_ms=(time.perf_counter() - started) * 1000,
            usage_status="not_applicable",
            usage={},
            metadata={"span_only": True, "indexed_messages": user.n_indexed},
        )
        return {
            "degraded": False,
            "completion_semantics": "native_add_persisted_and_lazy_index_rebuilt",
        }

    def search(self, store_id: str, question: str, top_n: int) -> dict[str, Any]:
        from mmmem import WINDOW

        started = time.perf_counter()
        result = self.store.search({"user_id": store_id, "query": question, "top_k": top_n})
        self.observe(
            work_kind="native_retrieval",
            state="completed",
            duration_ms=(time.perf_counter() - started) * 1000,
            usage_status="not_applicable",
            usage={},
            metadata={"span_only": True},
        )
        return {
            "data": [
                {
                    **row,
                    "content": WINDOW.format(i=index, t=row["content"]),
                    "source_ids": [str(value) for value in row["msg_ids"]],
                }
                for index, row in enumerate(result["data"], 1)
            ],
            "degraded": False,
        }

    @staticmethod
    def close() -> None:
        return None


NATIVE_ENGINES: dict[str, type[Any]] = {
    "resurface": ResurfaceNative,
    "mnemotree": MnemotreeNative,
    "starwing": StarwingNative,
}

__all__ = [
    "COMMITS",
    "NATIVE_ENGINES",
    "REPOSITORIES",
    "MnemotreeNative",
    "ResurfaceNative",
    "StarwingNative",
    "verify_source",
]
