# Phase 5: Stage Checkpoint、RunStore、SUT Memory Store 与 Event

状态：implemented

> 后续变更：Phase 16 已把保留策略改为“成功 store 保留、failed/blocked attempt store 自动
> 清理”。以下 Phase 5 内容保留当时实现历史；当前生产语义以最终架构和 Phase 16 为准。

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.2、3.3、4.1、4.2、4.8、5.8-5.11、6、8 和 12 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 10 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 3、4、5、7 和 8 节。
- 前置 Phase：Phase 0 的 contracts、ArtifactStore、RunStore primitives；Phase 1 的四层身份与
  resume 判定；Phase 2 的业务 Model Access；Phase 3 的 LLM/BGE Gateway；Phase 4 的 extraction
  response cache。

## 2. 目标与不变量

目标：

- 将正式 sample 执行接入 SQLite RunStore，使用 fenced lease 和不可变 artifact 实现 same-run
  Stage checkpoint、resume 和 doctor replay。
- 将 JiuwenMemory 的私有访问集中到 `evaluation.sut` 的薄 adapter，observer 只采集，不改变业务
  输入、候选、MemoryUnit、检索结果或时间语义。
- Phase 5 当时不自动删除 attempt 创建的 Redis scope、ES indexes 或 Milvus collections；生成 sealed
  `memory_store_manifest.json`，提供只读 inventory 和带审计的人工删除。
- 新的正式 sample 路径由 RunStore Stage 状态决定已完成工作，旧文件 marker 只允许作为运行报告和
  运维观测导出，不再作为新 formal run 的 resume 判定真源。

必须保持的不变量：

- 一个 Stage 的 event、artifact metadata 和 state projection 在同一 SQLite transaction 提交。
- 一个 Stage 最多由一个有效 lease holder 执行；过期 lease 的旧 holder 不能提交。
- 已完成且 artifact hash 有效的 Stage 不重复执行；artifact 缺失或不一致时 fail closed。
- Stage checkpoint 只用于同一 run；不跨 run 复用 construction、retrieval 或 QA Stage。
- `method_fingerprint`、deployment id、runtime policy 和 runtime state 的现有边界不变。
- Gateway 不读取 prompt、不判断 Stage、不修改 payload。
- SUT observer 不调用模型、不重试、不修改业务对象，也不进入 method fingerprint。
- Phase 5 当时 sample memory store 一旦分配，成功或失败 attempt 都保留，删除只能由显式 CLI 发起；Phase 16 覆盖此规则。
- Redis 删除只删除 manifest 指定 scope prefix，禁止 `FLUSHDB`；ES/Milvus 只删除 manifest
  指定的三个 indexes/collections。
- 任一 active run 或 in-flight attempt 查询强条件都必须在删除前拒绝；无法证明安全时 fail closed。
- 正式 500 题结果仍由当前 LongMemEval 方法论生成，不改变 prompt、模型、reasoning、top-k、
  数据筛选或评分协议。

非目标：

- 不实现 retrieval-first、hybrid-oracle、QA replay、Campaign 或跨 run Stage artifact cache。
- 不实现 dedup response cache。
- 不新增 catalog 数据库、Redis 集群、Postgres、Kafka 或其他服务。
- 不迁移旧 run，不双读旧 `run_fingerprint`、旧 COMPLETE/FAILED marker 或旧代理状态。
- Phase 5 非目标是不自动清理任何已经 sealed 的尝试级 memory store；Phase 16 已新增 failed/blocked cleanup。
- 不改变现有 Gateway key pool、admission、cache 和 retry 行为。

## 3. 当前事实

当前入口和调用链：

```text
start_nightly.sh
-> template/runtime_tools/launch.sh
-> template/runtime_tools/run_affinity.py
-> template/runtime_tools/run_shard.sh
-> evaluation/scripts/run_e2e_eval.py
-> evaluation.core.runner.Runner
-> evaluation.core.harness.EvalHarness
-> JiuwenMemory MemoryAPI
```

当前状态与资源事实：

- `run_shard.sh` 用 `COMPLETE`、`FAILED`、`canonical_attempt.txt` 和 attempt 目录决定 sample
  skip/retry；`finalize.sh` 以 `SHARD_DONE` 和 `EXPERIMENT_*` marker 收尾。
