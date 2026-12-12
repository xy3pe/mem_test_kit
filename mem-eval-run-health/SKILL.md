---
name: mem-eval-run-health
description: Check the current Mem Eval LongMemEval run and summarize progress, active workers, LLM/BGE proxy health, diagnostic capture, and rolling business/Gateway audit statistics. Use for latest-run status requests; do not use it to start, stop, or modify a run.
metadata:
  short-description: Summarize Mem Eval run and proxy health
---

# Mem Eval Run Health

Produce one combined read-only health report for the latest Mem Eval LongMemEval run. The report covers
run progress, active workers, LLM/BGE Gateway state, per-attempt diagnostics, and rolling audit counts.

Run the bundled helper instead of assembling ad hoc SSH, `status`, `metrics`, and audit commands:

```bash
python3 mem-eval-run-health/scripts/check_mem_eval_run.py
```

Useful options:

- `--host HOST`: SSH host; default `mem2-lme`.
- `--kit PATH`: remote kit root; default `/home/agent-memory/daily-bench/current`.
- `--python PATH` selects a shared remote interpreter. The default is `<kit>/.venv/bin/python`.
- `--config PATH`: remote `config.env` used to resolve `BASE/nightly/state.json`; pass this for
  isolated runs.
- `--result PATH`: remote result directory for a manual run without `state.json`; the helper reads
  the run store, coordinator process environment, shared Gateway manifest and active workers.
  Without an explicit run ID the store must identify a single run.
- `--window-hours N`: rolling audit window; default `24`.
- `--json`: print the raw structured result for debugging or further analysis.

For the sample60 baseline:

```bash
python3 mem-eval-run-health/scripts/check_mem_eval_run.py \
  --config /home/agent-memory/benchmark/longmemeval/mem-eval-nightly-kit/work/sample60-rewrite-r2/config/baseline.env
```

The helper is read-only. It does not stop, resume, restart, reconfigure, or publish the run.

## Data Sources

The helper aggregates only current architecture paths:

- manual canonical runs: `<result>/runtime/run_store.sqlite3` (`runs` and `evaluation_jobs`),
  `<result>/runtime/coordinator.pid`, and matching `canonical_job_worker.py` processes
- canonical completion: terminal RunStore jobs with no failures, blocks, or cancellations,
  a matching completed `runtime/canonical-launcher.json`, `EXPERIMENT_COMPLETE`, and both report files.
  This gate checks publication; metric reconciliation is separate. Canonical progress is reported
  by job kind instead of legacy sample and accuracy counters.
- active canonical history builds: count distinct input event IDs seen in
  `<result>/canonical-worker/history_build/<job_id>/api_audit.jsonl` `model_call_attempt`
  rows. This measures activity for workers with readable audit files, not completed Add operations.
- `<result>/samples/s*/attempt*/api_audit.jsonl`
- `<result>/samples/s*/attempt*/diagnostics/model_io_capture.jsonl`
- `<result>/runtime/llm_gateway_audit.jsonl`
- `<result>/runtime/embedding_gateway_audit.jsonl`
- `<result>/runtime/run_store.sqlite3`
- `<result>/runtime/gateway-manifest.json` (provider local tokens for metrics; never printed)

Do not read `runtime/unified_chat_audit.jsonl`; it is obsolete.

## Metric Definitions

- **Business attempts**: `model_call_attempt` rows in per-attempt business audit.
- **Logical LLM requests**: distinct `logical_request_id`, falling back to `correlation_id`, excluding
  embedding rows.
- **Proxy requests**: Gateway `proxy_request`, `proxy_cache_hit`, and `proxy_error` events.
- **Upstream attempts**: Gateway `proxy_request` events. Cache hits do not count.
- **Cache hit/miss/bypass**: business audit `cache_status` values.
- **Upstream 429 responses**: Gateway `proxy_request` events with HTTP 429.
- **Key cooldown events**: `upstream_key_rate_limited` lifecycle events.
- **Quota rotations**: `upstream_key_quota_exceeded` lifecycle events.
- **Auth rotations**: `upstream_key_auth_failure` lifecycle events.
- **Transient failures**: proxy request/error events with HTTP 5xx.
- **Parse failures**: business `protocol_failure` events.
- **BGE requests/429**: Embedding Gateway `proxy_request` events and their 429 status.

Business ISO-8601 timestamps and Gateway Unix timestamps are both normalized into the rolling window.
Malformed JSONL rows are reported separately and are not treated as successful records.

## Diagnostic Capture

`diagnostic_capture.enabled` comes from frozen `run.env`. When enabled, report file/case counts and
malformed rows from `diagnostics/model_io_capture.jsonl`. A missing file is reported as unavailable,
not as zero captured cases. Capture is optional and never determines run success.

## Reporting

Lead with whether the run is active, then progress, then rolling LLM/BGE audit counts, then current
Gateway capacity and risks. Include the window start and collection time. Report these states
explicitly when present:

- `active-workers-llm-metrics-unavailable`
- `active-workers-llm-audit-stale`
- missing Gateway or business audit
- malformed audit/capture rows

If the helper cannot reach SSH or a required file, report the specific failure and do not infer
health or zero traffic from partial data.
