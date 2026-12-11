---
name: mem-eval-launch-gate
description: Plan or verify a Mem Eval evaluation run before launch by freezing the feature arm, effective model chain, dataset/selection identity, store/cache policy, and runtime evidence. Use for new B0/TS/ES or feature runs; do not use it to start, stop, or modify a run without separate user authorization.
metadata:
  short-description: Gate Mem Eval evaluation launches
---

# Mem Eval Launch Gate

Create or review a run specification before a Mem Eval evaluation launch. The gate is read-only unless the user explicitly asks for configuration changes or run startup. Its purpose is to prevent a run from spending hours on the wrong SUT object, an ineffective feature toggle, a mismatched benchmark, or an undocumented model chain.

Read the project entry rules in `AGENTS.md` first. Use the current architecture documents as the authority; do not infer semantics from historical `.assistant-artifacts/` material.

## Required Output

Produce a compact launch gate with three mandatory conclusions:

1. **Ready / blocked**: state whether the run may start, and list every blocking condition.
2. **Effective run spec**: summarize the feature arm, SUT object, model roles, dataset identity, store/cache policy, and runtime policy.
3. **Evidence**: cite the exact local or remote source for each conclusion, such as config file, manifest, smoke artifact, observer event, audit row, or code path. Missing evidence is a blocker, not a warning.

Keep real keys secret. Report key counts and file paths, never key contents.

## Workflow

1. **Freeze the experiment object.**
   - Identify the campaign arm, comparison baseline, and intended paired-delta question.
   - Confirm the SUT repository, branch, commit, and worktree state. A feature run must use the campaign-frozen commit, not an unverified upstream HEAD.
   - Resolve every feature switch to its effective value from the assembled SUT config or runtime manifest, not only from `config.env`.
   - For each enabled feature, prove that its prerequisite exists and that the end-to-end path actually consumes it. A flag without downstream evidence is `blocked`.

2. **Verify the feature-to-effect chain.**
   - Read the current code path for construction and retrieval before claiming that a feature is active.
   - For `schema_enabled`, require evidence that schema extraction/evolution produced non-empty schema objects and that the relevant index/store was populated.
   - For `schema_temporal_enabled`, additionally require temporal query wiring and at least one retrieval observation or smoke result containing schema-temporal output, such as a schema temporal retrieval view.
   - For `entity_enabled`, require non-empty entity annotations and evidence that entity-linked recall/indexing participated in retrieval.
   - For hierarchy, rewrite, rerank, graph, layers, or future features, name the producer, consumer, and at least one runtime artifact proving the path executed.
   - If a feature is disabled, verify both the switch and the assembly are disabled; silent defaults and policy-only keys are not sufficient.

3. **Freeze the model and model-access chain.**
   - Record model, provider/upstream, thinking mode, reasoning effort, temperature, token limit, prompt/protocol version, and retry owner for each role: extraction, dedup/merge, query rewrite, answer, judge, embedding, and rerank when enabled.
   - Confirm each semantic setting is represented in `method_fingerprint`; worker count, key count, concurrency, timeout, cache policy, and cooldown are runtime policy and must not enter the fingerprint.
   - Confirm answer and judge use the protocol bound to the selected dataset. Do not claim a single global accuracy across heterogeneous protocols.
   - For disabled rerank, confirm both the SUT assembly and request path are actually disabled. For enabled rerank, record the model, gateway, candidate budget, and order.

4. **Freeze the benchmark and selection identity.**
   - Record domain, sources, context profiles, evaluation profiles, canonical family quotas, selection key/algorithm, query count, history count, raw dataset hashes, selection digest, and query manifest hash.
   - Re-materialize or read the frozen selection and compare it with the configured benchmark. The run must not silently fall back to another dataset version, source list, or sample file.
   - Verify gold answers/evidence do not enter history-build or answer inputs, and that scope identity is unique per run/history.
   - Compare the intended arm and baseline query IDs. Paired comparison requires identical query IDs, history IDs, and family mappings.

5. **Verify stores, cache, and execution policy.**
   - Classify the **evaluation intent**: `quality_replay` (accuracy/ablation/regression), `latency_benchmark` (wall/upstream latency measurement), or `variance_check` (stability/non-determinism measurement).
   - **Fail-closed cache-intent rule**: When intent is `latency_benchmark` or `variance_check`, require `cache_mode == "bypass"` (both LLM and embedding caches bypassed); any non-bypass cache mode is a hard **BLOCKED** condition.
   - For `quality_replay`, decide whether this arm can reuse a previous memory store or response cache. If construction semantics changed, create a new store; if only answer/judge semantics changed, do not rebuild history. Optionally record runtime-only per-stage cache bypass (`EVAL_LLM_CACHE_BYPASS_STAGES` / `MINI8_LLM_CACHE_BYPASS_STAGES`, e.g., `answer,judge`) when verifying live QA/Judge behavior while preserving construction cache.
   - Record Redis, Elasticsearch, and Milvus namespace identity and retention/deletion policy. A memory store is not reusable unless Redis plus all indexes are available and manifests match.
   - Record cache mode, per-stage bypass list (if any), cache path, reader/writer policy, and expected hit/miss behavior for this arm. Note that any non-zero `cache_hit_rate` marks latency diffs as `not_comparable_due_to_cache`.
   - Record workers, global LLM and embedding concurrency, per-key inflight/RPM/TPM, cooldown, lease, timeout, and retry budget. These are operational values and must be isolated from method identity.
   - Check Gateway and backend capacity before a full run. Use an isolated smoke when the feature chain has not already been proven.

6. **Run the launch gate, not a launch.**
   - Convert every unknown or contradiction into a blocker with a concrete next action.
   - Only after the user explicitly authorizes startup, use the approved command and run ID from the frozen spec. Do not start, stop, resume, reconfigure, or publish anything merely because the gate passes.

## Evidence Rules

- Prefer current manifests and runtime artifacts over comments or stale docs.
- Trace one concrete case through build, retrieval, answer, and judge when validating a new feature or protocol.
- Use the project-local `mem-eval-run-health` skill only for live-run health; this launch gate must not turn into an ad hoc status report.
- If checking the remote host, run read-only SSH commands unless the user separately authorizes mutation.
- If a required artifact is unavailable, report it as unavailable. Do not infer success from zero failures.

Use [run-spec.md](references/run-spec.md) as the output structure and [evidence-checks.md](references/evidence-checks.md) for detailed checks and pass/block examples.
