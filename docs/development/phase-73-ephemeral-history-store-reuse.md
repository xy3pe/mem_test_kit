# Phase 73: Ephemeral History Store Snapshot Reuse & Direct-IP Backend Transport

- **Status**: `ready`
- **Owner**: Mem2 Evaluation Control & `local-mini8` Runtime
- **Motivation**: At 100% LLM/Embedding cache hit on a 422-question daily suite (108 histories, 46,021 turns), ~99% of the ~75-minute wall time is local storage I/O (`history_build` ~70 min, `docker-proxy` on Redis 6379 consuming ~65% CPU on an 8-core host). When iterating on retrieval, reranking, query rewrite, cutoffs, or QA/Judge prompts on an unchanged SUT commit and construction configuration, rebuilding all 108 histories from scratch is redundant.

## Architecture Invariants

1. **Strict construction-only fingerprint (`construction_fingerprint`)**:
   - Includes ONLY variables that can change what is persisted into Redis, Elasticsearch, and Milvus during `history_build`:
     - `sut_commit`, frozen `selection_manifest` SHA-256 (histories + turns), `backend_image`
     - Construction-affecting sections of `memory_api` (explicitly excluding read-path/QA/deployment-only keys: `retriever`, `fuser`, `reranker`, `query_parser`, `discloser`, `recaller`, `secondary_scorer`, `qa_llm_*`, `query_rewrite_llm_*`, `reranker_*`, `rerank_enabled`, `schema_temporal_auto_enabled`, `schema_temporal_source_*`, `evaluation_retrieval_pipeline`, endpoints/secrets/timeouts/TLS/log_level)
     - Construction LLM parameters (`model`, `max_tokens` / `sdk_uncapped`, `thinking_enabled`, `reasoning_effort`, `temperature`), embedding (`model`, `dimensions`), construction flags (`infer`, `classifier`, `access_mode`, `schema_sha256`), and construction adapter source digests (`message_visibility.py`, `evolver_adapter.py`, `deepseek_worker.py`).
   - Any change to `sut_commit` or construction semantics produces a different fingerprint and **fails closed** (no reuse).
   - Pure retrieval / rerank / query_rewrite / cutoff / QA / Judge changes preserve the exact same `construction_fingerprint`.
2. **Immutable snapshots + copy-on-read isolation**:
   - Sealed snapshots live under `<cache_dir>/history-stores/<construction_fingerprint>/` and are published atomically (`staging` -> `snapshot-manifest.json` -> `os.replace`) ONLY when 100% of `history_build` jobs succeeded (`failed == 0`, `blocked == 0`).
   - Reusing a snapshot NEVER mounts the snapshot directory directly into a container: the runtime copies `backend-data/` into an isolated per-run temp directory (`cp -a --reflink=auto` or `shutil.copytree` fallback), mounts that copy into the ephemeral container, and deletes the copy on container exit.
   - `CanonicalLauncher` receives `reused_history_store_dir`, uses `snapshot.source_run_id` as the storage namespace key in `_job_environment`, materializes all sealed `history_builds/*.json` (and `query_index/*.json`) with `build_mode="readonly_reuse"` and `add_metrics.json` (`status="reused"`), marks `history_build` jobs `succeeded`, and executes `query_eval` directly.
3. **Active-consumer lock & strict disk budget**:
   - Consumers acquire a shared `fcntl.LOCK_SH` on `<snapshot>/.consumer.lock` while copying/reading.
   - LRU eviction (`MINI8_HISTORY_STORE_MAX_SNAPSHOTS`, default `2`) attempts non-blocking `fcntl.LOCK_EX | fcntl.LOCK_NB` before deleting any old snapshot; active snapshots are never deleted.
   - Free-space guard (`MINI8_HISTORY_STORE_MIN_FREE_GB`, default `10`) skips publishing when filesystem free space would drop below the threshold.
4. **Comparability guard**:
   - Reused runs automatically populate `reused_histories_count` in `daily_eval_report.json` (excluding reused histories from `add_ack_ms` / `history_build_seconds`).
   - `daily_diff.py` marks write-latency comparisons as `not_comparable_due_to_history_reuse` whenever either arm has `reused_histories_count > 0`, while keeping retrieval latency and QA accuracy fully comparable.
5. **Direct container bridge IP (zero `docker-proxy` on Linux)**:
   - `local-mini8/backend_container.py` adds `MINI8_BACKEND_DIRECT_IP=auto|1|0` (default `auto`). On Linux hosts with `docker0`, starts ephemeral containers without `-p` port publishing and connects directly to `<container_ip>:6379/9200/19530` after verifying TCP reachability, automatically falling back to `-p 127.0.0.1:0:...` on macOS/Colima or when bridge IP is unreachable.
   - `REDIS_HOST` (default `"127.0.0.1"`) is propagated across `backend_container.py`, `run.py`, `canonical_launcher.py`, `daily_console.py`, and `scheduler_worker.py`.
   - `suite_config.py` accepts `workers: auto` (or `MINI8_WORKERS=auto`) resolving to `min(32, max(8, cpu_count * 2))`.

