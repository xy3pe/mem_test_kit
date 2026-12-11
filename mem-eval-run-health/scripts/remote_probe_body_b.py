"""Remote health probe main body (part 2)."""

from __future__ import annotations

REMOTE_BODY_B = r"""
        result_text = str(result)
        for line in process_output.splitlines():
            if result_text not in line:
                continue
            if "run_e2e_eval.py" in line:
                active_workers += 1
                fields = line.strip().split(None, 2)
                elapsed = elapsed_seconds(fields[1]) if len(fields) >= 3 else 0
                if oldest_worker_elapsed is None or elapsed > oldest_worker_elapsed:
                    oldest_worker_elapsed = elapsed
                sample_match = re.search(r"/samples/s(\d+)/attempt(\d+)/", line)
                if sample_match:
                    active_samples.append(
                        {
                            "sample": int(sample_match.group(1)),
                            "attempt": int(sample_match.group(2)),
                            "elapsed_seconds": elapsed,
                        }
                    )
            elif "canonical_job_worker.py" in line:
                active_workers += 1
                canonical_worker_processes += 1
                fields = line.strip().split(None, 2)
                elapsed = elapsed_seconds(fields[1]) if len(fields) >= 3 else 0
                if oldest_worker_elapsed is None or elapsed > oldest_worker_elapsed:
                    oldest_worker_elapsed = elapsed
                history_progress = canonical_history_progress(line)
                if history_progress is not None:
                    canonical_turn_rows.append(history_progress)
            elif "scheduler_worker.py" in line:
                scheduler_worker_processes += 1
    except Exception as exc:
        process_error = f"{type(exc).__name__}: {exc}"

    active_samples.sort(key=lambda item: item["elapsed_seconds"], reverse=True)
    workers = {
        "active_eval_workers": active_workers,
        "canonical_worker_processes": canonical_worker_processes,
        "canonical_turn_progress": canonical_turn_progress(canonical_turn_rows),
        "scheduler_worker_processes": scheduler_worker_processes,
        "retrying_samples": sorted(
            item["sample"] for item in active_samples if item["attempt"] > 1
        ),
        "active_sample_count": len(active_samples),
        "oldest_worker_elapsed_seconds": oldest_worker_elapsed,
        "oldest_active_samples": active_samples[:5],
        "process_error": process_error,
    }
    if scheduler["max_workers"] == 0:
        scheduler["max_workers"] = active_workers

    llm_port = run_env.get("QA_CHAT_PORT") or run_env.get("EXTRACT_CHAT_PORT")
    bge_port = run_env.get("BGE_PORT")
    if not llm_port:
        llm_port = url_port(
            run_env.get("QA_CHAT_BASE_URL") or run_env.get("EXTRACT_CHAT_BASE_URL")
        )
    if not bge_port:
        bge_port = url_port(run_env.get("EMBED_BASE_URL"))
    manifest_path = result / "runtime" / "gateway-manifest.json"
    if not manifest_path.exists() and llm_port:
        manifest_path, llm_config_path = gateway_runtime_files(
            int(llm_port), "gateway.llm_gateway"
        )
    else:
        llm_config_path = result / "runtime" / "llm-gateway.json"
    bge_manifest_path = manifest_path
    if not bge_manifest_path and bge_port:
        bge_manifest_path, _ = gateway_runtime_files(
            int(bge_port), "gateway.embedding_gateway"
        )
    llm_token = manifest_local_token(manifest_path, "llm")
    bge_token = manifest_local_token(bge_manifest_path, "embedding")
    llm_metrics, llm_metrics_error = (
        fetch_metrics(int(llm_port), llm_token)
        if llm_port
        else (None, "run.env has no chat port")
    )
    llm_config = read_json(llm_config_path) if llm_config_path else {}
    if not isinstance(llm_config, dict) or "_error" in llm_config:
        llm_config = {}
    bge_metrics, bge_metrics_error = (
        fetch_metrics(int(bge_port), bge_token)
        if bge_port
        else (None, "run.env has no BGE port")
    )

    live_llm_policy = dict(llm_metrics.get("policy") or {}) if llm_metrics else {}
    if live_llm_policy and llm_config.get("revision") == live_llm_policy.get("revision"):
        live_llm_policy["rate_limit_cooldown_seconds"] = llm_config.get(
            "rate_limit_cooldown_seconds"
        )
        live_llm_policy["config_file_revision_matches"] = True
    elif live_llm_policy:
        live_llm_policy["config_file_revision_matches"] = False
        live_llm_policy["config_file_revision"] = llm_config.get("revision")

    llm = {
        "available": llm_metrics is not None,
        "port": int(llm_port) if llm_port else None,
        "error": llm_metrics_error,
        "logical_requests_cumulative": llm_metrics.get("logical_requests") if llm_metrics else None,
        "upstream_attempts_cumulative": (
            llm_metrics.get("upstream_attempts") if llm_metrics else None
        ),
        "transient_retries_cumulative": (
            llm_metrics.get("transient_retries") if llm_metrics else None
        ),
        "empty_retries_cumulative": llm_metrics.get("empty_retries") if llm_metrics else None,
        "concurrency": llm_metrics.get("concurrency") if llm_metrics else None,
        "key_pool": key_pool_summary(llm_metrics.get("key_pool")) if llm_metrics else None,
        "rotation": llm_metrics.get("rotation") if llm_metrics else None,
        "probe": llm_metrics.get("probe") if llm_metrics else None,
        "config": llm_metrics.get("config") if llm_metrics else None,
        "policy": live_llm_policy or None,
    }

    bge = {
        "available": bge_metrics is not None,
        "port": int(bge_port) if bge_port else None,
        "error": bge_metrics_error,
        "requests_cumulative": bge_metrics.get("requests") if bge_metrics else None,
        "successes_cumulative": bge_metrics.get("successes") if bge_metrics else None,
        "failures_cumulative": bge_metrics.get("failures") if bge_metrics else None,
        "upstream_429_cumulative": bge_metrics.get("upstream_429") if bge_metrics else None,
        "concurrency": bge_metrics.get("concurrency") if bge_metrics else None,
        "key_pool": key_pool_summary(bge_metrics.get("key_pool")) if bge_metrics else None,
        "rate_limit": bge_metrics.get("rate_limit") if bge_metrics else None,
        "config": bge_metrics.get("config") if bge_metrics else None,
    }

    audit_root = result
    if (
        llm_config_path
        and llm_config_path.exists()
        and llm_config_path.parent != result / "runtime"
    ):
        audit_root = llm_config_path.parent.parent
    audit_report = aggregate_audit_observability(
        audit_root, window_hours=window_hours, now=now
    )
    if audit_root != result:
        audit_report["business"] = aggregate_audit_observability(
            result, window_hours=window_hours, now=now
        )["business"]
    audit = dict(audit_report["business"])
    audit["final_records"] = audit["business_attempts"]
    audit["upstream_attempts"] = audit_report["gateway"]["llm"]["upstream_attempts"]
    audit["extra_upstream_attempts"] = max(
        0, audit["upstream_attempts"] - audit["logical_llm_requests"]
    )

    api_errors = Counter()
    business_retry_records = 0
    business_parse_error_indicators = 0
    business_log_files_scanned = 0
    timestamp_pattern = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]")
    parse_terms = (
        "jsondecodeerror",
        "json.decoder",
        "invalid json",
        "failed to parse",
        "parsing failed",
        "parse response",
    )
    cutoff_text = datetime.fromtimestamp(cutoff).strftime("%Y-%m-%d %H:%M:%S")

    def inspect_business_log(path):
        chunk = 262144
        while True:
            size = path.stat().st_size
            offset = max(0, size - chunk)
            file_errors = Counter()
            file_retries = 0
            file_parse_indicators = 0
            found_before_cutoff = False
            with path.open("rb") as handle:
                handle.seek(offset)
                if offset:
                    handle.readline()
                for raw_line in handle:
                    line = raw_line.decode("utf-8", errors="replace")
                    match = timestamp_pattern.match(line)
                    if not match:
                        continue
                    if match.group(1) < cutoff_text:
                        found_before_cutoff = True
                        continue
                    if "OpenAILLM: API error" in line:
                        status_match = re.search(r"Error code: (\d+)", line)
                        if status_match:
                            file_errors[status_match.group(1)] += 1
                    if "LLM call failed" in line and "retrying" in line:
                        file_retries += 1
                    lowered = line.lower()
                    if any(term in lowered for term in parse_terms):
                        if all(
                            term not in lowered for term in ("content=", "candidate", "built unit")
                        ):
                            file_parse_indicators += 1
            if found_before_cutoff or offset == 0:
                return file_errors, file_retries, file_parse_indicators
            chunk *= 4

    for log_path in result.glob("samples/s*/attempt*/run.log"):
        try:
            if log_path.stat().st_mtime < cutoff:
                continue
            business_log_files_scanned += 1
            file_errors, file_retries, file_parse_indicators = inspect_business_log(log_path)
            api_errors.update(file_errors)
            business_retry_records += file_retries
            business_parse_error_indicators += file_parse_indicators
        except OSError:
            continue

    terminal_requests = api_errors.get("502", 0) + api_errors.get("503", 0)
    rolling_aggregate = audit_report["rolling"]
    rolling = {
        "window_hours": window_hours,
        "window_start": audit_report["window_start"],
        "business_requests": rolling_aggregate["logical_llm_requests"],
        "business_attempts": rolling_aggregate["business_attempts"],
        "business_requests_exact": audit["exists"],
        "terminal_502_503_requests": terminal_requests,
        "proxy_requests": rolling_aggregate["proxy_requests"],
        "upstream_attempts": rolling_aggregate["upstream_attempts"],
        "upstream_attempts_exact": audit_report["gateway"]["llm"]["exists"],
        "extra_upstream_attempts": audit["extra_upstream_attempts"],
        "cache_hit": rolling_aggregate["cache_hit"],
        "cache_miss": rolling_aggregate["cache_miss"],
        "cache_bypass": rolling_aggregate["cache_bypass"],
        "parse_failures": rolling_aggregate["parse_failures"],
        "upstream_429": audit_report["gateway"]["llm"]["upstream_429"],
        "rate_limit_failures": rolling_aggregate["rate_limit_429"],
        "quota_rotations": rolling_aggregate["quota"],
        "auth_rotations": rolling_aggregate["auth"],
        "transient_failures": rolling_aggregate["transient"],
        "bge_requests": rolling_aggregate["bge_requests"],
        "bge_429": rolling_aggregate["bge_429"],
        "business_retry_records": business_retry_records,
        "business_api_errors": dict(api_errors),
        "business_parse_error_indicators": business_parse_error_indicators,
        "business_log_files_scanned": business_log_files_scanned,
    }

    if state.get("status") != "running":
        health = str(state.get("status") or "unknown")
    elif active_workers == 0:
        health = "running-state-but-no-active-workers"
    elif llm_metrics is None:
        health = "active-workers-llm-metrics-unavailable"
    elif audit["last_age_seconds"] is not None and audit["last_age_seconds"] > 1800:
        health = "active-workers-llm-audit-stale"
    else:
        health = "active"

    payload = {
        "ok": True,
        "collected_at": collected_at,
        "state_updated_at": state.get("updated_at"),
        "health": health,
        "run": progress,
        "completions": completions,
        "workers": workers,
        "llm_proxy": llm,
        "bge_proxy": bge,
        "llm_rolling": rolling,
        "llm_audit": audit,
    }
    capture = dict(audit["diagnostic_capture"])
    capture["enabled"] = (
        str(run_env.get("MODEL_IO_CAPTURE_ENABLED", "false")).lower() == "true"
    )
    payload["gateway_audit"] = audit_report["gateway"]
    payload["diagnostic_capture"] = capture
    print(json.dumps(payload, ensure_ascii=True, sort_keys=True))


if __name__ == "__main__":
    main()
"""
