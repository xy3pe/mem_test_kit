"""Fixed upstream engines; only public input/output and provider seams are adapted."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from ..model_access.common_call import CallPolicy
from ..model_access.sut_embedding import OpenAIEmbeddingSeam
from ..contracts.native_suts import COMMITS, REPOSITORIES


def verify_source(kind: str, root: Path) -> None:
    revision = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    dirty = subprocess.check_output(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"], text=True)
    if revision != COMMITS[kind] or dirty:
        raise ValueError("native source must be clean and at the frozen commit")
    sys.path.insert(0, str(root / ("src" if kind == "mnemotree" else "service" if kind == "starwing" else "")))


def timestamp_ms(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None  # Same parse boundary as the A/B/C canonical worker.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def native_message(event: Mapping) -> dict:
    return {"role": event["role"], "content": event["content"], "timestamp": timestamp_ms(event.get("timestamp"))}


class ResurfaceNative:
    def __init__(self, directory: Path, semantics: Mapping, provider: Mapping, observe: Callable) -> None:
        from core import Core, CoreConfig, Record
        from core.embedder import HttpEmbedder
        self.Record = Record
        seam = OpenAIEmbeddingSeam(
            model=semantics["embedding_model"], dimensions=semantics["embedding_dimensions"],
            endpoint=provider["base_url"], token=provider["token"], observe=observe,
            policy=CallPolicy(3, 300, 60),
        )
        embedder = HttpEmbedder(
            base_url=provider["base_url"], model=seam.model, dim=seam.dim,
            api_key=provider["token"], transport=seam.native_transport,
        )
        self.core = Core.build(CoreConfig(
            db_path=str(directory / "native.sqlite3"), paths=("keyword", "dense"),
            embedder=embedder, context_before=1, context_after=1,
            embed_max_concurrency=64,
        ))
        self.observe = observe

    def add(self, store_id: str, request_id: str, event: Mapping) -> list[str]:
        # Same native /add normalization: blank input is accepted but not indexed.
        from app.main import normalize_message
        normalized = normalize_message(native_message(event))
        if normalized is None:
            self.core.write([], space_id=store_id, batch_id=request_id)
            return []
        role, timestamp, content = normalized
        native_id = f"{request_id}#0"
        self.core.write([self.Record(
            record_id=native_id, session_id=event["session_id"], text=content,
            speaker=role, ts=timestamp.isoformat() if timestamp is not None else None,
            created_at=timestamp.isoformat() if timestamp is not None else datetime.now(timezone.utc).isoformat(),
        )], space_id=store_id, batch_id=request_id)
        return [native_id]

    def complete(self, store_id: str) -> dict:
        missing = len(self.core.missing_vector_records(store_id))
        return {"degraded": bool(missing), "missing_vectors": missing, "completion_semantics": "native_write_returned_and_vector_coverage_checked"}

    def search(self, store_id: str, question: str, top_n: int) -> dict:
        started = time.perf_counter()
        hits = self.core.search(question, space_id=store_id, top_k=top_n, context_before=1, context_after=1)
        native_wall = (time.perf_counter() - started) * 1000
        self.observe(work_kind="native_retrieval", state="succeeded", duration_ms=native_wall,
                     usage_status="not_applicable", usage={}, metadata={"span_only": True})
        def render(hit):
            if hit.ts:
                return f"[{hit.ts[:16].replace('T', ' ')}] {hit.speaker or 'unknown'}: {hit.text}"
            return f"[{hit.speaker or 'unknown'}] {hit.text}"
        data = [{"id": hit.record_id, "content": render(hit), "score": float(hit.score), "source_ids": [hit.record_id]} for hit in hits]
        seen = {hit.record_id for hit in hits}
        for hit in hits:
            for neighbor in list(hit.neighbors_before) + list(hit.neighbors_after):
                if len(data) >= top_n:
                    break
                if neighbor.record_id in seen:
                    continue
                seen.add(neighbor.record_id)
                data.append({"id": f"{hit.record_id}#nb{neighbor.record_id}", "content": render(neighbor), "score": 0.0, "source_ids": [neighbor.record_id]})
        return {"data": data[:top_n], **self.complete(store_id)}

    def close(self) -> None:
        return None


class MnemotreeNative:
    def __init__(self, directory: Path, semantics: Mapping, provider: Mapping, observe: Callable) -> None:
        from mnemotree.engine import EvidenceEngine
        from mnemotree.core.models import EmbeddingSpec, Message
        from mnemotree.service.presets import aml_options
        self.Message = Message
        seam = OpenAIEmbeddingSeam(
            model=semantics["embedding_model"], dimensions=semantics["embedding_dimensions"],
            endpoint=provider["base_url"], token=provider["token"], observe=observe,
            policy=CallPolicy(3, 300, 60),
        )
        class Embedder:
            spec = EmbeddingSpec(provider="mem2-gateway", model=seam.model, dimensions=seam.dim, revision="mem2-v1")

            async def embed_documents(self, texts):
                limit = asyncio.Semaphore(8)
                async def batch(values):
                    async with limit:
                        return await asyncio.to_thread(seam.embed, values)
                async with asyncio.TaskGroup() as group:
                    tasks = [group.create_task(batch(texts[start:start + 10])) for start in range(0, len(texts), 10)]
                return [vector for task in tasks for vector in task.result()]

            async def embed_query(self, text):
                return (await self.embed_documents([text]))[0]
        self.engine = EvidenceEngine(directory / "native.sqlite3", embedder=Embedder())
        self.options = aml_options(self.engine)
        self.observe = observe

    def add(self, store_id: str, request_id: str, event: Mapping) -> list[str]:
        if not event["content"].strip():
            return []  # Native HTTP accepts blank turns without ingesting them.
        ms = timestamp_ms(event.get("timestamp"))
        message = self.Message(content=event["content"], role=event["role"], timestamp=datetime.fromtimestamp(ms / 1000, timezone.utc) if ms is not None else None)
        receipt = asyncio.run(self.engine.add(store_id, [message], request_id=request_id, session_id=event["session_id"]))
        return list(receipt.source_ids)

    def complete(self, store_id: str) -> dict:
        return {"degraded": False, "completion_semantics": "native_atomic_ingest_returned"}

    def search(self, store_id: str, question: str, top_n: int) -> dict:
        from mnemotree.service.app import response_item
        result = asyncio.run(self.engine.search(store_id, question, options=self.options.model_copy(update={"limit": top_n, "candidate_limit": max(self.options.candidate_limit, top_n)})))
        for stage, duration in result.trace.timings_ms.items():
            self.observe(work_kind=f"native_{stage}", state="succeeded", duration_ms=duration,
                         usage_status="not_applicable", usage={}, metadata={"span_only": True})
        return {"data": [response_item(item) for item in result.evidence], "trace": result.trace.model_dump(mode="json"), "storage_recall_wall_ms": result.trace.timings_ms["retrieval"], "degraded": False}

    def close(self) -> None:
        self.engine.close()


class StarwingNative:
    """The textual core with the published server settings and provider transport."""

    def __init__(self, directory: Path, semantics: Mapping, provider: Mapping, observe: Callable) -> None:
        # The native module constructs its client/cache once, before memsys imports it.
        os.environ["DASHSCOPE_API_KEY"] = provider["token"]
        os.environ["AML_CACHE"] = str(directory.parent / "embedding-cache.sqlite3")
        os.environ["AML_EMB_USAGE_LOG"] = str(directory.parent / "embedding-usage.log")
        self.ds = importlib.import_module("dashscope")
        seam = OpenAIEmbeddingSeam(
            model=semantics["embedding_model"], dimensions=semantics["embedding_dimensions"],
            endpoint=provider["base_url"], token=provider["token"], observe=observe,
            policy=CallPolicy(3, 300, 60),
        )
        self.ds.EMB_MODEL, self.ds.EMB_DIM = seam.model, seam.dim
        def embed_batch(texts, kind):
            import numpy as np
            vectors = []
            for value in seam.embed(texts):
                vector = np.asarray(value, dtype=np.float32)
                norm = float(np.linalg.norm(vector))
                if not norm:
                    raise ValueError("zero BGE embedding")
                vectors.append((vector / (norm + 1e-9), {}))
            return vectors
        self.ds._embed_batch = embed_batch
        original_embed = getattr(self.ds, "_mem2_original_embed", self.ds.embed)
        self.ds._mem2_original_embed = original_embed
        def embed(texts, kind="document", workers=8):
            clipped = [text[:24000] if text.strip() else "(empty)" for text in texts]
            keys = [self.ds.CACHE.key(text, kind) for text in clipped]
            cached = self.ds.CACHE.get(list(set(keys)))
            started = time.perf_counter()
            try:
                return original_embed(texts, kind, workers)
            finally:
                observe(work_kind="native_embedding_cache", state="completed",
                        duration_ms=(time.perf_counter() - started) * 1000,
                        usage_status="not_applicable", usage={},
                        metadata={"input_count": len(keys), "hit_count": sum(key in cached for key in keys), "miss_count": sum(key not in cached for key in keys)})
        self.ds.embed = embed
        module = importlib.import_module("memsys")
        self.store = module.MemoryStore(module.Config(
            pack="fill", budget=16000, clean_query=True, time_boost=1.0,
            future_penalty=3.0, time_annot=True, w_session=0.5, header_auto=True,
            route={"advice": {"digest_k": 20}}, stream_fb="drop", max_indexed=200000,
        ))
        self.observe = observe
        self.directory = directory
        self.add_file = directory / "native-adds.jsonl"
        if self.add_file.exists():
            for line in self.add_file.read_text().splitlines():
                self.store.add(json.loads(line))

    def add(self, store_id: str, request_id: str, event: Mapping) -> list[str]:
        req = {"request_id": request_id, "user_id": store_id, "session_id": event["session_id"], "messages": [native_message(event)]}
        module = importlib.import_module("memsys")
        content = module.feedback_view(event["content"], self.store.cfg.stream_fb)
        if content is not None:
            self.ds.embed([f"{event['role']}: {p}" for p in module.passages(content)], "document")
        user = self.store.user(store_id)
        start = len(user.msgs)
        with self.add_file.open("a") as handle:
            handle.write(json.dumps(req, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.store.add(req)
        return [str(i) for i in range(start, len(user.msgs))]

    def complete(self, store_id: str) -> dict:
        user = self.store.user(store_id)
        started = time.perf_counter()
        with user.lock:
            if user.dirty:
                user.rebuild()
        self.observe(work_kind="native_index_build", state="completed", duration_ms=(time.perf_counter() - started) * 1000,
                     usage_status="not_applicable", usage={}, metadata={"span_only": True, "indexed_messages": user.n_indexed})
        return {"degraded": False, "completion_semantics": "native_add_persisted_and_lazy_index_rebuilt"}

    def search(self, store_id: str, question: str, top_n: int) -> dict:
        from mmmem import WINDOW
        started = time.perf_counter()
        result = self.store.search({"user_id": store_id, "query": question, "top_k": top_n})
        self.observe(work_kind="native_retrieval", state="completed", duration_ms=(time.perf_counter() - started) * 1000,
                     usage_status="not_applicable", usage={}, metadata={"span_only": True})
        return {"data": [{**row, "content": WINDOW.format(i=index, t=row["content"]), "source_ids": [str(value) for value in row["msg_ids"]]} for index, row in enumerate(result["data"], 1)], "degraded": False}

    def close(self) -> None:
        return None


NATIVE_ENGINES = {"resurface": ResurfaceNative, "mnemotree": MnemotreeNative, "starwing": StarwingNative}

__all__ = ["COMMITS", "REPOSITORIES", "NATIVE_ENGINES", "verify_source"]
