"""Verify frozen source inputs and exercise native SUTs through canonical workers."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from ..contracts.specs import canonical_sha256
from ..storage.artifact_store import ArtifactStore
from ..storage.run_store import RunStore
from ..sut.factory import build_memory_sut
from ..sut.observer import snapshot_value
from .canonical_launcher import (
    CanonicalLauncher, CanonicalRunIdentity,
    query_manifest_sha256, selection_digest, smoke_selection,
)
from .sut_config import load_sut_config


def load_source_selections(state_root: Path, data_root: Path) -> tuple[dict, dict]:
    """Reconstruct exactly the sealed benchmark, without reading any QA output."""
    state_root = state_root.resolve()
    artifact_root = state_root / "artifacts"
    index = json.loads((artifact_root / "canonical/selection.json").read_text())
    report = json.loads((state_root / "experiment/report.json").read_text())
    content_hash = report.pop("report_content_sha256")
    if canonical_sha256(report) != content_hash:
        raise ValueError("source canonical report content hash differs")
    histories: dict[str, list] = {}
    queries: dict[str, list] = {}
    for entries, field, output in ((index["history_paths"], "history", histories), (index["query_paths"], "query", queries)):
        for identity, relative in entries.items():
            path = (artifact_root / relative).resolve()
            if artifact_root not in path.parents:
                raise ValueError("source benchmark path escapes artifact root")
            row = json.loads(path.read_text())
            value = row[field]
            if value[f"{field}_id"] != identity:
                raise ValueError("source benchmark identity differs")
            output.setdefault(row["source_id"], []).append(value)
    from .canonical_launcher import build_daily_source_registry, materialize_daily_selection, CanonicalSourcePaths
    import yaml
    arm = state_root.parent
    manifest_path = arm / "selection-manifest.json"
    manifest = json.loads(manifest_path.read_text())
    sampling_path = arm / "sampling.daily-v1-aml.yml"
    if (
        hashlib.sha256(sampling_path.read_bytes()).hexdigest() != manifest["config_sha256"]
        or hashlib.sha256(manifest_path.read_bytes()).hexdigest() != index["frozen_manifest_sha256"]
    ):
        raise ValueError("frozen sampling config or manifest hash differs")
    paths = CanonicalSourcePaths(
        data_root / "longmemeval/longmemeval_s_cleaned.json",
        data_root / "locomo-refined/data/public/questions.jsonl",
        data_root / "locomo-refined/data/public/conversations.jsonl",
        data_root / "PersonaMem-v2-hf",
        data_root / "beam/data/100K-00000-of-00001.parquet",
    )
    selections = materialize_daily_selection(
        sampling_config=yaml.safe_load(sampling_path.read_text()),
        source_registry=build_daily_source_registry(paths, manifest["raw_inputs"],
            longmemeval_granularity=manifest.get("longmemeval_granularity", "turn")),
        frozen_manifest=manifest,
    )
    if selection_digest(selections) != index["selection_digest"]:
        raise ValueError("source selection digest differs")
    if query_manifest_sha256(selections) != index["query_manifest_sha256"]:
        raise ValueError("source query manifest differs")
    actual_histories = {h.history_id: snapshot_value(h) for bundle in selections.values() for h in bundle.histories}
    expected_histories = {h["history_id"]: h for rows in histories.values() for h in rows}
    if actual_histories != expected_histories:
        raise ValueError("materialized history differs from A/B/C frozen content")
    actual_queries = {q.query_id: snapshot_value(q) for bundle in selections.values() for q in bundle.queries}
    if actual_queries != {q["query_id"]: q for rows in queries.values() for q in rows}:
        raise ValueError("materialized query differs from A/B/C frozen content")
    return selections, index


def run_native_smoke(*, source_state: Path, data_root: Path, sut_config: Path, memory_config: Path,
                     evaluator_config: Path, output: Path, history_events: int) -> Mapping:
    """An isolated four-source canonical run, using the real service and QA models."""
    output = output.resolve()
    if output.exists():
        raise ValueError("smoke output already exists; use a new isolated directory")
    selections, source_index = load_source_selections(source_state, data_root)
    source_identity = json.loads((source_state.parent / "identity.json").read_text())
    qa_models = source_identity["method_manifest"]["chat_models"]
    for role in ("answer", "judge"):
        if qa_models[role]["model"] != "GLM-5.2" or qa_models[role]["parameters"].get("thinking") != "disabled":
            raise ValueError("source Answer/Judge model or thinking differs")
    if hashlib.sha256(memory_config.read_bytes()).hexdigest() != hashlib.sha256((source_state.parent / "deployment/evaluation/configs/longmemeval_0804.yml").read_bytes()).hexdigest():
        raise ValueError("smoke QA config differs from A/B/C")
    from ..model_access.dataset_protocols import qa_prompt_profiles
    from ..model_access.dataset_protocols import longmemeval, locomo_refined, personamem, beam
    from ..metrics import mem0_longmemeval_prompt
    for module in (qa_prompt_profiles, longmemeval, locomo_refined, personamem, beam, mem0_longmemeval_prompt):
        current = Path(module.__file__)
        relative = current.relative_to(Path(__file__).parents[2])
        source = source_state.parent / "deployment" / relative
        if current.read_bytes() != source.read_bytes():
            raise ValueError(f"Answer/Judge prompt code differs from A/B/C: {relative}")
    sut = load_sut_config(sut_config)
    client = build_memory_sut(sut)
    client.close()
    selected = {}
    for source in selections:
        if source == "personamem":
            bundle = selections[source]
            history = sorted(bundle.histories, key=lambda item: item.history_id)[0]
            query = sorted((q for q in bundle.queries if q.history_id == history.history_id), key=lambda item: item.query_id)[0]
            selected[source] = replace(bundle, histories=(replace(history, events=history.events[:history_events]),), queries=(query,))
        else:
            selected.update(smoke_selection(selections, source_id=source, history_events=history_events, queries=1))
    identity = CanonicalRunIdentity(
        "native_smoke_" + sut.spec.kind + "_" + output.name, "1",
        canonical_sha256({"sut": snapshot_value(sut.spec), "selection": selection_digest(selected),
                          "qa_source": source_index["method_fingerprint"]}),
        canonical_sha256({"sut": snapshot_value(sut.spec), "mode": "isolated-native-smoke"}),
    )
    output.mkdir(parents=True)
    evidence = {
        "run_type": "isolated-smoke", "sut": snapshot_value(sut.spec),
        "source_state": str(source_state.resolve()),
        "source_selection_digest": source_index["selection_digest"],
        "source_query_manifest_sha256": source_index["query_manifest_sha256"],
        "full_history_count": sum(len(bundle.histories) for bundle in selections.values()),
        "full_query_count": sum(len(bundle.queries) for bundle in selections.values()),
        "smoke_history_events": history_events,
        "smoke_query_ids": [q.query_id for bundle in selected.values() for q in bundle.queries],
        "memory_config_sha256": hashlib.sha256(memory_config.read_bytes()).hexdigest(),
        "evaluator_config_sha256": hashlib.sha256(evaluator_config.read_bytes()).hexdigest(),
        "evaluation_sources_sha256": canonical_sha256({
            str(path.relative_to(Path(__file__).parents[1])): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in Path(__file__).parents[1].rglob("*.py")
        }),
    }
    (output / "source-proof.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")
    # Scoped environment, shared with the actual canonical subprocess workers.
    environment = {
        "PYTHONPATH": str(Path(__file__).parents[2]),
        "CANONICAL_SUT_CONFIG": str(sut_config.resolve()),
        "CANONICAL_EVALUATOR_CONFIG": str(evaluator_config.resolve()),
        "CANONICAL_MEMORY_CONFIG": str(memory_config.resolve()),
        "CANONICAL_FEATURE_ARM": sut.spec.kind, "DEPLOYMENT_ID": identity.deployment_id,
        "ANSWER_JUDGE_MODEL": "GLM-5.2", "ANSWER_JUDGE_THINKING_ENABLED": "false",
        "ANSWER_JUDGE_REASONING_EFFORT": "", "ANSWER_MAX_TOKENS": "16384", "JUDGE_MAX_TOKENS": "4096",
    }
    @contextmanager
    def runtime_environment():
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
    with runtime_environment():
        launcher = CanonicalLauncher(
            identity=identity, run_store=RunStore(output / "state/run-store.sqlite3"),
            artifact_store=ArtifactStore(output / "state/artifacts"),
            experiment_root=output / "state/experiment", selections=selected,
            frozen_manifest_sha256=source_index["frozen_manifest_sha256"],
            job_worker_command=(sys.executable, str(Path(__file__).parents[1] / "scripts/canonical_job_worker.py")),
            workers=1, lease_seconds=1800, poll_seconds=0.1,
        )
        launcher.prepare()
        result = launcher.run()
    return {"complete": result.complete, "report_json": result.report_json, "source_proof": str(output / "source-proof.json")}


__all__ = ["load_source_selections", "run_native_smoke"]
