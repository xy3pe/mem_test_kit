"""Score competitor retrieval results with pinned task protocols and emit fixed daily reports."""

from __future__ import annotations

import argparse
import fcntl
import getpass
import hashlib
import json
import os
import signal
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

MINI8_DIR = Path(__file__).resolve().parents[1]
if str(MINI8_DIR) not in sys.path:
    sys.path.insert(0, str(MINI8_DIR))

from daily_report import generate_report_for_run
from failure_diagnosis import normalize_competitor_contexts
from suite_config import TargetConfig, load_suite_config

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_SUITE = MINI8_DIR / "daily_suite.yml"


def slug(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def read_json(path: Path) -> dict:
    return json.loads(path.read_bytes())


def _safe_read_json(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError):
        return default


def commit_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, 0o644)
    tmp.replace(path)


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


def _resolve_api_key() -> str:
    from response_transport import load_llm_api_keys

    keys = load_llm_api_keys()
    key = keys[0] if keys else ""
    if key:
        return key
    if sys.stdin.isatty():
        key = getpass.getpass("Inference credential (hidden): ").strip()
    if not key:
        raise ValueError(
            "Missing inference credential: set API_KEY, MINI8_PROVIDER_KEY, or MINI8_PROVIDER_KEYS_FILE in environment"
        )
    return key


def _build_memory_payload(
    template_dir: Path, target: TargetConfig, custom_config: Path | None
) -> dict:
    if custom_config is not None and custom_config.is_file():
        raw = yaml.safe_load(custom_config.read_text(encoding="utf-8"))
    else:
        raw = yaml.safe_load(
            (template_dir / "evaluation/configs/longmemeval_0804.yml").read_text(
                encoding="utf-8"
            )
        )
    payload = raw.get("memory_api", raw)
    globals_cfg = payload.setdefault("globals", {})
    globals_cfg["llm_token_limit_enabled"] = True
    globals_cfg["llm_max_tokens"] = target.llm.max_tokens
    globals_cfg["qa_llm_max_attempts"] = target.llm.max_attempts
    globals_cfg["qa_llm_attempt_timeout_seconds"] = target.llm.attempt_timeout_seconds
    globals_cfg["qa_llm_deadline_seconds"] = target.llm.deadline_seconds
    return payload


