# Evidence Checks And Pass/Block Examples

Use this table when the launch decision is not obvious. Each check must have current evidence from code, config, manifest, smoke, or audit. A missing source is a blocker.

## Feature Effect Chain

| Feature | Minimum construction evidence | Minimum retrieval/answer evidence | Fingerprint rule |
|---|---|---|---|
| `infer=true` | Official extractor ran; memory units persisted | Search returns units derived from official extraction path | Included |
| `schema_enabled=true` | Schema extractor/evolver emitted non-empty schema objects; schema property/index store has records | Retrieval can read the schema-backed index, or answer context contains schema-derived records | Included |
| `schema_temporal_enabled=true` | Schema properties with temporal data exist | Retrieval observation contains schema-temporal output/view, or a smoke case proves a temporal query is assembled | Included |
| `entity_enabled=true` | Units have non-empty entity annotations; entity index/store is populated | Entity-linked retrieval or index lookup participates in the ranked path | Included |
| Query rewrite | Rewriter prompt/model fixed | Business audit shows rewrite attempt or explicit bypass; retrieval query differs as expected | Included |
| Rerank | Reranker assembly configured | Gateway/rerank request and reordered candidates observed | Included |
| Hierarchy/layers | Annotator and tree/index built | Rollup/expand/L0/L1 records participate in retrieval | Included |
| Graph | Graph producer created edges | Graph recall path returns or is explicitly absent | Included |

Pass example for a TS arm:

```text
schema_enabled=true, schema_temporal_enabled=true
Construction smoke: schema property index non-empty for selected history
Retrieval smoke: schema_temporal_entity appears for a temporal query
Answer path: retrieved top-k includes schema-temporal units
Fingerprint: feature switches and prompt/protocol hash included
=> feature chain PASS
```

Block example:

```text
schema_enabled=true in config.env
But assembled SUT config resolves schema_enabled=false
No schema extractor/evolver artifact exists
=> BLOCKED: feature flag is not on the effective path
```

## Model Chain Checks

1. Resolve effective values, not shell defaults.
   - Compare `config.env`, runtime `run.env`, assembled SUT config, and Gateway manifest.
   - A field present in one file but not the effective manifest is not proof.
2. Keep retry semantics in one layer.
   - Business layer owns timeout, retry count, backoff, and semantic logging.
   - Gateway makes at most one upstream request per proxy request.
   - Report SUT-internal retries separately; do not hide them as Gateway retries.
3. Include semantic variables in fingerprint.
   - Model name, thinking, reasoning effort, temperature, effective token limit, prompt, protocol, dataset, sampling, and payload-construction code are method identity.
   - Workers, keys, concurrency, cache path, timeouts, cooldown, and deployment identity are runtime policy.
4. Verify protocol binding.
   - LongMemEval, LoCoMo Refined, PersonaMem-v2, and BEAM use their own evaluation profiles.
   - Answer and judge prompts must match the selected protocol.
   - Judge input must not receive retrieved memories unless the protocol explicitly defines that behavior.

## Dataset Checks

- Re-compare raw source hashes with the frozen manifest.
- Re-materialize selection when possible and compare:
  - `selection_digest`
  - `query_manifest_sha256`
  - query count by source and family
  - history count and history IDs
  - context/evaluation profiles
- For paired comparison, confirm baseline and treatment use identical `query_id`, `history_id`, source version, and family mapping.
- Verify gold is absent from:
  - history-build payload
  - answer input
  - generic memory construction
- Confirm scope identity contains a unique run/history identity so parallel or repeated runs cannot share a scope accidentally.

## Store And Cache Checks

- Bind evaluation intent to cache mode (fail-closed):
  - `latency_benchmark` and `variance_check` MUST use `cache_mode == "bypass"` for both LLM and embedding caches; otherwise mark the gate `BLOCKED`.
  - `quality_replay` may use `read-write` / `read-only` cache and may selectively bypass stages via `EVAL_LLM_CACHE_BYPASS_STAGES` / `MINI8_LLM_CACHE_BYPASS_STAGES` (e.g. `answer,judge`) without altering `method_fingerprint`.
- New construction semantics require a new store. Example: enabling schema extraction changes persisted objects, so B0 and TS cannot use the same memory store.
- Answer/judge-only changes can reuse an already completed history/store when construction and retrieval membership are unchanged.
- Do not reuse a store unless Redis, ES, and Milvus are all present and readable.
- If response cache is enabled, record whether the arm is expected to read, write, or read-write. A feature change that alters construction payloads will miss extraction cache and may write new entries.
- Formal, smoke, probe, and replay results must use separate directories and report identities.

## Common Failure Modes

- Flag-only validation: reading only `config.env` while the SUT resolves another effective value.
- Prerequisite missing: enabling `schema_temporal_enabled` without schema temporal data, or enabling entity recall without populated entity annotations.
- Silent assembly fallback: the code path uses default rerank/graph/layers even though a policy key says disabled.
- Dataset drift: changing sampling key, source data, profile, or adapter version without changing fingerprint.
- Retry ambiguity: counting SUT-internal retries as Gateway retries, or treating parse failures as upstream failures.
- Store leakage: parallel runs sharing a Redis scope, ES index, or Milvus collection.
- Mixed metrics: combining heterogeneous primary scores into one unlabeled accuracy.

## Reporting Shape

Lead with the gate decision. Then list blockers in this order:

1. SUT or feature effectiveness
2. Benchmark/selection identity
3. Model chain and protocol
4. Store/cache isolation
5. Runtime capacity and smoke readiness
6. Minor observability or cleanup risks

Do not start the run from the gate itself. Return the approved Run Spec and wait for explicit authorization.
