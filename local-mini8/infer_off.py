"""Run this single Top 50 arm with the pinned scheduler, public SUT and data1 cache."""
from datetime import datetime
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import sys
import uuid

BASE = Path("/Volumes/data1/agent-memory-daily-bench")
ENV = BASE / "env"
KIT = ENV / "releases/phase7-0992d55-kit"
KIT_REV = "0992d55119cdcc3cff29802aa93f794eb1aa61e9"
SUT = ENV / "sut"
SUT_REV = "c64e5644d582cde3381e38c44f1268151c6d9146"
OLD = BASE / "reports/2026-11-27-v41-mini8-warm-transport"
OUT = BASE / "reports/2026-11-27-phase7-infer-false-top50-direct"
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(KIT / "template"), str(SUT)]
os.environ.update(PYTHONPATH=os.pathsep.join(map(str, (KIT / "template", SUT))), SUT_COMMIT=SUT_REV)
from evaluation.control import canonical_launcher
from evaluation.scripts import canonical_job_worker
from evaluation.metrics import evaluation_report
from evaluation.model_access import embedding_adapter, llm_adapter
from evaluation.model_access.common_call import audit_path, append_audit, current_model_call_context
from evaluation.storage.artifact_store import ArtifactStore
from evaluation.storage.run_store import RunStore
from evaluation.sut.harness import SUTAdapter
from evaluation.contracts.specs import canonical_sha256
from deepseek_worker import DailyLLMCall, EvalHarness, recorded_ingest
from response_transport import LocalTransport
from daily_metrics import read, save
from run import check_revision, check_storage, configure_cache, ensure_embedding, freeze_selection, sha, write_immutable
import yaml

DEPTHS = (50,)


def checkpoint(stage, **facts):
    with (OUT / "phases.jsonl").open("a") as log:
        log.write(json.dumps({"time": datetime.now().astimezone().isoformat(), "stage": stage, **facts}) + "\n")


def worker():
    from dataclasses import replace
    native_seeds = canonical_job_worker._seeds_from_history
    native_add = SUTAdapter.add
    history_job = sys.argv[1] == "history_build"
    class ArmLLMCall(DailyLLMCall):
        def execute(self, request, context):
            if history_job:
                append_audit({"blocked_stage":str(request.stage)}, audit_path().with_name("history-llm-guard.jsonl"))
                raise RuntimeError("Unexpected history LLM call with keyword classification")
            return super().execute(request, context)
    def direct_seeds(payload, scope):
        return [replace(seed, metadata={**seed.metadata, "infer": False}) for seed in native_seeds(payload, scope)]
    def checked_add(harness, content, scope, *, tags, occurred_at, metadata):
        assert metadata["infer"] is False
        classifier = type(harness.api._engine._classifier).__name__
        assert classifier == "KeywordClassifier", classifier
        units = native_add(harness, content, scope, tags=tags, occurred_at=occurred_at, metadata=metadata)
        append_audit({"event":current_model_call_context().seed_key, "infer":metadata["infer"], "classifier":classifier, "unit_count":len(units)},
                     audit_path().with_name("infer-writes.jsonl"))
        return units
    canonical_job_worker._seeds_from_history = direct_seeds
    SUTAdapter.add = checked_add
    EvalHarness.ingest = recorded_ingest
    llm_adapter.LLMCall = ArmLLMCall
    embedding_adapter.HttpxTransport = LocalTransport
    assert Path(canonical_job_worker.__file__).is_relative_to(KIT)
    return canonical_job_worker.main()


def verify_pair():
    changes = []
    for group, item in (("histories","history"), ("queries","query")):
        def inventory(root):
            values = [read(p) for p in (root / "artifacts/canonical" / group).glob("*.json")]
            return {v[item][item+"_id"]:(v["source_id"],v[item]) for v in values}
        before, after = inventory(OLD), inventory(OUT)
        assert before.keys() == after.keys() and len(before) == (5 if item == "history" else 8)
        for uid, (source, v) in before.items():
            other_source, v2 = after[uid]
            assert source == other_source
            differences = {k for k in v.keys() | v2.keys() if v.get(k) != v2.get(k)}
            if differences:
                assert item == "query" and source == "locomo_refined" and differences == {"question_time"}
                changes.append({"query":uid,"before":v.get("question_time"),"after":v2.get("question_time")})
    return changes


