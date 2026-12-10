"""Run a competitor memory system against frozen canonical fixtures with cached embeddings."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import signal
import time
import uuid
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval.common.timefmt import SHANGHAI_TZ
from mem_eval.storage.profile_yaml import freeze as freeze_profile_yaml
from mem_eval_workbench.daily.competitors.memory_run_adapters import (
    build_competitor_app,
    git_rev_if_present,
    resolve_embedding_digest,
)
from mem_eval_workbench.daily.response_transport import CachedEmbeddingProxy, init_vectors
from mem_eval_workbench.daily.suite_config import (
    DEFAULT_SUITE_CONFIG,
    REPO_ROOT,
    TargetConfig,
    load_suite_config,
)


@dataclass(frozen=True)
class CompetitorMemoryOptions:
    """Execution options for ``run_competitor_memory``."""

    out_dir: Path
    frozen_dir: Path
    env_dir: Path
    kit_dir: Path
    run_date: str
    cache_dir: Path
    deadline_epoch: float | None = None
    time_limit_seconds: float | None = None


def read_json(path: Path) -> Any:
    """Read and parse a UTF-8 JSON file."""
    return json.loads(path.read_bytes())


def save_json(path: Path, obj: Any) -> None:
    """Atomically write formatted JSON with 0o644 permissions."""
    atomic_write_json(path, obj, mode=0o644)


def log_jsonl(path: Path, row: dict[str, Any]) -> None:
    """Append one UTC-timestamped JSONL record to ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps({"time": datetime.now(UTC).isoformat(), **row}, ensure_ascii=False) + "\n"
        )


