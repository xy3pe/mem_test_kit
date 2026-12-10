# Phase 27: History Build / Query Eval Scheduler

状态：implemented（2026-11-12）

## 1. 权威上下文

- 路线图：`docs/development/new-evaluation-system-implementation-roadmap.md` Phase 27。
- 架构：`docs/research/multi-dataset-memory-evaluation-architecture.md` 第 6、10 节。
- 现有 scheduler：`template/evaluation/control/scheduler.py`、`template/evaluation/storage/run_store.py`。
- 前置：Phase 26 Source Registry 和 `SelectedBenchmarkBundle`。

## 2. 目标与不变量

目标：

- 为 string `history_id` / `query_id` 建立持久化、可恢复的两级 job scheduler。
- 一个 history 只有一个 build job；一个 query 只有一个 eval job。
- query job 只有在对应 history job succeeded 后才可 claim。
- history 完成后，多个 query 可独立执行、失败和恢复。

不在本 Phase：

- 不执行真实 SUT ingest/search。
- 不替换当前 LongMemEval `scheduler_worker.py`；新 scheduler 供新测评架构装配。
- 不实现 Stage 内部 checkpoint、cache 或 report。

## 3. 接口与语义

同名数据库新增 `evaluation_jobs` 表，不建立第二状态库：

```text
job_id
run_id
kind              history_build | query_eval
history_id
query_id          query job 才有
status
payload_sha256
lease_*
created_at / updated_at
```

接口：

```text
EvaluationJobs.enqueue_bundle(selected_bundle, history_payload_hashes, query_payload_hashes)
EvaluationJobs.claim(run_id, worker_id, lease_seconds)
EvaluationJobs.renew(job, lease_seconds)
EvaluationJobs.finish(job, status)
EvaluationJobs.recover_expired(run_id)
HistoryQueryScheduler
HistoryQueryWorkerPool
```

规则：

- history job 和 query job 都用 string resource id。
- query job 的 dependency 是同一 run/history 的 history job。
- query job 在 history 未成功前保持 queued but not claimable。
- history 失败则依赖 query 标记 blocked。
- history 成功不重复创建 query。
- worker pool 只 claim ready job，不扫描业务数据。

## 4. 文件变更

| 操作 | 文件 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/storage/evaluation_jobs.py` | SQLite job/lease/dependency 事务 |
| 新增 | `template/evaluation/control/history_query_scheduler.py` | string resource scheduler API 和 worker pool |
| 修改 | `template/evaluation/storage/__init__.py` | 导出 job store |
| 修改 | `template/evaluation/control/__init__.py` | 导出 scheduler |
| 修改 | `template/evaluation/storage/AGENTS.md` | 新表与租约约束 |
| 修改 | `template/evaluation/control/AGENTS.md` | history/query 编排职责 |
| 新增 | `tests/integration/evaluation/storage/test_evaluation_jobs.py` | 幂等、依赖、租约、恢复 |
| 新增 | `tests/integration/evaluation/control/test_history_query_scheduler.py` | bundle enqueue 和 worker 执行 |

不修改旧 `scheduler_jobs` 表；新表与旧表同库不同语义，新架构装配只使用新表。

## 5. 最小测试

- 同 bundle 重复 enqueue 不产生重复 history/query。
- history job 未完成时 query claim 返回空。
- history succeeded 后 query 可按稳定顺序 claim。
- history failed 时 query 被 blocked。
- worker 执行多个 query 只完成一个 history job。
- 过期 lease 可恢复，旧 lease 不能 finish。

## 6. 验收与回滚

验收：

- scheduler 重启后可从 SQLite 恢复 queued/running history/query 状态。
- query job 永远不能早于 history 成功执行。
- 同一 history 的多 query 不重复 build。
- 运行数据只落 SQLite 和已有 artifact 边界。

回滚：删除新表和新增模块/测试；旧 scheduler 不受影响。

## 7. 完成记录

已完成同库 `evaluation_jobs` projection、string history/query job、lease、依赖、恢复和 worker pool。

- 直接测试 4 个：幂等 enqueue、query dependency、history failure blocking、worker execution 全部通过。
- query job 在 history succeeded 前不可 claim；history 失败会将 queued query 标记 blocked。
- 偏离：本阶段未接入现有 LongMemEval launcher，新 scheduler 只供新测评系统装配使用。
