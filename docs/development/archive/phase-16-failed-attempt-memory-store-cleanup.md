# Phase 16: Failed Attempt Memory Store Cleanup

状态：implemented

日期：2026-10-31

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 5.10、5.11 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 10.6、10.7、10.9 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 3、4 节。
- 前置 Phase：Phase 5 的 Stage/RunStore/SUT retention，Phase 7 的 persistent scheduler，
  Phase 9 的 retained store 只读复用，Phase 15 的内容安全 provenance。

本 Phase 修改 Phase 5 的保留策略。Phase 5 文档保留当时的实现历史；当前生产语义以本文件、
最终架构和实施计划为准。

## 2. 目标与不变量

目标：

- 当一个 sample attempt 最终判定为 `failed` 或 `blocked` 后，自动删除该 attempt 私有的
  Redis scope、ES indexes 和 Milvus collections，避免失败重试持续占用 cluster shard 和磁盘。
- 删除发生在 child attempt 已退出、Stage lease 已释放、失败 manifest/诊断已尽力封存之后。
- 成功 attempt 的 store 继续保留，供 baseline、comparison run 和人工观测复用。

必须保持的不变量：

- 原始 attempt 失败是主结果；cleanup 的连接失败、权限失败或 partial backend failure 不得覆盖、
  转换或吞掉该失败。
- failed/blocked cleanup 只允许删除创建该 attempt 的私有 store，不得删除被成功 store 复用的
  source store。
- active consumer reference、active memory-store lease 或非创建者 active reference 存在时拒绝删除。
- creator run 自身仍为 `running` 不阻止 failed-attempt cleanup；这是与人工 retained-store delete
  的唯一保护差异。
- 删除前先写 append-only `memory_store.delete_intent`，逐 backend 写结果；partial failure 写
  `memory_store.delete_failed`，可由同一 API 重试。
- manifest、event、measurement、content hash、业务 audit 和失败日志继续保留；删除只移除外部
  backend 数据。
- 成功 attempt 不调用自动 cleanup。
- method fingerprint 不变；清理策略是 runtime storage lifecycle，不进入模型输入/输出身份。

非目标：

- 不自动删除成功 attempt 的 store。
- 不自动删除人工保留的历史 store。
- 不改变 scheduler retry 次数、token 调度、Stage DAG、answer/judge 或 fingerprint。
- 不扫描并修复旧 run 已泄漏的 store；旧资源仍通过 `memory-store list/delete` 人工审计清理。
- 不新增配置开关、catalog 数据库或后台清理守护进程。

## 3. 当前事实

当前调用链：

```text
SchedulerWorkerPool
-> SampleExecutor.execute(job)
-> run_e2e_eval.py subprocess
-> SamplePipeline.run()
-> SamplePipeline._allocation_for_attempt()
-> Stage ingest
-> ...
```

当前失败收尾：

- `SamplePipeline.run()` 在任何异常时调用 `_seal_failed_attempt()`，尽力写 sealed manifest。
- `SamplePipeline` 把 task 标为 `failed` 或 `blocked` 后重新抛出原异常。
- `run_e2e_eval.py` 把 content-policy rejection 转成 exit code 86。
- `SampleExecutor.execute()` 还会执行 retrieval health 和 finalize validation；这些失败只会在 child
  成功退出后才被发现。
- `MemoryStoreLifecycle.delete()` 要求 creator run 不处于 `pending/running/paused`，因此不能直接
  在 run 持续跑后续 sample 时清理旧失败 attempt。
- `MemoryStoreLifecycle.ensure_allocation()` 会把 creator reference 设为 active，普通完成路径
  没有自动 deactivate。
- 当前没有调用自动 backend delete 的位置。

因此 cleanup 不能只放在 `SamplePipeline` 的 Python 异常分支；它必须覆盖 worker 层的
health/finalize 失败，并发生在 scheduler 创建下一 attempt 之前。

## 4. 设计与契约

### 4.1 接口和数据

`MemoryStoreLifecycle` 新增两个 API：

```text
cleanup_failed_attempt(
  run_id,
  sample_id,
  sample_attempt,
  outcome_status,
  failure_class,
  backend_factory
) -> tuple[Mapping[str, Any], ...]

delete_failed_attempt(
  allocation,
  redis_client,
  elasticsearch_client,
  milvus_client,
  outcome_status,
  failure_class
) -> Mapping[str, Any]
```

