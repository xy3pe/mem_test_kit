"""Verify frozen source inputs and exercise native SUTs through canonical workers."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.contracts.benchmark import SelectedBenchmarkBundle
from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.common.hashing import sha256_file
from mem_eval.engine.launcher.launcher import CanonicalLauncher, CanonicalLauncherConfig
from mem_eval.engine.launcher.manifest import (
    CanonicalRunIdentity,
    CanonicalSourcePaths,
    build_daily_source_registry,
    materialize_daily_selection,
    query_manifest_sha256,
    selection_digest,
    smoke_selection,
)
from mem_eval.engine.sut_config import load_sut_config
from mem_eval.metrics import mem0_longmemeval_prompt
from mem_eval.model_access.dataset_protocols import (
    beam,
    locomo_refined,
    longmemeval,
    personamem,
    qa_prompt_profiles,
)
from mem_eval.storage.artifact_store import ArtifactStore
from mem_eval.storage.run_store import RunStore
from mem_eval.sut.factory import build_memory_sut
from mem_eval.sut.observer import snapshot_value

_PROMPT_MODULES = (
    qa_prompt_profiles,
    longmemeval,
    locomo_refined,
    personamem,
    beam,
    mem0_longmemeval_prompt,
)
_PKG_ROOT = Path(__file__).resolve().parents[2]
_REPO_ROOT = _PKG_ROOT.parent


@dataclass(frozen=True)
class NativeSmokeRequest:
    """Inputs for running an isolated four-source native-SUT canonical smoke test."""

    source_state: Path
    data_root: Path
    sut_config: Path
    memory_config: Path
    evaluator_config: Path
    output: Path
    history_events: int
    job_worker_command: Sequence[str] | None = None


def _load_frozen_entries(
    artifact_root: Path, entries: Mapping[str, str], field_name: str
) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for identity, relative in entries.items():
        path = (artifact_root / relative).resolve()
        if artifact_root not in path.parents:
            raise ValueError("source benchmark path escapes artifact root")
        row = json.loads(path.read_text(encoding="utf-8"))
        value = row[field_name]
        if value[f"{field_name}_id"] != identity:
            raise ValueError("source benchmark identity differs")
        grouped.setdefault(row["source_id"], []).append(value)
    return grouped


def load_source_selections(
    state_root: Path, data_root: Path
) -> tuple[dict[str, SelectedBenchmarkBundle], dict[str, Any]]:
    """Reconstruct exactly the sealed benchmark, without reading any QA output."""
    resolved = state_root.resolve()
    artifact_root = resolved / "artifacts"
    index = json.loads((artifact_root / "canonical/selection.json").read_text(encoding="utf-8"))
    report = json.loads((resolved / "experiment/report.json").read_text(encoding="utf-8"))
    if (
        canonical_sha256({k: v for k, v in report.items() if k != "report_content_sha256"})
        != report["report_content_sha256"]
    ):
        raise ValueError("source canonical report content hash differs")
    histories = _load_frozen_entries(artifact_root, index["history_paths"], "history")
    queries = _load_frozen_entries(artifact_root, index["query_paths"], "query")
    arm = resolved.parent
    manifest_path, sampling_path = (
        arm / "selection-manifest.json",
        arm / "sampling.daily-v1-aml.yml",
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    cfg_ok = sha256_file(sampling_path) == manifest["config_sha256"]
    if not cfg_ok or sha256_file(manifest_path) != index["frozen_manifest_sha256"]:
        raise ValueError("frozen sampling config or manifest hash differs")
    paths = CanonicalSourcePaths(
        data_root / "longmemeval/longmemeval_s_cleaned.json",
        data_root / "locomo-refined/data/public/questions.jsonl",
        data_root / "locomo-refined/data/public/conversations.jsonl",
        data_root / "PersonaMem-v2-hf",
        data_root / "beam/data/100K-00000-of-00001.parquet",
    )
    selections = materialize_daily_selection(
        sampling_config=yaml.safe_load(sampling_path.read_text(encoding="utf-8")),
        source_registry=build_daily_source_registry(
            paths,
            manifest["raw_inputs"],
            longmemeval_granularity=manifest.get("longmemeval_granularity", "turn"),
        ),
        frozen_manifest=manifest,
    )
    if selection_digest(selections) != index["selection_digest"]:
        raise ValueError("source selection digest differs")
    if query_manifest_sha256(selections) != index["query_manifest_sha256"]:
        raise ValueError("source query manifest differs")
    act_h = {h.history_id: snapshot_value(h) for b in selections.values() for h in b.histories}
    if act_h != {h["history_id"]: h for rows in histories.values() for h in rows}:
        raise ValueError("materialized history differs from A/B/C frozen content")
    act_q = {q.query_id: snapshot_value(q) for b in selections.values() for q in b.queries}
    if act_q != {q["query_id"]: q for rows in queries.values() for q in rows}:
        raise ValueError("materialized query differs from A/B/C frozen content")
    return selections, index


def _verify_qa_parity(source_state: Path, memory_config: Path) -> None:
    identity = json.loads((source_state.parent / "identity.json").read_text(encoding="utf-8"))
    qa_models = identity["method_manifest"]["chat_models"]
    for role in ("answer", "judge"):
        info = qa_models[role]
        if info["model"] != "GLM-5.2" or info["parameters"].get("thinking") != "disabled":
            raise ValueError("source Answer/Judge model or thinking differs")
    source_cfg = source_state.parent / "deployment/evaluation/configs/longmemeval_0804.yml"
    if sha256_file(memory_config) != sha256_file(source_cfg):
        raise ValueError("smoke QA config differs from A/B/C")
    deployment_root = source_state.parent / "deployment"
    for module in _PROMPT_MODULES:
        current = Path(str(module.__file__)).resolve()
        rel_v2 = current.relative_to(_REPO_ROOT)
        candidate = deployment_root / rel_v2
        if not candidate.is_file():
            candidate = deployment_root / "evaluation" / current.relative_to(_PKG_ROOT)
        if current.read_bytes() != candidate.read_bytes():
            raise ValueError(f"Answer/Judge prompt code differs from A/B/C: {rel_v2}")


def _build_smoke_selection(
    selections: Mapping[str, SelectedBenchmarkBundle], history_events: int
) -> dict[str, SelectedBenchmarkBundle]:
    selected: dict[str, SelectedBenchmarkBundle] = {}
    for source_id, bundle in selections.items():
        if source_id == "personamem":
            history = sorted(bundle.histories, key=lambda item: item.history_id)[0]
            matching = [q for q in bundle.queries if q.history_id == history.history_id]
            query = sorted(matching, key=lambda item: item.query_id)[0]
            selected[source_id] = replace(
                bundle,
                histories=(replace(history, events=history.events[:history_events]),),
                queries=(query,),
            )
        else:
            selected.update(
                smoke_selection(
                    selections, source_id=source_id, history_events=history_events, queries=1
                )
            )
    return selected


@contextmanager
def _scoped_environment(environment: Mapping[str, str]) -> Iterator[None]:
    previous = {key: os.environ.get(key) for key in environment}
    os.environ.update(environment)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def run_native_smoke(
    request: NativeSmokeRequest | None = None, **overrides: Any
) -> Mapping[str, Any]:
    """Run an isolated four-source canonical smoke run against a native HTTP SUT."""
    if request is not None and overrides:
        raise ValueError("pass either request or keyword overrides, not both")
    req = request if request is not None else NativeSmokeRequest(**overrides)
    output = req.output.resolve()
    if output.exists():
        raise ValueError("smoke output already exists; use a new isolated directory")
    selections, source_index = load_source_selections(req.source_state, req.data_root)
    _verify_qa_parity(req.source_state, req.memory_config)
    sut = load_sut_config(req.sut_config)
    build_memory_sut(sut).close()
    selected = _build_smoke_selection(selections, req.history_events)
    sut_snap = snapshot_value(sut.spec)
    identity = CanonicalRunIdentity(
        f"native_smoke_{sut.spec.kind}_{output.name}",
        "1",
        canonical_sha256(
            {
                "sut": sut_snap,
                "selection": selection_digest(selected),
                "qa_source": source_index["method_fingerprint"],
            }
        ),
        canonical_sha256({"sut": sut_snap, "mode": "isolated-native-smoke"}),
    )
    output.mkdir(parents=True)
    eval_hashes = {
        str(p.relative_to(_PKG_ROOT)): sha256_file(p) for p in sorted(_PKG_ROOT.rglob("*.py"))
    }
    proof_path = output / "source-proof.json"
    atomic_write_json(
        proof_path,
        {
            "run_type": "isolated-smoke",
            "sut": sut_snap,
            "source_state": str(req.source_state.resolve()),
            "source_selection_digest": source_index["selection_digest"],
            "source_query_manifest_sha256": source_index["query_manifest_sha256"],
            "full_history_count": sum(len(b.histories) for b in selections.values()),
            "full_query_count": sum(len(b.queries) for b in selections.values()),
            "smoke_history_events": req.history_events,
            "smoke_query_ids": [q.query_id for b in selected.values() for q in b.queries],
            "memory_config_sha256": sha256_file(req.memory_config),
            "evaluator_config_sha256": sha256_file(req.evaluator_config),
            "evaluation_sources_sha256": canonical_sha256(eval_hashes),
        },
    )
    environment = {
        "PYTHONPATH": str(_REPO_ROOT),
        "CANONICAL_SUT_CONFIG": str(req.sut_config.resolve()),
        "CANONICAL_EVALUATOR_CONFIG": str(req.evaluator_config.resolve()),
        "CANONICAL_MEMORY_CONFIG": str(req.memory_config.resolve()),
        "CANONICAL_FEATURE_ARM": sut.spec.kind,
        "DEPLOYMENT_ID": identity.deployment_id,
        "ANSWER_JUDGE_MODEL": "GLM-5.2",
        "ANSWER_JUDGE_THINKING_ENABLED": "false",
        "ANSWER_JUDGE_REASONING_EFFORT": "",
        "ANSWER_MAX_TOKENS": "16384",
        "JUDGE_MAX_TOKENS": "4096",
    }
    worker_cmd = (
        tuple(req.job_worker_command)
        if req.job_worker_command is not None
        else (sys.executable, "-m", "mem_eval.engine.workers.canonical_worker")
    )
    with _scoped_environment(environment):
        launcher = CanonicalLauncher(
            CanonicalLauncherConfig(
                identity,
                RunStore(output / "state/run-store.sqlite3"),
                ArtifactStore(output / "state/artifacts"),
                output / "state/experiment",
                selected,
                source_index["frozen_manifest_sha256"],
                worker_cmd,
                1,
                1800,
                0.1,
            )
        )
        launcher.prepare()
        result = launcher.run()
    return {
        "complete": result.complete,
        "report_json": result.report_json,
        "source_proof": str(proof_path),
    }


__all__ = ["NativeSmokeRequest", "load_source_selections", "run_native_smoke"]