def launch():
    from evaluation.control.canonical_launcher import CanonicalSourcePaths, CanonicalRunIdentity
    check_revision(KIT, KIT_REV)
    check_revision(SUT, SUT_REV)
    assert os.environ["MODEL_NAME"] == "DeepSeek-V4.1-Flash-1017" and os.environ["API_BASE"] == read(OLD/"cache-deployment.json")["endpoint"]
    cred = getpass.getpass("Inference credential (hidden): ")
    if not cred:
        raise ValueError("Missing inference credential")
    os.environ.update(API_KEY=cred, JUDGE_API_KEY=cred, CANONICAL_FEATURE_ARM="infer_false")
    check_storage()
    ensure_embedding(OUT)
    configure_cache()
    cfg = read(OLD / "cache-deployment.json")
    assert cfg["cache_dir"] == os.environ["MINI8_CACHE_DIR"] and cfg["embedding_digest"] == os.environ["MINI8_EMBED_DIGEST"]
    write_immutable(OUT/"cache-deployment.json", cfg)
    memory = OUT / "mini8-memory.json"
    config = read(OLD / memory.name)
    config["memory_api"]["classifier"]["default"] = {"target": "keyword", "params": {}}
    write_immutable(memory,config)
    manifest_file = OUT / "mini8-selection-manifest.json"
    dataset = BASE / "datasets"
    paths = CanonicalSourcePaths(longmemeval_data=dataset/"longmemeval_s_cleaned.json",
        locomo_questions=dataset/"locomo/data/public/questions.jsonl", locomo_conversations=dataset/"locomo/data/public/conversations.jsonl",
        personamem_root=dataset/"personamem", beam_parquet=dataset/"beam/data/100K-00000-of-00001.parquet")
    freeze_selection(paths, manifest_file)
    manifest, old_manifest = read(manifest_file), read(OLD/manifest_file.name)
    assert manifest["raw_inputs"] == old_manifest["raw_inputs"]
    for src, selection in old_manifest["sources"].items():
        assert manifest["sources"][src]["query_ids"] == selection["query_ids"]
    registry = canonical_launcher.build_daily_source_registry(paths, manifest["raw_inputs"],longmemeval_granularity=manifest["longmemeval_granularity"])
    bundles = canonical_launcher.materialize_daily_selection(sampling_config=yaml.safe_load((HERE/"sampling.yml").read_text()),
                                                            source_registry=registry,frozen_manifest=manifest)
    method = canonical_sha256(dict(kit=KIT_REV,sut=SUT_REV,infer=False,cutoffs=DEPTHS,selection=manifest["selection_digest"],
        config=sha(memory),model=cfg["model"],thinking=cfg["thinking"],max_tokens=cfg["max_tokens"],
        embedding=cfg["embedding_digest"],entry=sha(Path(__file__)), transport=sha(HERE/"response_transport.py"),worker=sha(HERE/"deepseek_worker.py")))
    identity_file = OUT / "mini8-run.json"
    if not identity_file.exists():
        write_immutable(identity_file,dict(run_id="mini8-noinfer-"+uuid.uuid4().hex,method_fingerprint=method,
                                           deployment_id=read(OLD/"mini8-run.json")["deployment_id"]))
    identity = read(identity_file)
    assert identity["method_fingerprint"] == method
    os.environ.update(CANONICAL_MEMORY_CONFIG=str(memory),RUN_ID=identity["run_id"])
    launcher = canonical_launcher.CanonicalLauncher(identity=CanonicalRunIdentity(**identity,attempt_id="1"),
        run_store=RunStore(OUT/"runtime/run_store.sqlite3"),artifact_store=ArtifactStore(OUT/"artifacts"),experiment_root=OUT,
        selections=bundles,frozen_manifest_sha256=sha(manifest_file),job_worker_command=(sys.executable,"-B",str(Path(__file__).resolve()),"worker"),
        workers=5,lease_seconds=600,poll_seconds=1)
    launcher.prepare()
    changes = verify_pair()
    write_immutable(OUT/"run-spec.json",dict(ready=True,branch="codex/phase-7-scheduler-campaign",kit=KIT_REV,sut=SUT_REV,
        infer=False,classifier="keyword",retrieval_k=50,scored_cutoffs=DEPTHS,selection=manifest["selection_digest"],old_selection=old_manifest["selection_digest"],
        fixture_metadata_changes=changes,memory_store="fresh per history and run",cache=cfg,feature_arm="infer_false",
        workers=5,attempt_timeout_seconds=120,max_attempts=2,method=method,worker_source=str(__file__),
        kit_source=str(KIT),baseline=str(OLD),scope_evidence="artifacts/canonical/histories",write_evidence="canonical-worker/history_build/*/infer-writes.jsonl"))
    checkpoint("verified",queries=8,histories=5,kit=KIT_REV,infer=False,cutoffs=DEPTHS)
    print("Branch, fixtures, stores and provider verified; starting native scheduler", flush=True)
    result = launcher.run()
    checkpoint("native_schedule_finished",complete=result.complete)
    print("Native scheduler complete:",result.complete,flush=True)
    return 0 if result.complete else 1


if __name__ == "__main__":
    os.umask(0o077)
    evaluation_report.CANONICAL_CUTOFFS = canonical_launcher.CANONICAL_CUTOFFS = canonical_job_worker.CANONICAL_CUTOFFS = DEPTHS
    if sys.argv[1:] and sys.argv[1] == "worker":
        del sys.argv[1]
        raise SystemExit(worker())
    OUT.mkdir(parents=True,exist_ok=True)
    with (OUT/".run.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise SystemExit(launch())
