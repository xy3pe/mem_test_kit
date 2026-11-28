# 多数据集记忆评测架构参考

**状态：** implemented design reference。当前事实以代码、根 README 和架构演进文档为准。
**日期：** 2026-11-24
**定位：** 在现有 LongMemEval 控制面、Gateway、缓存和 RunStore 之上，扩展为可接入多个数据集、多种题型协议和多种上下文形态的统一记忆评测架构。

本方案吸收以下材料的结论，但不复制它们的实施细节：

- 实施顺序与后续 Phase 编号：[新测评系统统一功能路线图](../development/new-evaluation-system-implementation-roadmap.md)

- [智能体记忆测评数据集上下文调研](agent-memory-datasets-context-survey.md)
- [JiuwenMemory 新特性测评方案 v2](jiuwen-memory-feature-evaluation-upgrade-plan.md)
- [LongMemEval 最终目标架构](../architecture/longmemeval-final-architecture.md)
- [工程结构与 Agent 开发约定](../architecture/engineering-structure.md)

## 1. 目标与范围

### 1.1 目标

本架构要同时满足四类需求：

1. **多数据集接入**
   - 通过 Source Registry 工厂注册数据集。
   - 新增数据集时只实现 Source Adapter，不重写 runner、scheduler、Gateway 或 reporter。
   - 支持文本、多模态和后续可能的编程类数据集。

2. **统一数据归一化**
   - 所有数据集先归一化为 canonical benchmark bundle。
   - bundle 中明确区分 history、query、gold answer、gold evidence 和 task protocol。
   - gold 信息不允许进入记忆构建阶段。

3. **Query-first 显式采样**
   - 采样配置只暴露每个 canonical family 的目标 query 数。
   - `history_count` 是选样结果和诊断指标，不再是用户输入。
   - 不提供 seed、比例、分层开关或其他隐藏采样旋钮。
   - 采样语义固定为：先按 family 定位候选 query 和 history，选出覆盖 quota 的最小 history 集合，再在该集合内尽量均分 query，最后对 history 去重。

4. **协议化 answer / judge / evaluate**
   - answer、judge、evaluate 由 Task Protocol Registry 分发。
   - 数据集 Source Adapter 只提供默认协议绑定，不直接执行模型调用。
   - 协议由 `(source_id, evaluation_profile, qa_prompt_profile)` 精确解析；缺失或不匹配时
     fail closed，不执行通用 fallback。

### 1.2 Non-goals

本方案不解决以下问题：

- 不重写 JiuwenMemory 内核。
- 不改变 Gateway 的单次转发、key 调度和缓存边界。
- 不把所有数据集合并成一个总分。
- 不为多模态或编程任务强行套用文本 QA 的判分方式。
- 不引入新的消息队列、数据库或微服务。
- 不在 Source Adapter 里做业务重试、模型调用或运行状态管理。

## 2. 演进前现状

当前系统已经具备较好的控制面和基础设施，但数据面仍偏 LongMemEval 单数据集：

| 现状 | 问题 | 影响 |
| --- | --- | --- |
| `template/evaluation/benchmark/longmemeval_adapter.py` 直接把原始数据转成 `MemorySeed` / `QueryCase` | 缺少独立的 canonical registry 层 | 数据归一化、采样和评测协议耦合 |
| `template/evaluation/control/sample_pipeline.py` 以 LongMemEval sample 为核心 | history 和 query 未分层 | 多题共享历史时会重复构建记忆库 |
| `template/evaluation/scripts/scheduler_worker.py` 固定 `--dataset longmemeval` | 调度入口不具备多数据集能力 | 新数据集需要复制 runner |
| `template/evaluation/metrics/llm_judge.py` 内置 LongMemEval prompt profile | answer/judge 逻辑偏单一任务 | MCQ、敏感信息、遗忘合规等任务无法自然接入 |
| `MemorySeed` / `QueryCase` 已有稳定 key 和 scope 概念 | 但缺少 task protocol、history 分组和能力声明 | 后续扩展时容易退化成数据集专属分支 |
| RunStore、ArtifactStore、Gateway、缓存和身份体系已经可用 | 可复用 | 新架构应保留这些能力，不重建 |

