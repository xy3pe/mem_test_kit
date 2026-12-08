"""Run a competitor memory system against frozen canonical fixtures with cached embeddings and timing."""

from __future__ import annotations

import argparse
import hashlib
import inspect
import itertools
import json
import os
import signal
import subprocess
import sys
import time
import uuid
import zipfile
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

MINI8_DIR = Path(__file__).resolve().parents[1]
_KIT_DIR = Path(os.getenv("MINI8_KIT", str(MINI8_DIR.parent))).resolve()
_TEMPLATE_DIR = _KIT_DIR / "template"
_INITIAL_PATHS = [str(MINI8_DIR), str(_TEMPLATE_DIR)]
sys.path[:] = _INITIAL_PATHS + [p for p in sys.path if p not in _INITIAL_PATHS]

from response_transport import (
    CachedEmbeddingProxy,
    init_vectors,
    is_loopback_url,
    should_trust_env,
)
from suite_config import TargetConfig, load_suite_config

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_SUITE = MINI8_DIR / "daily_suite.yml"


def read(path: Path):
    return json.loads(path.read_bytes())


def save(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, 0o644)
    tmp.replace(path)


def log_jsonl(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {"time": datetime.now(timezone.utc).isoformat(), **row},
                ensure_ascii=False,
            )
            + "\n"
        )