- `launch.sh` 在 `$EXP/runtime/redis-data` 启动 Redis，当前为 `--appendonly no`。
- 每个 attempt 使用独立 ES L0/L1/L2 index 和 Milvus L0/L1/L2 collection；scope org 包含 run、
  commit 和 attempt identity。
- `run_shard.sh` 在成功、blocked 和失败 attempt 后主动删除 ES indexes 与 Milvus collections。
- `EvalHarness` 直接读取 `_api._engine._retriever`、替换 `storage.recall`，并 monkey patch
  extractor `_build_units` 以捕获 pre-dedup 输入输出。
- `RunStore` 已有 events、artifacts、stage_states 和 leases primitives，但没有 runs/tasks、
  event append API、projection replay、artifact integrity doctor 或正式执行接入。
- `LongMemEvalDataset` 每个 sample 一个 query、一个 `Scope(org=..., user=question_id)`；正式 shard
  每次只执行一个 sample。

与上游 `jiuwen_memory` 的边界：

- 公共 API：`MemoryAPI.add/search/list/inspect`。
- 当前锁定 commit 没有提取/检索 observer hook，因此 Phase 5 的 adapter 内允许集中读取私有
  extractor retriever/storage 字段，但 `core` 和 `scripts` 不得继续新增私有访问。
- adapter 必须记录 SUT commit、observed boundary 和 private API 技术债，artifact 中可追溯到实际
  执行代码。

## 4. 设计与契约

### 4.1 接口和数据

RunStore：

- `runs`：`run_id`、created/updated、status、method fingerprint、deployment id、attempt id。
- `tasks`：`task_id`、run/sample/attempt、kind、status、payload hash、timestamps。
- `stage_states`：stage execution id、run/sample/attempt、stage name、input hash、status、
  result JSON、timestamps。
- `events`：append-only envelope；Stage 事件 payload 必须包含可重建 state projection 的
  `stage_state`。
- `artifacts`：artifact ref metadata，内容真源仍是文件 hash。

Stage identity：

```text
stage_execution_id =
  sha256(canonical_json(
    schema_version + run_id + sample_id + sample_attempt + stage_name + discriminator
  ))
```

Stage DAG：

```text
sample.ingest
-> sample.retrieve
-> answer@10 / answer@20 / answer@50
-> judge@10 / judge@20 / judge@50
-> sample.finalize
```

- `sample.ingest` 产出 key→unit ids、persisted units 和 pre-dedup observation。
- `sample.retrieve` 产出 CaseOutcome、storage recall observation 和 retrieval artifact。
- `answer@K` 只生成并保存一个 cutoff 的 answer record。
- `judge@K` 只判断同一 cutoff 的 answer，并保存 verdict/score。
- `sample.finalize` 汇总 IR、性能、QA 和兼容的 attempt artifact；不调用模型。
- Stage artifact 写到 `ArtifactStore` root 下唯一 `stages/<stage_execution_id>/e<lease_epoch>.json`。
- completed Stage 只有 state 为 `succeeded` 且 artifact size/hash 全部通过校验时才可 skip。

SUT observer：

```python
class EvaluationObserver(Protocol):
    def extraction_completed(context, observation) -> None: ...
    def retrieval_completed(context, observation) -> None: ...
```

- observation 是 JSON-safe immutable snapshot。
- `ArtifactObserver` 只累积 observation，不参与控制流。
- Adapter 记录 `sut_commit`、`adapter_contract_version`、private boundary 和 observation counts。
- `EvalHarness` 通过 adapter 执行 add/search/list/inspect 和 no-source 校验。

Memory store manifest：

- 包含 `memory_store_id`、run/sample/attempt、purpose、method fingerprint、created/sealed time。
- Redis：URL identity（无密码）、database、scope prefix、预期/实际 key count 和 logical bytes。
- ES：endpoint identity、L0/L1/L2 indexes、document count、store bytes。
- Milvus：URI identity、L0/L1/L2 collections、entity count；bytes 不支持时明确 `unsupported`。
- 记录 expected unit ids/count/content hash、index manifest hash、measurement source 和 error。
- allocation event 在第一个 SUT 外部副作用前写入 RunStore。
- sealed manifest 通过临时文件、fsync、hash 和 atomic rename 发布。

### 4.2 身份与 fingerprint

- Stage、RunStore、observer、inventory 和 deletion audit 不进入 `method_fingerprint`。
- SUT adapter/observer 若改变业务输入或输出，必须进入 method source allowlist；当前设计为
  observer-only，不改变 fingerprint。