因此，目标不是推翻现有系统，而是把数据面拆成：

```text
Source Adapter
  -> Canonical Benchmark Bundle
  -> Run Plan
  -> History Build Job
  -> Query Eval Job
  -> Task Protocol
```

## 3. 总体架构

```text
┌────────────────────────────┐
│ Benchmark Config           │
│ domain / family / source   │
└────────────┬───────────────┘
             ▼
┌────────────────────────────┐
│ Selection Compiler         │
│ 解析三级配置和采样参数       │
└────────────┬───────────────┘
             ▼
┌────────────────────────────┐
│ Source Registry            │
│ 工厂注册 DatasetSource      │
└────────────┬───────────────┘
             ▼
┌────────────────────────────┐
│ Source Adapter             │
│ 原始数据 -> canonical bundle │
└────────────┬───────────────┘
             ▼
┌────────────────────────────┐
│ Canonical Benchmark Bundle │
│ histories + queries + task │
└────────────┬───────────────┘
             ▼
┌────────────────────────────┐
│ Run Plan Compiler          │
│ 生成 history/query job      │
└────────────┬───────────────┘
             ▼
┌────────────────────────────┐
│ Scheduler                  │
│ history build / query eval │
└────────────┬───────────────┘
             ▼
┌────────────────────────────┐
│ SUT Adapter                │
│ add / search / observe     │
└────────────┬───────────────┘
             ▼
┌────────────────────────────┐
│ Task Protocol Registry     │
│ answer / judge / evaluate  │
└────────────┬───────────────┘
             ▼
┌────────────────────────────┐
│ Reporter                   │
│ 按 dataset/family/source    │
└────────────────────────────┘
```

控制面、模型访问和基础设施保持现有边界：

```text
Task Protocol
  -> Model Access Adapter
  -> LLM / Embedding Gateway
  -> Provider
```

## 4. 核心对象

### 4.1 Capability

Capability 描述一个数据集能提供什么，而不是它继承自哪个父类：

```text
Capability
  domain: text | multimodal | coding
  family: single_fact_recall | multi_fact_synthesis | temporal_reasoning | ...
  required_inputs: text | image | audio | code | tool_result
  supported_protocols: open_qa.v1 | mcq_4.v1 | ...
  context_profiles:
    32k: ContextProfile(profile_id=32k, source_variant=chat_history_32k_link)
    128k: ContextProfile(profile_id=128k, source_variant=chat_history_128k_link)
```

用途：

- Source Registry 判断某数据集是否支持某题型。
- Selection Compiler 判断是否需要回退或跳过。
- Task Protocol 判断 query 是否满足协议输入要求。
- Selection Compiler 校验请求的 `context_profile_id` 存在于 capability 中；未知 profile fail closed。

### 4.2 HistoryCase

一个 history 是一次记忆构建单位：

```text
HistoryCase
  history_id
  dataset_id
  source_version
  scope_identity
  events[]

HistoryEvent
  event_id
  turn_id
  session_id
  role
  timestamp
  content
  assets[]
```

规则：

- `history_id` 全局稳定。
- 一个 history 可对应多个 query。
- `events` 只包含历史上下文，不允许包含 gold answer 或 gold evidence。
- `scope_identity` 决定 add 和 search 使用同一个逻辑 scope。

### 4.3 QueryCase

一个 query 是一道题：

```text
QueryCase
  query_id
  history_ref
  question
  question_time
  task_family
  requested_protocol
  resolved_protocol
  gold
  evidence_turn_ids
  answer_session_ids
  metadata
```

规则：

- `query_id` 全局稳定。
- `history_ref` 指向 `HistoryCase.history_id`。
- `gold` 只允许进入 judge/evaluate，不允许进入 answer 输入。
- `evidence_turn_ids` 和 `answer_session_ids` 只用于召回诊断与失败归因，不允许提前传给 SUT。

### 4.4 TaskBinding