def slug(value: str) -> str:
    """Return a 24-hex stable slug for ``value``."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def to_competitor_message(event: dict[str, Any]) -> dict[str, Any]:
    """Convert a canonical history event into a competitor ``/add`` message object."""
    role, content = event["role"], event["content"]
    if role not in ("user", "assistant"):
        content, role = f"[{role}] {content}", "user"
    msg: dict[str, Any] = {"role": role, "content": content}
    stamp = event.get("timestamp")
    if stamp:
        try:
            dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            dt = datetime.strptime(str(stamp), "%B-%d-%Y")
        msg["timestamp"] = int((dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp() * 1000)
    return msg


def _resolve_target(args: argparse.Namespace) -> TargetConfig:
    suite = load_suite_config(args.suite_config)
    selected = suite.select_targets(
        target_ids=(args.target,) if args.target else (),
        subjects=(args.system,) if args.system else (),
        config_groups=(args.config_group,) if args.config_group else (),
        include_disabled=True,
    )
    competitors = [target for target in selected if target.subject_type == "competitor"]
    if len(competitors) != 1:
        raise SystemExit(
            f"Expected exactly 1 competitor target, matched {[t.id for t in competitors]}"
        )
    return competitors[0]


def _ingest_history(
    cli: Any,
    prefix: str,
    *,
    doc: dict[str, Any],
    runtime: dict[str, Any],
) -> bool:
    """Ingest one history into the competitor app; returns True when time-boxed."""
    hist = doc["history"]
    src = doc["source_id"]
    hid = hist["history_id"]
    uid = f"{src}-{slug(hid)}"
    events = hist["events"]
    out_dir: Path = runtime["out_dir"]
    state_path = out_dir / f"history-{slug(hid)}.json"
    if state_path.exists() and read_json(state_path).get("status") == "complete":
        return False

    current_scope: dict[str, Any] = runtime["current_scope"]
    current_scope.clear()
    current_scope.update(source_id=src, history_id=hid, phase="history_build", query_id=None)
    batch_size: int = runtime["batch_size"]
    deadline_epoch: float | None = runtime["deadline_epoch"]

    tick = time.perf_counter()
    total = 0
    batch_timings: list[dict[str, object]] = []
    for sid, group in itertools.groupby(events, key=lambda item: item["session_id"]):
        block = list(group)
        for pos in range(0, len(block), batch_size):
            if deadline_epoch is not None and time.time() >= deadline_epoch:
                return True
            batch = block[pos : pos + batch_size]
            request = {
                "user_id": uid,
                "session_id": sid,
                "request_id": f"{uid}-{total}",
                "messages": [to_competitor_message(evt) for evt in batch],
            }
            batch_tick = time.perf_counter()
            cli.post(prefix + "/add", json=request).raise_for_status()
            batch_wall_ms = round((time.perf_counter() - batch_tick) * 1000.0, 3)
            batch_timings.append({"size": len(batch), "wall_ms": batch_wall_ms})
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
    elapsed_s = time.perf_counter() - tick
    save_json(
        state_path,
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
    return False


def _search_history_queries(
    cli: Any,
    prefix: str,
    *,
    doc: dict[str, Any],
    questions: Sequence[dict[str, Any]],
    runtime: dict[str, Any],
) -> bool:
    """Run retrieval queries for one history; returns True when time-boxed."""
    hist = doc["history"]
    src = doc["source_id"]
    hid = hist["history_id"]
    uid = f"{src}-{slug(hid)}"
    out_dir: Path = runtime["out_dir"]
    current_scope: dict[str, Any] = runtime["current_scope"]
    deadline_epoch: float | None = runtime["deadline_epoch"]
    max_k: int = runtime["max_k"]
    subject_name: str = runtime["subject_name"]

    for raw in questions:
        if deadline_epoch is not None and time.time() >= deadline_epoch:
            return True
        query_doc = raw["query"]
        qid = query_doc["query_id"]
        if raw["source_id"] != src or query_doc["history_id"] != hid:
            continue
        target_file = out_dir / f"evidence-{slug(qid)}.json"
        if target_file.exists() and read_json(target_file).get("status") == "complete":
            continue
        current_scope.clear()
        current_scope.update(phase="retrieval", source_id=src, history_id=hid, query_id=qid)
        recall_tick = time.perf_counter()
        try:
            hits = (
                cli.post(
                    prefix + "/search",
                    json={"user_id": uid, "query": query_doc["question"], "top_k": max_k},
                )
                .raise_for_status()
                .json()["data"]
            )
            recall_s = time.perf_counter() - recall_tick
            if not hits or any(not hit.get("content") for hit in hits):
                raise ValueError("Empty evidence")
            save_json(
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
            print(subject_name, src, qid, "evidence", len(hits), flush=True)
        except Exception as exc:  # noqa: BLE001
            recall_s = time.perf_counter() - recall_tick
            save_json(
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
    return False


def run_competitor_memory(
    target: TargetConfig,
    *,
    options: CompetitorMemoryOptions | None = None,
    **kwargs: Any,
) -> int:
    """Ingest frozen histories and run retrieval for one competitor target."""
    from fastapi.testclient import TestClient

    opts = options if options is not None else CompetitorMemoryOptions(**kwargs)
    out_dir = opts.out_dir.resolve()
    frozen_dir = opts.frozen_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if not target.profile_metadata.get("config_snapshot"):
        snap_name = str(target.profile_metadata.get("system_profile_name") or target.config_group)
        ref = freeze_profile_yaml(out_dir, snap_name, dict(target.system_params))
        target = replace(
            target, profile_metadata={**target.profile_metadata, "config_snapshot": ref}
        )

    os.umask(0o077)
    started_at = datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")
    started_mono = time.perf_counter()

    os.environ["MINI8_CACHE_DIR"] = str(opts.cache_dir.resolve())
    embed_digest = resolve_embedding_digest(target.embedding.endpoint, target.embedding.model)
    os.environ["MINI8_EMBED_DIGEST"] = embed_digest
    os.environ["MINI8_EMBED_DIMENSIONS"] = str(target.embedding.dimensions)
    os.environ["MINI8_EMBED_CACHE_MODE"] = target.cache.embedding_cache_mode
    init_vectors()

    adapter_name = str(target.system_params.get("adapter") or target.subject_name)
    adapter_repo = opts.env_dir / adapter_name
    subject_commit = git_rev_if_present(adapter_repo)
    kit_commit = git_rev_if_present(opts.kit_dir)

    manifest_path = frozen_dir / "mini8-selection-manifest.json"
    manifest = read_json(manifest_path) if manifest_path.is_file() else {}
    run_id = f"daily-{target.subject_id}-{target.config_group}-{uuid.uuid4().hex[:12]}"
    existing_spec = out_dir / "run-spec.json"
    if existing_spec.is_file():
        run_id = read_json(existing_spec).get("run_id") or run_id

    run_spec = target.to_run_spec(
        run_date=opts.run_date,
        run_id=run_id,
        kit_commit=kit_commit,
        subject_commit=subject_commit,
        selection_digest=str(manifest.get("selection_digest", "")),
        selection_key=str(manifest.get("selection_key", "")),
        cache_dir=str(opts.cache_dir.resolve()),
        embedding_digest=embed_digest,
    )
    run_spec["frozen_dir"] = str(frozen_dir)
    save_json(out_dir / "run-spec.json", run_spec)
    save_json(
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
    current_scope: dict[str, Any] = {}
    time_boxed = False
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
        app_handle = build_competitor_app(
            adapter_name,
            target,
            context={
                "adapter_repo": adapter_repo,
                "env_dir": opts.env_dir,
                "out_dir": out_dir,
                "proxy": proxy,
                "service_key": service_key,
                "embed_api_key": embed_api_key,
                "embed_digest": embed_digest,
            },
            stack=stack,
        )
        cli = stack.enter_context(
            TestClient(app_handle.app, headers={"Authorization": "Bearer " + service_key})
        )
        questions = [
            read_json(p)
            for p in sorted((frozen_dir / "artifacts/canonical/queries").glob("*.json"))
        ]
        history_files = sorted((frozen_dir / "artifacts/canonical/histories").glob("*.json"))
        if not history_files or not questions:
            raise RuntimeError(
                f"Frozen canonical fixtures missing under {frozen_dir}: "
                f"found {len(history_files)} histories and {len(questions)} queries"
            )
        runtime = {
            "out_dir": out_dir,
            "current_scope": current_scope,
            "batch_size": int(target.system_params.get("batch_size", 32)),
            "deadline_epoch": opts.deadline_epoch,
            "max_k": max(target.cutoffs),
            "subject_name": target.subject_name,
        }
        try:
            for file_path in history_files:
                if opts.deadline_epoch is not None and time.time() >= opts.deadline_epoch:
                    time_boxed = True
                    break
                doc = read_json(file_path)
                src = doc["source_id"]
                hid = doc["history"]["history_id"]
                try:
                    if _ingest_history(cli, app_handle.prefix, doc=doc, runtime=runtime):
                        time_boxed = True
                        break
                    if _search_history_queries(
                        cli, app_handle.prefix, doc=doc, questions=questions, runtime=runtime
                    ):
                        time_boxed = True
                        break
                except Exception as exc:  # noqa: BLE001
                    save_json(
                        out_dir / f"history-{slug(hid)}.json",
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
            save_json(
                out_dir / "timing.json",
                {
                    "started_at": started_at,
                    "retrieval_finished_at": datetime.now(SHANGHAI_TZ).isoformat(
                        timespec="seconds"
                    ),
                    "retrieval_phase_seconds": round(time.perf_counter() - started_mono, 4),
                },
            )
            if time_boxed:
                save_json(
                    out_dir / "run-status.json",
                    {
                        "schema_version": 1,
                        "completion_reason": "time_boxed",
                        "phase": "retrieval",
                        "time_limit_seconds": opts.time_limit_seconds,
                        "finished_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
                    },
                )
    print(
        target.subject_name,
        "retrieval time_boxed" if time_boxed else "retrieval finished",
        flush=True,
    )
    return 3 if time_boxed else 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for running one competitor memory retrieval job."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite-config", type=Path, default=DEFAULT_SUITE_CONFIG)
    parser.add_argument("--target", default=None, help="Target id in daily_suite.yml")
    parser.add_argument("--system", default=None, help="Competitor subject name/id")
    parser.add_argument("--config-group", default=None)
    parser.add_argument("--frozen-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--env-dir", type=Path, default=None)
    parser.add_argument("--cache-dir", type=Path, default=None)
    parser.add_argument("--run-date", default=None)
    parser.add_argument("--deadline-epoch", type=float, default=None)
    parser.add_argument("--time-limit-seconds", type=float, default=None)
    args = parser.parse_args(argv)

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    target = _resolve_target(args)
    bench_root = Path(os.getenv("DAILY_BENCH_ROOT", "/Volumes/data1/agent-memory-daily-bench"))
    env_dir = (args.env_dir or Path(os.getenv("MINI8_WORK", str(bench_root / "env")))).resolve()
    kit_dir = Path(os.getenv("MINI8_KIT", str(REPO_ROOT))).resolve()
    cache_dir = (
        args.cache_dir or Path(os.getenv("MINI8_CACHE_DIR", str(bench_root / "cache")))
    ).resolve()
    run_date = args.run_date or datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")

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

__all__ = [
    "CompetitorMemoryOptions",
    "log_jsonl",
    "main",
    "read_json",
    "run_competitor_memory",
    "save_json",
    "slug",
    "to_competitor_message",
]