## Real Files & Interfaces

| File | Responsibility |
|---|---|
| `template/evaluation/control/history_store_cache.py` | New canonical module: `compute_construction_fingerprint`, `HistoryStoreReusePolicy`, `SnapshotLease`, `lookup_snapshot`, `copy_snapshot_backend_data`, `publish_snapshot`, `evict_lru_snapshots`, `materialize_reused_history_builds`. |
| `template/evaluation/control/canonical_launcher.py` | `CanonicalLauncher(..., reused_history_store_dir=...)`, `namespace_run_id` in `_job_environment`, `REDIS_HOST` support, reuse materialization in `prepare()`. |
| `local-mini8/backend_container.py` | `EphemeralBackendEndpoints.host`, `MINI8_BACKEND_DIRECT_IP`, `seed_data_dir`, `data_dir_override`. |
| `local-mini8/run.py` | `fingerprint` subcommand, `REDIS_HOST` in `_storage_defaults`/`check_storage`, pass `--reused-history-store` to `launch.py`. |
| `local-mini8/launch.py` | `--reused-history-store` CLI flag forwarded to `CanonicalLauncher`. |
| `local-mini8/daily_runner.py` & `template/evaluation/control/daily_console.py` | Pre-container `run.py fingerprint` lookup -> snapshot copy/mount on hit or staging + atomic publish on clean completion; `try/finally` cleanup of temporary dirs. |
| `local-mini8/suite_config.py` | `workers: auto` / `MINI8_WORKERS=auto` CPU-aware resolver. |
| `local-mini8/daily_diff.py` | `not_comparable_due_to_history_reuse` write-latency comparability guard. |
| `template/evaluation/scripts/scheduler_worker.py` | `REDIS_HOST` support. |
| `template/evaluation/control/AGENTS.md` & `local-mini8/local.env.example` | Document new module and config fields. |

## Configuration Fields

- `MINI8_HISTORY_STORE_REUSE`: `auto` (default) | `read-write` | `read-only` | `off`
  - `auto` resolves to `read-write` when `cache_scope == "shared"` (or `daily_runner` with `read-write` cache), `read-only` when `shared_ro` / `read-only`, and `off` when `isolated`.
- `MINI8_HISTORY_STORE_MAX_SNAPSHOTS`: integer `>= 1` (default `2`).
- `MINI8_HISTORY_STORE_MIN_FREE_GB`: float `>= 0` (default `10`).
- `MINI8_BACKEND_DIRECT_IP`: `auto` (default) | `1` | `0`.
- `MINI8_WORKERS`: positive integer or `auto`.

## Migration, Deletion & Rollback

- Zero dual-read compatibility shims: snapshots use `schema_version: 1` from day one and live strictly under `<cache_dir>/history-stores/`.
- Rollback is instant and non-destructive: set `MINI8_HISTORY_STORE_REUSE=off` and `MINI8_BACKEND_DIRECT_IP=0`, and optionally delete `<cache_dir>/history-stores/`.

## Minimal Sufficient Tests

1. `tests/unit/evaluation/control/test_history_store_cache.py`:
   - `construction_fingerprint` invariance across retrieval/rerank/query_rewrite/cutoff/QA/Judge changes, and sensitivity to `sut_commit`, construction LLM/embedding, extractor/evolver/classifier/schema/selection changes.
   - Atomic `publish_snapshot`, `lookup_snapshot` validation (rejects missing histories, mismatched `sut_commit` or `backend_image`), copy-on-read isolation, `max_snapshots` LRU eviction respecting active `SnapshotLease` locks, and `min_free_gb` disk guard.
   - End-to-end `materialize_reused_history_builds` + `CanonicalLauncher` skipping all `history_build` jobs while preserving `source_run_id` namespace and `add_metrics.json` `status="reused"`.
2. `tests/unit/local_mini8/test_backend_container.py`:
   - Linux direct-IP path omits `-p` flags, emits `REDIS_HOST=<ip>`, and falls back to `-p` when unreachable or disabled (`MINI8_BACKEND_DIRECT_IP=0`).
   - `seed_data_dir` mounts isolated copy and removes it on exit without touching the source snapshot.
3. `tests/unit/local_mini8/test_suite_config.py` & `test_daily_diff_and_trend_html.py`:
   - `workers: auto` CPU-aware resolution.
   - `daily_diff.py` flags `not_comparable_due_to_history_reuse` when `reused_histories_count > 0`.