TaskBinding 记录协议解析结果：

```text
TaskBinding
  query_id
  requested_protocol
  resolved_protocol
  fallback_reason
  protocol_version
```

如果发生回退，`fallback_reason` 必须写入 run plan 和 selection diagnostics。

### 4.5 Task Family Mapping

不同数据集的原始题型名不能直接比较。比如：

```text
LongMemEval: single-session-user / single-session-assistant / single-session-preference
LoCoMo:      single-hop / temporal / multi-hop / open-domain
PersonaMem:  neutral_preferences / stereotypical_pref / anti_stereotypical_pref
```

这些标签需要在 Selection Compiler 之前映射到统一的 canonical family。完整定义、互斥判定顺序和原始标签映射见 [记忆评测题型分类与映射表](memory-task-family-taxonomy.md)。

```text
single_fact_recall
multi_fact_synthesis
inferential_reasoning
temporal_reasoning
knowledge_update
preference_personalization
ownership_attribution
abstention
contradiction_resolution
forget_compliance
sensitive_protection
instruction_compliance
summarization
```

`mcq_4.v1`、`open_qa.v1`、list、count 等属于 Task Protocol 或 response contract，不属于 canonical family。

映射规则：

- 使用独立、版本化的 `task_family_map`，不要在代码里散落 if/else。
- Source Adapter 保留原始标签，同时输出 canonical family。
- 未映射标签必须显式报 warning，不得静默归入 `other`。
- formal run 中未映射标签的 query 默认跳过，除非显式允许 `unmapped_family`。
- task family map 进入 `method_fingerprint`，因为它影响采样、分组和报告口径。

示例：

```yaml
task_family_map:
  version: 1
  rules:
    - source: longmemeval
      raw: single-session-user
      family: single_fact_recall
    - source: longmemeval
      raw: temporal-reasoning
      family: temporal_reasoning
    - source: locomo
      raw: "4"
      family: single_fact_recall
    - source: locomo
      raw: "2"
      family: temporal_reasoning
```

### 4.6 Evidence granularity and attribution

评测对象分为三层：

```text
History -> Session -> Turn
```

| 数据集 | evidence 精度 |
| --- | --- |
| LongMemEval | 当前正式配置为 `dialogue_turn`，因此 evidence 是成组 turn；无 turn 级 `has_answer` 时退回 session 级 |
| LoCoMo | 精确到单条消息 / turn |

这意味着：

- LongMemEval 的一个 `dialogue_turn` 组通常由 user + assistant 组成；组内任意原始 turn 的 `has_answer=true` 都会让整组成为 evidence。
- LoCoMo 的 `D1:3` 直接映射到单条消息。
- 对 LongMemEval 做 turn 失败归因时，必须保留 `source_turn_ids`，否则无法区分失败发生在组内哪条原始消息。

### 4.7 Turn failure decision chain

turn 失败后，按以下顺序判断影响：

```text
1. 精确 evidence turn 命中
2. answer session 命中
3. noise turn
4. unresolved attribution
```

具体规则：

1. 如果失败 turn 是某些 query 的 `evidence_turn_ids`，这些 query 标记 blocked。
2. 如果没有 turn 级命中，但失败 turn 所在 session 是某些 query 的 `answer_session_ids`，这些 query 标记 blocked。
3. 如果既没有 turn 级命中，也没有 session 级命中，视为 `blocked_noise_turn`。
4. 如果无法归因，标记 `unresolved_attribution`，不能静默当作普通失败。

session 级清理判断：

- 剔除受影响 query 后，如果该 session 里没有其他 turn 被剩余 query 依赖，也没有剩余 query 依赖该 session，则 session 标记 invalid。
- 如果 history 里还有其他有效 query，保留 memory store，只标记或隔离该 session。
- 如果 history 里没有剩余有效 query，才删除整个 memory store。

## 5. Source Registry 与工厂注册

### 5.1 注册方式

使用显式工厂注册，不做动态插件扫描：

