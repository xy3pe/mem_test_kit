"""Run/store bootstrap, selection artifact publication, reuse materialization, and worker env."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mem_eval.common.contracts.benchmark import SelectedBenchmarkBundle
from mem_eval.common.contracts.serialization import canonical_json_bytes
from mem_eval.common.contracts.specs import ArtifactRef
from mem_eval.common.hashing import sha256_bytes
from mem_eval.engine.history_query_scheduler import HistoryQueryScheduler
from mem_eval.engine.launcher.manifest import (
    CanonicalArtifacts,
    CanonicalLauncherError,
    CanonicalRunIdentity,
    history_artifact_path,
    load_selection_index,
    query_artifact_path,
    query_manifest_sha256,
    selection_digest,
    selection_index_path,
)
from mem_eval.engine.lifecycle.history_store_cache import (
    MaterializeReusedBuildsRequest,
    materialize_reused_history_builds,
)
from mem_eval.engine.lifecycle.history_store_snapshot import (
    HistoryStoreSnapshot,
    load_snapshot_manifest,
)
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.evaluation_jobs import EvaluationJob, EvaluationJobStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.observer import snapshot_value

logger = logging.getLogger(__name__)

_SDK_PREFIX_KEYS = (
    "ES_FULLTEXT_INDEX",
    "ES_FULLTEXT_INDEX_L0",
    "ES_FULLTEXT_INDEX_L1",
    "MEM_EVAL_MILVUS_COLLECTION",
    "MEM_EVAL_MILVUS_COLLECTION_L0",
)


@dataclass(frozen=True)
class CanonicalPreparation:
    """Output of preparing a canonical run (frozen artifacts + enqueued job count)."""

    artifacts: CanonicalArtifacts
    enqueued: int


@dataclass(frozen=True)
class BootstrapRunRequest:
    """Dependencies and selection inputs for initializing a canonical run."""

    identity: CanonicalRunIdentity
    run_store: RunStore
    artifact_store: ArtifactStore
    experiment_root: Path
    selections: Mapping[str, SelectedBenchmarkBundle]
    frozen_manifest_sha256: str
    scheduler: HistoryQueryScheduler
    job_store: EvaluationJobStore
    reused_snapshot: HistoryStoreSnapshot | None = None


@dataclass(frozen=True)
class JobEnvironmentSpec:
    """Identity fields used to derive isolated Redis/ES/Milvus locators per history."""

    run_id: str
    history_id: str
    sample_id: int
    attempt: int


@dataclass(frozen=True)
class JobCommandContext:
    """Inputs for assembling the canonical worker subprocess CLI invocation."""

    job_worker_command: Sequence[str]
    job: EvaluationJob
    job_file: Path
    history_artifact_path: Path
    output_dir: Path
    artifact_root: Path
    run_store_path: Path
    identity: CanonicalRunIdentity
    query_artifact_path: Path | None = None
    reuse_result_root: str = ""
    reuse_run_id: str = ""


def put_or_validate_json(
    artifact_store: ArtifactStore,
    relative_path: str,
    payload: Mapping[str, Any],
) -> ArtifactRef:
    """Publish a canonical JSON artifact or verify byte-exact equality if already present."""
    expected = canonical_json_bytes(payload) + b"\n"
    target = artifact_store.root / relative_path
    if target.is_file():
        actual = target.read_bytes()
        if actual != expected:
            raise CanonicalLauncherError(f"immutable canonical artifact differs: {relative_path}")
        return ArtifactRef(
            path=relative_path,
            sha256=sha256_bytes(actual),
            size=len(actual),
            media_type="application/json",
        )
    return artifact_store.put_json(relative_path, payload)


def write_selection_artifacts(
    artifact_store: ArtifactStore,
    *,
    identity: CanonicalRunIdentity,
    selections: Mapping[str, SelectedBenchmarkBundle],
    frozen_manifest_sha256: str,
    storage_namespace_run_id: str | None = None,
) -> ArtifactRef:
    """Write immutable per-history, per-query, and index JSON artifacts for a selection."""
    scope_run_id = str(storage_namespace_run_id or identity.run_id)
    all_histories = sorted(
        (
            (source_id, history)
            for source_id, bundle in selections.items()
            for history in bundle.histories
        ),
        key=lambda item: item[1].history_id,
    )
    sample_ids = {
        history.history_id: index for index, (_source_id, history) in enumerate(all_histories)
    }
    history_paths: dict[str, str] = {}
    query_paths: dict[str, str] = {}

    for source_id, history in all_histories:
        rel_history_path = history_artifact_path(history.history_id)
        history_paths[history.history_id] = rel_history_path
        matching_queries = [
            {"query_id": query.query_id, "answer_session_ids": query.answer_session_ids}
            for query in selections[source_id].queries
            if query.history_id == history.history_id
        ]
        put_or_validate_json(
            artifact_store,
            rel_history_path,
            {
                "schema_version": 2,
                "source_id": source_id,
                "context_profile_id": history.context_profile_id,
                "sample_id": sample_ids[history.history_id],
                "runtime_scope": {
                    "org": f"eval:{scope_run_id}:{history.scope_org}",
                    "user": history.scope_user,
                },
                "history": snapshot_value(history),
                "queries": matching_queries,
            },
        )

    for source_id, bundle in selections.items():
        for query in bundle.queries:
            rel_query_path = query_artifact_path(query.query_id)
            query_paths[query.query_id] = rel_query_path
            put_or_validate_json(
                artifact_store,
                rel_query_path,
                {
                    "schema_version": 2,
                    "source_id": source_id,
                    "history_id": query.history_id,
                    "context_profile_id": bundle.context_profile.profile_id,
                    "query": snapshot_value(query),
                },
            )

    source_summaries = {
        source_id: {
            "source_version": bundle.source_version,
            "mapping_version": bundle.mapping_version,
            "context_profile_id": bundle.context_profile.profile_id,
            "history_count": len(bundle.histories),
            "query_count": len(bundle.queries),
            "qa_prompt_profile_ids": sorted(
                {query.evaluation.qa_prompt_profile_id for query in bundle.queries}
            ),
            "diagnostics": snapshot_value(bundle.diagnostics),
        }
        for source_id, bundle in sorted(selections.items())
    }
    return put_or_validate_json(
        artifact_store,
        selection_index_path(),
        {
            "schema_version": 1,
            "run_id": identity.run_id,
            "attempt_id": identity.attempt_id,
            "method_fingerprint": identity.method_fingerprint,
            "deployment_id": identity.deployment_id,
            "frozen_manifest_sha256": frozen_manifest_sha256,
            "selection_digest": selection_digest(selections),
            "query_manifest_sha256": query_manifest_sha256(selections),
            "source_summaries": source_summaries,
            "history_paths": history_paths,
            "query_paths": query_paths,
            "history_sample_ids": sample_ids,
        },
    )


def load_reused_history_snapshot(
    reused_history_store_dir: str | Path | None,
) -> HistoryStoreSnapshot | None:
    """Load a sealed history-store snapshot manifest when reuse is configured."""
    if not reused_history_store_dir:
        return None
    return load_snapshot_manifest(reused_history_store_dir)


def resolve_storage_namespace_run_id(
    identity: CanonicalRunIdentity,
    reused_snapshot: HistoryStoreSnapshot | None,
) -> str:
    """Return the run ID governing backend storage namespaces (source run when reusing)."""
    if reused_snapshot is not None:
        return reused_snapshot.source_run_id
    return identity.run_id


def bootstrap_canonical_run(request: BootstrapRunRequest) -> CanonicalPreparation:
    """Register run, freeze selection artifacts, enqueue DAG jobs, and materialize reuse."""
    request.run_store.register_run(
        request.identity.run_id,
        request.identity.method_fingerprint,
        request.identity.deployment_id,
        request.identity.attempt_id,
        status="running",
    )
    namespace_run_id = (
        request.reused_snapshot.source_run_id if request.reused_snapshot is not None else None
    )
    ref = write_selection_artifacts(
        request.artifact_store,
        identity=request.identity,
        selections=request.selections,
        frozen_manifest_sha256=request.frozen_manifest_sha256,
        storage_namespace_run_id=namespace_run_id,
    )
    artifacts = load_selection_index(request.artifact_store, ref)
    enqueued = 0
    for bundle in request.selections.values():
        enqueued += request.scheduler.enqueue_bundle(bundle)
    if request.reused_snapshot is not None:
        source_by_history = {
            history.history_id: source_id
            for source_id, bundle in request.selections.items()
            for history in bundle.histories
        }
        materialize_reused_history_builds(
            request.reused_snapshot,
            MaterializeReusedBuildsRequest(
                run_id=request.identity.run_id,
                experiment_root=request.experiment_root,
                artifact_root=request.artifact_store.root,
                job_store=request.job_store,
                source_by_history=source_by_history,
            ),
        )
    return CanonicalPreparation(artifacts=artifacts, enqueued=enqueued)


def build_job_environment(spec: JobEnvironmentSpec) -> dict[str, str]:
    """Derive deterministic, run-isolated Redis/ES/Milvus environment variables for a history."""
    digest = sha256_bytes(spec.history_id.encode("utf-8"))
    run_digest = sha256_bytes(spec.run_id.encode("utf-8"))
    name = f"canon_{run_digest[:10]}_{digest[:10]}"
    redis_host = os.getenv("REDIS_HOST", "").strip() or "127.0.0.1"
    redis_port = os.getenv("REDIS_PORT", "6379")
    es_hosts = os.getenv("ES_HOSTS", "").strip() or os.getenv("ES_URL", "").strip()
    milvus_env_key = "MILVUS_LOW" if int(digest[:2], 16) % 2 == 0 else "MILVUS_HIGH"
    milvus_uri = os.getenv(milvus_env_key, "")
    environment = {
        "REDIS_URL": f"redis://{redis_host}:{redis_port}/{int(digest[2:4], 16) % 16}",
        "ES_HOSTS": es_hosts,
        "ES_URL": es_hosts,
        "ES_FULLTEXT_INDEX": f"{name}_l2",
        "ES_FULLTEXT_INDEX_L0": f"{name}_l0",
        "ES_FULLTEXT_INDEX_L1": f"{name}_l1",
        "MEM_EVAL_MILVUS_URI": milvus_uri,
        "MEM_EVAL_MILVUS_COLLECTION": f"{name}_l2",
        "MEM_EVAL_MILVUS_COLLECTION_L0": f"{name}_l0",
        "MEM_EVAL_MILVUS_COLLECTION_L1": f"{name}_l1",
        "LME_AUDIT_SAMPLE": f"h{spec.sample_id:05d}/{spec.attempt}",
        "CANONICAL_SAMPLE_ID": str(spec.sample_id),
        "CANONICAL_HISTORY_ID": spec.history_id,
    }
    if os.getenv("MINI8_SDK_PROFILE") == "1":
        redis_base = urlsplit(os.environ["MINI8_SDK_REDIS"])
        database = redis_base.path.strip("/") or str(int(digest[2:4], 16) % 16)
        environment["REDIS_URL"] = f"{redis_base.scheme}://{redis_base.netloc}/{database}"
        for key in _SDK_PREFIX_KEYS:
            prefix = os.getenv("MINI8_PREFIX_" + key)
            if prefix:
                environment[key] = f"{prefix}_{environment[key]}"
    return environment


def build_worker_command(ctx: JobCommandContext) -> list[str]:
    """Assemble the CLI command list for executing a canonical history/query worker job."""
    command = [
        *ctx.job_worker_command,
        ctx.job.kind,
        "--job-file",
        str(ctx.job_file),
        "--history-artifact",
        str(ctx.history_artifact_path),
        "--output-dir",
        str(ctx.output_dir),
        "--artifact-root",
        str(ctx.artifact_root),
        "--memory-config",
        os.environ["CANONICAL_MEMORY_CONFIG"],
        "--run-store",
        str(ctx.run_store_path),
        "--run-id",
        ctx.identity.run_id,
        "--method-fingerprint",
        ctx.identity.method_fingerprint,
        "--attempt",
        str(ctx.job.lease_epoch),
    ]
    if ctx.job.kind == "query_eval" and ctx.query_artifact_path is not None:
        command.extend(["--query-artifact", str(ctx.query_artifact_path)])
    if ctx.reuse_result_root:
        command.extend(
            [
                "--reuse-result-root",
                ctx.reuse_result_root,
                "--reuse-run-id",
                ctx.reuse_run_id,
            ]
        )
    sut_config = os.environ.get("CANONICAL_SUT_CONFIG")
    if sut_config:
        command.extend(["--sut-config", sut_config])
    evaluator_config = os.environ.get("CANONICAL_EVALUATOR_CONFIG")
    if evaluator_config:
        command.extend(["--evaluator-config", evaluator_config])
    return command


def release_milvus_enabled() -> bool:
    """Return True unless ``CANONICAL_RELEASE_MILVUS_COLLECTIONS`` explicitly disables release."""
    raw = os.getenv("CANONICAL_RELEASE_MILVUS_COLLECTIONS", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


class MilvusCollectionReleaser:
    """Losslessly load and unload settled history Milvus collections in QueryNode RAM."""

    def __init__(self, client_factory: Callable[[str], Any] | None = None) -> None:
        self._client_factory = client_factory
        self._lock = threading.Lock()
        self._clients: dict[str, Any] = {}

    def _get_client(self, uri: str) -> Any:
        client = self._clients.get(uri)
        if client is not None:
            return client
        if self._client_factory is not None:
            client = self._client_factory(uri)
        else:
            from pymilvus import MilvusClient

            client = MilvusClient(uri=uri)
        self._clients[uri] = client
        return client

    def _apply_collection_op(
        self,
        uri: str,
        collections: Sequence[str],
        *,
        method_name: str,
        verb: str,
    ) -> list[str]:
        if not uri.startswith(("http://", "https://")):
            return []
        unique = tuple(dict.fromkeys(name for name in collections if name))
        if not unique:
            return []
        affected: list[str] = []
        with self._lock:
            client = self._get_client(uri)
            has_collection = getattr(client, "has_collection", None)
            operation = getattr(client, method_name, None)
            if not callable(operation):
                return []
            for name in unique:
                try:
                    if callable(has_collection) and not has_collection(collection_name=name):
                        continue
                    operation(collection_name=name)
                    affected.append(name)
                except Exception as exc:
                    if "collection not found" in str(exc).lower():
                        continue
                    logger.warning(
                        "Failed to %s Milvus collection %s at %s: %s",
                        verb,
                        name,
                        uri,
                        exc,
                    )
        return affected

    def release(self, uri: str, collections: Sequence[str]) -> list[str]:
        """Release existing Milvus collections from QueryNode memory."""
        return self._apply_collection_op(
            uri,
            collections,
            method_name="release_collection",
            verb="release",
        )

    def ensure_loaded(self, uri: str, collections: Sequence[str]) -> list[str]:
        """Load existing Milvus collections into QueryNode memory before querying."""
        return self._apply_collection_op(
            uri,
            collections,
            method_name="load_collection",
            verb="load",
        )

    def close(self) -> None:
        """Close all cached Milvus client handles."""
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                with suppress(Exception):
                    close_fn()


__all__ = [
    "BootstrapRunRequest",
    "CanonicalPreparation",
    "JobCommandContext",
    "JobEnvironmentSpec",
    "MilvusCollectionReleaser",
    "bootstrap_canonical_run",
    "build_job_environment",
    "build_worker_command",
    "load_reused_history_snapshot",
    "put_or_validate_json",
    "release_milvus_enabled",
    "resolve_storage_namespace_run_id",
    "write_selection_artifacts",
]