- memory store id 由 run/sample/attempt/purpose 生成，不属于方法身份。
- manifest 记录 method fingerprint 和 deployment id，便于归属核验，但不得用这些字段改变
  fingerprint。
- runtime concurrency、key 状态、lease、queue、Stage 状态和 backend usage 不进入 fingerprint。

### 4.3 配置和热更新

新增配置：

```text
REDIS_DATA_DIR
REDIS_APPENDONLY=yes
MEMORY_STORE_ROOTS
```

- `REDIS_DATA_DIR` 默认 `$CACHE_ROOT/memory-store/redis-aof`，不能落在 attempt 或 run 临时清理路径。
- launch 使用 `--dir "$REDIS_DATA_DIR" --appendonly yes --appendfsync everysec`。
- `MEMORY_STORE_ROOTS` 是 `evalctl memory-stores list` 的只读发现根，可包含多个 result/deploy 根。
- 这些字段属于 deployment/runtime policy，不进入 method fingerprint。
- 均不支持热更新；改变 Redis 持久化或 store roots 需要新 deployment 或重启后运维命令。

### 4.4 错误、重试和超时

- Stage lease 冲突由控制面拒绝或等待，不进入业务 retry。
- Stage handler 业务错误保持现有内容安全 86、解析失败和 infra 错误语义。
- failed Stage 原子记录 event/state；同一 execution 可被新 lease 重试，旧 lease 不可提交。
- artifact hash/path 冲突、event replay 冲突和外部 store 不一致都 fail closed。
- deletion 对每个 backend 独立返回结果；部分失败非零退出并新增 audit event。
- inventory 测量失败不伪造数值，记录 `unsupported` 或 `error` 原因。

### 4.5 状态、事务和恢复

Stage 成功提交顺序：

```text
completed dependency check
-> acquire fenced lease
-> execute handler
-> ArtifactStore temp/fsync/hash/rename/dir fsync
-> BEGIN IMMEDIATE
-> validate lease
-> insert event
-> insert artifact metadata
-> upsert stage state
-> delete lease
-> COMMIT
```

Stage 失败：

```text
lease
-> BEGIN IMMEDIATE
-> append stage.failed
-> upsert failed state
-> delete lease
-> COMMIT
```

恢复规则：

- same execution succeeded + artifact valid：skip。
- same execution failed/infra_deferred：新 lease 重试。
- completed state artifact 缺失/hash 错：doctor/diagnosis 报 corruption，拒绝 skip。
- event 与 projection 不一致：`doctor replay` 从 `stage.completed` 事件重建 projection；不修改 artifact。
- `sample.finalize` 成功是 sample 完成的 RunStore 条件；导出 marker 只能在其后写。
- memory store 已 allocation 但未 sealed：inventory 显示 `incomplete`；Phase 5 路径不自动删除。
- 新 attempt 使用新 scope/index/collection；Phase 5 的旧 attempt store 原样保留，Phase 16 仅自动清理 failed/blocked store。

### 4.6 迁移和删除

- `core/harness.py` 删除私有 `_api._engine` 和 storage monkey patch，改为 `sut` adapter。
- `core/no_source.py` 移入 `sut/no_source.py`，不保留旧 shim。
- `run_shard.sh` 删除所有 ES DELETE 和 `drop_attempt_collections.py` 调用。
- 删除 `template/runtime_tools/drop_attempt_collections.py`。
- 新 formal run 的 Stage 完成判定来自 RunStore；`COMPLETE`/`FAILED` 仅由控制面投影后导出，
  不允许新代码反向读取后决定 resume。
- `run_e2e_eval.py` 在正式 run 参数下走 Stage pipeline；普通库调用和 smoke 可继续使用 Runner，
  但 formal `run_shard.sh` 必须传入 RunStore 上下文。