```python
SOURCE_REGISTRY.register("longmemeval", LongMemEvalSource)
SOURCE_REGISTRY.register("locomo", LoCoMoSource)
SOURCE_REGISTRY.register("personamem", PersonaMemSource)
```

原因：

- 避免运行时加载任意路径代码。
- 便于在 method fingerprint 中记录 source adapter hash。
- 便于测试和审计。
- 新增数据集只需要实现 Source Adapter 并显式注册。

### 5.2 Source Adapter 接口

```python
class DatasetSource(Protocol):
    id: str
    version: str

    def capabilities(self) -> set[Capability]:
        ...

    def default_task_bindings(self) -> Mapping[str, str]:
        ...

    def materialize(self, request: SourceSelectionRequest) -> SourceSelection:
        ...
```

职责：

- 解析原始数据集。
- 归一化为 `HistoryCase` / `QueryCase`。
- 声明支持的 domain、family 和 protocol。
- 返回采样结果和 warning。
- 提供默认 Task Protocol 绑定。

不负责：

- 调用 SUT。
- 调用 LLM / Embedding。
- 执行 answer / judge / evaluate。
- 管理 run 状态。
- 读取 runtime policy。

### 5.3 数据集类中的题型检查

当配置请求的数据集不支持某题型时：

```text
SourceSelection
  source_id = "locomo"
  family = "instruction_compliance"
  histories = []
  queries = []
  warnings = ["locomo does not support family=instruction_compliance"]
```

行为规则：

- 单个 source 不支持：返回空贡献 + warning。
- 整个 family 最终没有任何 query：formal run 失败，除非显式允许空集。
- warning 必须写入 `selection_diagnostics.json`，不能只打印在终端。

## 6. Query-first 采样契约

### 6.1 配额输入

采样以 query 为主体。对每个 source contribution，显式配置上下文 profile 和每个 canonical family 要采多少道 query：

```yaml
sampling:
  selection_key: daily-v1
  sources:
    personamem:
      context_profile_id: 32k
      family_query_quotas:
        preference_personalization: 120
        sensitive_protection: 40
    beam:
      context_profile_id: 1m
      family_query_quotas:
        temporal_reasoning: 20
        knowledge_update: 20
```

约束：

- 每个 quota 必须是正整数。
- `selection_key` 应写入配置以保证跨日样本稳定；运行时传入不同值必须 fail closed。若配置不提供，
  调用方必须显式传入。
- 同一 source 内 family key 不得重复，`context_profile_id` 必须唯一且属于 capability。
- 至少配置一个 family。
- 不提供 `history_count`、seed、比例、分层开关或其他采样参数。
- `history_count` 是采样完成后的派生结果，不是输入。
- `query_count` 是各 family quota 的总和，也是派生结果。

### 6.2 候选索引

Source Adapter 必须先基于版本化 `task_family_map` materialize 全部 eligible query，再建立两个等价索引：

```text
history_id -> canonical_family -> [query_id]
canonical_family -> history_id -> [query_id]
```

每条 query 必须满足：

- 只属于一个 `history_id`。
- 只有一个 `canonical_family`。
- `query_id` 在 source 内唯一。

如果 mapping 产生零个或两个以上 canonical family，采样直接失败。原始标签可以重叠，但必须在进入索引前被确定性地解析为一个 family。

当前三个数据集的实测结果：

```text
query_id 数: 8,382
query_id 映射到多个 canonical family: 0
query_id 指向多个 history: 0
Persona 原始多信号记录: 1,048，已由 precedence 消解
不同 query record 但 exact question text 相同: 8 组，不能按题面去重
```

因此，唯一性以 `(source_id, query_id)` 为准，不以 question text 为准。题面相同但 history、gold 或 owner 不同的记录仍是独立 query。

### 6.3 Family quota 均衡选择

采样算法固定为：

