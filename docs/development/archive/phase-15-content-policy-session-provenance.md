# Phase 15: Content-Policy Session Provenance

状态：implemented
日期：2026-10-29

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md`。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md`。
- 工程结构：`docs/architecture/engineering-structure.md`。
- 测评总计划：`docs/development/longmemeval-feature-evaluation-program.md`。
- 前置能力：Phase 2 业务 Model Access、Phase 5 Stage/RunStore/SUT、Phase 6 QA Stage、
  Phase 7 Scheduler，以及当前 Model Access 的内容安全 incident 记录。

## 2. 目标与不变量

目标：

- 在正式 sample 运行过程中，为内容安全拒绝记录可清洗数据所需的会话来源。
- Extract 阶段可记录精确 source session；Dedup/Merge 只能把当前已知的 ingest source 作为候选，
  不能声称是 provider 判定的唯一因果 session。
- Query、Answer、Judge 阶段无法由 provider 精确指出具体 session 时，必须记录本次 prompt
  实际包含的召回 session IDs，以及其中是否包含答案会话。
- 同一份 incident 必须写入 per-attempt `api_audit.jsonl` 和
  `content_policy_incidents.jsonl`，字段一致。
- 不记录完整敏感正文、API key 或 provider secret。

非目标：

- 不在本 Phase 自动删除 session 或生成 cleaned dataset。
- 不修改 LLM/BGE Gateway；Gateway 继续只负责准入、转发和缓存。
- 不修改 JiuwenMemory 内核。
- 不根据 prompt 文本猜测 stage。
- 不新增独立内容安全重试链路；现有业务重试和终态规则保持不变。

## 3. 当前事实

当前调用链：

```text
LongMemEvalDataset
-> MemorySeed / QueryCase
-> EvalHarness.ingest / run_query
-> model_call_boundary(ModelCallContext)
-> LLMAdapter -> LLMCall -> local Gateway
-> record_content_policy_incident
-> api_audit.jsonl + content_policy_incidents.jsonl
```

当前问题：

- `ModelCallContext.session_id` 在 ingest 时来自 `seed.tags[0]`，可以定位多数抽取输入，但没有
  结构化的答案会话集合。
- `is_answer_session` 在 query 阶段表示“样本存在答案会话”，并不表示当前触发内容安全的具体
  session，语义含混。
- Answer/Judge 的 `candidate_session_ids` 来源是 `answer_session_ids`，不是实际召回并被放入
  prompt 的 session；后续无法判断内容安全是否由普通 distractor session 引起。
- `CaseOutcome` 没有记录召回内容与 source session 的对齐关系，Stage resume 后也无法还原。

## 4. 设计与契约

### 4.1 业务层边界

本能力完全位于业务评测层：

- `benchmark/longmemeval_adapter.py`：构造 seed 和 query 的 provenance。
- `core/harness.py`：绑定每次 ingest/retrieve 的 `ModelCallContext`，并建立 physical unit 到
  source session 的映射。
- `model_access/common_call.py`：规范化 provenance，并写入 incident row。
- `metrics/qa_metrics.py`、`metrics/llm_judge.py`：把 Answer/Judge 实际使用的 cutoff 范围内
  session IDs 传入 Model Access。
- `control/sample_pipeline.py`：把 `CaseOutcome.context_session_ids` 持久化到 Stage artifact。

Gateway 和 SUT adapter 不增加内容安全判断。

### 4.2 Provenance 数据模型

`MemorySeed` 增加：

```text
source_session_id: str
answer_session_ids: tuple[str, ...]
question_type: str
```

这些字段只用于业务上下文和诊断，不加入 SUT `add()` 的 metadata，不改变写入内容和检索参数。

`CaseOutcome` 增加：

```text
context_session_ids: list[list[str]]
```

其长度和顺序与 `contents`、`ranked_unit_ids` 对齐。一个 MemoryUnit 由多个来源 session 派生时，
对应项可以包含多个 session ID。

`ModelCallContext` 使用：

```text
session_id                 精确的当前 source session；无法确定时为空
context_session_ids        当前业务层可确认属于本次模型输入的 session 集合
answer_session_ids         dataset 标注的答案 session 集合
```

禁止继续使用含义不清的 `candidate_session_ids` 或样本级 `is_answer_session`。

### 4.3 Incident schema

每个 content-policy incident 至少包含：

```text
event=content_policy_rejected
stage
run_id
sample
sample_attempt
query_id
correlation_id
input_sha256
status_code
marker_sha256
causal_session
session_attribution=exact|context_candidates|sample_only
context_session_ids
answer_session_ids
causal_session_is_answer_session
context_contains_answer_session
question_type
```

语义：

- `exact`：只有 `extract` 阶段且当前输入只有一个已知 source session。
- `context_candidates`：Answer/Judge 等只能确定 prompt 中包含的候选 session 集合。
  Dedup 和 Merge 也归为此类，因为 prompt 可能包含多个 candidate/hit。
  Dedup/Merge 的已知集合可能不完整，因此只能用于 quarantine 候选，不能据此自动删除单个
  session。
