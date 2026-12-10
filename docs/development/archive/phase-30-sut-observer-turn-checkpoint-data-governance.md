# Phase 30: SUT Observer、Turn Checkpoint 与数据治理

状态：implemented（2026-11-12）

## 1. 权威上下文

- 路线图：`docs/development/new-evaluation-system-implementation-roadmap.md` Phase 30。
- 架构：`docs/architecture/longmemeval-final-architecture.md` 5.8、5.9、5.11 和 8.2。
- 前置：Phase 27 history/query scheduler、Phase 29 canonical source adapters、Phase 15 content-policy provenance。
- SUT 边界：`template/evaluation/sut/harness.py` 是唯一 private-hook 入口。

## 2. 目标与不变量

目标：

- 为 canonical history build 增加 turn 级同 run checkpoint。
- 扩展 observer artifact，使 extract、dedup、index write 和 retrieval trajectory 可审计。
- 把内容安全 incident 转成可复算的 turn/session/query 影响清单。
- 生成 cleaned bundle 与 exclude/quarantine manifest，不直接修改源数据。

不变量：

- checkpoint key 必须包含 `turn_id + method_fingerprint + memory_store_id + stage_input_hash`。
- 只有完整 turn 写入成功后才能写 `completed`；异常或部分写入只能写 `failed`/`pending`。
- observer 只读取，不修改 candidates、MemoryUnits、query、filters、结果或控制流。
- 无法精确归因的 incident 只能 quarantine，不能自动删除单个 session/turn。
- answer session 命中时至少排除依赖该 evidence 的 query；不得静默进入正式分数。

非目标：

- 不自动删除 Redis/ES/Milvus；失败 attempt 清理继续使用 Phase 16。
- 不重跑完整 history 来补 checkpoint。
- 不把模型审计中的 embedding/rewrite span 伪装成 SUT 内部 span。

## 3. 当前事实

- `SUTAdapter` 当前 hook `_extractor._build_units` 和 retrieval storage recall。
- SUT `trajectory` 已提供 parse/recall/fuse/recheck/rerank/threshold/disclose 的 stage、count 和 cost。
- `OrchestratingEvolver` 当前提供 `_dedup_batch` 和 `_persist` 边界，分别代表去重与索引写入完成。
- embedding/query rewrite 的模型调用事实位于 business `api_audit.jsonl`，由 Phase 31 reporter 汇总。
- Phase 15 incident 已包含 stage、session attribution、context/answer session IDs。

## 4. 设计与契约

### 4.1 Turn checkpoint

新增 `contracts/governance.py`：

```text
TurnCheckpointKey
  turn_id
  method_fingerprint
  memory_store_id
  stage_input_hash

TurnCheckpoint
  key
  status: pending|completed|failed|blocked
  session_id
  affected_query_ids
  error_class
  updated_at
```

新增 `storage/turn_checkpoints.py`，表存储在现有 `RunStore` SQLite 中：

```text
turn_checkpoints(
  checkpoint_id PRIMARY KEY,
  run_id,
  turn_id,
  method_fingerprint,
  memory_store_id,
  stage_input_hash,
  status,
  session_id,
  affected_query_ids_json,
  error_class,
  updated_at
)
```

调用顺序：`begin` -> SUT turn write -> `complete`。`begin` 可覆盖同 key 的非 completed 状态；`complete`
只接受当前 pending 状态。已完成 key 再次 begin/complete 返回原记录，不重复写入。resume 只能跳过
`completed`，pending/failed 必须 fail closed 或显式重试。

### 4.2 Observer artifact

`ArtifactObserver` 增加有序 `stages[]`，每项：

```text
stage
started_at
duration_ms
input_count
output_count
detail
```

真实采集：

- `extract`：`_build_units` 前后计数和耗时。
- `dedup`：`_dedup_batch` 候选中数与 created/updated/superseded 数。
- `index_write`：`_persist` 输入 unit 数和 completed 标记。
- `retrieve/rerank/merge`：由 SUT trajectory 原样记录；其他 trajectory stage 保留原名。
- `embedding/rewrite`：由 business audit 记录，不复制进 SUT artifact。

所有 snapshot 在 hook 返回业务值之后生成；observer 异常不得改变业务结果。

### 4.3 内容安全数据治理

新增 `contracts/governance.py`：

```text
ContentPolicyIncident
  incident_id
  dataset_id
  history_id
  session_id
  turn_id
  stage
  query_id
  attribution: exact|context_candidates|sample_only
  affected_query_ids

GovernanceDecision
  query_id
  action: exclude|quarantine
  reason

CleanedBundle
  bundle
  decisions
  manifest
```

新增 `control/content_policy_governance.py`：

- exact + answer session/turn：排除所有 evidence 或 answer session 命中的 query。
- exact + noise turn：从 canonical history 删除该 turn，保留其他 query。
- context_candidates/sample_only：quarantine incident 明确影响的 query；未给 query 时 quarantine
  该 history 的所有 query。
- 清洗后 history 无 events 或无 query 时从 bundle 删除。
- manifest 记录 before/after bundle hash、excluded queries、removed turns、quarantine 和原因。

### 4.4 身份与 fingerprint

checkpoint identity 使用现有 `method_fingerprint`。observer 实现和 artifact 路径不进入 fingerprint。
cleaned bundle hash 由 source/mapping/profile/selection/histories/queries 和 cleaning manifest 派生，单独记录，
不替代 method fingerprint。