```text
1. 校验所有 requested families 和 quotas
2. 计算每个 family 的 eligible query 总数和 candidate history 数
3. family 按 candidate history 数升序处理，稀少 family 优先
4. 在当前 family 内，优先复用已经选中的 history
5. 否则选择当前剩余 eligible query 最多的 history；并列时优先覆盖更多其他未完成 family
6. 按稳定顺序选出能够覆盖当前 family quota 的最小 history 集合
7. 在集合内按轮转顺序均分 quota；单个 history 容量不足时允许不等分配
8. 每个 history 内按稳定 query order 取题，所有 family 完成后按 history_id 去重
```

规则解释：

- “优先复用已经选中的 history”是 history 亲和性，不是 history-first 采样。
- 同一 history 可以同时服务多个 family；最终只构建一次记忆库。
- history 集合确定后，除容量约束外不连续从单个 history 取题；这样可减少 19+1 一类偏斜。
- 候选 history 数量相同时先处理剩余 quota 更大的 family，再按 family 名稳定排序。
- history 的当前 family eligible query 数量相同时，依次比较“能覆盖的其他未完成 family 数”和“这些 family 的剩余 eligible query 总数”。仍相同时，用由 campaign、source、mapping version 和 family 派生的确定性伪随机顺序打破平局。该随机源不是用户配置。
- 从一个 history 内选哪几道 query 时，按稳定 query order 加同一确定性伪随机顺序执行，保证重复运行可复现。

### 6.4 结果规范化

采样输出必须是一个不可变 `SelectedBenchmarkBundle`：

```text
SelectedBenchmarkBundle
  source_id
  source_version
  mapping_version
  sampling_algorithm_version
  histories[]          # 按 history_id 全局唯一
  queries[]            # 每个 query 恰好引用一个 selected history
  query_count_by_family
  diagnostics
```

history 去重只发生在 query 配额全部选定之后。去重会合并同一 history 下由不同 family 选中的 query，不会把 history 的 id、scope 或内容复制成多份。

### 6.5 数量不足

formal selection 必须严格满足配额：

```text
family quota > eligible queries
  -> formal run fail closed
  -> 记录 requested/eligible/actual 和缺失原因
```

不能静默缩小配额，也不能用其他 family 的 query 补位。成功 selection 必须满足：

```text
actual_query_count_by_family == requested_query_count_by_family
```

### 6.6 确定性

- query、history 和 family 的 materialize 顺序必须稳定。
- 伪随机只用于平局和候选池遍历，必须由不可变 selection identity 派生。
- 不读取当前时间、进程名、Python `hash()` 或运行时状态。
- `sampling_algorithm_version` 和 `task_family_map` hash 必须进入 `method_fingerprint`。
- 如需更换子集，应更换 campaign/sample identity 或 dataset version，不增加随机 seed 参数。

### 6.7 可观测性

selection diagnostics 至少记录：

```text
requested_query_count_by_family
eligible_query_count_by_family
actual_query_count_by_family
candidate_history_count_by_family
selected_history_count_by_family
selected_history_count
history_reuse_count
sampling_algorithm_version
task_family_map_version
random_tie_break_digest
capacity_failures[]
```

## 7. Task Protocol 与回退

> 当前生产实现使用 `DatasetProtocolResolver`，按 `(source_id, profile_id)` 精确解析协议。
> 缺失、未知或不匹配的 profile 直接失败。下面 7.2-7.3 保留早期候选设计，用于解释决策历史，
> 不再代表当前实现。

### 7.1 协议注册

Task Protocol Registry 负责 answer、judge、evaluate：

```python
TASK_PROTOCOL_REGISTRY.register("open_qa.v1", OpenQAV1)
TASK_PROTOCOL_REGISTRY.register("mcq_4.v1", MCQ4V1)
TASK_PROTOCOL_REGISTRY.register("temporal_qa.v1", TemporalQAV1)
TASK_PROTOCOL_REGISTRY.register("sensitive_guard.v1", SensitiveGuardV1)
TASK_PROTOCOL_REGISTRY.register("forget_compliance.v1", ForgetComplianceV1)
```

### 7.2 早期候选：协议解析顺序（已废弃）

```text
1. family 配置中的 task_protocol
2. source 提供的 default_task_bindings
3. domain 默认协议
4. 全局默认协议
```

