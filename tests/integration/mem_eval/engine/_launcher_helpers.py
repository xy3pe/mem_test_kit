"""Shared offline fixtures and Jiuwen runtime stubs for canonical launcher integration tests."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import types
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from mem_eval.common.contracts.benchmark import (
    ContextProfile,
    EvaluationSpec,
    HistoryCase,
    HistoryEvent,
    QueryCase,
    ResponseContract,
    SelectedBenchmarkBundle,
    SelectionDiagnostics,
    TaskFamily,
)
from mem_eval.common.contracts.qa_prompt_profiles import DAILY_NATIVE_PROFILE_ID
from mem_eval.engine.launcher import (
    CanonicalLauncher,
    CanonicalLauncherConfig,
    CanonicalRunIdentity,
)
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.observer import snapshot_value

REPO_ROOT = Path(__file__).resolve().parents[4]
LONGMEMEVAL_BASE_CONFIG = REPO_ROOT / "configs/suites/longmemeval_0804.yml"
EVALUATOR_COMPARISON_CONFIG = REPO_ROOT / "configs/suites/evaluator.comparison.yml"

_ENV_VAR_RX = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def make_selection(source_id: str) -> SelectedBenchmarkBundle:
    """Build a minimal deterministic single-history, single-query benchmark bundle."""
    history_id = f"{source_id}:h1"
    event = HistoryEvent(
        event_id=f"{history_id}:e1",
        turn_id="e1",
        session_id=f"{source_id}:s1",
        role="user",
        content="Ada traveled to the French capital.",
        timestamp="2024-01-01T00:00:00+00:00",
    )
    history = HistoryCase(
        history_id=history_id,
        dataset_id=source_id,
        source_version="source-v1",
        context_profile_id="full",
        scope_org=source_id,
        scope_user=history_id,
        events=(event,),
    )
    query = QueryCase(
        query_id=f"{source_id}:q1",
        history_id=history_id,
        question="Where did Ada travel?",
        canonical_family=TaskFamily.SINGLE_FACT_RECALL,
        raw_family="single_fact_recall",
        response_contract=ResponseContract.OPEN_ENDED,
        evaluation=EvaluationSpec(
            profile_id="fixture-v1",
            qa_prompt_profile_id=DAILY_NATIVE_PROFILE_ID,
            reference_answers=("Paris",),
        ),
        evidence_event_ids=(event.event_id,),
        answer_session_ids=(event.session_id,),
    )
    counts = {"single_fact_recall": 1}
    return SelectedBenchmarkBundle(
        source_id=source_id,
        source_version="source-v1",
        mapping_version="mapping-v1",
        context_profile=ContextProfile("full", "full", None),
        sampling_algorithm_version="query-first-balanced-v2",
        histories=(history,),
        queries=(query,),
        diagnostics=SelectionDiagnostics(
            requested_query_count_by_family=counts,
            eligible_query_count_by_family=counts,
            actual_query_count_by_family=counts,
            candidate_history_count_by_family=counts,
            selected_history_count_by_family=counts,
            selected_history_count=1,
            history_reuse_count=0,
            sampling_algorithm_version="query-first-balanced-v2",
            mapping_version="mapping-v1",
            context_profile_id="full",
            random_tie_break_digest="a" * 64,
        ),
    )


def make_identity(
    *,
    run_id: str = "run-1",
    attempt_id: str = "1",
    method_fingerprint: str = "b" * 64,
    deployment_id: str = "deployment-1",
) -> CanonicalRunIdentity:
    """Create a canonical run identity fixture."""
    return CanonicalRunIdentity(
        run_id=run_id,
        attempt_id=attempt_id,
        method_fingerprint=method_fingerprint,
        deployment_id=deployment_id,
    )


def make_launcher(
    experiment_root: Path,
    run_store: RunStore,
    artifact_store: ArtifactStore,
    selections: Mapping[str, SelectedBenchmarkBundle],
    **overrides: Any,
) -> CanonicalLauncher:
    """Create a ``CanonicalLauncher`` via ``CanonicalLauncherConfig``."""
    defaults: dict[str, Any] = {
        "identity": make_identity(),
        "frozen_manifest_sha256": "c" * 64,
        "job_worker_command": ("python", "worker.py"),
        "workers": 1,
        "lease_seconds": 30.0,
        "poll_seconds": 0.05,
    }
    defaults.update(overrides)
    return CanonicalLauncher(
        CanonicalLauncherConfig(
            run_store=run_store,
            artifact_store=artifact_store,
            experiment_root=experiment_root,
            selections=selections,
            **defaults,
        )
    )


def write_minimal_sut_config(path: Path) -> Path:
    """Write a minimal valid Jiuwen SUT comparison YAML config for offline tests."""
    path.write_text(
        "schema_version: 1\n"
        "sut:\n"
        "  kind: jiuwen\n"
        "  repository: fixture\n"
        f"  commit: {'a' * 40}\n"
        "  adapter_contract: mem-eval-sut-v1\n"
        f"  semantic_config_sha256: {'b' * 64}\n"
        "runtime:\n"
        "  transport: http\n"
        "  base_url: http://127.0.0.1:1\n"
        "  token_env: MEM_EVAL_SUT_TOKEN\n"
        "  timeout_seconds: 1\n",
        encoding="utf-8",
    )
    return path


@dataclass(frozen=True)
class QueryJobFixtureSpec:
    """Inputs for materializing canonical query-eval worker test fixtures."""

    source_id: str
    history: HistoryCase
    query: QueryCase
    sample_id: int
    runtime_org: str
    runtime_user: str
    build_payload: Mapping[str, Any]
    build_relpath: str
    run_id: str


def write_query_job_inputs(root: Path, spec: QueryJobFixtureSpec) -> types.SimpleNamespace:
    """Materialize history/query/job/build/sut files and return worker args namespace."""
    history_path = root / "history.json"
    query_path = root / "query.json"
    job_path = root / "job.json"
    history_path.write_text(
        json.dumps(
            {
                "sample_id": spec.sample_id,
                "runtime_scope": {"org": spec.runtime_org, "user": spec.runtime_user},
                "history": snapshot_value(spec.history),
            }
        ),
        encoding="utf-8",
    )
    query_path.write_text(
        json.dumps(
            {
                "source_id": spec.source_id,
                "context_profile_id": "full",
                "query": snapshot_value(spec.query),
            }
        ),
        encoding="utf-8",
    )
    job_path.write_text(
        json.dumps(
            {
                "job": {
                    "kind": "query_eval",
                    "history_id": spec.history.history_id,
                    "query_id": spec.query.query_id,
                }
            }
        ),
        encoding="utf-8",
    )
    artifact_root = root / "artifacts"
    build_path = artifact_root / spec.build_relpath
    build_path.parent.mkdir(parents=True, exist_ok=True)
    build_path.write_text(json.dumps(spec.build_payload), encoding="utf-8")
    sut_config_path = write_minimal_sut_config(root / "sut.yml")
    return types.SimpleNamespace(
        history_artifact=str(history_path),
        query_artifact=str(query_path),
        artifact_root=str(artifact_root),
        output_dir=str(root / "output"),
        job_file=str(job_path),
        memory_config=str(root / "memory.yml"),
        sut_config=str(sut_config_path),
        evaluator_config=str(EVALUATOR_COMPARISON_CONFIG),
        run_id=spec.run_id,
        method_fingerprint="a" * 64,
        attempt="1",
    )


def _expand_env_tokens(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV_VAR_RX.sub(
            lambda m: os.environ.get(m.group(1), m.group(2) if m.group(2) is not None else ""),
            value,
        )
    if isinstance(value, dict):
        return {key: _expand_env_tokens(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env_tokens(item) for item in value]
    return value


def _offline_load_yaml_layer(path: str | Path) -> dict[str, Any]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    expanded = _expand_env_tokens(raw)
    if not isinstance(expanded, dict):
        raise ValueError("memory config layer must be a mapping")
    return expanded


def _offline_load_schema_types(schema_path: Path) -> list[Any]:
    parsed = json.loads(schema_path.read_text(encoding="utf-8"))
    return list(parsed) if isinstance(parsed, list) else []


def _has_jiuwen_memory() -> bool:
    return importlib.util.find_spec("jiuwen_memory") is not None


@contextmanager
def jiuwen_config_runtime() -> Iterator[None]:
    """Use real ``jiuwen_memory`` when installed, else offline YAML/schema adapters."""
    if _has_jiuwen_memory() and importlib.util.find_spec("jiuwen_memory_entry") is not None:
        yield
        return
    with (
        patch(
            "mem_eval.engine.jiuwen_config._load_schema_types",
            side_effect=_offline_load_schema_types,
        ),
        patch(
            "mem_eval.engine.jiuwen_config._load_yaml_layer",
            side_effect=_offline_load_yaml_layer,
        ),
        patch(
            "mem_eval.engine.jiuwen_config._build_jiuwen_config",
            side_effect=lambda payload: payload,
        ),
    ):
        yield


@dataclass(frozen=True)
class _StubContext:
    scope: Any
    extensions: Mapping[str, Any]


class _StubDisclosureLevel(str, Enum):
    L0 = "L0"
    L1 = "L1"
    L2 = "L2"


@contextmanager
def jiuwen_search_types() -> Iterator[None]:
    """Provide ``Context`` and ``DisclosureLevel`` when ``jiuwen_memory`` is not installed."""
    if _has_jiuwen_memory():
        yield
        return
    pkg = types.ModuleType("jiuwen_memory")
    common_pkg = types.ModuleType("jiuwen_memory.common")
    type_def_mod = types.ModuleType("jiuwen_memory.common.type_def")
    retrieval_pkg = types.ModuleType("jiuwen_memory.retrieval")
    retrieval_types_mod = types.ModuleType("jiuwen_memory.retrieval.types")
    type_def_mod.Context = _StubContext  # type: ignore[attr-defined]
    retrieval_types_mod.DisclosureLevel = _StubDisclosureLevel  # type: ignore[attr-defined]
    modules = {
        "jiuwen_memory": pkg,
        "jiuwen_memory.common": common_pkg,
        "jiuwen_memory.common.type_def": type_def_mod,
        "jiuwen_memory.retrieval": retrieval_pkg,
        "jiuwen_memory.retrieval.types": retrieval_types_mod,
    }
    with patch.dict(sys.modules, modules):
        yield
