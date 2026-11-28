"""Prepare or run the four-source, eight-question local evaluation."""

import argparse
import csv
import hashlib
from datetime import datetime
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import yaml


KIT_REV = "2594ac9c4d1f79f8947f210cbe01e2209e400937"
SUT_REV = "c64e5644d582cde3381e38c44f1268151c6d9146"
SOURCES = {"longmemeval", "locomo_refined", "personamem", "beam"}
SAMPLING = Path(__file__).resolve().with_name("sampling.yml")


def sha(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def write_immutable(path, value):
    data = (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()
    with tempfile.NamedTemporaryFile(dir=path.parent) as handle:
        handle.write(data)
        handle.flush()
        try:
            os.link(handle.name, path)
        except FileExistsError:
            if path.read_bytes() != data:
                raise SystemExit(f"Frozen settings differ at {path}. Use a new output directory.")


def check_revision(root, expected):
    actual = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    if actual != expected:
        raise SystemExit(f"{root}: expected {expected}, found {actual}")
    subprocess.run(["git", "-C", str(root), "diff", "--quiet", "HEAD", "--"], check=True)


def persona_hashes(root):
    table = root / "benchmark/text/benchmark.csv"
    with table.open(encoding="utf-8", newline="") as handle:
        histories = {row["chat_history_32k_link"] for row in csv.DictReader(handle)}
    files = {}
    for name in sorted(histories | {"benchmark/text/benchmark.csv"}):
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError(f"PersonaMem path outside snapshot: {name}")
        files[name] = sha(root / name)
    return files


def freeze_selection(paths, manifest_path):
    from evaluation.benchmark.source import parse_sampling_config
    from evaluation.contracts.specs import canonical_sha256
    from evaluation.control.canonical_launcher import (
        build_daily_source_registry, query_manifest_sha256, selection_digest,
    )

    cfg = yaml.safe_load(SAMPLING.read_text())
    raw = {
        "longmemeval": {"longmemeval_s_cleaned_sha256": sha(paths.longmemeval_data)},
        "locomo_refined": {"questions_sha256": sha(paths.locomo_questions),
                          "conversations_sha256": sha(paths.locomo_conversations)},
        "beam": {"100k_parquet_sha256": sha(paths.beam_parquet)},
        "personamem": persona_hashes(paths.personamem_root),
    }
    granularity = "turn"
    registry = build_daily_source_registry(paths, raw, longmemeval_granularity=granularity)
    selections = {src: registry.create(src).materialize(req)
                  for src, req in parse_sampling_config(cfg).items()}
    if set(selections) != SOURCES or any(len(b.queries) != 2 for b in selections.values()):
        raise SystemExit("Expected two queries from each of four sources.")
    for query in selections["beam"].queries:
        if not query.evaluation.rubric_items:
            raise SystemExit(f"BEAM input lacks the scoring rubric for {query.query_id}.")
    sources = {}
    for src, bundle in sorted(selections.items()):
        sources[src] = {
            "bundle_sha256": canonical_sha256(bundle), "history_count": len(bundle.histories),
            "query_count": len(bundle.queries), "query_ids": [q.query_id for q in bundle.queries],
        }
        print(f"{src}: {len(bundle.queries)} queries, {len(bundle.histories)} histories", flush=True)
    write_immutable(manifest_path, {
        "selection_key": cfg["sampling"]["selection_key"], "config_sha256": sha(SAMPLING),
        "longmemeval_granularity": granularity, "selection_digest": selection_digest(selections),
        "query_manifest_sha256": query_manifest_sha256(selections), "raw_inputs": raw, "sources": sources,
    })


def check_storage():
    from elasticsearch import Elasticsearch
    from pymilvus import MilvusClient
    from redis import Redis

    with Redis(host="127.0.0.1", port=int(os.environ["REDIS_PORT"]), socket_timeout=5) as redis:
        redis.ping()
    with Elasticsearch(os.environ["ES_HOSTS"], request_timeout=5) as es:
        es.info()
    for uri in {os.environ["MILVUS_LOW"], os.environ["MILVUS_HIGH"]}:
        client = MilvusClient(uri=uri, timeout=10)
        try:
            client.get_server_version()
        finally:
            client.close()



def ensure_embedding(out):
    import httpx

    endpoint = os.environ["EMBED_BASE_URL"].rstrip("/")
    with httpx.Client(timeout=10, trust_env=False) as client:
        try:
            client.get(endpoint + "/models").raise_for_status()
        except httpx.ConnectError:
            launcher = Path("/Volumes/data1/agent-memory/bin/start-embedding")
            with (out / "embedding-service.log").open("ab") as log:
                subprocess.Popen([str(launcher)], stdout=log, stderr=log,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
            for _ in range(30):
                time.sleep(1)
                try:
                    client.get(endpoint + "/models").raise_for_status()
                    break
                except httpx.ConnectError:
                    continue
        probe = client.post(endpoint + "/embeddings",
                            json={"model": os.environ["EMBED_MODEL_NAME"], "input": ["embedding readiness"]},
                            timeout=120)
        probe.raise_for_status()
        if len(probe.json()["data"][0]["embedding"]) != 1024:
            raise RuntimeError("BGE-M3 returned an unexpected vector dimension")


def configure_cache():
    import httpx
    from response_transport import init_vectors, llm_store

    endpoint = os.environ["EMBED_BASE_URL"].removesuffix("/v1")
    with httpx.Client(timeout=12, trust_env=False) as client:
        tags = client.get(endpoint + "/api/tags")
        tags.raise_for_status()
        model = next(row for row in tags.json()["models"] if row["name"] == os.environ["EMBED_MODEL_NAME"])
    os.environ["MINI8_EMBED_DIGEST"] = model["digest"]
    init_vectors()
    llm_store()


def run_with_report(cmd, out, manifest):
    state = {"started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
             "steps": [], "state": "preflight", "note": ""}
    status_path = out / "run-status.md"
    source = os.getenv("MINI8_RECOVERY_SOURCE", "")
    sources = {source: manifest["sources"][source]} if source else manifest["sources"]
    scope = set(filter(None, os.getenv("MINI8_RECOVERY_HISTORIES", "").split(",")))
    if scope:
        recovery = {}
        for item in (out/"artifacts/canonical/histories").glob("*.json"):
            history = json.loads(item.read_bytes())
            if history["history"]["history_id"] in scope:
                group = recovery.setdefault(history["source_id"], {"history_count": 0, "query_count": 0})
                group["history_count"] += 1
                group["query_count"] += len(history["queries"])
        sources = recovery
    expected = sum(item["query_count"] for item in sources.values())

    def record():
        lines = ["# Agent Memory 抽样评测运行记录", "",
                 f"开始时间  {state['started_at']}", "",
                 f"运行状态  {state['state']}", "",
                 "模型为 DeepSeek-V4.1-Flash-1017，OpenAI 格式，关闭思考。",
                 "向量使用本地 bge-m3:567m，1024 维。五档检索深度为 10、20、50、100、200。",
                 "抽取、去重、作答与裁判实际请求的输出上限统一为 65,536 token。", "",
                 "| 来源 | 已选题数 | 历史数 |", "|---|---:|---:|"]
        lines += [f"| {name} | {entry['query_count']} | {entry['history_count']} |"
                  for name, entry in sorted(sources.items())]
        lines += ["", *["- " + msg for msg in state["steps"]], "", state["note"], "",
                  "更新时间  " + datetime.now().astimezone().isoformat(timespec="seconds")]
        with tempfile.NamedTemporaryFile(dir=out, mode="w", delete=False) as f:
            f.write("\n".join(lines) + "\n")
        os.replace(f.name, status_path)

    with (out / ".daily-run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("This experiment is already running")
        try:
            record()
            subprocess.run(["bash", str(SAMPLING.with_name("backend-up.sh"))], check=True)
            check_storage()
            state["steps"].append("Redis、Elasticsearch、Milvus 已通过客户端探测，共用数据盘上的持久化目录。")
            ensure_embedding(out)
            state["steps"].append("BGE-M3 真实向量请求通过。")
            record()
            if not os.environ.get("MINI8_PROVIDER_KEY"):
                raise ValueError("Missing MINI8_PROVIDER_KEY")
            configure_cache()
            state["steps"].append("两种 SQLite 缓存已打开，已固定本地向量模型的实际 digest。")
            write_immutable(out / "cache-deployment.json", {
                "endpoint": os.environ["API_BASE"], "model": os.environ["MODEL_NAME"],
                "max_tokens": 65536, "thinking": "disabled", "embedding_digest": os.environ["MINI8_EMBED_DIGEST"],
                "cache_dir": os.environ["MINI8_CACHE_DIR"]})
            state["state"] = "running"
            record()
            finished = subprocess.run(cmd, cwd=out, check=False)
            report = json.loads((out / "report.json").read_text())
            if not ((out / "EXPERIMENT_COMPLETE").is_file() and report["query_count"] == expected
                    and set(report["source_ids"]) == set(sources) and report["query_cutoff_count"] == expected * 5
                    and report["status_counts"] == {"succeeded": expected * 5}):
                if not (out / "runtime/canonical-launcher.json").is_file():
                    raise RuntimeError(f"Launcher did not finish (exit {finished.returncode})")
                state.update(state="completed_with_errors", note="调度已结束。失败和阻塞的用例已单列，见 report.md。")
                return
            state.update(state="completed", note="完整指标见 [当日评测报告](report.md) 和 [结构化报告](report.json)。")
        except KeyboardInterrupt:
            state.update(state="interrupted", note="评测进程已中断；保留本次运行产物。")
            raise
        except Exception as exc:
            preflight = state["state"] == "preflight"
            state.update(state="blocked" if preflight else "failed",
                         note=str(exc) + (" 本次尝试止于运行前检查，未产生新的评分。" if preflight else ""))
            raise
        finally:
            record()
        print(out / "report.md")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "run"))
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    kit = Path(os.environ["MINI8_KIT"]).resolve()
    sut = Path(os.environ["MINI8_SUT"]).resolve()
    data = Path(os.environ["MINI8_DATA"]).resolve()
    check_revision(kit, KIT_REV)
    sut_rev = subprocess.check_output(["git", "-C", str(sut), "rev-parse", "HEAD"], text=True).strip()
    check_revision(sut, sut_rev)
    template = kit / "template"
    # The coordinator launches each job from its experiment directory.
    os.environ["PYTHONPATH"] = os.pathsep.join(map(str, (template, sut)))
    sys.path[:0] = [str(template), str(sut)]
    os.environ["SUT_COMMIT"] = sut_rev
    from evaluation.control.canonical_launcher import CanonicalSourcePaths
    from evaluation.contracts.specs import canonical_sha256

    paths = CanonicalSourcePaths(
        longmemeval_data=data / "longmemeval_s_cleaned.json",
        locomo_questions=data / "locomo/data/public/questions.jsonl",
        locomo_conversations=data / "locomo/data/public/conversations.jsonl",
        personamem_root=data / "personamem",
        beam_parquet=data / "beam/data/100K-00000-of-00001.parquet",
    )
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    manifest_path = out / "mini8-selection-manifest.json"
    identity_path = out / "mini8-run.json"
    if args.mode == "prepare":
        freeze_selection(paths, manifest_path)
    manifest = json.loads(manifest_path.read_text())
    if args.mode == "run":
        if persona_hashes(paths.personamem_root) != manifest["raw_inputs"]["personamem"]:
            raise SystemExit("PersonaMem input differs from the prepared run.")
    # Freeze the actual provider output budgets alongside the sample manifest.
    # Keep environment placeholders in the file; the config loader expands them at runtime.
    base_config = yaml.safe_load((template / "evaluation/configs/longmemeval_0804.yml").read_text())
    llm_settings = base_config["memory_api"]["globals"]
    llm_settings["llm_token_limit_enabled"] = True
    llm_settings["llm_max_tokens"] = 65536
    for group in ("construction_llm", "qa_llm", "embedding"):
        llm_settings[group + "_max_attempts"] = 2
        llm_settings[group + "_attempt_timeout_seconds"] = 120
        llm_settings[group + "_deadline_seconds"] = 245
    memory_config = out / "mini8-memory.json"
    write_immutable(memory_config, base_config)
    role_settings = ("MODEL_NAME", "ANSWER_JUDGE_MODEL", "EMBED_MODEL_NAME", "EXTRACT_REASONING_EFFORT",
                     "ANSWER_JUDGE_REASONING_EFFORT", "EXTRACT_THINKING_ENABLED", "ANSWER_JUDGE_THINKING_ENABLED",
                     "EXTRACT_SOURCE_ID_NORMALIZATION", "EXTRACT_JSON_RESPONSE_MODE", "QUERY_REWRITE_ENABLED",
                     "ANSWER_MAX_TOKENS", "JUDGE_MAX_TOKENS", "CANONICAL_FEATURE_ARM")
    launcher_script = SAMPLING.with_name("launch.py")
    worker_script = SAMPLING.with_name("deepseek_worker.py")
    method = canonical_sha256({"launcher": sha(launcher_script), "worker": sha(worker_script), "query": sha(SAMPLING.with_name("daily_query.py")), "cache_transport": sha(SAMPLING.with_name("response_transport.py")),
                               "history_scope": os.getenv("MINI8_RECOVERY_HISTORIES", ""),
                               "source_scope": os.getenv("MINI8_RECOVERY_SOURCE", "") or "all", "kit": KIT_REV, "sut": sut_rev, "memory_config": sha(memory_config),
                               "manifest": sha(manifest_path),
                               "roles": {k: os.environ[k] for k in role_settings}})
    deployment = canonical_sha256({k: os.environ[k] for k in (
        "API_BASE", "JUDGE_BASE_URL", "EMBED_BASE_URL", "REDIS_PORT", "ES_HOSTS", "MILVUS_LOW", "MILVUS_HIGH")})
    if args.mode == "prepare" and not identity_path.exists():
        write_immutable(identity_path, {"run_id": "local-mini8-" + uuid.uuid4().hex,
                                        "method_fingerprint": method, "deployment_id": deployment})
    identity = json.loads(identity_path.read_text())
    if method != identity["method_fingerprint"] or deployment != identity["deployment_id"]:
        raise SystemExit("The method or endpoints changed after prepare. Use a fresh output directory.")
    cmd = [
        sys.executable, str(launcher_script),
        "--exp", str(out), "--run-store", str(out / "runtime/run_store.sqlite3"),
        "--artifact-root", str(out / "artifacts"), "--run-id", identity["run_id"],
        "--attempt-id", "1", "--method-fingerprint", method, "--deployment-id", deployment,
        "--sampling-config", str(SAMPLING), "--selection-manifest", str(manifest_path),
        "--memory-config", str(memory_config), "--workers", os.environ.get("MINI8_WORKERS", "4"),
        "--longmemeval-data", str(paths.longmemeval_data),
        "--locomo-questions", str(paths.locomo_questions), "--locomo-conversations", str(paths.locomo_conversations),
        "--personamem-root", str(paths.personamem_root), "--beam-parquet", str(paths.beam_parquet),
    ]
    if args.mode == "prepare":
        cmd.append("--prepare-only")
        subprocess.run(cmd, cwd=out, check=True)
    else:
        try:
            run_with_report(cmd, out, manifest)
        finally:
            if (out / "artifacts/canonical/selection.json").exists():
                from daily_metrics import write_report
                write_report(out)


if __name__ == "__main__":
    main()