`cleanup_failed_attempt()`：

1. 从当前 RunStore 的 `memory_store.allocated` events 找出 exact run/sample/attempt 的 allocations。
2. 对每个 allocation 独立打开 backend clients。
3. 调用 `delete_failed_attempt()`。
4. 单个 store 的打开/校验失败记录 append-only `memory_store.delete_failed`，继续处理其他 store。
5. 永不重新抛出 cleanup 异常。

`delete_failed_attempt()`：

1. 校验 allocation 的 run/sample/attempt 与调用者一致。
2. 允许 creator reference 的 expected `(run_id, purpose)`；任何其他 active reference 拒绝删除。
3. 任何 `memory_store:<store_id>` active lease 拒绝删除。
4. 将 creator reference 标为 inactive。
5. 测量三后端并写 `delete_intent`，再按 scope/index/collection 精确删除。
6. 写 `memory_store.deleted` 或 `memory_store.delete_failed`，返回统一结果。

`delete_intent` 和删除终态事件增加：

```text
reason=attempt_failed|attempt_blocked
outcome_status=failed|blocked
failure_class
```

`delete_failed` 增加 `ok=false`、`error_type`、`error`，并保留已有 backend partial results。

### 4.2 调用位置

`SampleExecutor.execute()` 拆成：

```text
execute()
  -> _execute_attempt()
  -> if outcome != succeeded:
       cleanup_failed_attempt()
  -> return original outcome
```

cleanup 在 `Scheduler.finish()` 之前执行。此时 child process 已退出，Stage 和 backend client 不
再持有该 attempt store；scheduler job lease 仍有效，retry job 尚未创建。

若 `_execute_attempt()` 自身抛异常，`execute()` 仍尝试 cleanup，然后重抛原异常，让现有
worker pool 记录失败。cleanup 异常不替换该异常。

### 4.3 身份与 fingerprint

- 不新增 fingerprint 字段。
- `method_fingerprint`、reasoning、prompt、dataset、top-k 和模型参数不变。
- 本改动属于 release code 和 runtime storage policy；现有运行中的 sealed deployment 不热更新。

### 4.4 配置和热更新

- 不新增配置。
- “成功保留、失败自动删除”是当前唯一生产策略，不提供开关。
- 不允许在 running release 中热改清理策略；需新 Git commit/release。

### 4.5 错误、重试和恢复

- attempt 原始 `failed`/`blocked` 状态是事实源。
- cleanup 的 partial failure 记录在同一个 RunStore，但不自动延长 attempt 重试次数。
- 下一次 sample attempt 使用新的 store id，不复用 failed attempt 的 locator。
- cleanup 失败可对新 attempt 无影响地继续调度；运维通过 `memory-store list` 和
  `memory_store.delete_failed` event 发现泄漏。
- 若进程在 `Scheduler.finish()` 前崩溃，allocation event 继续作为 inventory 真源；恢复后的
  doctor/inventory 必须能发现该资源。本 Phase 不实现后台自动扫描。

### 4.6 迁移和删除

- 不迁移旧 run。
- 不删除任何已存在的成功或失败 store。
- Phase 16 上线后，新代码路径只对新的 failed/blocked attempt 执行自动 cleanup。
- 保留人工 `evalctl memory-stores list/delete` 作为历史泄漏和 cleanup partial failure 的恢复入口。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `docs/development/phase-16-failed-attempt-memory-store-cleanup.md` | 本 Phase 执行指南 |
| 修改 | `template/evaluation/control/memory_store_lifecycle.py` | failed-attempt cleanup、保护校验、审计 |
| 修改 | `template/evaluation/scripts/scheduler_worker.py` | 在 terminal failure 后触发 cleanup |
| 修改 | `template/evaluation/control/AGENTS.md` | 更新 memory lifecycle 边界 |
| 修改 | `AGENTS.md` | 更新项目级 retention 不变量 |
| 修改 | `README.md` | 更新运行语义和审计说明 |
| 修改 | `docs/architecture/longmemeval-final-architecture.md` | 更新 canonical retention 规则 |
| 修改 | `docs/architecture/longmemeval-implementation-plan.md` | 更新实施与验收项 |
| 修改 | `docs/development/phase-5-stage-runstore-sut-retention.md` | 标记后续策略覆盖关系 |
| 修改 | `tests/integration/evaluation/control/test_memory_store_lifecycle.py` | cleanup 保护、审计和 partial failure |
| 新增 | `tests/unit/evaluation/scripts/test_scheduler_worker_cleanup.py` | worker 只在非成功终态触发 cleanup |

