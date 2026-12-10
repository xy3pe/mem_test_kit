"""Recover a canonical query after an audited model or judge parser failure."""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mem_eval.common.contracts.serialization import canonical_sha256
from mem_eval.common.hashing import sha256_bytes
from mem_eval.engine.launcher.manifest import history_build_path, query_result_path
from mem_eval.model_access.dataset_protocols.locomo_refined import _extract_json_object
from mem_eval.storage.evaluation_jobs import EvaluationJob, EvaluationJobStore
from mem_eval.storage.run_store import RunStore


@dataclass(frozen=True)
class QueryRetryRequest:
    """Validated inputs for auditing and optionally requeuing a failed canonical query."""

    experiment_root: Path
    artifact_root: Path
    run_store_path: Path
    run_id: str
    query_id: str
    apply: bool
    judge_cache_pair: tuple[Path, Path] | None = None


@dataclass(frozen=True)
class _ValidatedRetryTarget:
    job: EvaluationJob
    history_id: str
    source_id: str
    queued_count: int


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _member(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError("artifact path escapes root")
    return path


def _terminal_archive(root: Path, run_id: str, queued: int) -> tuple[Path, list[Path]]:
    launcher = root / "runtime/canonical-launcher.json"
    paths = [launcher, root / "report.json", root / "report.md", root / "EXPERIMENT_FAILED"]
    if (root / "EXPERIMENT_COMPLETE").exists():
        raise ValueError("failed run has a conflicting completion marker")
    if not launcher.is_file() and queued and not any(path.exists() for path in paths):
        return root / "runtime/retry-history", []
    raw = launcher.read_bytes()
    state = json.loads(raw)
    valid_state = state["run_id"] == run_id and state["status"] == "failed"
    if not valid_state or not all(path.is_file() for path in paths):
        raise ValueError("failed run terminal publication is incomplete")
    return root / "runtime/retry-history" / sha256_bytes(raw), paths


def _verify_judge_recovery_cache(
    source: Path,
    recovery: Path,
    call: Mapping[str, Any],
) -> dict[str, str]:
    source = source.resolve(strict=True)
    recovery = recovery.resolve(strict=True)
    if source.samefile(recovery):
        raise ValueError("Judge recovery requires an isolated cache")
    request_hashes = (
        bytes.fromhex(call["system_context_sha256"]),
        bytes.fromhex(call["user_input_sha256"]),
    )
    matches: list[bytes] = []
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            "SELECT cache_key,response_blob FROM llm_responses WHERE profile_id='exact-chat-v1' "
            "AND system_context_sha256=? AND user_input_sha256=?",
            request_hashes,
        )
        for key, blob in rows:
            content = json.loads(zlib.decompress(blob))["choices"][0]["message"]["content"]
            if sha256_bytes(content.encode("utf-8")) != call["output_sha256"]:
                continue
            try:
                _extract_json_object(content)
            except json.JSONDecodeError:
                matches.append(key)
    if len(matches) != 1:
        raise ValueError("expected one cached response rejected by the LoCoMo parser")
    (matched_key,) = matches
    with closing(sqlite3.connect(recovery.as_uri() + "?mode=ro", uri=True)) as db:
        exists = db.execute(
            "SELECT 1 FROM llm_responses WHERE cache_key=?", (matched_key,)
        ).fetchone()
        if exists:
            raise ValueError("the malformed reply remains in the recovery cache")
    return {
        "cache_key": matched_key.hex(),
        "cache_path": str(recovery),
        "response_sha256": str(call["output_sha256"]),
    }


def _validate_target_job(
    run_store_path: Path,
    artifact_root: Path,
    run_id: str,
    query_id: str,
) -> _ValidatedRetryTarget:
    run_store = RunStore(run_store_path, read_only=True)
    run = run_store.get_run(run_id)
    jobs = EvaluationJobStore(run_store, read_only=True)
    snapshot = jobs.snapshot(run_id)
    if run is None or run.status != "failed" or snapshot.running:
        raise ValueError("query retry requires a failed run with no live jobs")

    selection = _read_json(artifact_root / "canonical/selection.json")
    selection_identity = (
        selection["run_id"],
        selection["method_fingerprint"],
        selection["deployment_id"],
    )
    run_identity = (run.run_id, run.method_fingerprint, run.deployment_id)
    if selection_identity != run_identity:
        raise ValueError("frozen selection and RunStore identities differ")

    relative = selection["query_paths"].get(query_id)
    if relative is None:
        raise ValueError("query is not in the frozen selection")
    payload = _read_json(_member(artifact_root, relative))
    history_id = str(payload["history_id"])
    job_id = jobs.job_id(run_id, "query_eval", history_id, query_id)
    history_job_id = jobs.job_id(run_id, "history_build", history_id)
    projection = {item.job_id: item for item in jobs.list_jobs(run_id)}
    job = projection.get(job_id)
    history_job = projection.get(history_job_id)

    job_ready = job is not None and job.status == "failed"
    history_ready = history_job is not None and history_job.status == "succeeded"
    if not job_ready or not history_ready:
        raise ValueError("expected a failed frozen query with a successful history")
    payload_matches = payload["query"][
        "query_id"
    ] == query_id and job.payload_sha256 == canonical_sha256(payload["query"])
    if not payload_matches:
        raise ValueError("expected a failed frozen query with a successful history")

    build = _read_json(artifact_root / history_build_path(history_id))
    if build["history_id"] != history_id or build["source_id"] != payload["source_id"]:
        raise ValueError("history build identity differs from frozen query")
    return _ValidatedRetryTarget(
        job=job,
        history_id=history_id,
        source_id=str(payload["source_id"]),
        queued_count=snapshot.queued,
    )