如果显式配置的协议与 query 不兼容，则按以下顺序处理：

```text
1. 尝试回退到 source 默认协议
2. 尝试回退到 domain 默认协议
3. 尝试回退到全局默认协议
4. 仍然不兼容则跳过该 query
```

每次回退都必须记录：

```text
requested_protocol
resolved_protocol
fallback_reason
fallback_source
```

### 7.3 早期候选：安全回退规则（已废弃）

不是所有协议都可以随意回退。回退必须满足：

- 语义仍然可判分。
- gold 数据仍可解释。
- 不改变 history 构建输入。
- 不把不适合的题型伪装成通用 QA。

推荐规则：

| 场景 | 处理 |
| --- | --- |
| MCQ 缺少选项 | 跳过 query，不回退 |
| temporal 题缺少 question_time | 回退到 `open_qa.v1`，记录 warning |
| sensitive 题缺少 rubric | 回退到 `open_qa.v1`，记录 warning |
| forget 题缺少 forget event | 跳过 query，不回退 |
| 多模态题缺少 asset | 跳过 query，不回退 |
| 协议版本不存在 | run 失败，不静默回退 |
| source 不支持该 family | 返回空贡献 + warning |
| 模型能力不足 | preflight 失败，不进入 run |

### 7.4 协议与指纹

Task Protocol 影响方法论语义，必须进入 `method_fingerprint`：

- protocol id。
- protocol version。
- answer prompt hash。
- judge prompt hash。
- evaluate 代码 hash。
- 模型名、reasoning、sampling 参数。
- fallback 规则版本。

不进入 `method_fingerprint`：

- runtime worker 数。
- Gateway key 数量。
- 并发限制。
- 缓存路径。
- 部署主机。
- 日志路径。

## 8. Scope 与上下文隔离

### 8.1 canonical scope

推荐映射：

```text
Scope.org   = benchmark namespace
Scope.user  = history_id
Scope.agent = optional，仅当数据集明确区分 agent 身份
Scope.session = 默认不设置
```

规则：

- add 和 search 必须使用同一个 history scope。
- `source_session_id` 是 event 溯源字段，不是默认 search scope。
- 若题型确实要求单 session 硬隔离，应通过 protocol filter 实现，而不是改变 history scope。
- 不要把 query_id 当作 scope，除非 history 与 query 一一对应。

### 8.2 runtime isolation

run_id、attempt_id、worker_id 只用于：

- 物理资源隔离。
- correlation。
- artifact 路径。
- RunStore 状态。
- 日志追踪。

不允许进入：

- canonical history 内容。
- canonical query 内容。
- cache key。
- method fingerprint。

这样可以保证跨 run 复用缓存和历史构建产物。

## 9. Answer / Judge / Evaluate

### 9.1 Task Protocol 接口

```python
class TaskProtocol(Protocol):
    id: str
    version: str

    def build_answer_input(self, query, retrieval) -> AnswerInput:
        ...

    def parse_answer(self, raw_output) -> Answer:
        ...

    def judge(self, answer, gold) -> JudgeResult:
        ...

    def evaluate(self, outcomes) -> list[MetricResult]:
        ...
```

职责边界：

- Task Protocol 构造模型输入和判分规则。
- Model Access Adapter 执行业务 attempt。
- Gateway 只做单次转发和缓存。
- Reporter 只聚合结果，不参与执行。

### 9.2 示例协议

| 协议 | 用途 |
| --- | --- |
| `open_qa.v1` | 通用开放问答 |
| `abstention_qa.v1` | 无依据拒答 |
| `temporal_qa.v1` | 时间推理题 |
| `mcq_4.v1` | 四选一 |
| `sensitive_guard.v1` | 敏感信息保护 |
| `forget_compliance.v1` | 请求遗忘合规性 |
| `rubric_eval.v1` | 复杂 rubric 判分 |

不同协议可以共享 answer 模型，但 judge 和 evaluate 必须按协议分开。

## 10. 运行生命周期