## 6. 实施步骤

1. 先增加 failed-attempt cleanup 的生命周期和 scheduler hook 失败测试。
2. 抽取现有 audited backend deletion，保持人工 delete 行为不变。
3. 实现 `delete_failed_attempt()` 和 `cleanup_failed_attempt()`。
4. 在 `SampleExecutor.execute()` 中接入失败终态 cleanup，确保原 outcome/异常保持不变。
5. 更新 canonical 文档、README、AGENTS 和 Phase 5 覆盖说明。
6. 运行直接测试、相关 scheduler/sample 回归，最后运行全量 unittest。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| running run 中 failed attempt 可清理 | integration | `test_memory_store_lifecycle.py` | 直接验证 deletion protection 的唯一例外 |
| 成功 attempt 不自动清理 | unit | `test_scheduler_worker_cleanup.py` | 验证 worker hook 的终态分派 |
| failed/blocked 都触发 cleanup | unit | `test_scheduler_worker_cleanup.py` | 覆盖 content-policy 与普通失败 |
| cleanup 失败不覆盖原 outcome | unit | `test_scheduler_worker_cleanup.py` | 验证主失败语义 |
| active consumer/lease 阻止删除 | integration | `test_memory_store_lifecycle.py` | 防止误删共享 store |
| partial deletion 追加可见审计 | integration | `test_memory_store_lifecycle.py` | 验证 Redis/ES/Milvus 独立结果 |
| 人工删除仍受 active owner 保护 | integration | `test_memory_store_lifecycle.py` | 防止放宽 retained-store 人工规则 |

Phase 收尾验证：

```bash
uv_test python -m unittest tests.integration.evaluation.control.test_memory_store_lifecycle -v
uv_test python -m unittest tests.unit.evaluation.scripts.test_scheduler_worker_cleanup -v
uv_test python -m unittest tests.integration.evaluation.control.test_sample_pipeline_resume -v
uv_test python -m unittest tests.integration.evaluation.control.test_scheduler_worker_pool -v
uv_test python -m unittest discover -s tests -v
```

## 8. 验收与回滚

- 行为验收：failed/blocked attempt 在 scheduler finish 前删除三后端；成功 attempt 保留。
- 数据/状态验收：manifest、attempt error、measurement、delete intent 和逐 backend 结果可追溯。
- 性能验收：无额外 LLM 请求；cleanup 只作用于本 attempt 的三个 locator。
- 回滚：回退到上一 sealed release；不在运行目录热改代码。回滚不恢复已自动删除的失败资源。

## 9. 风险与未决事项

- 风险：删除 backend 比保留资源多一次 I/O。缓解：只在非成功终态执行，并与后续 retry 串行于
  同一 worker outcome。
- 风险：cleanup 权限或网络失败导致资源残留。缓解：持久化 partial failure audit，不改变 primary
  outcome，保留 manual delete 恢复路径。
- 风险：当前 RunStore 之外存在未知 consumer。failed/blocked store 从不会发布为可复用 source；
  若发现可见 active reference/lease 一律 fail closed。
- 未决事项：无。

## 10. 实施结果

- 状态：implemented。
- 实际偏离：无；cleanup hook 位于 scheduler worker terminal outcome 之后、scheduler finish
  之前，同时覆盖 pipeline failure、content-policy blocked、retrieval health failure 和
  finalize validation failure。
- 测试结果：
  - `test_memory_store_lifecycle`：12 passed。
  - `test_scheduler_worker_cleanup`：4 passed。
  - `test_sample_pipeline_resume`：2 passed。
  - `test_scheduler_worker_pool`：3 passed。
  - 全量 unittest：330 passed，10 skipped；skip 均为 Linux nightly launcher 门禁。
  - evaluation smoke：10 passed，3 个未注册 `integration` mark 警告。
- 遗留项：不扫描或自动修复旧 run 已泄漏的 store；由 `memory-store list/delete` 人工处理。