- `sample_only`：只能定位到 sample，无法定位任何 session，例如 query rewrite 被拒绝。
- `causal_session_is_answer_session` 只在 `exact` 下直接回答是否为答案会话。
- `context_contains_answer_session` 用于 Answer/Judge 清洗判断；为 true 时不自动删除单个
  session，应优先隔离整个 sample。

### 4.4 身份与 fingerprint

- 修改的方法源码进入 `method_fingerprint`，包括 LongMemEval adapter、harness、QA metric 和
  Model Access 中影响请求上下文/结果代码的 allowlist 文件。
- provenance 字段本身不单独增加 fingerprint 配置项。
- gateway key、并发、日志路径、incident 文件路径和 retry policy 不进入 method fingerprint。
- 修改后必须启动新 run，不能把旧 run 的结果与新 incident schema 混为同一方法论结果。

### 4.5 配置和热更新

- 不新增配置项。
- 继续使用已有 `LME_CONTENT_POLICY_INCIDENTS_PATH`。
- 路径由 `scheduler_worker.py` 在 attempt 创建时注入，属于 runtime path，不可热更新到其他
  attempt。
- 未设置 incident 路径时仍写普通 business audit，不影响当前请求。

### 4.6 错误、重试和超时

- 内容安全 400 或 `finish_reason=content_filter` 继续作为终态业务失败。
- 不重试内容安全请求。
- 同一个 sample 后续模型调用通过现有 `_CONTENT_POLICY_BLOCKED` 立即失败，避免重复调用。
- 本 Phase 不修改 timeout、backoff 或 attempt 上限。

### 4.7 状态、事务和恢复

- `CaseOutcome.context_session_ids` 随 retrieve Stage artifact 持久化。
- `_case_outcome()` 必须恢复该字段；缺失时 fail closed，不能静默生成空 provenance。
- ingest 不重复执行时，用当前 dataset seeds 与持久化 `key2ids` 重建 physical unit 到 session
  的映射，不新增第二份持久状态源。
- incident 是 append-only 审计，不参与 RunStore projection 或 resume 判定。

### 4.8 迁移和删除

- 删除 `ModelCallContext.candidate_session_ids` 和语义含混的 `is_answer_session`。
- 删除测试和调用点中对旧字段的使用，不保留双字段兼容。
- 不使用旧 run 的 incident schema 推断新 run 的清洗结果。
- 不修改 sealed run 或在跑 run 的代码。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 修改 | `template/evaluation/core/types.py` | 增加 seed 和 case 的 session provenance |
| 修改 | `template/evaluation/benchmark/longmemeval_adapter.py` | 填充 source/answer session 和题型 |
| 修改 | `template/evaluation/core/harness.py` | 绑定完整 context，建立 unit/session 映射 |
| 修改 | `template/evaluation/model_access/common_call.py` | 规范化 provenance，写 incident 字段 |
| 修改 | `template/evaluation/model_access/model_io_capture.py` | 完整诊断同步记录 provenance |
| 修改 | `template/evaluation/metrics/qa_metrics.py` | 把召回 session IDs 传入 QA metadata |
| 修改 | `template/evaluation/metrics/llm_judge.py` | 按 answer cutoff 绑定 Answer/Judge context |
| 修改 | `template/evaluation/control/sample_pipeline.py` | 持久化并恢复 `context_session_ids` |
| 修改 | `template/evaluation/core/report.py` | 将 `context_session_ids` 写入 canonical result |
| 新增 | `tests/unit/evaluation/benchmark/test_longmemeval_session_provenance.py` | 数据集 provenance |
| 修改 | `tests/unit/evaluation/model_access/test_llm_call.py` | incident 字段和归因级别 |
| 修改 | `tests/unit/evaluation/metrics/test_llm_judge.py` | cutoff session provenance |
| 修改 | `tests/e2e/evaluation/test_formal_sample_chain.py` | 完整 sample 链路携带 provenance |
| 新增 | `tests/e2e/evaluation/test_content_policy_session_provenance.py` | 模拟 extraction 和 answer 内容拒绝链路 |
| 修改 | `tests/integration/evaluation/control/test_memory_store_reuse.py` | 复用链路的 harness 契约 |
| 修改 | `tests/integration/evaluation/control/test_sample_pipeline_resume.py` | resume 链路的 harness 契约 |
| 修改 | `docs/development/longmemeval-feature-evaluation-program.md` | 固化 daily 100 题和能力状态 |

## 6. 实施步骤

1. 先补失败测试，覆盖 LongMemEval seed provenance、extraction incident、Answer/Judge cutoff
   provenance 和 Stage artifact round-trip。