- 旧 run 继续使用旧 sealed deployment，不回填 RunStore 或 memory store manifest。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 修改 | `template/evaluation/contracts/memory_store.py` | manifest、locator、measurement schemas |
| 修改 | `template/evaluation/contracts/events.py` | Stage/Run/Store event payload 合法性和 secret 边界 |
| 修改 | `template/evaluation/storage/run_store.py` | runs/tasks、event append、projection replay、integrity queries |
| 修改 | `template/evaluation/storage/artifact_store.py` | 原子 JSON/校验辅助，不覆盖既有内容 |
| 新增 | `template/evaluation/control/stage_graph.py` | Stage DAG、依赖、确定性 execution id |
| 新增 | `template/evaluation/control/stage_executor.py` | lease、handler、artifact、event/state 原子提交 |
| 新增 | `template/evaluation/control/sample_pipeline.py` | 正式 sample 的 ingest/retrieve/answer/judge/finalize 编排 |
| 新增 | `template/evaluation/control/doctor.py` | artifact integrity 与 event replay 诊断/修复 |
| 新增 | `template/evaluation/sut/observer.py` | observer protocol、snapshot 和 artifact observer |
| 新增 | `template/evaluation/sut/harness.py` | 公共 MemoryAPI 与集中私有 observer boundary |
| 新增 | `template/evaluation/sut/no_source.py` | 现有 no-source 业务校验迁移 |
| 新增 | `template/evaluation/sut/memory_store_inventory.py` | Redis/ES/Milvus 只读测量和派生 inventory |
| 新增 | `template/evaluation/control/memory_store_lifecycle.py` | allocation、seal、list、人工删除和审计 |
| 修改 | `template/evaluation/core/harness.py` | 只做 benchmark orchestration，使用 SUT adapter |
| 修改 | `template/evaluation/core/runner.py` | 保留普通库调用；正式 Stage 由 sample pipeline 编排 |
| 删除 | `template/evaluation/core/no_source.py` | 被 `sut/no_source.py` 替代 |
| 修改 | `template/evaluation/metrics/llm_judge.py` | 允许 answer/judge 分 Stage，保持同一 prompt/record |
| 修改 | `template/evaluation/scripts/run_e2e_eval.py` | formal RunStore 参数和 sample pipeline 装配 |
| 修改 | `template/evaluation/scripts/evalctl.py` | `run`、`doctor`、`memory-stores` 子命令 |
| 修改 | `template/runtime_tools/run_shard.sh` | RunStore 上下文、allocation/seal、移除后端删除 |
| 删除 | `template/runtime_tools/drop_attempt_collections.py` | 自动删除路径移除 |
| 修改 | `template/runtime_tools/launch.sh` | 持久 AOF、RunStore 初始化和固定 store root |
| 修改 | `config.env.example` | `REDIS_DATA_DIR`、`REDIS_APPENDONLY`、`MEMORY_STORE_ROOTS` |
| 修改 | `template/evaluation/configs/method_sources.txt` | SUT 方法源码 allowlist 切到 `evaluation/sut/` |
| 修改 | `template/evaluation/configs/deployment_contract.json` | Redis AOF 和 memory-store schema |
| 修改 | `README.md` | inventory/delete/Stage doctor 运维入口 |
| 修改 | `template/evaluation/AGENTS.md`、`control/AGENTS.md`、`storage/AGENTS.md`、`sut/AGENTS.md` | 新模块边界和当前实现 |
| 新增 | `tests/unit/evaluation/storage/test_run_store_transactions.py` | schema、event append、replay、transaction |
| 新增 | `tests/integration/evaluation/control/test_stage_lease.py` | lease、skip、artifact corruption、failed retry |
| 新增 | `tests/integration/evaluation/control/test_event_replay.py` | doctor dry-run 和 repair |
| 新增 | `tests/integration/evaluation/control/test_sample_pipeline_resume.py` | 不重复 completed Stage 和 LLM 调用 |
| 新增 | `tests/unit/evaluation/contracts/test_memory_store_manifest.py` | canonical、secret、measurement 校验 |
| 新增 | `tests/unit/evaluation/sut/test_memory_store_inventory.py` | 三后端 count/bytes/unsupported |
| 新增 | `tests/integration/evaluation/control/test_memory_store_lifecycle.py` | allocate/seal/active protection/audit/partial failure |
| 新增 | `tests/integration/evaluation/sut/test_sut_adapter_observer.py` | observer-only、私有 boundary 集中 |
| 修改 | `tests/test_nightly_resume.py` | 新 RunStore 完成判定和 marker 导出 |

## 6. 实施步骤

1. 先补 memory store contract 和 RunStore 失败测试，证明 event/state/artifact transaction、replay、
   secret rejection 和 active allocation 行为。
2. 扩展 RunStore schema/API，增加 StageGraph 和 StageExecutor；完成 skip、lease fencing、failed
   retry、artifact corruption 测试。