def _load_final_qa_call(output_dir: Path, query_id: str) -> dict[str, Any]:
    final_call: dict[str, Any] | None = None
    with (output_dir / "api_audit.jsonl").open(encoding="utf-8") as audit:
        for line in audit:
            row = json.loads(line)
            is_qa_attempt = row.get("event") == "model_call_attempt" and row.get("stage") in {
                "answer",
                "judge",
            }
            if not is_qa_attempt:
                continue
            if row.get("failure_class") == "content_policy_rejected":
                raise ValueError("content policy rejection is not eligible for retry")
            final_call = row
    if final_call is None or final_call.get("query_id") != query_id:
        raise ValueError("missing audit for the final QA attempt")
    return final_call


def _is_locomo_judge_parse_failure(
    source_id: str,
    outcome: Mapping[str, Any],
    final_call: Mapping[str, Any],
) -> bool:
    if source_id != "locomo_refined" or outcome.get("failure_class") != "JSONDecodeError":
        return False
    return (
        final_call.get("stage") == "judge"
        and final_call.get("status") == "success"
        and final_call.get("http_status") == 200
    )


def _is_rate_or_quota_failure(
    outcome: Mapping[str, Any],
    final_call: Mapping[str, Any],
) -> bool:
    if outcome.get("failure_class") != "ModelCallError":
        return False
    return (
        final_call.get("status") == "error"
        and final_call.get("http_status") == 429
        and final_call.get("failure_class") in {"rate_limited", "quota_exceeded"}
    )


def _resolve_retry_reason(
    source_id: str,
    outcome: Mapping[str, Any],
    final_call: Mapping[str, Any],
    judge_cache_pair: tuple[Path, Path] | None,
) -> tuple[str, dict[str, str] | None]:
    if judge_cache_pair is not None and _is_locomo_judge_parse_failure(
        source_id, outcome, final_call
    ):
        cache_evidence = _verify_judge_recovery_cache(
            judge_cache_pair[0], judge_cache_pair[1], final_call
        )
        return "judge_json_parse_failure", cache_evidence
    if judge_cache_pair is None and _is_rate_or_quota_failure(outcome, final_call):
        return str(final_call["failure_class"]), None
    raise ValueError("final QA attempt is not a recorded rate or quota limit")


def _apply_archive_and_requeue(
    *,
    archives: Sequence[tuple[Path, list[Path]]],
    run_store_path: Path,
    job: EvaluationJob,
    reason: str,
    cache_evidence: dict[str, str] | None,
) -> None:
    created: list[Path] = []
    moved: list[tuple[Path, Path]] = []
    try:
        for folder, paths in archives:
            if not paths:
                continue
            folder.mkdir(parents=True, exist_ok=False)
            created.append(folder)
            for original in paths:
                saved = folder / original.name
                original.rename(saved)
                moved.append((original, saved))
        writable = EvaluationJobStore(RunStore(run_store_path))
        writable.requeue_failed_query(job, reason, recovery_evidence=cache_evidence)
    except Exception:
        for original, saved in reversed(moved):
            saved.rename(original)
        for folder in reversed(created):
            folder.rmdir()
        raise


def retry_failed_query(
    request: QueryRetryRequest | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """Audit failure evidence and optionally archive and requeue a single failed query."""
    if request is not None and overrides:
        raise ValueError("pass either request or keyword overrides, not both")
    req = request if request is not None else QueryRetryRequest(**overrides)

    experiment_root = Path(req.experiment_root).resolve()
    artifact_root = Path(req.artifact_root).resolve()
    target = _validate_target_job(Path(req.run_store_path), artifact_root, req.run_id, req.query_id)
    output = experiment_root / "canonical-worker/query_eval" / target.job.job_id
    already_published = (artifact_root / query_result_path(req.query_id)).exists() or (
        output / "query_execution.json"
    ).exists()
    if already_published:
        raise ValueError("query already has a published result")

    outcome = _read_json(output / "outcome.json")
    if outcome.get("status") != "failed":
        raise ValueError("query outcome is not failed")
    final_call = _load_final_qa_call(output, req.query_id)
    reason, cache_evidence = _resolve_retry_reason(
        target.source_id, outcome, final_call, req.judge_cache_pair
    )

    archive = output / "retry-history" / f"lease-{target.job.lease_epoch}"
    terminal_archive, terminal_paths = _terminal_archive(
        experiment_root, req.run_id, target.queued_count
    )
    result: dict[str, Any] = {
        "run_id": req.run_id,
        "history_id": target.history_id,
        "query_id": req.query_id,
        "job_id": target.job.job_id,
        "failure_class": reason,
        "archive": str(archive),
        "applied": False,
    }
    if cache_evidence is not None:
        result["judge_recovery_cache"] = cache_evidence
    if not req.apply:
        return result

    worker_paths = [output / name for name in ("api_audit.jsonl", "outcome.json", "worker.log")]
    _apply_archive_and_requeue(
        archives=((archive, worker_paths), (terminal_archive, terminal_paths)),
        run_store_path=Path(req.run_store_path),
        job=target.job,
        reason=reason,
        cache_evidence=cache_evidence,
    )
    return {**result, "applied": True}


__all__ = [
    "QueryRetryRequest",
    "retry_failed_query",
]
