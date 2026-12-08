# Run Spec Output Template

Use this structure for the launch gate. Keep it short enough for review, but preserve all identity-bearing values. Store generated run specs outside Git unless the user explicitly asks to commit a template.

```markdown
# Run Spec: <run-id or proposed run-id>

## Decision
- Gate: READY | BLOCKED
- Blockers:
  - <blocker and next action>
- Warnings:
  - <non-blocking risk>

## Experiment
- Campaign: <campaign-id>
- Arm: <B0 | TS | ES | future-arm-id>
- Baseline: <arm-id and run-id>
- Purpose: <paired question to answer>
- Evaluation intent: quality_replay | latency_benchmark | variance_check
- Run type: formal | smoke | replay | retrieval-only
- SUT repo: <repo-url>
- SUT branch/commit: <branch @ full commit>
- Worktree state: <clean/dirty and path>
- Feature switches:
  - <name>: <effective value> (<evidence>)

## Feature Effect Chain
- Producer:
  - <construction component and evidence>
- Store/index:
  - <Redis/ES/Milvus artifact and evidence>
- Consumer:
  - <retrieval component and evidence>
- Runtime case:
  - <sample/history/query or smoke case>
- Fingerprint inclusion:
  - <yes/no and reason>

## Model Chain
| Role | Model | Thinking | Reasoning | Temperature | Token Limit | Upstream/Gateway | Prompt/Protocol | Evidence |
|---|---|---:|---:|---:|---:|---|---|---|
| Extract/Dedup/Merge | | | | | | | | |
| Query Rewrite | | | | | | | | |
| Answer | | | | | | | | |
| Judge | | | | | | | | |
| Embedding | | | | | | | | |
| Rerank | | | | | | | | |

- Retry owner: <business layer | SUT internal | disabled>
- Gateway/runtime policy: <workers, concurrency, per-key limit, RPM/TPM, cooldown, timeout>
- Response cache:
  - Mode/path: <...>
  - Per-stage bypass: <none | EVAL_LLM_CACHE_BYPASS_STAGES / MINI8_LLM_CACHE_BYPASS_STAGES>
  - Expected behavior: <expected hit/miss and whether cache key changes; must be bypass for latency_benchmark / variance_check>

## Benchmark And Selection
- Sampling config: <path and version>
- Selection key/algorithm: <...>
- Domain/sources: <...>
- Context/evaluation profiles: <...>
- Requested query count: <...>
- Actual materialized query count: <...>
- History count: <...>
- Raw dataset hashes: <source=sha256; ...>
- Selection digest: <sha256>
- Query manifest SHA256: <sha256>
- Family distribution: <family=count; ...>
- Baseline/treatment query IDs identical: <yes/no or not-applicable>

## Memory Stores And Isolation
- Reuse decision: <new-store | reuse-run-id | replay-only>
- Redis scope: <...>
- ES indexes: <...>
- Milvus collections: <...>
- Retention/deletion: <...>
- Store manifest hash: <...>

## Launch Command
- Approved command: <only after user authorization>
- Run ID: <...>
- Result root: <...>

## Verification
- Smoke: <done/blocked/not-required and artifact>
- Config validation: <done/blocked and artifact>
- Fingerprint recomputation: <value>
- Final gate: <READY | BLOCKED>
```

Do not put API keys in this file. Identify key files by path and count only.