3. 实现 doctor，校验 artifact 与 state，并可从 completed events 修复 projection。
4. 建立 `evaluation.sut`，迁移 no-source，集中 extractor/retriever 私有访问；用 fake SUT 验证
   observer 不改变 add/search 参数和返回结果。
5. 实现 memory store manifest、inventory、allocation/seal/list/delete；使用 fake Redis/ES/Milvus
   客户端验证三后端、partial failure、sibling scope 和 audit。
6. 将 `LLMJudge` 拆出可独立执行的 answer/judge 方法，并用现有回归保证 prompt、record 和 cutoff
   语义不变。
7. 实现 sample pipeline，在正式 CLI 参数下执行 Stage DAG；证明 ingest/retrieve/answer/judge
   completed 后再次运行不调用 SUT 写/检索/LLM。
8. 修改 launch/run_shard：初始化 RunStore，attempt 前 allocate，结束后 seal，删除所有自动后端
   delete；marker 仅从 RunStore 成功投影导出。
9. 扩展 `evalctl`，更新配置模板、部署 contract、README、AGENTS 和 Phase 记录。
10. 运行直接单元/集成测试，再运行全量 `uv_test` 和 shell 语法检查。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| event/artifact/state 同事务与 lease fencing | integration | `uv_test python -m unittest tests.integration.evaluation.control.test_stage_lease -v` | 真实临时 SQLite 和文件原子性覆盖崩溃边界 |
| doctor replay 不修改 artifact | integration | `uv_test python -m unittest tests.integration.evaluation.control.test_event_replay -v` | 证明 projection 可由 append-only events 重建 |
| completed Stage 不重复 SUT/LLM 调用 | integration | `uv_test python -m unittest tests.integration.evaluation.control.test_sample_pipeline_resume -v` | 用 fake harness/judge 统计调用次数即可阻断重复副作用 |
| artifact 缺失/hash 错 fail closed | integration | stage lease/corruption case | 不访问真实 provider，能验证恢复门禁 |
| observer 不改变输入输出 | integration | `uv_test python -m unittest tests.integration.evaluation.sut.test_sut_adapter_observer -v` | fake API 可精确比较参数和返回快照 |
| manifest 无 secret 且 canonical | unit | `uv_test python -m unittest tests.unit.evaluation.contracts.test_memory_store_manifest -v` | schema 边界无需外部服务 |
| inventory 三后端、unsupported/error | unit | `uv_test python -m unittest tests.unit.evaluation.sut.test_memory_store_inventory -v` | fake clients 覆盖测量口径 |
| active 引用拒删、partial failure audit、sibling scope | integration | `uv_test python -m unittest tests.integration.evaluation.control.test_memory_store_lifecycle -v` | 临时 RunStore/artifact 与 fake backend 足以验证控制流 |
| formal 参数强制 RunStore、attempt 后不 DELETE | integration | `uv_test python -m unittest tests.test_nightly_resume -v` | shell 行为与 CLI 参数契约在同一测试层验证 |
| 原 LongMemEval answer/judge 语义不变 | regression | 全量 unittest + smoke | 跨模块改动收尾回归 |

Phase 收尾验证：

```bash
SUT_COMMIT=$(sed -n 's/^FORMAL_BASE_COMMIT=//p' config.env 2>/dev/null)
SUT_COMMIT=${SUT_COMMIT:-$(sed -n 's/^FORMAL_BASE_COMMIT=//p' config.env.example)}
uv run --no-project --python 3.11 \
  --with 'pyyaml==6.0.3' \
  --with 'httpx==0.28.1' \
  --with 'pytest>=8,<9' \
  --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@${SUT_COMMIT}" \
  python -m unittest discover -s tests -v
for f in mem2-lme doctor.sh host_storage.sh infra.sh metrics.sh report.sh \
  schedule.sh setup.sh start_nightly.sh status.sh stop.sh \
  template/runtime_tools/*.sh; do bash -n "$f" || exit 1; done
```

## 8. 验收与回滚

行为验收：

- 新 formal sample 可在任一 completed Stage 后恢复，不重复 SUT write、retrieval 或 LLM answer/judge。
- artifact 缺失/hash 错、lease 冲突和 projection 冲突都拒绝 resume/complete。
- blocked 或 failed attempt 的实际 memory store 仍存在，inventory 能列出。
- 人工删除 active store 被拒绝；删除 intent 和逐 backend 结果可查询。
- 原 500 题 formal 输出 schema、Top-K 正确性和指标口径不变。

