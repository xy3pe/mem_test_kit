---
name: mem2-run-health
description: Check the current Mem2 LongMemEval run and summarize progress, active workers, LLM/BGE proxy health, and rolling upstream request and retry counts. Use for latest-run status requests; do not use it to start, stop, or modify a run.
metadata:
  short-description: Summarize Mem2 run and proxy health
---

# Mem2 Run Health

Produce one combined read-only health report for the latest Mem2 LongMemEval run. The report covers run progress and quality, active workers, latest completions, LLM/BGE proxy state, and the requested rolling window for upstream requests and retries.

Run the bundled helper instead of assembling ad hoc SSH, `status`, `metrics`, and audit commands:

```bash
python3 mem2-run-health/scripts/check_mem2_run.py
```

Useful options:

- `--host HOST`: SSH host; default `mem2-lme`.
- `--kit PATH`: remote kit root; default `/home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit`.
- `--window-hours N`: rolling audit window; default `24`.
- `--json`: print the raw structured result for debugging or further analysis.

The helper is read-only. It does not stop, resume, restart, reconfigure, or publish the run.

## Interpretation Rules

Use these exact metric definitions:

- **Business requests**: final LLM proxy audit records plus terminal 502/503 responses observed in business logs. When terminal 502/503 is zero, this is exact for the current audit format.
- **Upstream attempts**: sum of `upstream_attempts` across final audit records. This is exact when there are no terminal 502/503 requests; otherwise the current audit cannot recover attempts for requests that exhausted the proxy retry budget.
- **429 rate-limit failures**: count of `upstream_key_rate_limited` audit events in the window.
- **Quota rotations**: count of `upstream_key_quota_exceeded` events.
- **Auth rotations**: count of `upstream_key_auth_failure` events.
- **Proxy parse/empty retries**: rolling count is exact as `0` when cumulative `empty_retries` is zero. If cumulative `empty_retries` is nonzero, the current audit does not contain per-event timestamps, so report the business parse-error indicators and state that the rolling proxy count is not recoverable rather than guessing.
- **Business retry records**: `LLM call failed ... retrying` log lines. These are not necessarily parse errors; inspect the paired API status and message before classifying them.

When reporting, lead with whether the run is active, then progress, then the rolling LLM request breakdown, then BGE and risks. Include the window start and the data collection time. Mention stale activity explicitly, for example workers active but no recent LLM audit writes.

If the helper cannot reach SSH, state files, or proxy metrics, report the specific failure and do not infer run health from partial data.
