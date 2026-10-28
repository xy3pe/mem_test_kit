# Phase 9: Retained Memory Store 只读复用

状态：implemented（2026-10-27）

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 5.10 节
  （SUT memory store retention 与 inventory）、第 5.11 节（SUT observer）、第 10 节
  （身份决策）和第 11 节（风险）。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` Phase 5 的 retained
  memory store、Stage checkpoint 和 sample pipeline 部分。
- 工程结构：`docs/architecture/engineering-structure.md` 中 `evaluation.control`、
  `evaluation.storage`、`evaluation.scripts` 和 `runtime_tools` 的职责划分。
- 前置能力：Phase 5 的 sealed memory-store manifest、active reference 和人工删除保护；
  Phase 7 的 persistent scheduler；Phase 8 的 answer/judge 契约硬化。

## 2. 目标与不变量

目标：

- 允许一个 treatment run 按 `sample_id` 只读复用另一个 terminal baseline run（`completed` 或
  `failed`）中已经成功的
  sealed memory store。
- treatment 的 `sample.ingest` 不调用 SUT `add/write`，而是导入 baseline 的
  `key2ids`、persisted units、extraction observation 和 ingest provenance。
- treatment 在每个 sample 执行期间登记 `readonly-reuse` active reference，结束或失败后释放；
  不删除 baseline store，也不在 treatment RunStore 创建 allocation。
- 使用 baseline store 原始 `ScopeIdentity` 执行检索，避免 run 级 scope org 差异导致查不到数据。
- launcher、scheduler worker 和 formal CLI 暴露同一个只读复用接口，并把源 run/store/hash
  写入当前 run 的运行证据。

必须保持的不变量：

- sealed manifest 是三后端成员真源；不能根据 source run 目录猜测 locator。
- source run 必须为 terminal `completed|failed`，source sample 必须恰有一个 `succeeded` task，
  manifest 不得为 `empty|missing`；`incomplete` 必须在复用前通过三后端 live measurement。
- source manifest 的 SUT commit 必须等于 treatment 当前 `SUT_COMMIT`；否则拒绝复用。
- source manifest 的 adapter contract version 必须等于 treatment 当前 adapter provenance；否则拒绝复用。
- 导入的 persisted unit ids 必须与 manifest `expected_unit_ids` 完全一致。
- treatment 的 `sample.ingest` Stage checkpoint 只导入不可变证据，不执行抽取、dedup、embedding
  或索引写入。
- 一个 run 的 memory store 生命周期仍由所有 RunStore 中的 active reference 和 lease 保护。
- `memory_store_id`、source run id、source result path、复用关系和读取并发不进入
  `method_fingerprint`；它们进入当前 run manifest、Stage artifact 和 RunStore reference。
- baseline 和 treatment 的 `method_fingerprint` 可以因 query rewrite 等真实方法配置不同而不同；
  不能按 fingerprint 相同判定可以复用 store。

非目标：

- 不配置 query rewrite 的模型、prompt、reasoning effort、temperature、token 或 fallback 策略。
- 不修改、启动、停止、恢复或重新发布任何远端 run。
- 不自动选择历史 store、不迁移旧 RunStore、不给旧 manifest 加兼容字段。
- 不实现 store 复制、在线同步、删除或垃圾回收。
- 不改变 baseline 的构建路径；baseline 仍按要求重新 ingest。
- 不把 read-only reuse 扩展到普通 Runner、非 LongMemEval 数据集或跨 SUT commit。

## 3. 实现前事实

当前调用链：

```text
start_nightly.sh
-> runtime_tools/launch.sh
-> scheduler enqueue
-> scheduler_worker.py
-> run_e2e_eval.py --run-store ...
-> SamplePipeline
-> sample.ingest -> sample.retrieve -> answer@K -> judge@K -> sample.finalize
```

实现前缺口：

- `SamplePipeline` 无条件调用 `allocation_from_environment()`、`EvalHarness.ingest()` 和
  `MemoryStoreLifecycle.seal()`，因此 treatment 只能重新 ingest。
- RunStore 已支持 `add_memory_store_reference()`，但没有生产流程登记
  `readonly-reuse` consumer。
- Stage artifact 已可供 recovery 校验，但没有导入另一 run 的 completed `sample.ingest`
  artifact 的 control API。
- scheduler 每个 worker 用当前 run id 生成新 backend locator，覆盖了正在复用的 store locator。
- `MemoryStoreLifecycle.list_records()` 能读取 source allocation、sealed manifest 和 artifact；
  这些能力足以实现 fail-closed 的 source resolver。

状态真源：

- source store 成员和 locator：source `memory_store.sealed` event 指向的 manifest artifact。
- source ingest 证据：source RunStore 的 `sample.ingest` succeeded Stage state 及其唯一 artifact。
- treatment 恢复：treatment RunStore 的 Stage state 和 artifact；不使用文件 marker。
- active reference：各 RunStore 的 memory-store reference 记录。

SUT 边界：

- treatment 只调用公开 `MemoryAPI.search/recall` 和 `inspect` 路径；不调用 `add/write`。
- 不读取或修改 `jiuwen_memory` 私有 extractor/retriever 状态。
- 新代码位于 evaluation control/storage/scripts/runtime overlay，不写回 SUT 仓库。

## 4. 设计与契约

### 4.1 Source 输入

新增 control 契约：

```text
MemoryStoreReuseRequest(
  result_root: absolute path,
  source_run_id: str,
)
```

`result_root` 必须包含：

```text
runtime/run_store.sqlite3
artifacts/
```

resolver 按以下顺序验证：

1. source run 存在且状态为 terminal `completed|failed`。
2. 该 sample 恰好有一个 succeeded `longmemeval.sample` task。
3. 该 task 的 sample attempt 恰好对应一个 sealed memory-store record。
4. manifest 存在且不为 `empty|missing`；seal 时测量为 `incomplete` 时允许继续到 live 校验；
   SUT commit 等于当前 `SUT_COMMIT`。
5. source `sample.ingest` Stage 为 succeeded，且恰有一个 artifact。
6. ingest payload 含 `key2ids`、`persisted_units`、`observer` 和 `provenance`。
7. persisted unit ids 与 manifest `expected_unit_ids` 完全一致。
8. persisted unit 正文优先读取顶层 `content`，正式 SUT snapshot 则按 `segments[].content` 以换行连接；ids 和正文 hash 必须与 manifest 一致。
9. 为已生成的旧 artifact 只兼容一种精确历史格式：全部 unit 均为 segmented snapshot，且 manifest hash 正好等于同数量空字符串的 canonical hash。该兼容写入 `content_hash_compatibility=legacy-segmented-empty-hash`；其他 hash 漂移继续 fail closed。
10. 在 Stage 执行期间用三后端只读测量确认 Redis/ES/Milvus object count 均大于零。

任何不一致都抛出 `MemoryStoreReuseError`，不退回重新 ingest。

sealed measurement 是 seal 时刻的观测，不是永久可用性缓存。若 seal 时 Elasticsearch 测量失败，
resolver 使用当前 runtime `ES_URL` 作为 effective endpoint，并在 reuse evidence 中同时记录 source
manifest locator、effective locator 和调整原因；任一 backend live measurement 失败或为空仍 fail closed。

### 4.2 导入 Stage

treatment 保留现有 Stage DAG。`sample.ingest` 的 handler 返回：

```text
key2ids             source ingest key -> physical unit ids
persisted_units     source ingest 观测到的 MemoryUnits
observer            source extraction observation snapshot
provenance          source SUT/adapter provenance
reuse               source run/sample/attempt/store/manifest/stage identity
```

Stage input hash 包含当前 sample payload、source run/sample/attempt、source manifest hash 和 source
ingest artifact hash。Source artifact 或 manifest 变化会使 treatment checkpoint 失效。

导入 payload 在当前 artifact root 内形成唯一 Stage artifact。后续 retrieval 必须依赖该 checkpoint；
恢复时不重复读取并重新导入已完成 Stage 的副作用，但 runtime 在进入 retrieval 前仍只读校验三后端可用。

### 4.3 Scope 和 locator

resolver 返回 source allocation。treatment：

- 用 `apply_allocation_to_environment()` 设置 source Redis DB、ES indexes 和 Milvus collections。
- 从 source `ScopeIdentity` 构造当前 `QueryCase.scope`，只覆盖当前 SUT `Scope` 实际存在的字段。
- RunStore reference 的 consumer run id 仍为 treatment run id，不沿用 source run id。
- worker 最初生成的新 backend 环境变量必须被 source locator 完全覆盖。

### 4.4 RunStore reference 生命周期

每个 treatment sample：

1. source resolver、SUT commit 和 adapter provenance 校验通过后，在首次 live measurement 前写入
   `add_memory_store_reference(store_id, treatment_run_id, "readonly-reuse", active=True)`。
2. answer/judge/retrieve 可继续访问 source store。
3. 无论成功或异常，`finally` 将同一 reference 更新为 `active=False`。
4. treatment 不写 `memory_store.allocated` 或 `memory_store.sealed` event。

引用释放只解除 deletion protection，不删除 store。若进程在 `finally` 前崩溃，active reference
保留，inventory 必然阻止误删；run resume 会重新激活并在结束时释放。

### 4.5 证据和 attempt artifact

导入 payload 继续提供 source `persisted_units` 和 extraction `observer`。formal attempt 仍生成：

```text
artifacts/pre_dedup_candidates.json
artifacts/persisted_memory_units.json
artifacts/retrieval_audit.json
artifacts/artifact_manifest.json
```

这些文件描述 treatment 实际使用的 source store 证据，不伪造 treatment 重新抽取。reuse 元数据同时记录
source store id、manifest SHA-256、source ingest Stage id/hash、source run/sample/attempt。

若 attempt 指定 `memory_store_manifest.json` 输出路径，treatment 写入一个小型 reuse record，
包含当前 run/sample/attempt、source allocation、manifest hash 和 active reference purpose；不复制或改写
source sealed manifest。

### 4.6 身份与 fingerprint

- source result path、source run id、memory-store id、reference purpose 和 active 状态不进入
  `method_fingerprint`。
- baseline/treatment 的方法差异仍由 config、SUT code、prompt、模型和 reasoning 参数决定。
- 新增 `evaluation/control/memory_store_reuse.py` 到 method source allowlist；代码变化会使新 release
  的 method code hash 变化。
- 不迁移旧 fingerprint，不新增 fingerprint 兼容读取。

### 4.7 配置和启动参数

新增可选运行参数，必须成对出现：

```text
--memory-store-reuse-result PATH
--memory-store-reuse-run-id RUN_ID
```

对应环境变量：

```text
MEMORY_STORE_REUSE_RESULT
MEMORY_STORE_REUSE_RUN_ID
```

新增样本列表参数：

```text
--samples-file PATH
```

启动器把样本列表冻结为 deployment 内 `samples_active.txt`，launcher/finalizer 都读取该冻结文件。
默认仍为现有 `samples_full.txt`。

这些参数属于 runtime provenance，不支持运行中热改。fresh run 写入 sealed `run.env`；resume 必须与
冻结值一致或沿用冻结值。

样本列表同时以 SHA-256 进入 `method_fingerprint.protocol.parameters.sample_selection_sha256`。
同一数据文件改用不同 sample 集合时必须创建新 run，不能按 runtime provenance 相同而 resume。

### 4.8 错误和恢复

- source run 未完成、task 不唯一、store empty/missing、SUT commit/adapter contract 不匹配、ingest artifact
  hash/内容错误：fail closed，sample 失败。
- 三后端只读测量失败或 count 为零：fail closed，不回退 ingest。
- treatment `sample.ingest` completed 后恢复：使用当前 Stage artifact，不读取 source ingest 内容重建。
- treatment retrieve/answer/judge 恢复沿用现有 Stage 规则。
- source store 在 treatment 运行期间由 active reference 保护，不提供删除旁路。

### 4.9 迁移和删除

- 当前 eager-ingest-only pipeline 分叉被一个显式 reuse 分支替代，默认路径不变。
- 不新增旧参数别名或双读 manifest。
- 不删除已有 baseline store、attempt artifact 或 RunStore。
- 新功能只对显式提供 source 参数的 formal LongMemEval run 生效。

### 4.10 60 题 baseline/treatment 操作契约

本 Phase 的自测/特性对比采用两臂：

1. baseline 使用固定 sample60 数据文件和 `samples_sample60.txt`，query rewrite 关闭；完整执行
   ingest、retrieve、answer、judge 和 finalize，保留并封存 60 个 store。
2. baseline RunStore 状态必须达到 `completed`，全部预期 sample 的最新尝试必须 `succeeded`。
3. treatment 使用同一 SUT commit 和同一份 store-building 配置，仅切换 query rewrite；
   通过 `--memory-store-reuse-result`/`--memory-store-reuse-run-id` 只读复用 baseline store。
4. treatment 不 ingest、不分配新 backend scope、不 seal 新 store；它拥有独立 run id、result、RunStore
   和报告，不能把两臂结果合并成一个 formal run。
5. treatment 的 preflight（若启用）也必须携带同一 reuse 参数，不能对 sample 0 误做重新 ingest。
6. 两臂启动前都要核对 query rewrite 之外的方法参数；source 只校验 SUT commit/adapter contract 和 store
   完整性，不能证明任意配置项等价。

若 source run 因其他样本失败而整体为 `failed`，仍可按 sample 只读复用其中成功且已 sealed 的 store：
treatment 样本清单必须排除所有 failed/blocked sample，resolver 继续逐样本要求 succeeded task、唯一
`sample.ingest`、非 `empty|missing` manifest 和 live store 校验全部通过。该模式不能把 source run 改写成
`completed`，也不改变正式完整 baseline 仍应先达到 strict-complete 的要求。

基线结果完成后再启动 treatment；resolver 会拒绝未完成 baseline。正式命令和 60 题配置切换步骤记录在
`README.md`，本 Phase 不固定 query rewrite 的模型、prompt、reasoning 或 token 参数。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `docs/development/phase-9-memory-store-readonly-reuse.md` | 本 Phase 执行指南 |
| 新增 | `template/evaluation/control/memory_store_reuse.py` | source resolver、Scope 恢复、live measurement、reuse provenance |
| 修改 | `template/evaluation/control/sample_pipeline.py` | 导入 baseline ingest、跳过 SUT ingest/allocation/seal、管理 read-only reference |
| 修改 | `template/evaluation/core/harness.py` | 允许 scope artifact 使用导入的 extraction observation snapshot |
| 修改 | `template/evaluation/control/identity.py` | 将 sample selection hash 纳入 method fingerprint |
| 修改 | `template/evaluation/control/identity_cli.py` | 构建身份时要求显式 sample selection hash |
| 修改 | `template/evaluation/scripts/run_e2e_eval.py` | formal CLI 解析并装配 reuse 参数 |
| 修改 | `template/evaluation/scripts/scheduler_worker.py` | 把 reuse 参数传给每个 sample CLI |
| 修改 | `template/evaluation/storage/run_store.py` | 支持 SQLite 只读连接和 `query_only`，读取 source 时不写库 |
| 修改 | `tests/integration/evaluation/storage/test_run_store.py` | 防止 read-only RunStore 接受写入 |
| 修改 | `template/evaluation/configs/method_sources.txt` | 将 reuse control 模块纳入方法源码身份 |
| 修改 | `template/runtime_tools/launch.sh` | 冻结 reuse/sample-list 参数并传给 preflight/worker |
| 新增 | `template/runtime_tools/samples_sample60.txt` | 固定 sample60 的 `0..59` 索引清单 |
| 修改 | `template/runtime_tools/finalize.sh` | 使用冻结的 active sample list |
| 修改 | `start_nightly.sh` | 解析、校验、复制 sample list 并传递 reuse 参数 |
| 修改 | `config.env.example` | 声明可选 reuse 与 sample-list 运行参数 |
| 核对 | `docs/architecture/longmemeval-final-architecture.md` | 已声明 sample 集合属于 method fingerprint，无需改变架构契约 |
| 修改 | `README.md` | 文档化 baseline/treatment 只读复用命令和审计字段 |
| 修改 | `template/evaluation/control/AGENTS.md` | 登记新 control 模块边界 |
| 新增 | `tests/integration/evaluation/control/test_memory_store_reuse.py` | 完整 baseline ingest 到 treatment reuse 的集成验证 |
| 修改 | `tests/unit/evaluation/control/test_identity.py` | sample selection hash 进入 fingerprint |
| 修改 | `tests/integration/evaluation/control/test_identity_cli.py` | identity CLI sample selection 参数契约 |
| 修改 | `tests/integration/evaluation/control/test_sample_pipeline_resume.py` | fake harness 适配 imported observation snapshot；保持恢复回归 |
| 修改 | `tests/unit/evaluation/scripts/test_run_e2e_eval_llm_binding.py` | reuse CLI 参数成对校验和装配 |
| 修改 | `tests/test_nightly_resume.py` | sample-list 与 reuse 参数冻结/resume 契约 |

## 6. 实施步骤

1. 新增失败集成的第一阶段测试，构造 completed baseline run、sealed store 和 succeeded ingest；
   treatment 尚未实现时应因尝试重新 allocation/ingest 而失败。
2. 实现 `memory_store_reuse.py` 的 source 校验、Scope 恢复、payload 导入和 live store measurement。
3. 修改 `SamplePipeline`：formal reuse 分支导入 ingest、覆盖 locator/scope、登记并在 finally 释放
   read-only reference；默认 eager ingest 路径保持。
4. 扩展 scope artifact writer 使用导入的 extraction snapshot，并证明 treatment attempt 要求的
   pre-dedup/persisted/retrieval artifacts 完整。
5. 接入 `run_e2e_eval.py` 和 `scheduler_worker.py`，拒绝只提供一半 reuse 参数。
6. 接入 `start_nightly.sh`、`launch.sh`、`finalize.sh`：冻结 `samples_active.txt` 和 reuse 参数。
7. 更新方法 allowlist、配置模板、README 和模块 AGENTS。
8. 运行直接单元/集成测试、shell 语法检查、相关 nightly launcher 回归和全量 unittest。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| baseline ingest 后 treatment 不再 add/write 或 allocation | integration | `test_memory_store_reuse` | fake harness 可精确计数，临时 RunStore/artifact 覆盖状态 |
| source manifest/task/artifact/SUT id 不完整时 fail closed | integration | `test_memory_store_reuse` | 不需要真实后端也能覆盖所有 source 一致性门禁 |
| treatment 使用 source Scope 和 locator | integration | `test_memory_store_reuse` | fake harness 捕获 QueryCase scope 与 backend env |
| read-only reference active during run，成功/失败后释放 | integration | `test_memory_store_reuse` | 真实 SQLite reference 投影验证 deletion protection 状态 |
| completed ingest 恢复不重复导入或构建 | integration | `test_sample_pipeline_resume`、`test_memory_store_reuse` | Stage checkpoint 与 fake 调用计数直接阻断重复副作用 |
| completed ingest 恢复仍在 retrieval 前实测三后端 | integration | `test_memory_store_reuse` | resume 回归同时验证测量次数、空 store fail closed 和 reference 释放 |
| attempt artifact 仍满足 formal validator | integration | `test_memory_store_reuse` | 真实 ArtifactStore 生成 schema，不访问模型 |
| reuse CLI 参数必须成对 | unit | `test_run_e2e_eval_llm_binding` | 参数契约是纯装配边界 |
| sample 集合变化使 method fingerprint 变化 | unit/integration | `test_identity`、`test_identity_cli` | canonical manifest 直接验证指纹输入 |
| launch/resume 冻结 sample list 和 source identity | integration | `test_nightly_resume` | 真实 shell 参数、Git staging 和 run.env |
| 默认 eager ingest 与既有 Stage 恢复不回归 | regression | 全量 unittest | 跨模块改动收尾验证 |

Phase 收尾验证：

```bash
SUT_COMMIT=$(sed -n 's/^FORMAL_BASE_COMMIT=//p' config.env 2>/dev/null)
SUT_COMMIT=${SUT_COMMIT:-$(sed -n 's/^FORMAL_BASE_COMMIT=//p' config.env.example)}
uv run --no-project --python 3.11 \
  --with 'pyyaml==6.0.3' \
  --with 'httpx==0.28.1' \
  --with 'pytest>=8,<9' \
  --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@${SUT_COMMIT}" \
  python -m unittest tests.integration.evaluation.control.test_memory_store_reuse -v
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