### 4.5 配置和热更新

不新增运行配置。observer 由构造参数显式启用。checkpoint store 使用 RunStore 路径。数据清洗是
离线/预运行操作，不热更新到 sealed run。

### 4.6 错误、重试和超时

- observer hook 只观察；SUT 业务异常原样抛出。
- turn checkpoint 写入失败使 turn 失败，不把该 turn 标 completed。
- content policy 仍是无重试终态；治理器只消费 incident。
- resume 不自动重试 `failed` checkpoint，由业务层显式发起新 attempt。

### 4.7 状态、事务和恢复

- checkpoint 使用短 SQLite `BEGIN IMMEDIATE` 事务和唯一 key。
- 外部 SUT 写入不在 SQLite 事务中；因此 checkpoint 提交必须发生在 SUT write 返回之后。
- `pending` 表示写入可能已开始；崩溃后不得假定成功，只能按 incomplete 处理。
- cleaned bundle 只写 artifact/内存结果，不修改源 dataset。

### 4.8 迁移和删除

保留现有 retrieval/extraction observer API，并新增 span 字段。没有旧 turn marker 或第二状态库。
新 checkpoint 只用于 Phase 27 新 scheduler，不改造旧 sample marker。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/contracts/governance.py` | checkpoint、incident、decision schema |
| 新增 | `template/evaluation/storage/turn_checkpoints.py` | 同 RunStore turn checkpoint 事务 |
| 新增 | `template/evaluation/control/content_policy_governance.py` | incident 影响分析与 cleaned bundle |
| 新增 | `template/evaluation/control/content_policy_registry.py` | append-only canonical incident registry |
| 新增 | `template/evaluation/control/turn_checkpointing.py` | begin/execute/complete/fail turn 状态机 |
| 修改 | `template/evaluation/sut/observer.py` | 有序 sub-stage spans |
| 修改 | `template/evaluation/sut/harness.py` | 只读 hook dedup/index 与 trajectory spans |
| 修改 | `template/evaluation/contracts/__init__.py` | 导出治理契约 |
| 修改 | `template/evaluation/storage/__init__.py` | 导出 checkpoint store |
| 修改 | `template/evaluation/control/__init__.py` | 导出治理器 |
| 修改 | `template/evaluation/sut/AGENTS.md` | 记录新增私有边界 |
| 新增 | `tests/integration/evaluation/storage/test_turn_checkpoints.py` | checkpoint 状态和恢复 |
| 新增 | `tests/unit/evaluation/control/test_content_policy_governance.py` | answer/noise/quarantine |
| 修改 | `tests/integration/evaluation/sut/test_sut_adapter_observer.py` | observer-only 与 spans |

## 6. 实施步骤

1. 先写 checkpoint、governance 和 observer 失败测试。
2. 实现 schema、SQLite store 和清洗器。
3. 扩展 SUTAdapter hook，并保持返回值/异常完全一致。
4. 运行 Phase 30 定向测试和相关 scheduler/SUT 回归。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| completed 才可 skip | integration | `uv_test python -m unittest tests.integration.evaluation.storage.test_turn_checkpoints -v` | 直接验证 SQLite 状态与重入 |
| answer/noise/quarantine 归因 | unit | `uv_test python -m unittest tests.unit.evaluation.control.test_content_policy_governance -v` | 纯 bundle/incident 决策可确定性验证 |
| hook 不改业务结果且产生 spans | integration | `uv_test python -m unittest tests.integration.evaluation.sut.test_sut_adapter_observer -v` | fake API 覆盖真实 adapter 边界 |

Phase 收尾验证：

```bash
uv_test python -m unittest tests.integration.evaluation.storage.test_turn_checkpoints tests.unit.evaluation.control.test_content_policy_governance tests.integration.evaluation.sut.test_sut_adapter_observer -v
```

## 8. 验收与回滚

- 行为验收：completed turn 可跳过；failed/pending 不可跳过；observer 不改变 add/search 返回。
- 数据验收：incident 可追溯到 turn/session/query；cleaned bundle 的 exclude/quarantine manifest 可复算。
- 性能验收：不适用。
- 回滚：停止装配 observer/checkpoint，继续使用 Phase 27 scheduler；不修改 SUT 数据格式。

## 9. 风险与未决事项

- 风险：SUT write 成功但 checkpoint 提交前崩溃会重试外部写；通过 `pending` fail-closed 和新 attempt 避免
  静默重复，完整补偿留给后续 SUT 幂等能力。
- 未决事项：无。

## 10. 实施结果

- 状态：implemented。
- 实际偏离：SUT artifact 记录 extract/dedup/index_write 和 retrieval trajectory；embedding/rewrite 继续由
  business audit 承担，没有伪造为 SUT span。
- 测试结果：Phase 30 定向 9 项通过，覆盖 completed-only resume、failed/blocked 不可恢复、
  跨 run 同 key 隔离、registry 幂等/冲突、
  answer/noise/quarantine 分流，以及 observer 不改变 add/search 返回。
- 遗留项：turn checkpoint 和 observer 已提供装配 API；正式 canonical launcher 的接入留给 Phase 33，
  不修改当前旧 LongMemEval scheduler。
