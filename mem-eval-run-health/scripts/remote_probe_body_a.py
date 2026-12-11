"""Remote health probe main body (part 1)."""

from __future__ import annotations

REMOTE_BODY_A = r"""
def main():
    kit = Path(sys.argv[1])
    window_hours = float(sys.argv[2])
    window_seconds = window_hours * 3600
    now = time.time()
    cutoff = now - window_seconds
    collected_at = datetime.now().isoformat(timespec="seconds")
    config_path = sys.argv[3] if len(sys.argv) > 3 else ""
    result_path = sys.argv[4] if len(sys.argv) > 4 else ""
    state, state_path, state_path_error = resolve_run_source(
        kit, config_path, result_path
    )
    if state_path_error:
        print(json.dumps({
            "collected_at": collected_at,
            "ok": False,
            "error": "state_path_unresolved",
            "state_error": state_path_error,
        }, ensure_ascii=True))
        return 2
    if not isinstance(state, dict) or "_error" in state:
        print(json.dumps({
            "collected_at": collected_at,
            "ok": False,
            "error": "state_unavailable",
            "state_path": str(state_path),
            "state_error": state.get("_error") if isinstance(state, dict) else str(state),
        }, ensure_ascii=True))
        return 2

    result = Path(state.get("result") or "")
    deploy_value = str(state.get("deploy") or "")
    deploy = Path(deploy_value) if deploy_value else None
    if not result.is_dir():
        print(json.dumps({
            "collected_at": collected_at,
            "ok": False,
            "error": "result_unavailable",
            "result": str(result),
        }, ensure_ascii=True))
        return 2
    run_env = {}
    run_env_paths = [result / "runtime" / "run.env"]
    if deploy is not None:
        run_env_paths.insert(
            0, deploy / "runtime_tools_nightly_lme500" / "run.env"
        )
    for path in run_env_paths:
        if path.exists():
            run_env.update(parse_env(path))
    run_env.update(read_process_env(result / "runtime" / "coordinator.pid"))
    module_root = audit_module_root(kit, run_env)
    if str(module_root) not in sys.path:
        site.addsitedir(str(module_root))
    from mem_eval.engine.audit_observability import aggregate_audit_observability
    summary_path = result / "runtime" / "stage_summary.json"
    summary = read_json(summary_path) if summary_path.exists() else {}
    summary_ready = isinstance(summary, dict) and "_error" not in summary

    target_samples = len(summary.get("target_samples") or [])
    if not target_samples:
        target_samples = (
            int(summary.get("valid") or 0)
            + len(summary.get("failed") or [])
            + len(summary.get("invalid") or [])
            + len(summary.get("missing") or [])
        )

    progress = {
        "status": state.get("status"),
        "commit": state.get("commit"),
        "result": str(result),
        "deploy": str(deploy) if deploy is not None else None,
        "target_samples": target_samples,
        "valid": int(summary.get("valid") or 0),
        "failed": len(summary.get("failed") or []),
        "invalid": len(summary.get("invalid") or []),
        "missing": len(summary.get("missing") or []),
        "failed_samples": summary.get("failed") or [],
        "summary_ready": summary_ready,
    }
    scheduler = {
        "available": False,
        "state": None,
        "terminal": None,
        "queued": 0,
        "running": 0,
        "succeeded": 0,
        "failed": 0,
        "blocked": 0,
        "cancelled": 0,
        "max_workers": int(state.get("scheduler_max_workers") or 0),
    }
    evaluation_jobs = {"available": False}
    run_store = result / "runtime" / "run_store.sqlite3"
    run_id = str(state.get("run_id") or "")
    if run_id and run_store.is_file():
        try:
            connection = sqlite3.connect(
                f"file:{run_store}?mode=ro", uri=True, timeout=5
            )
            try:
                row = connection.execute(
                    "SELECT state, max_workers FROM run_schedules WHERE run_id=?", (run_id,)
                ).fetchone()
                if row is not None:
                    scheduler.update(state=row[0], max_workers=int(row[1]))
                    for status, count in connection.execute(
                        "SELECT status, COUNT(*) FROM scheduler_jobs "
                        "WHERE run_id=? GROUP BY status",
                        (run_id,),
                    ):
                        if status in scheduler:
                            scheduler[status] = int(count)
                    scheduler["terminal"] = (
                        scheduler["running"] == 0
                        and (
                            scheduler["state"] == "cancelled"
                            or (
                                scheduler["state"] == "draining"
                                and scheduler["queued"] == 0
                            )
                        )
                    )
                    scheduler["available"] = True
            finally:
                connection.close()
        except (OSError, sqlite3.Error) as exc:
            scheduler["error"] = f"{type(exc).__name__}: {exc}"
    if run_id and run_store.is_file():
        try:
            connection = sqlite3.connect(
                f"file:{run_store}?mode=ro", uri=True, timeout=5
            )
            try:
                run_row = connection.execute(
                    "SELECT status, updated_at FROM runs WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                if run_row is not None and progress["status"] == "unknown":
                    progress["status"] = run_row[0]
                    state["status"] = run_row[0]
                    state["updated_at"] = run_row[1]
                if not scheduler["available"]:
                    job_rows = list(
                        connection.execute(
                            "SELECT kind, status, COUNT(*) FROM evaluation_jobs "
                            "WHERE run_id=? GROUP BY kind, status ORDER BY kind, status",
                            (run_id,),
                        )
                    )
                    if job_rows:
                        by_kind = {}
                        for kind, status, count in job_rows:
                            by_kind.setdefault(kind, {})[status] = int(count)
                            if status in scheduler:
                                scheduler[status] += int(count)
                        evaluation_jobs = {
                            "available": True,
                            "source": "evaluation_jobs",
                            "total": sum(
                                sum(statuses.values())
                                for statuses in by_kind.values()
                            ),
                            "by_kind": by_kind,
                            "failed_jobs": [
                                {
                                    "job_id": row[0],
                                    "kind": row[1],
                                    "history_id": row[2],
                                    "query_id": row[3],
                                    "updated_at": row[4],
                                }
                                for row in connection.execute(
                                    "SELECT job_id, kind, history_id, query_id, updated_at "
                                    "FROM evaluation_jobs WHERE run_id=? AND kind='history_build' "
                                    "AND status='failed' ORDER BY updated_at",
                                    (run_id,),
                                )
                            ],
                        }
                        scheduler.update(
                            available=True,
                            state=progress["status"],
                            source="evaluation_jobs",
                        )
                        scheduler["terminal"] = (
                            scheduler["queued"] == 0
                            and scheduler["running"] == 0
                        )
            finally:
                connection.close()
        except (OSError, sqlite3.Error) as exc:
            scheduler["error"] = f"{type(exc).__name__}: {exc}"
    progress["evaluation_jobs"] = evaluation_jobs
    progress["scheduler"] = scheduler
    if summary_ready:
        for cutoff_value in (10, 20, 50):
            progress[f"correct_at_{cutoff_value}"] = summary.get(f"correct_at_{cutoff_value}")
            accuracy = summary.get(f"accuracy_at_{cutoff_value}")
            progress[f"accuracy_at_{cutoff_value}"] = accuracy
        progress["top50_by_question_type"] = {
            name: {
                "valid": values.get("valid"),
                "correct_at_50": values.get("correct_at_50"),
                "accuracy_at_50": values.get("accuracy_at_50"),
            }
            for name, values in (summary.get("by_question_type") or {}).items()
        }
        retrieval = summary.get("memory_retrieval_e2e_wall_ms") or {}
        progress["memory_retrieval_e2e_wall_ms"] = {
            key: retrieval.get(key)
            for key in ("count", "avg", "p50", "p95", "p99", "min", "max")
        }

    complete_marker = result / "EXPERIMENT_COMPLETE"
    method_markers = (
        result / "LONGMEMEVAL_NIGHTLY_COMPLETE",
        result / "LONGMEMEVAL_FIXED_CONTEXT_REPLAY_COMPLETE",
    )
    experiment_complete = complete_marker.exists()
    if evaluation_jobs["available"]:
        method_complete = canonical_completion_ready(
            result, run_id, progress["status"], scheduler
        )
    else:
        method_complete = any(path.exists() for path in method_markers)
    experiment_failed = (result / "EXPERIMENT_FAILED").exists()
    progress["gate"] = (
        "PASS"
        if experiment_complete and method_complete and not experiment_failed
        else "NOT_FINAL"
    )
    progress["experiment_complete"] = experiment_complete
    progress["method_complete"] = method_complete
    progress["experiment_failed"] = experiment_failed

    latest_completion = None
    recent_results = []
    for path in result.glob("samples/s*/attempt*/result.json"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        sample_match = re.search(r"/samples/s(\d+)/attempt", str(path))
        sample = int(sample_match.group(1)) if sample_match else None
        if latest_completion is None or mtime > latest_completion[0]:
            latest_completion = (mtime, str(path))
        if mtime >= now - 24 * 3600 and sample is not None:
            recent_results.append((mtime, sample))
    completions = {}
    for hours in (6, 12, 24):
        boundary = now - hours * 3600
        completions[f"last_{hours}h_unique_samples"] = len(
            {sample for mtime, sample in recent_results if mtime >= boundary}
        )
    if latest_completion:
        completions["latest"] = iso_timestamp(latest_completion[0])
        completions["latest_path"] = latest_completion[1]
        completions["latest_age_seconds"] = max(0, int(now - latest_completion[0]))

    process_error = None
    active_workers = 0
    scheduler_worker_processes = 0
    canonical_worker_processes = 0
    canonical_turn_rows = []
    active_samples = []
    oldest_worker_elapsed = None
    try:
        process_output = subprocess.run(
            ["ps", "-eo", "pid=,etime=,args="],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
"""