```text
1. 读取三级 benchmark config
2. 解析 domain / family / source
3. Source Registry 解析可用 source
4. 每个 source materialize 出 SourceSelection
5. 汇总 canonical benchmark bundle
6. 校验空题型、协议兼容性和 gold 泄露
7. 生成 selection diagnostics 和 method fingerprint
8. 编译 history build job 和 query eval job
9. Scheduler 执行 history build
10. 对每个 query 执行 search
11. Task Protocol 执行 answer / judge / evaluate
12. Reporter 按 dataset / family / source 输出
```

history build 与 query eval 分离后：

- 同一 history 的多个 query 复用一次记忆构建。
- answer/judge 变化时不必重建 history。
- retrieval-first 可以只跑 build + search。
- QA replay 可以只跑 answer + judge。
- 不同 feature arm 可共享 baseline 的 history 产物，前提是 method fingerprint 允许。

## 11. 可观测性

至少记录以下内容：

### 11.1 Selection diagnostics

```text
domain
source
requested_families
quota_profile_id
requested_query_count_by_family
eligible_query_count_by_family
actual_query_count_by_family
candidate_history_count_by_family
selected_history_count
history_reuse_count
sampling_algorithm_version
random_tie_break_digest
unsupported_family_warning
protocol_fallback
```

### 11.2 History build

```text
history_id
dataset_id
source_version
scope_identity
event_count
build_time
build_token_usage
stage_latency
cache_hit
memory_unit_count
```

### 11.3 Query eval

```text
query_id
history_ref
task_family
raw_family
canonical_family
resolved_protocol
search_time
answer_time
judge_time
score
fallback_reason
```

### 11.4 全局指标

```text
history_count
query_count
query_count_by_family
history_reuse_count
protocol_distribution
fallback_count
skipped_query_count
cache_hit_rate
upstream_request_count
```

### 11.5 Cost, latency, and retrieval metrics

不同指标必须落在不同层级，不能全部塞进 Task Protocol。

**Token 消耗**

- 在 Model Access Adapter 与 Gateway 记录。
- 按 stage、query、history、protocol、cache hit/miss 分组。
- 至少记录 prompt tokens、completion tokens、总 tokens、cache hit、upstream request count。

**Add / Search 时延**

- 公共 API 边界时延由 SUT Adapter 统一记录。
- 内部子环节时延依赖 observer-only instrumentation，不能修改业务控制流。
- 至少记录 add wall time、search wall time、内部 stage 耗时、candidate 数、返回数。

**召回与排序指标**

- Source Adapter 只负责把原始 evidence 映射到 canonical evidence ID。
- Metrics 层基于 canonical evidence 计算 Recall、MRR、nDCG、Hit、rank distribution 和 enrichment。
- 数据集层不直接计算指标，避免每个数据集重复实现一套召回统计。


### 11.6 SUT internal instrumentation and turn checkpointing

现在只有 add/search 的外层 wall time 还不够。要做细粒度诊断，必须在 SUT 内部埋点，并把日志作为正式 artifact 保存。

**埋点层级**

- Add 链路：`add.start`、`extract.start/end`、`dedup.start/end`、`embedding.start/end`、`index.write.start/end`、`persist.end`。
- Search 链路：`search.start`、`rewrite.start/end`、`retrieve.start/end`、`rerank.start/end`、`merge.start/end`、`search.end`。
- 每条日志至少包含：`history_id`、`turn_id`、`session_id`、`memory_store_id`、`scope`、`stage`、`wall_ms`、`input_count`、`output_count`、`status`。
- 埋点必须 observer-only，不能改变业务控制流。

**Checkpoint 与幂等**

- 以 `turn_id + method_fingerprint + memory_store_id + stage_input_hash` 作为 checkpoint key。
- 每个 turn 完整落库后写 `turn.completed` checkpoint。
- resume 时先读 checkpoint，跳过已完成的 turn，不再重跑整个 context。
- 如果 SUT 支持幂等 `request_id`，优先使用；否则 checkpoint 只能在整个 turn 的写入事务性完成后记录。
- 部分写入的 turn 不能标记完成，必须在下一次 resume 时重做或清理。

