"""Recover a canonical query after an audited model failure."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import zlib
from contextlib import closing
from pathlib import Path
from typing import Any

from ..contracts.specs import canonical_sha256
from ..model_access.dataset_protocols.locomo_refined import _extract_json_object
from ..storage.evaluation_jobs import EvaluationJobStore
from ..storage.run_store import RunStore
from .canonical_launcher import history_build_path, query_result_path


def _read(path: Path) -> dict[str, Any]:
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
    if (state["run_id"] != run_id or state["status"] != "failed"
            or not all(path.is_file() for path in paths)):
        raise ValueError("failed run terminal publication is incomplete")
    return root / "runtime/retry-history" / hashlib.sha256(raw).hexdigest(), paths


def _verify_judge_recovery_cache(
    source: Path, recovery: Path, call: dict[str, Any]
) -> dict[str, str]:
    source, recovery = source.resolve(strict=True), recovery.resolve(strict=True)
    if source.samefile(recovery):
        raise ValueError("Judge recovery requires an isolated cache")
    request_hashes = tuple(bytes.fromhex(call[field]) for field in (
        "system_context_sha256", "user_input_sha256",
    ))
    matches = []
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        for key, blob in db.execute(
            "SELECT cache_key,response_blob FROM llm_responses WHERE profile_id='exact-chat-v1' "
            "AND system_context_sha256=? AND user_input_sha256=?", request_hashes,
        ):
            content = json.loads(zlib.decompress(blob))["choices"][0]["message"]["content"]
            if hashlib.sha256(content.encode()).hexdigest() != call["output_sha256"]:
                continue
            try:
                _extract_json_object(content)
            except json.JSONDecodeError:
                matches.append(key)
    if len(matches) != 1:
        raise ValueError("expected one cached response rejected by the LoCoMo parser")
    key, = matches
    with closing(sqlite3.connect(recovery.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT 1 FROM llm_responses WHERE cache_key=?", (key,)).fetchone():
            raise ValueError("the malformed reply remains in the recovery cache")
    return {"cache_key": key.hex(), "cache_path": str(recovery),
            "response_sha256": call["output_sha256"]}


def retry_failed_query(
    *,
    experiment_root: Path,
    artifact_root: Path,
    run_store_path: Path,
    run_id: str,
    query_id: str,
    apply: bool,
    judge_cache_pair: tuple[Path, Path] | None = None,
) -> dict[str, Any]:
    experiment_root = experiment_root.resolve()
    artifact_root = artifact_root.resolve()
    run_store = RunStore(run_store_path, read_only=True)
    run = run_store.get_run(run_id)
    jobs = EvaluationJobStore(run_store, read_only=True)
    snapshot = jobs.snapshot(run_id)
    if run is None or run.status != "failed" or snapshot.running:
        raise ValueError("query retry requires a failed run with no live jobs")

    selection = _read(artifact_root / "canonical/selection.json")
    if (
        selection["run_id"], selection["method_fingerprint"], selection["deployment_id"]
    ) != (run.run_id, run.method_fingerprint, run.deployment_id):
        raise ValueError("frozen selection and RunStore identities differ")
    relative = selection["query_paths"].get(query_id)
    if relative is None:
        raise ValueError("query is not in the frozen selection")
    payload = _read(_member(artifact_root, relative))
    history_id = payload["history_id"]
    job_id = jobs.job_id(run_id, "query_eval", history_id, query_id)
    history_job_id = jobs.job_id(run_id, "history_build", history_id)
    projection = {job.job_id: job for job in jobs.list_jobs(run_id)}
    job = projection.get(job_id)
    history_job = projection.get(history_job_id)
    if (job is None or job.status != "failed" or history_job is None
            or history_job.status != "succeeded"
            or payload["query"]["query_id"] != query_id
            or job.payload_sha256 != canonical_sha256(payload["query"])):
        raise ValueError("expected a failed frozen query with a successful history")

    build = _read(artifact_root / history_build_path(history_id))
    if build["history_id"] != history_id or build["source_id"] != payload["source_id"]:
        raise ValueError("history build identity differs from frozen query")
    output = experiment_root / "canonical-worker/query_eval" / job_id
    if ((artifact_root / query_result_path(query_id)).exists()
            or (output / "query_execution.json").exists()):
        raise ValueError("query already has a published result")

    outcome = _read(output / "outcome.json")
    if outcome.get("status") != "failed":
        raise ValueError("query outcome is not failed")
    final_call = None
    with (output / "api_audit.jsonl").open(encoding="utf-8") as audit:
        for line in audit:
            row = json.loads(line)
            if row.get("event") == "model_call_attempt" and row.get("stage") in {"answer", "judge"}:
                if row.get("failure_class") == "content_policy_rejected":
                    raise ValueError("content policy rejection is not eligible for retry")
                final_call = row
    if final_call is None or final_call.get("query_id") != query_id:
        raise ValueError("missing audit for the final QA attempt")
    cache_evidence = None
    if (judge_cache_pair is not None and payload["source_id"] == "locomo_refined"
            and outcome.get("failure_class") == "JSONDecodeError"
            and final_call.get("stage") == "judge" and final_call.get("status") == "success"
            and final_call.get("http_status") == 200):
        cache_evidence = _verify_judge_recovery_cache(*judge_cache_pair, final_call)
        reason = "judge_json_parse_failure"
    elif (judge_cache_pair is None and outcome.get("failure_class") == "ModelCallError"
            and final_call.get("status") == "error" and final_call.get("http_status") == 429
            and final_call.get("failure_class") in {"rate_limited", "quota_exceeded"}):
        reason = final_call["failure_class"]
    else:
        raise ValueError("final QA attempt is not a recorded rate or quota limit")
    archive = output / "retry-history" / f"lease-{job.lease_epoch}"
    terminal_archive, terminal_paths = _terminal_archive(
        experiment_root, run_id, snapshot.queued
    )
    result = {"run_id": run_id, "history_id": history_id, "query_id": query_id,
              "job_id": job_id, "failure_class": reason, "archive": str(archive),
              "applied": False}
    if cache_evidence is not None:
        result["judge_recovery_cache"] = cache_evidence
    if not apply:
        return result

    created = []
    moved = []
    try:
        for folder, paths in (
            (archive, [output / name for name in ("api_audit.jsonl", "outcome.json", "worker.log")]),
            (terminal_archive, terminal_paths),
        ):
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
    return dict(result, applied=True)