2. 扩展 `MemorySeed`、`CaseOutcome` 和 `ModelCallContext` 数据结构。
3. LongMemEval adapter 填充 source session、answer sessions 和 question type。
4. EvalHarness 建立 `unit_id -> source_session_ids` 映射，并为 ingest/query 绑定 context。
5. QA metric 和 LLMJudge 将实际 cutoff 内 context session IDs 传入 Model Access。
6. incident writer 输出新的归因字段，同时保留 audit 与 incident 文件一致。
7. sample pipeline 持久化和恢复 `context_session_ids`。
8. 运行直接测试、集成测试和完整 formal sample 仿真。
9. 更新总计划中的完成状态和验证记录。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试 | 为什么这一层足够 |
| --- | --- | --- | --- |
| 数据集没有正确答案 session 标注 | unit | `test_longmemeval_session_provenance.py` | 直接验证 seed provenance |
| extraction incident 无法精确归因 | unit/integration | `test_llm_call.py` | 覆盖真实 LLMCall incident writer |
| Answer/Judge 记录的是错误 session | unit | `test_llm_judge.py` | 直接验证 cutoff 与 context context |
| Stage resume 丢失 session 对齐 | integration | `test_formal_sample_chain.py` | 覆盖 artifact 序列化与恢复 |
| 端到端 extraction/answer 拒绝无 incident | e2e | `test_content_policy_session_provenance.py` | 覆盖 benchmark -> harness -> Model Access -> JSONL |

直接测试：

```bash
uv_test python -m unittest \
  tests.unit.evaluation.benchmark.test_longmemeval_session_provenance \
  tests.unit.evaluation.model_access.test_llm_call \
  tests.unit.evaluation.metrics.test_llm_judge -v
```

跨模块和链路仿真：

```bash
uv_test python -m unittest \
  tests.e2e.evaluation.test_formal_sample_chain \
  tests.e2e.evaluation.test_content_policy_session_provenance -v
```

Phase 收尾：

```bash
uv_test python -m unittest discover -s tests -v
uv_test python -m pytest template/evaluation/smoke_test
```

## 8. 验收与回滚

行为验收：

- Extraction incident 有精确 session，且答案会话标记正确。
- Answer/Judge incident 有 cutoff 后实际 context session IDs。
- `session_attribution` 与实际可知程度一致。
- `api_audit.jsonl` 和 `content_policy_incidents.jsonl` 对应行一致。
- 日志不包含完整敏感正文。

数据/状态验收：

- Stage artifact 中 `context_session_ids` 可 round-trip。
- resume 不需要重跑 ingest 即可恢复 unit/session 对齐。
- 旧 schema 不存在时 fail closed，不生成空 provenance 假数据。

性能验收：

- provenance 只为每个结果保存 session ID 列表，不复制 memory 正文。
- 不新增模型调用、网络调用或后台线程。

回滚：

- 回退本 Phase 的 commit 和 deployment。
- 停止引用新 incident schema 的后续清洗流程。
- 已有审计文件保留，不回写或删除。

## 9. 风险与未决事项

风险：

- 单个物理 unit 可能聚类多个 source session，Answer/Judge 只能记录候选集合，不能声称 provider
  精确指出了某一个 session。
- Dedup batch 的 prompt 同时包含 candidate 和 top hits；当前业务上下文只能稳定提供当前 ingest
  source，因此必须记录为 `context_candidates`。不能把 batch 内容安全拒绝归到该 source 之外的
  某个 session。
- 内容安全可能由问题、模型输出或 prompt 中的非 session 内容触发，`sample_only` 必须保留。
- 变更 benchmark 和 harness 源码会改变 method fingerprint，必须创建新 run。

未决事项：无。

## 10. 实施结果

- 状态：implemented（2026-10-29）
- 实际偏离：除 retrieve Stage 外，`context_session_ids` 同时写入 canonical `result.json`
  并在 `_run_result()` 恢复，避免 finalize 后丢失 Answer/Judge 所需的 session 对齐。
  未修改 Gateway、SUT adapter、热更新配置或重试策略。
- 直接测试：19 个 unit/integration 用例通过，覆盖 seed provenance、incident 字段、
  Dedup 非 exact 归因和 Answer cutoff。
- 链路仿真：4 个 e2e 用例通过。formal sample 覆盖 Gateway/Stage/RunStore/artifact/
  Answer/Judge/finalize；内容安全用例覆盖 extraction、Answer、Judge，并验证
  `api_audit.jsonl` 与 `content_policy_incidents.jsonl` 双写字段一致。
- 全量回归：`312` 个 unittest 通过，`9` 个仅因非 Linux 平台跳过。
- 评测 smoke：`10 passed`；仅有现存的未注册 pytest marker warning。
- 遗留项：Answer/Judge 只能提供 `context_candidates`，不是 provider 级别的精确因果
  session；基于 incident 自动生成 cleaned dataset 属于后续 P05b，不在本 Phase。
  Dedup/Merge 的 `context_session_ids` 是当前业务层已知候选，不能代替完整非法内容归因。
- 运行影响：benchmark/harness/report 等方法源码变化会改变 method fingerprint，必须启动
  新 run，不能与旧方法结果混用。