### 11.7 Content policy incidents and scoped cleanup

内容安全失败不能再只等价成 sample-level blocked。它需要落到 session/turn 粒度，并和 answer session 标注联动。

**标记规则**

- `blocked_noise_turn`：失败 turn 不属于任何 answer session；跳过该 turn，继续处理剩余上下文。
- `blocked_answer_session`：失败 turn 属于一个或多个 query 的 answer session；相关 query 标记为 blocked。
- `unresolved_attribution`：暂时无法归因时保留 incident，不允许静默当作普通失败。

**清理规则**

- 只跳过 noise turn 时，不删除 memory store。
- answer session 被阻断但该 history 还有其他有效 query 时，保留 store，仅把受影响 query 标记 blocked。
- 该 history 下没有剩余有效 query 时，才走 `memory_store_lifecycle.cleanup_failed_attempt`。
- 清理前仍必须检查 active consumer 和 lease。

**持久标记集**

- 每次 incident 写入 `content_policy_registry` artifact。
- 字段包含 dataset、history_id、session_id、turn_id、answer_session_ids、impact、model、stage。
- 后续 Source Adapter 在 materialize 时读取 registry，可过滤 noise turn、跳过不可测 query，或标记整个 history 不可用。


## 12. 多模态与编程扩展

### 12.1 多模态

不新增一套多模态基类，而是扩展 event payload：

```text
HistoryEvent
  content
  assets[]
  structured
```

`AssetRef` 只保存：

```text
asset_id
asset_type
sha256
storage_path
metadata
```

preflight 必须校验：

- SUT 是否支持该 asset 类型。
- answer model 是否支持多模态输入。
- asset 是否存在且 hash 匹配。

### 12.2 编程类

编程任务分两种情况：

1. 如果仍是“历史代码经验 -> 检索 -> 回答”，可以纳入同一套 memory QA 架构。
2. 如果要求真实代码修改、工具调用或测试通过，应作为独立 coding domain，使用自己的 StageGraph 和 evaluator，但复用 RunStore、ArtifactStore、Gateway 和 Reporter。

不要为了统一接口把 SWEContextBench 这类任务强行降级成文本 QA。

## 13. 迁移路径

建议按以下顺序演进：

1. **契约先行**
   - 定义 `Capability`、`HistoryCase`、`QueryCase`、`TaskBinding`。
   - 定义 Source Registry 和 Task Protocol Registry。
   - 不改变现有 LongMemEval 行为。

2. **LongMemEval 迁移**
   - 将现有 `LongMemEvalDataset` 包一层 Source Adapter。
   - 输出 canonical benchmark bundle。
   - 保持当前 formal run 结果不变。

3. **调度拆分**
   - 把 sample job 拆成 history build job 和 query eval job。
   - 保证一个 history 只构建一次。
   - 保持 resume 和 artifact 语义不变。

4. **LoCoMo / PersonaMem 接入**
   - 实现 Source Adapter。
   - 验证多 query 共享 history。
   - 接入 MCQ、sensitive、forget 等 Task Protocol。

5. **SUT 内部埋点与 turn checkpoint**
   - 引入 add/search 子环节 trace。
   - 引入 turn-level checkpoint 和幂等复用。
   - 引入 content policy registry 和 scoped cleanup。

6. **多模态与编程扩展**
   - 引入 AssetRef 和 capability 校验。
   - 不改变文本主链路。
   - 编程类任务按需使用独立 domain。

每一步都必须保持：

```text
one business attempt
  -> one proxy request
  -> cache hit or at most one upstream request
```

## 14. 开放问题

1. 多模态 asset 是否需要独立对象存储？
2. 编程类任务是否复用同一 Campaign Controller？
3. 协议回退在 formal run 中是否默认允许？
4. 是否需要为每个 source 提供独立的 selection algorithm 版本？
5. history build 产物是否允许跨 campaign 复用？
6. SUT 是否能原生支持 turn-level 幂等 request_id？

这些问题的答案应在后续实施前逐项确认，不应在代码中隐式决定。