def score_competitor(
    target: TargetConfig,
    *,
    out_dir: Path,
    frozen_dir: Path,
    template_dir: Path,
    cache_dir: Path,
    memory_config: Path | None = None,
    retry_failed: bool = False,
    deadline_epoch: float | None = None,
    time_limit_seconds: float | None = None,
) -> int:
    from daily_metrics import public_error
    from deepseek_worker import DailyLLMCall
    from evaluation.model_access import llm_adapter
    from evaluation.scripts.canonical_job_worker import (
        DEFAULT_TASK_PROTOCOL_RESOLVER,
        TaskProtocolRunner,
        _build_adapters,
        query_from_mapping,
        snapshot_value,
    )
    from response_transport import llm_store, telemetry_scope

    out_dir = out_dir.resolve()
    frozen_dir = frozen_dir.resolve()
    os.umask(0o077)
    score_started = time.perf_counter()

    key = _resolve_api_key()
    os.environ["API_KEY"] = key
    os.environ["JUDGE_API_KEY"] = os.getenv("JUDGE_API_KEY") or key
    os.environ["MODEL_NAME"] = target.llm.model
    os.environ["ANSWER_JUDGE_MODEL"] = target.llm.model
    os.environ["API_BASE"] = target.llm.endpoint
    os.environ["JUDGE_BASE_URL"] = target.llm.endpoint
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
    os.environ["MINI8_LLM_CACHE_MODE"] = target.cache.llm_cache_mode
    os.environ["MINI8_LLM_RPM"] = str(target.llm.rpm)

    effective_cache_dir = (
        cache_dir.resolve()
        if target.cache.shared_llm_cache
        else (out_dir / "llm-cache").resolve()
    )
    os.environ["MINI8_CACHE_DIR"] = str(effective_cache_dir)
    os.environ["RUN_ID"] = (
        read_json(out_dir / "run-spec.json").get(
            "run_id", f"competitor-{target.subject_id}"
        )
        if (out_dir / "run-spec.json").is_file()
        else f"competitor-{target.subject_id}"
    )

    llm_adapter.LLMCall = DailyLLMCall
    llm_store()

    payload = _build_memory_payload(template_dir, target, memory_config)
    all_queries = [
        read_json(p)
        for p in sorted((frozen_dir / "artifacts/canonical/queries").glob("*.json"))
    ]
    if not all_queries:
        raise RuntimeError(
            f"No canonical query fixtures found under {frozen_dir / 'artifacts/canonical/queries'}"
        )
    failed_count = 0
    time_boxed = False
    try:
        for doc in all_queries:
            if deadline_epoch is not None and time.time() >= deadline_epoch:
                time_boxed = True
                break
            q = query_from_mapping(doc["query"])
            src = str(doc["source_id"])
            evidence_path = out_dir / f"evidence-{slug(q.query_id)}.json"
            hist_path = out_dir / f"history-{slug(q.history_id)}.json"
            evidence_obj: dict | None = None
            if evidence_path.is_file():
                parsed_ev = _safe_read_json(evidence_path)
                evidence_obj = (
                    parsed_ev
                    if isinstance(parsed_ev, dict)
                    else {
                        "status": "failed",
                        "error": f"corrupt_artifact: {evidence_path.name}",
                    }
                )
            elif hist_path.is_file():
                parsed_hist = _safe_read_json(hist_path)
                if not isinstance(parsed_hist, dict):
                    evidence_obj = {
                        "status": "failed",
                        "error": f"corrupt_artifact: {hist_path.name}",
                    }
                elif parsed_hist.get("status") != "complete":
                    evidence_obj = parsed_hist
                else:
                    # History finished building, but per-query evidence-*.json was never written
                    # (e.g. memory_run.py hit time-box or SIGTERM between history build and search).
                    evidence_obj = {
                        "status": "failed",
                        "error": "Missing evidence artifact",
                    }
            else:
                evidence_obj = {
                    "status": "failed",
                    "error": "Missing evidence artifact",
                }

            retrieval_latency_ms = evidence_obj.get("wall_ms")
            if retrieval_latency_ms is None and isinstance(
                evidence_obj.get("seconds"), (int, float)
            ):
                retrieval_latency_ms = float(evidence_obj["seconds"]) * 1000.0

            q = replace(
                q,
                metadata={
                    **q.metadata,
                    "source_id": src,
                    "query_id": q.query_id,
                    "question_type": q.raw_family,
                },
            )
            protocol, binding = DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(q, source_id=src)
            os.environ["LME_AUDIT_SAMPLE"] = f"{q.history_id}/1"

            for k in target.cutoffs:
                if deadline_epoch is not None and time.time() >= deadline_epoch:
                    time_boxed = True
                    break
                score_dir = out_dir / "scores" / slug(q.query_id) / str(k)
                target_file = score_dir / "result.json"
                if target_file.exists():
                    existing_row = _safe_read_json(target_file)
                    if isinstance(existing_row, dict) and (
                        existing_row.get("status") == "succeeded" or not retry_failed
                    ):
                        continue
                row: dict = {
                    "source": src,
                    "query": q.query_id,
                    "history": q.history_id,
                    "depth": k,
                    "protocol": protocol.protocol_id,
                    "retrieval_latency_ms": retrieval_latency_ms,
                }
                raw_hits = evidence_obj.get("hits")
                hits_valid = isinstance(raw_hits, list) and all(
                    isinstance(hit, dict) and isinstance(hit.get("content"), str)
                    for hit in raw_hits[:k]
                )
                if evidence_obj.get("status") != "complete" or not hits_valid:
                    row.update(
                        status="blocked",
                        error=evidence_obj.get("error")
                        or (
                            "Missing sealed history"
                            if evidence_obj.get("status") != "complete"
                            else "corrupt_artifact: invalid or missing hits in evidence artifact"
                        ),
                        actual_k=0,
                    )
                    commit_json(target_file, row)
                    failed_count += 1
                    continue

                top_hits = raw_hits[:k]
                contexts = [hit["content"] for hit in top_hits]
                row["retrieved_contexts"] = list(
                    normalize_competitor_contexts(top_hits, top_k=k)
                )
                score_dir.mkdir(parents=True, exist_ok=True)
                os.environ["LME_CLIENT_API_AUDIT_PATH"] = str(
                    score_dir / "api_audit.jsonl"
                )
                answer_adapter, judge_adapter = _build_adapters(
                    payload,
                    timeout_seconds=target.llm.qa_timeout_seconds,
                )
                runner = TaskProtocolRunner(
                    protocol=protocol,
                    binding=binding,
                    answer_adapter=answer_adapter,
                    judge_adapter=judge_adapter,
                )
                tick = time.perf_counter()
                try:
                    with telemetry_scope(
                        phase="query_eval",
                        source_id=src,
                        history_id=q.history_id,
                        query_id=q.query_id,
                        top_k=k,
                    ):
                        result = runner.execute(
                            q,
                            contexts,
                            observe_answer_input=lambda _answer_input: None,
                        )
                    row.update(
                        status="succeeded",
                        answer=result.answer.answer,
                        judge=snapshot_value(result.judge),
                        logical_prompt_tokens=result.prompt_tokens,
                        logical_completion_tokens=result.completion_tokens,
                        answer_latency_ms=round(result.answer_latency_ms, 3),
                        judge_latency_ms=round(result.judge_latency_ms, 3),
                    )
                except Exception as exc:
                    failed_count += 1
                    row.update(
                        status="failed",
                        error=public_error(str(exc)),
                        error_type=type(exc).__name__,
                    )
                row.update(
                    actual_k=len(contexts), seconds=round(time.perf_counter() - tick, 4)
                )
                commit_json(target_file, row)
                print(
                    target.subject_name, src, q.query_id, k, row["status"], flush=True
                )
            if time_boxed:
                break
    except KeyboardInterrupt:
        time_boxed = True
    finally:
        prev_sigterm = None
        try:
            prev_sigterm = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        except (ValueError, OSError):
            pass
        try:
            timing_path = out_dir / "timing.json"
            raw_timing = _safe_read_json(timing_path, {})
            timing = dict(raw_timing) if isinstance(raw_timing, dict) else {}
            elapsed_scoring = round(time.perf_counter() - score_started, 4)
            prev_scoring = (
                float(timing.get("scoring_phase_seconds", 0.0))
                if retry_failed
                and isinstance(timing.get("scoring_phase_seconds"), (int, float))
                else 0.0
            )
            scoring_seconds = round(prev_scoring + elapsed_scoring, 4)
            raw_ret_sec = timing.get("retrieval_phase_seconds")
            retrieval_seconds = (
                float(raw_ret_sec)
                if isinstance(raw_ret_sec, (int, float))
                and not isinstance(raw_ret_sec, bool)
                else 0.0
            )
            timing.update(
                finished_at=datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
                scoring_phase_seconds=scoring_seconds,
                total_wall_seconds=round(retrieval_seconds + scoring_seconds, 4),
            )
            commit_json(timing_path, timing)

            # Inspect actual on-disk result completeness so `--retry-failed` can clear
            # a stale `time_boxed` status once every planned (query, cutoff) is accounted for.
            missing_results = 0
            incomplete_results = 0
            blocked_missing_evidence = 0
            for doc in all_queries:
                q_obj = query_from_mapping(doc["query"])
                for k in target.cutoffs:
                    res_path = out_dir / "scores" / slug(q_obj.query_id) / str(k) / "result.json"
                    res_doc = _safe_read_json(res_path)
                    if not isinstance(res_doc, dict):
                        missing_results += 1
                    elif res_doc.get("status") != "succeeded":
                        incomplete_results += 1
                        if res_doc.get("status") == "blocked" and "missing" in str(
                            res_doc.get("error") or ""
                        ).lower():
                            blocked_missing_evidence += 1

            prior_status_path = out_dir / "run-status.json"
            prior_doc = _safe_read_json(prior_status_path, {})
            prior_time_boxed = (
                isinstance(prior_doc, dict)
                and prior_doc.get("completion_reason") == "time_boxed"
            )
            # Inherit prior time_boxed only if planned results are still missing or blocked on
            # missing upstream retrieval evidence — never mask a genuine scoring failure as time_boxed.
            effective_time_boxed = time_boxed or (
                prior_time_boxed
                and (missing_results > 0 or blocked_missing_evidence > 0)
            )
            any_failures = failed_count > 0 or incomplete_results > 0 or missing_results > 0
            commit_json(
                prior_status_path,
                {
                    "schema_version": 1,
                    "completion_reason": (
                        "time_boxed"
                        if effective_time_boxed
                        else ("completed" if not any_failures else "failed")
                    ),
                    "time_limit_seconds": time_limit_seconds,
                    "finished_at": datetime.now(SHANGHAI_TZ).isoformat(
                        timespec="seconds"
                    ),
                },
            )
            generate_report_for_run(
                out_dir, frozen_dir=frozen_dir, subject_type="competitor"
            )
        finally:
            if prev_sigterm is not None:
                try:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                except (ValueError, OSError):
                    pass
    if effective_time_boxed:
        return 3
    return 0 if not any_failures else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite-config", type=Path, default=DEFAULT_SUITE)
    parser.add_argument("--target", default=None)
    parser.add_argument("--system", default=None)
    parser.add_argument("--config-group", default=None)
    parser.add_argument("--frozen-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cache-dir", type=Path, default=None)
    parser.add_argument("--memory-config", type=Path, default=None)
    parser.add_argument("--retry-failed", action="store_true")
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
    env_dir = Path(os.getenv("MINI8_WORK", str(bench_root / "env"))).resolve()
    kit_dir = Path(os.getenv("MINI8_KIT", str(MINI8_DIR.parent))).resolve()
    template_dir = kit_dir / "template"
    sut_dir = Path(os.getenv("MINI8_SUT", str(env_dir / "sut"))).resolve()
    cache_dir = (
        args.cache_dir or Path(os.getenv("MINI8_CACHE_DIR", str(bench_root / "cache")))
    ).resolve()

    ordered_paths = [str(MINI8_DIR), str(template_dir), str(sut_dir)]
    sys.path[:] = ordered_paths + [p for p in sys.path if p not in ordered_paths]

    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / ".scoring.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return score_competitor(
            target,
            out_dir=args.out,
            frozen_dir=args.frozen_dir,
            template_dir=template_dir,
            cache_dir=cache_dir,
            memory_config=args.memory_config,
            retry_failed=args.retry_failed,
            deadline_epoch=args.deadline_epoch,
            time_limit_seconds=args.time_limit_seconds,
        )


if __name__ == "__main__":
    raise SystemExit(main())
