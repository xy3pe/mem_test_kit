"""Prepare or run one Agent Memory evaluation target with config-group settings and fixed daily reporting."""

from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from daily_report import generate_report_for_run
from suite_config import TargetConfig, load_suite_config

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_SUITE = HERE / "daily_suite.yml"
DEFAULT_SAMPLING = HERE / "sampling.yml"


def sha(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def write_immutable(path: Path, value: object) -> None:
    data = (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        handle.write(data)
        handle.flush()
    try:
        os.link(tmp, path)
    except FileExistsError:
        if path.read_bytes() != data:
            raise SystemExit(
                f"Frozen settings differ at {path}. Use a new output directory."
            )
    finally:
        tmp.unlink(missing_ok=True)


def git_revision(root: Path, expected: str = "") -> str:
    if not (root / ".git").exists():
        return expected or "unknown"
    actual = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    if expected and actual != expected:
        raise SystemExit(f"{root}: expected {expected}, found {actual}")
    return actual


def persona_hashes(root: Path) -> dict[str, str]:
    table = root / "benchmark/text/benchmark.csv"
    with table.open(encoding="utf-8", newline="") as handle:
        histories = {row["chat_history_32k_link"] for row in csv.DictReader(handle)}
    files: dict[str, str] = {}
    for name in sorted(histories | {"benchmark/text/benchmark.csv"}):
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError(f"PersonaMem path outside snapshot: {name}")
        files[name] = sha(root / name)
    return files


def freeze_selection(
    paths,
    manifest_path: Path,
    *,
    sampling_path: Path = DEFAULT_SAMPLING,
    granularity: str = "turn",
) -> dict:
    from evaluation.benchmark.source import parse_sampling_config
    from evaluation.contracts.specs import canonical_sha256
    from evaluation.control.canonical_launcher import (
        build_daily_source_registry,
        query_manifest_sha256,
        selection_digest,
    )

    cfg = yaml.safe_load(sampling_path.read_text(encoding="utf-8"))
    raw: dict[str, object] = {}
    if paths.longmemeval_data and paths.longmemeval_data.exists():
        raw["longmemeval"] = {
            "longmemeval_s_cleaned_sha256": sha(paths.longmemeval_data)
        }
    if (
        paths.locomo_questions
        and paths.locomo_questions.exists()
        and paths.locomo_conversations
        and paths.locomo_conversations.exists()
    ):
        raw["locomo_refined"] = {
            "questions_sha256": sha(paths.locomo_questions),
            "conversations_sha256": sha(paths.locomo_conversations),
        }
    if paths.beam_parquet and paths.beam_parquet.exists():
        raw["beam"] = {"100k_parquet_sha256": sha(paths.beam_parquet)}
    if paths.personamem_root and paths.personamem_root.exists():
        raw["personamem"] = persona_hashes(paths.personamem_root)

    registry = build_daily_source_registry(
        paths, raw, longmemeval_granularity=granularity
    )
    selections = {
        src: registry.create(src).materialize(req)
        for src, req in parse_sampling_config(cfg).items()
    }
    if not selections:
        raise SystemExit("Sampling config selected zero sources.")
    if "beam" in selections:
        for query in selections["beam"].queries:
            if not query.evaluation.rubric_items:
                raise SystemExit(
                    f"BEAM input lacks the scoring rubric for {query.query_id}."
                )
    sources = {}
    for src, bundle in sorted(selections.items()):
        sources[src] = {
            "bundle_sha256": canonical_sha256(bundle),
            "history_count": len(bundle.histories),
            "query_count": len(bundle.queries),
            "query_ids": [q.query_id for q in bundle.queries],
        }
        print(
            f"{src}: {len(bundle.queries)} queries, {len(bundle.histories)} histories",
            flush=True,
        )
    manifest = {
        "selection_key": cfg["sampling"]["selection_key"],
        "config_sha256": sha(sampling_path),
        "longmemeval_granularity": granularity,
        "selection_digest": selection_digest(selections),
        "query_manifest_sha256": query_manifest_sha256(selections),
        "raw_inputs": raw,
        "sources": sources,
    }
    write_immutable(manifest_path, manifest)
    return manifest


def check_storage() -> None:
    from elasticsearch import Elasticsearch
    from pymilvus import MilvusClient
    from redis import Redis

    with Redis(
        host="127.0.0.1", port=int(os.environ["REDIS_PORT"]), socket_timeout=5
    ) as redis:
        redis.ping()
    with Elasticsearch(os.environ["ES_HOSTS"], request_timeout=5) as es:
        es.info()
    for uri in {os.environ["MILVUS_LOW"], os.environ["MILVUS_HIGH"]}:
        client = MilvusClient(uri=uri, timeout=10)
        try:
            client.get_server_version()
        finally:
            client.close()


def ensure_embedding(out: Path, *, expected_dimensions: int = 1024) -> None:
    import httpx

    endpoint = os.environ["EMBED_BASE_URL"].rstrip("/")
    with httpx.Client(timeout=10, trust_env=False) as client:
        try:
            client.get(endpoint + "/models").raise_for_status()
        except httpx.ConnectError:
            launcher_path = Path(
                os.getenv(
                    "MINI8_EMBED_LAUNCHER",
                    "/Volumes/data1/agent-memory/bin/start-embedding",
                )
            )
            if launcher_path.is_file():
                with (out / "embedding-service.log").open("ab") as log:
                    subprocess.Popen(
                        [str(launcher_path)],
                        stdout=log,
                        stderr=log,
                        stdin=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                for _ in range(30):
                    time.sleep(1)
                    try:
                        client.get(endpoint + "/models").raise_for_status()
                        break
                    except httpx.ConnectError:
                        continue
            else:
                raise
        probe = client.post(
            endpoint + "/embeddings",
            json={
                "model": os.environ["EMBED_MODEL_NAME"],
                "input": ["embedding readiness"],
            },
            timeout=120,
        )
        probe.raise_for_status()
        if len(probe.json()["data"][0]["embedding"]) != expected_dimensions:
            raise RuntimeError(
                f"Embedding model returned unexpected dimension (expected {expected_dimensions})"
            )


def configure_cache() -> str:
    import httpx
    from response_transport import init_vectors, llm_store

    endpoint = os.environ["EMBED_BASE_URL"].removesuffix("/v1")
    digest = os.getenv("MINI8_EMBED_DIGEST", "").strip()
    if not digest:
        with httpx.Client(timeout=12, trust_env=False) as client:
            tags = client.get(endpoint + "/api/tags")
            tags.raise_for_status()
            model = next(
                row
                for row in tags.json()["models"]
                if row["name"] == os.environ["EMBED_MODEL_NAME"]
            )
            digest = str(model["digest"])
    os.environ["MINI8_EMBED_DIGEST"] = digest
    init_vectors()
    llm_store()
    return digest


def _apply_target_memory_config(
    base_config: dict,
    target: TargetConfig,
) -> dict:
    config = json.loads(json.dumps(base_config))
    globals_cfg = config.setdefault("memory_api", {}).setdefault("globals", {})
    globals_cfg["llm_token_limit_enabled"] = True
    globals_cfg["llm_max_tokens"] = target.llm.max_tokens
    globals_cfg["schema_temporal_enabled"] = bool(
        target.system_params.get("schema_temporal_enabled", False)
    )
    for group in ("construction_llm", "qa_llm"):
        globals_cfg[group + "_max_attempts"] = target.llm.max_attempts
        globals_cfg[group + "_attempt_timeout_seconds"] = (
            target.llm.attempt_timeout_seconds
        )
        globals_cfg[group + "_deadline_seconds"] = target.llm.deadline_seconds
    globals_cfg["embedding_max_attempts"] = target.embedding.max_attempts
    globals_cfg["embedding_attempt_timeout_seconds"] = (
        target.embedding.attempt_timeout_seconds
    )
    globals_cfg["embedding_deadline_seconds"] = target.embedding.deadline_seconds

    classifier = str(target.system_params.get("classifier", "llm")).strip().lower()
    if classifier == "keyword":
        config["memory_api"].setdefault("classifier", {})["default"] = {
            "target": "keyword",
            "params": {},
        }
    return config


def _apply_target_env(target: TargetConfig) -> None:
    os.environ["MODEL_NAME"] = target.llm.model
    os.environ["ANSWER_JUDGE_MODEL"] = target.llm.model
    os.environ["API_BASE"] = target.llm.endpoint
    os.environ["JUDGE_BASE_URL"] = target.llm.endpoint
    os.environ["EMBED_MODEL_NAME"] = target.embedding.model
    os.environ["EMBED_BASE_URL"] = target.embedding.endpoint
    os.environ["MINI8_EMBED_DIMENSIONS"] = str(target.embedding.dimensions)
    os.environ["MINI8_CUTOFFS"] = ",".join(str(c) for c in target.cutoffs)
    os.environ["MINI8_MAX_TOKENS"] = str(target.llm.max_tokens)
    os.environ["ANSWER_MAX_TOKENS"] = str(target.llm.max_tokens)
    os.environ["JUDGE_MAX_TOKENS"] = str(target.llm.max_tokens)
    os.environ["MINI8_THINKING_ENABLED"] = (
        "true" if target.llm.thinking_enabled else "false"
    )
    os.environ["MINI8_ALLOW_THINKING"] = (
        "true" if target.llm.thinking_enabled else "false"
    )
    os.environ["EXTRACT_THINKING_ENABLED"] = (
        "true" if target.llm.thinking_enabled else "false"
    )
    os.environ["ANSWER_JUDGE_THINKING_ENABLED"] = (
        "true" if target.llm.thinking_enabled else "false"
    )
    os.environ["EXTRACT_REASONING_EFFORT"] = target.llm.reasoning_effort
    os.environ["ANSWER_JUDGE_REASONING_EFFORT"] = target.llm.reasoning_effort
    os.environ["CANONICAL_LLM_TIMEOUT_SECONDS"] = str(target.llm.qa_timeout_seconds)
    os.environ["MINI8_LLM_RPM"] = str(target.llm.rpm)
    os.environ["MINI8_LLM_CACHE_MODE"] = target.cache.llm_cache_mode
    os.environ["MINI8_EMBED_CACHE_MODE"] = target.cache.embedding_cache_mode

    infer_val = bool(target.system_params.get("infer", True))
    os.environ["MINI8_INFER_ENABLED"] = "true" if infer_val else "false"
    os.environ["MINI8_CLASSIFIER"] = str(target.system_params.get("classifier", "llm"))
    os.environ["QUERY_REWRITE_ENABLED"] = (
        "true" if target.system_params.get("query_rewrite_enabled", False) else "false"
    )
    os.environ["CANONICAL_FEATURE_ARM"] = str(
        target.system_params.get("feature_arm", target.config_group)
    )
    provider_key = os.getenv("API_KEY") or os.getenv("MINI8_PROVIDER_KEY") or ""
    if provider_key:
        os.environ["API_KEY"] = provider_key
        os.environ["JUDGE_API_KEY"] = os.getenv("JUDGE_API_KEY") or provider_key


def run_with_report(
    cmd: list[str],
    out: Path,
    manifest: dict,
    target: TargetConfig,
    *,
    run_spec_base: dict,
) -> int:
    state = {
        "started_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "steps": [],
        "state": "preflight",
        "note": "",
    }
    status_path = out / "run-status.md"
    sources = manifest["sources"]
    expected = sum(item["query_count"] for item in sources.values())
    expected_cutoffs = expected * len(target.cutoffs)

    def record() -> None:
        lines = [
            f"# {target.subject_name} 每日评测运行记录 ({target.config_group})",
            "",
            f"开始时间  {state['started_at']}",
            f"运行状态  {state['state']}",
            f"模型  {target.llm.model} (max_tokens={target.llm.max_tokens}, thinking={target.llm.thinking_enabled})",
            f"检索深度  {list(target.cutoffs)} (主档 Top {target.primary_cutoff})",
            "",
            "| 来源 | 已选题数 | 历史数 |",
            "|---|---:|---:|",
            *[
                f"| {name} | {entry['query_count']} | {entry['history_count']} |"
                for name, entry in sorted(sources.items())
            ],
            "",
            *["- " + msg for msg in state["steps"]],
            "",
            state["note"],
            "",
            "更新时间  " + datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        ]
        with tempfile.NamedTemporaryFile(
            dir=out, mode="w", encoding="utf-8", delete=False
        ) as handle:
            handle.write("\n".join(lines) + "\n")
        os.replace(handle.name, status_path)

    with (out / ".daily-run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("This experiment is already running")
        exit_code = 1
        try:
            record()
            if os.getenv("MINI8_SKIP_BACKEND_UP", "false").lower() != "true":
                subprocess.run(["bash", str(HERE / "backend-up.sh")], check=True)
            check_storage()
            state["steps"].append("Redis、Elasticsearch、Milvus 健康检查通过。")
            ensure_embedding(out, expected_dimensions=target.embedding.dimensions)
            state["steps"].append(f"Embedding ({target.embedding.model}) 探测通过。")
            record()
            if not (os.environ.get("API_KEY") or os.environ.get("MINI8_PROVIDER_KEY")):
                raise ValueError("Missing API_KEY / MINI8_PROVIDER_KEY")
            embed_digest = configure_cache()
            state["steps"].append("LLM 与 Embedding SQLite 缓存已就绪。")
            cache_dep = {
                "endpoint": target.llm.endpoint,
                "model": target.llm.model,
                "max_tokens": target.llm.max_tokens,
                "thinking": "enabled" if target.llm.thinking_enabled else "disabled",
                "embedding_digest": embed_digest,
                "cache_dir": os.environ["MINI8_CACHE_DIR"],
            }
            write_immutable(out / "cache-deployment.json", cache_dep)
            run_spec = json.loads(json.dumps(run_spec_base))
            run_spec["config_group"]["embedding"]["digest"] = embed_digest
            run_spec["config_group"]["cache_policy"]["cache_dir"] = os.environ[
                "MINI8_CACHE_DIR"
            ]
            write_immutable(out / "run-spec.json", run_spec)

            state["state"] = "running"
            record()
            finished = subprocess.run(cmd, cwd=out, check=False)
            report_path = out / "report.json"
            if report_path.is_file():
                native_report = json.loads(report_path.read_text(encoding="utf-8"))
                if (
                    (out / "EXPERIMENT_COMPLETE").is_file()
                    and native_report["query_count"] == expected
                    and set(native_report["source_ids"]) == set(sources)
                    and native_report["query_cutoff_count"] == expected_cutoffs
                    and native_report["status_counts"]
                    == {"succeeded": expected_cutoffs}
                ):
                    state.update(
                        state="completed",
                        note="完整固定格式报告见 [daily_eval_report.md](daily_eval_report.md) / [daily_eval_report.html](daily_eval_report.html)。",
                    )
                    exit_code = 0
                else:
                    state.update(
                        state="completed_with_errors",
                        note="调度已结束，存在失败或未完成题项，详见固定格式报告 daily_eval_report.md。",
                    )
                    exit_code = 1
            elif not (out / "runtime/canonical-launcher.json").is_file():
                raise RuntimeError(
                    f"Launcher did not finish (exit {finished.returncode})"
                )
        except KeyboardInterrupt:
            state.update(state="interrupted", note="评测进程已中断；保留本次运行产物。")
            raise
        except Exception as exc:
            preflight = state["state"] == "preflight"
            state.update(
                state="blocked" if preflight else "failed",
                note=str(exc) + ("（止于运行前检查）" if preflight else ""),
            )
            raise
        finally:
            record()
            if (out / "artifacts/canonical/histories").is_dir():
                generate_report_for_run(out, subject_type="agent_memory")
        return exit_code


def _resolve_target(args: argparse.Namespace) -> TargetConfig:
    suite = load_suite_config(args.suite_config)
    selected = suite.select_targets(
        target_ids=(args.target,) if args.target else (),
        subjects=("agent_memory",),
        config_groups=(args.config_group,) if args.config_group else (),
        include_disabled=True,
    )
    if not selected:
        raise SystemExit(
            f"No agent_memory target matched target={args.target!r}, config_group={args.config_group!r}"
        )
    if len(selected) > 1 and not args.target and not args.config_group:
        return selected[0]
    if len(selected) != 1:
        raise SystemExit(f"Ambiguous target selection: {[t.id for t in selected]}")
    return selected[0]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "run"))
    parser.add_argument("out", type=Path)
    parser.add_argument("--suite-config", type=Path, default=DEFAULT_SUITE)
    parser.add_argument("--target", default=None, help="Target id in daily_suite.yml")
    parser.add_argument(
        "--config-group", default=None, help="Config group name in daily_suite.yml"
    )
    parser.add_argument(
        "--run-date", default=None, help="YYYY-MM-DD (defaults to Asia/Shanghai today)"
    )
    args = parser.parse_args(argv)

    target = _resolve_target(args)
    _apply_target_env(target)

    kit = Path(os.environ.get("MINI8_KIT", str(HERE.parent))).resolve()
    sut = Path(os.environ["MINI8_SUT"]).resolve()
    data = Path(os.environ["MINI8_DATA"]).resolve()
    kit_rev = git_revision(kit, expected=os.getenv("MINI8_KIT_REV", ""))
    sut_rev = git_revision(sut, expected=os.getenv("MINI8_SUT_REV", ""))

    template = kit / "template"
    os.environ["PYTHONPATH"] = os.pathsep.join(map(str, (HERE, template, sut)))
    sys.path[:0] = [str(HERE), str(template), str(sut)]
    os.environ["SUT_COMMIT"] = sut_rev

    from evaluation.contracts.specs import canonical_sha256
    from evaluation.control.canonical_launcher import CanonicalSourcePaths

    paths = CanonicalSourcePaths(
        longmemeval_data=(
            data / "longmemeval_s_cleaned.json"
            if (data / "longmemeval_s_cleaned.json").exists()
            else None
        ),
        locomo_questions=(
            data / "locomo/data/public/questions.jsonl"
            if (data / "locomo/data/public/questions.jsonl").exists()
            else None
        ),
        locomo_conversations=(
            data / "locomo/data/public/conversations.jsonl"
            if (data / "locomo/data/public/conversations.jsonl").exists()
            else None
        ),
        personamem_root=(
            data / "personamem" if (data / "personamem").exists() else None
        ),
        beam_parquet=(
            data / "beam/data/100K-00000-of-00001.parquet"
            if (data / "beam/data/100K-00000-of-00001.parquet").exists()
            else None
        ),
    )
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    manifest_path = out / "mini8-selection-manifest.json"
    identity_path = out / "mini8-run.json"
    if args.mode == "prepare" or not manifest_path.exists():
        freeze_selection(
            paths,
            manifest_path,
            sampling_path=target.sampling_config,
            granularity=target.longmemeval_granularity,
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if args.mode == "run" and "personamem" in manifest.get("raw_inputs", {}):
        if (
            persona_hashes(paths.personamem_root)
            != manifest["raw_inputs"]["personamem"]
        ):
            raise SystemExit("PersonaMem input differs from the prepared run.")

    base_config = yaml.safe_load(
        (template / "evaluation/configs/longmemeval_0804.yml").read_text(
            encoding="utf-8"
        )
    )
    resolved_memory_cfg = _apply_target_memory_config(base_config, target)
    memory_config = out / "mini8-memory.json"
    write_immutable(memory_config, resolved_memory_cfg)

    launcher_script = HERE / "launch.py"
    worker_script = HERE / "deepseek_worker.py"
    method = canonical_sha256(
        {
            "target_id": target.id,
            "config_group": target.config_group,
            "cutoffs": list(target.cutoffs),
            "system_params": dict(target.system_params),
            "launcher": sha(launcher_script),
            "worker": sha(worker_script),
            "query": sha(HERE / "daily_query.py"),
            "cache_transport": sha(HERE / "response_transport.py"),
            "kit": kit_rev,
            "sut": sut_rev,
            "memory_config": sha(memory_config),
            "manifest": sha(manifest_path),
            "llm": {
                "model": target.llm.model,
                "max_tokens": target.llm.max_tokens,
                "thinking_enabled": target.llm.thinking_enabled,
                "reasoning_effort": target.llm.reasoning_effort,
                "temperature": target.llm.temperature,
            },
            "embedding": {
                "model": target.embedding.model,
                "dimensions": target.embedding.dimensions,
            },
        }
    )
    deployment = canonical_sha256(
        {
            k: os.environ.get(k, "")
            for k in (
                "API_BASE",
                "JUDGE_BASE_URL",
                "EMBED_BASE_URL",
                "REDIS_PORT",
                "ES_HOSTS",
                "MILVUS_LOW",
                "MILVUS_HIGH",
            )
        }
    )
    run_date = args.run_date or datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
    if not identity_path.exists():
        write_immutable(
            identity_path,
            {
                "run_id": f"daily-{target.subject_id}-{target.config_group}-{uuid.uuid4().hex[:12]}",
                "method_fingerprint": method,
                "deployment_id": deployment,
            },
        )
    identity = json.loads(identity_path.read_text(encoding="utf-8"))
    if (
        method != identity["method_fingerprint"]
        or deployment != identity["deployment_id"]
    ):
        raise SystemExit(
            "The method or endpoints changed after prepare. Use a fresh output directory."
        )

    run_spec_base = target.to_run_spec(
        run_date=run_date,
        run_id=identity["run_id"],
        kit_commit=kit_rev,
        subject_commit=sut_rev,
        method_fingerprint=method,
        deployment_id=deployment,
        selection_digest=manifest["selection_digest"],
        selection_key=manifest["selection_key"],
        cache_dir=os.environ.get("MINI8_CACHE_DIR", ""),
    )

    cmd = [
        sys.executable,
        str(launcher_script),
        "--exp",
        str(out),
        "--run-store",
        str(out / "runtime/run_store.sqlite3"),
        "--artifact-root",
        str(out / "artifacts"),
        "--run-id",
        identity["run_id"],
        "--attempt-id",
        "1",
        "--method-fingerprint",
        method,
        "--deployment-id",
        deployment,
        "--sampling-config",
        str(target.sampling_config),
        "--selection-manifest",
        str(manifest_path),
        "--memory-config",
        str(memory_config),
        "--workers",
        str(target.workers),
    ]
    for flag, value in (
        ("--longmemeval-data", paths.longmemeval_data),
        ("--locomo-questions", paths.locomo_questions),
        ("--locomo-conversations", paths.locomo_conversations),
        ("--personamem-root", paths.personamem_root),
        ("--beam-parquet", paths.beam_parquet),
    ):
        if value is not None:
            cmd.extend([flag, str(value)])
    if args.mode == "prepare":
        write_immutable(out / "run-spec.json", run_spec_base)
        cmd.append("--prepare-only")
        subprocess.run(cmd, cwd=out, check=True)
        return 0
    return run_with_report(cmd, out, manifest, target, run_spec_base=run_spec_base)


if __name__ == "__main__":
    raise SystemExit(main())