def slug(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def message(event: dict) -> dict:
    role, content = event["role"], event["content"]
    if role not in ("user", "assistant"):
        content, role = f"[{role}] {content}", "user"
    msg: dict = {"role": role, "content": content}
    stamp = event.get("timestamp")
    if stamp:
        try:
            dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            dt = datetime.strptime(stamp, "%B-%d-%Y")
        msg["timestamp"] = int(
            (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp() * 1000
        )
    return msg


def git_rev_if_present(repo_dir: Path) -> str:
    if not (repo_dir / ".git").exists():
        return ""
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True
        ).strip()
    except subprocess.SubprocessError:
        return ""


def setup_mnemotree_tokenizer(env_dir: Path, cache_dir: Path) -> None:
    fixture = env_dir / "mnemotree/benchmarks/ci/fixtures/open-model-v1.zip"
    if not fixture.is_file():
        return
    data = zipfile.ZipFile(fixture).read("tokenizer.tiktoken")
    cache_dir.mkdir(parents=True, exist_ok=True)
    url = "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
    (cache_dir / hashlib.sha1(url.encode()).hexdigest()).write_bytes(data)
    os.environ["TIKTOKEN_CACHE_DIR"] = str(cache_dir)


def resolve_embedding_digest(embed_base_url: str, model_name: str) -> str:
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
                            m
                            for m in models
                            if isinstance(m, dict) and m.get("name") == model_name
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


def _resolve_target(args: argparse.Namespace) -> TargetConfig:
    suite = load_suite_config(args.suite_config)
    selected = suite.select_targets(
        target_ids=(args.target,) if args.target else (),
        subjects=(args.system,) if args.system else (),
        config_groups=(args.config_group,) if args.config_group else (),
        include_disabled=True,
    )
    competitors = [t for t in selected if t.subject_type == "competitor"]
    if len(competitors) != 1:
        raise SystemExit(
            f"Expected exactly 1 competitor target, matched {[t.id for t in competitors]}"
        )
    return competitors[0]


def run_competitor_memory(
    target: TargetConfig,
    *,
    out_dir: Path,
    frozen_dir: Path,
    env_dir: Path,
    kit_dir: Path,
    run_date: str,
    cache_dir: Path,
    deadline_epoch: float | None = None,
    time_limit_seconds: float | None = None,
) -> int:
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    out_dir = out_dir.resolve()
    frozen_dir = frozen_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    from evaluation.control.native_profiles import target_snapshot
    ref, document = target_snapshot(target, out_dir, dict(target.system_params))
    target = replace(target, system_params={**target.system_params, **document},
                     profile_metadata={**target.profile_metadata, "config_snapshot": ref})
    os.umask(0o077)
    started_at = datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")
    started_mono = time.perf_counter()

    os.environ["MINI8_CACHE_DIR"] = str(cache_dir.resolve())
    embed_digest = resolve_embedding_digest(
        target.embedding.endpoint, target.embedding.model
    )
    os.environ["MINI8_EMBED_DIGEST"] = embed_digest
    os.environ["MINI8_EMBED_DIMENSIONS"] = str(target.embedding.dimensions)
    os.environ["MINI8_EMBED_CACHE_MODE"] = target.cache.embedding_cache_mode
    init_vectors()

    adapter_name = str(target.system_params.get("adapter") or target.subject_name)
    adapter_repo = env_dir / adapter_name
    subject_commit = git_rev_if_present(adapter_repo)
    kit_commit = git_rev_if_present(kit_dir)

    manifest_path = frozen_dir / "mini8-selection-manifest.json"
    manifest = read(manifest_path) if manifest_path.is_file() else {}
    run_id = f"daily-{target.subject_id}-{target.config_group}-{uuid.uuid4().hex[:12]}"
    existing_spec = out_dir / "run-spec.json"
    if existing_spec.is_file():
        run_id = read(existing_spec).get("run_id") or run_id

    run_spec = target.to_run_spec(
        run_date=run_date,
        run_id=run_id,
        kit_commit=kit_commit,
        subject_commit=subject_commit,
        selection_digest=str(manifest.get("selection_digest", "")),
        selection_key=str(manifest.get("selection_key", "")),
        cache_dir=str(cache_dir.resolve()),
        embedding_digest=embed_digest,
    )
    run_spec["frozen_dir"] = str(frozen_dir)
    save(out_dir / "run-spec.json", run_spec)
    save(
        out_dir / "identity.json",
        {
            "system": target.subject_name,
            "subject_id": target.subject_id,
            "config_group": target.config_group,
            "commit": subject_commit,
            "embedding": target.embedding.model,
            "digest": embed_digest,
            "selection": str(manifest.get("selection_digest", "")),
            "cutoffs": list(target.cutoffs),
        },
    )

    embed_api_key = os.getenv("EMBED_API_KEY", "").strip()
    current_scope: dict = {}
    with ExitStack() as stack:
        proxy = stack.enter_context(
            CachedEmbeddingProxy(
                upstream_base_url=target.embedding.endpoint,
                expected_model=target.embedding.model,
                event_log_path=out_dir / "cache-events.jsonl",
                scope_provider=lambda: dict(current_scope),
                cache_mode_value=target.cache.embedding_cache_mode,
                dimensions=target.embedding.dimensions,
                timeout_seconds=target.embedding.attempt_timeout_seconds,
                api_key=embed_api_key,
            )
        )
        service_key = "local-mini8"
        batch_size = int(target.system_params.get("batch_size", 32))
        max_k = max(target.cutoffs)

        if adapter_name.lower() == "resurface":
            if str(adapter_repo) not in sys.path:
                sys.path.insert(0, str(adapter_repo))
            from app import main as resurface
            from core.embedder import HttpEmbedder

            recall_paths = tuple(
                target.system_params.get("recall_paths") or ("keyword", "dense")
            )
            settings = replace(
                resurface.load(),
                db_path=str(out_dir / "memory.sqlite"),
                api_key=service_key,
                recall_paths=recall_paths,
                rerank_enabled=bool(target.system_params.get("rerank_enabled", False)),
                stem_english=bool(target.system_params.get("stem_english", False)),
                neighbour_candidates=bool(
                    target.system_params.get("neighbour_candidates", True)
                ),
                embed_max_concurrency=int(
                    target.system_params.get("embed_max_concurrency", 64)
                ),
            )
            embedder_kwargs: dict = {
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
            stack.enter_context(
                patch.object(resurface, "_build_embedder", return_value=embedder)
            )
            app = resurface.make_app(settings)
            prefix = ""
        elif adapter_name.lower() == "mnemotree":
            for cand in (adapter_repo / "src", adapter_repo):
                if cand.is_dir() and str(cand) not in sys.path:
                    sys.path.insert(0, str(cand))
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
                    token_counter=TiktokenCounter(
                        str(target.system_params.get("tokenizer", "o200k_base"))
                    ),
                )
            )
            app = create_app(
                engine, api_key=service_key, request_log=out_dir / "service.jsonl"
            )
            prefix = "/v1/memories"
        else:
            raise ValueError(f"Unsupported competitor adapter: {adapter_name!r}")

        cli = stack.enter_context(
            TestClient(app, headers={"Authorization": "Bearer " + service_key})
        )
        questions = [
            read(p)
            for p in sorted((frozen_dir / "artifacts/canonical/queries").glob("*.json"))
        ]
        history_files = sorted(
            (frozen_dir / "artifacts/canonical/histories").glob("*.json")
        )
        if not history_files or not questions:
            raise RuntimeError(
                f"Frozen canonical fixtures missing under {frozen_dir}: "
                f"found {len(history_files)} histories and {len(questions)} queries"
            )
        time_boxed = False
        try:
            for file_path in history_files:
                if deadline_epoch is not None and time.time() >= deadline_epoch:
                    time_boxed = True
                    break
                doc = read(file_path)
                h = doc["history"]
                src = doc["source_id"]
                hid = h["history_id"]
                uid = src + "-" + slug(hid)
                events = h["events"]
                state = out_dir / f"history-{slug(hid)}.json"
                try:
                    if not state.exists() or read(state).get("status") != "complete":
                        current_scope.clear()
                        current_scope.update(
                            source_id=src,
                            history_id=hid,
                            phase="history_build",
                            query_id=None,
                        )
                        tick = time.perf_counter()
                        total = 0
                        batch_timings: list[dict[str, object]] = []
                        for sid, group in itertools.groupby(
                            events, key=lambda x: x["session_id"]
                        ):
                            block = list(group)
                            for pos in range(0, len(block), batch_size):
                                if (
                                    deadline_epoch is not None
                                    and time.time() >= deadline_epoch
                                ):
                                    time_boxed = True
                                    break
                                batch = block[pos : pos + batch_size]
                                request = {
                                    "user_id": uid,
                                    "session_id": sid,
                                    "request_id": f"{uid}-{total}",
                                    "messages": [message(evt) for evt in batch],
                                }
                                batch_tick = time.perf_counter()
                                cli.post(prefix + "/add", json=request).raise_for_status()
                                batch_wall_ms = round((time.perf_counter() - batch_tick) * 1000.0, 3)
                                batch_timings.append(
                                    {"size": len(batch), "wall_ms": batch_wall_ms}
                                )
                                total += len(batch)
                                log_jsonl(
                                    out_dir / "progress.jsonl",
                                    {
                                        "source_id": src,
                                        "history_id": hid,
                                        "phase": "history_build",
                                        "written": total,
                                        "expected": len(events),
                                        "batch_size": len(batch),
                                        "wall_ms": batch_wall_ms,
                                    },
                                )
                            if time_boxed:
                                break
                        if time_boxed:
                            break
                        elapsed_s = time.perf_counter() - tick
                        save(
                            state,
                            {
                                "source": src,
                                "history": hid,
                                "status": "complete",
                                "events": total,
                                "batch_size": batch_size,
                                "batches": batch_timings,
                                "seconds": round(elapsed_s, 4),
                                "wall_ms": round(elapsed_s * 1000.0, 3),
                            },
                        )
                    for raw in questions:
                        if (
                            deadline_epoch is not None
                            and time.time() >= deadline_epoch
                        ):
                            time_boxed = True
                            break
                        q = raw["query"]
                        qid = q["query_id"]
                        if raw["source_id"] != src or q["history_id"] != hid:
                            continue
                        target_file = out_dir / f"evidence-{slug(qid)}.json"
                        if (
                            target_file.exists()
                            and read(target_file).get("status") == "complete"
                        ):
                            continue
                        current_scope.clear()
                        current_scope.update(
                            phase="retrieval", source_id=src, history_id=hid, query_id=qid
                        )
                        recall_tick = time.perf_counter()
                        try:
                            hits = (
                                cli.post(
                                    prefix + "/search",
                                    json={
                                        "user_id": uid,
                                        "query": q["question"],
                                        "top_k": max_k,
                                    },
                                )
                                .raise_for_status()
                                .json()["data"]
                            )
                            recall_s = time.perf_counter() - recall_tick
                            if not hits or any(not hit.get("content") for hit in hits):
                                raise ValueError("Empty evidence")
                            save(
                                target_file,
                                {
                                    "source": src,
                                    "history": hid,
                                    "query": qid,
                                    "status": "complete",
                                    "hits": hits,
                                    "seconds": round(recall_s, 4),
                                    "wall_ms": round(recall_s * 1000.0, 3),
                                },
                            )
                            print(
                                target.subject_name,
                                src,
                                qid,
                                "evidence",
                                len(hits),
                                flush=True,
                            )
                        except Exception as exc:
                            recall_s = time.perf_counter() - recall_tick
                            save(
                                target_file,
                                {
                                    "source": src,
                                    "history": hid,
                                    "query": qid,
                                    "status": "failed",
                                    "error": str(exc)[:400],
                                    "seconds": round(recall_s, 4),
                                    "wall_ms": round(recall_s * 1000.0, 3),
                                },
                            )
                    if time_boxed:
                        break
                except Exception as exc:
                    save(
                        state,
                        {
                            "source": src,
                            "history": hid,
                            "status": "failed",
                            "error": str(exc)[:400],
                        },
                    )
                    print(
                        target.subject_name,
                        src,
                        hid,
                        type(exc).__name__,
                        str(exc)[:150],
                        flush=True,
                    )
        except KeyboardInterrupt:
            time_boxed = True
        finally:
            save(
                out_dir / "timing.json",
                {
                    "started_at": started_at,
                    "retrieval_finished_at": datetime.now(SHANGHAI_TZ).isoformat(
                        timespec="seconds"
                    ),
                    "retrieval_phase_seconds": round(
                        time.perf_counter() - started_mono, 4
                    ),
                },
            )
            if time_boxed:
                save(
                    out_dir / "run-status.json",
                    {
                        "schema_version": 1,
                        "completion_reason": "time_boxed",
                        "phase": "retrieval",
                        "time_limit_seconds": time_limit_seconds,
                        "finished_at": datetime.now(SHANGHAI_TZ).isoformat(
                            timespec="seconds"
                        ),
                    },
                )
    print(
        target.subject_name,
        "retrieval time_boxed" if time_boxed else "retrieval finished",
        flush=True,
    )
    return 3 if time_boxed else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite-config", type=Path, default=DEFAULT_SUITE)
    parser.add_argument("--target", default=None, help="Target id in daily_suite.yml")
    parser.add_argument(
        "--system",
        default=None,
        help="Competitor subject name/id (e.g. Resurface, mnemotree)",
    )
    parser.add_argument("--config-group", default=None)
    parser.add_argument(
        "--frozen-dir",
        type=Path,
        required=True,
        help="Directory with frozen artifacts/canonical",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output directory for this competitor run",
    )
    parser.add_argument(
        "--env-dir",
        type=Path,
        default=None,
        help="Directory containing competitor repos",
    )
    parser.add_argument(
        "--cache-dir", type=Path, default=None, help="Shared SQLite cache directory"
    )
    parser.add_argument("--run-date", default=None, help="YYYY-MM-DD")
    parser.add_argument("--deadline-epoch", type=float, default=None)
    parser.add_argument("--time-limit-seconds", type=float, default=None)
    args = parser.parse_args(argv)

    def _handle_sigterm(_signum, _frame):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    target = _resolve_target(args)
    bench_root = Path(
        os.getenv("DAILY_BENCH_ROOT", "/Volumes/data1/agent-memory-daily-bench")
    )
    env_dir = (
        args.env_dir or Path(os.getenv("MINI8_WORK", str(bench_root / "env")))
    ).resolve()
    kit_dir = Path(os.getenv("MINI8_KIT", str(MINI8_DIR.parent))).resolve()
    cache_dir = (
        args.cache_dir or Path(os.getenv("MINI8_CACHE_DIR", str(bench_root / "cache")))
    ).resolve()
    run_date = args.run_date or datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")

    template_dir = kit_dir / "template"
    sut_dir = Path(os.getenv("MINI8_SUT", str(env_dir / "sut"))).resolve()
    ordered_paths = [str(MINI8_DIR), str(template_dir), str(sut_dir)]
    sys.path[:] = ordered_paths + [p for p in sys.path if p not in ordered_paths]

    return run_competitor_memory(
        target,
        out_dir=args.out,
        frozen_dir=args.frozen_dir,
        env_dir=env_dir,
        kit_dir=kit_dir,
        run_date=run_date,
        cache_dir=cache_dir,
        deadline_epoch=args.deadline_epoch,
        time_limit_seconds=args.time_limit_seconds,
    )


if __name__ == "__main__":
    raise SystemExit(main())