- 行为验收：treatment sample 的 ingest 调用数为 0，检索使用 baseline store 和 source Scope，
  trial 结束后 reference inactive。
- 数据验收：source RunStore/artifact 不被修改；treatment 不产生新的 allocation/sealed event；
  treatment Stage artifact 记录 source manifest/ingest hash。
- 身份验收：source path/run/store/reference 不进入 method fingerprint；config/query rewrite/code
  仍按现有规则进入方法或 release 身份。
- 回滚：不提供 reuse 参数即恢复现有 eager ingest 路径；已创建 store 和 reference 记录保留，
  不自动删除或回填。

## 9. 风险与未决事项

- 风险：baseline 和 treatment 的配置除 query rewrite 外可能漂移。代码只能校验 SUT commit、adapter
  完整性和 source provenance；配置对等性由运行前 method manifest 对比保证。
- 风险：source store 数据量大，live measurement 可能增加每 sample 启动延迟。该检查是必要
  fail-closed 门禁，本 Phase 不缓存“已验证”状态。
- 风险：进程崩溃时 reference 保持 active。下一次 resume 重用同一 reference，并在 sample 结束时
  释放；人工删除保持拒绝。
- 未决事项：无。

## 10. 实施结果

- 已新增 `memory_store_reuse.py`：解析 completed baseline、校验 task/store/manifest/ingest 证据与
  SUT commit、adapter contract、恢复 source Scope/locator、生成 provenance，并对 Redis/ES/Milvus 做
  fail-closed 实测。
- `SamplePipeline` 的 treatment 路径已跳过 SUT ingest、allocation 和 seal；导入 baseline `sample.ingest`
  checkpoint，登记 `readonly-reuse` active reference，并在成功/失败后释放。
- treatment 从已完成 `sample.ingest` resume 时仍会在 retrieval 前实时测量三后端；store 变空或测量失败
  时 sample 失败，不回退 ingest。
- `RunStore(read_only=True)` 使用 SQLite URI `mode=ro` 和 `PRAGMA query_only=ON`，读取 baseline 不写 source。
- formal CLI、scheduler worker、launcher、finalizer 和 `mem2-lme` 已接入成对 reuse 参数及冻结 sample list；
  preflight 与正式 worker 使用同一 reuse 配置。
- sample list SHA-256 已进入 `method_fingerprint`；新增 `samples_sample60.txt` 固定 0..59 的 60 题选择。
- 已新增/更新 identity、reuse、Stage resume、CLI 和 nightly launcher 回归测试。
- 未配置 query rewrite 的模型、prompt、reasoning、temperature、token 或 fallback，也未修改或启动远端 run。