数据/状态验收：

- RunStore reopen 后 projection 一致；event replay 可修复派生 state。
- sealed manifest hash 稳定且不含 secret；三后端 locator 可唯一定位资源。
- Redis AOF 重启后 sealed store 的 scope keys 仍存在。
- 删除一个 Redis scope 不影响同 DB sibling scope。

性能验收：

- 不因 RunStore 引入成倍模型调用；Stage skip 路径不产生 SUT 或 LLM 调用。
- 每个 artifact 正常小于 attempt 结果体，SQLite 只保存 metadata/state/event。

回滚：

- 停止新 deployment，回到上一 sealed deployment，并从新 attempt/run 开始。
- 新 RunStore 不迁回旧 marker；Phase 16 回滚不恢复已自动清理的失败 attempt store。
- 旧 run 继续由旧 deployment 完成，不读取新 RunStore。

## 9. 风险与未决事项

- 风险：JiuwenMemory observer 依赖私有 extractor/retriever 字段。缓解：访问集中在 adapter，
  启动时检查接口签名，artifact 记录 SUT commit 和 private boundary；官方提供 hook 后替换。
- 风险：对 Stage 粒度拆分可能改变 answer/judge prompt。缓解：answer/judge 方法只拆分调用边界，
  prompt、record、cutoff 和异常路径继续使用现有实现并加 golden/record 回归。
- 风险：Redis AOF 增加磁盘占用。缓解：inventory 分别报告 scope logical bytes 与全局 AOF bytes，
  由人工删除和容量监控处理。
- 风险：ES/Milvus 资源跨 attempt 增长。Phase 16 缓解为成功 store 保留、failed/blocked store 自动
  清理并审计；其他 retained store 的人工删除必须经 active 引用检查。
- 风险：旧 finalizer 仍依赖导出 marker。缓解：marker 只能由 `sample.finalize` 成功后的控制面投影
  写入，RunStore 是 resume 事实源；不得反向从 marker 生成 Stage 状态。

未决事项：无。

## 10. 实施结果

- 状态：implemented
- 实际偏离：
  - 计划中的 Stage lease、event replay、pipeline resume 和 SUT adapter 测试按职责合并到
    `test_stage_executor.py`、`test_sample_pipeline_resume.py` 和
    `test_sut_adapter_observer.py`；没有创建同名重复测试文件。
  - 增加 `evaluation.sut.backend_clients` 统一装配 Redis/ES/Milvus 客户端，并增加
    `evaluation.control.run_status` 与 `evalctl run status/export-sample/accept-sample/verify`。
  - method source allowlist 从已删除的 `evaluation/core/no_source.py` 切到当前
    `evaluation/sut/harness.py` 和 `evaluation/sut/no_source.py`，避免 Linux formal 启动在
    materialize 阶段因缺失路径失败。
  - allocation 已写入 RunStore 但尚未 sealed 的 store 可直接由 inventory 列出，并可按同一套
    审计流程删除；sealed manifest 不是删除 incomplete store 的前置条件。
  - `sample_pipeline_resume` 同时覆盖 allocation 先于 SUT ingest，以及 ingest 后失败 attempt 仍
    sealed manifest 且 task 标记 failed。
  - manifest 的文件名和 event digest 对发布文件原始字节（含末尾换行）计算 SHA-256；
    backend 未测得数量时，状态固定为 `incomplete`，不被 `actual_unit_count == 0` 掩盖。
  - 删除保护遍历发现到的所有 RunStore 引用和 active lease，并检查 owner run 状态；
    `delete_intent` 记录删除前三后端测量，结果按 backend 独立审计。
  - SQLite worker 连接明确使用 WAL 和 30 秒 busy timeout。
- 测试结果：
  - 全量 `unittest`：160 tests passed，9 skipped；skipped 均因 nightly launcher 的 Linux 门禁。
  - evaluation smoke：10 tests passed。
  - 全部运维 shell：`bash -n` 通过。
  - `git diff --check`、Markdown fence/trailing-whitespace 和 stale-path 检查通过。
- 遗留项：
  - 当前环境没有 `redis-server`，因此真实 Redis AOF 重启后 recall 验证未执行；已通过静态
    deployment contract 和 launch/config 测试确认 AOF 位于 run cleanup 路径之外。正式依赖跨 Redis
    重启复用 retained store 前，仍须在目标服务器完成一次重启回归。
