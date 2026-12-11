# Mem Eval 评测系统三阶段演进与架构介绍

**状态：** current
**日期：** 2026-11-24
**定位：** 面向研发、评测、运维和汇报读者的系统演进介绍。本文不替代
[最终目标架构](longmemeval-final-architecture.md)，而是解释系统如何从 LongMemEval 专用链路演进为
多数据集、多题型的评测平台。

## 1. 总体演进

评测系统经历三个阶段。三个阶段不是三次推倒重来，而是逐层演进：

```text
阶段一：LongMemEval 专用评测系统
  目标：先跑通 LongMemEval
  结果：能评测，但链路耦合、恢复弱、效率低

阶段二：围绕 LongMemEval 的工程优化
  目标：让单数据集链路稳定、高效、可追踪
  结果：运行控制面、Gateway、cache、SUT lifecycle 和观测能力成型

阶段三：多数据集横向扩展架构
  目标：新增数据集通过 adapter 接入，不改主链路
  结果：canonical contract、query-first selection、task protocol 和 reporter 成型
```

一句话总结：

工程编号上，阶段二主要对应 Phase 0-23 的通用运行链路成果；阶段三对应 Phase 25-31。Phase 24 是竞赛服务
独立轨道，不属于本文的主演进线。

- 阶段一解决“能不能评测”。
- 阶段二解决“跑得稳、跑得快、结果能不能解释”。
- 阶段三解决“能不能横向扩展到更多数据集，并支持系统化对比”。

## 2. 阶段一：LongMemEval 专用评测系统

### 2.1 架构

```mermaid
flowchart TD
    A[LongMemEval Dataset] --> B[LongMemEvalDataset Adapter]
    B --> C[Sample Pipeline]
    C --> D[SUT Memory Build]
    D --> E[SUT Search]
    E --> F[Answer Model]
    F --> G[Judge Model]
    G --> H[Metrics / Report]
```

### 2.2 架构特点

- LongMemEval 是唯一主入口。
- 一个 sample 通常对应一份上下文和一个 query。
- 数据解析、采样、执行、SUT 调用、answer、judge、评分和报告在同一条链路中完成。
- Dataset Adapter 和业务 runner 强绑定。
- Answer/Judge 逻辑与 LongMemEval 的数据结构耦合。
- 新增数据集需要复制或大改原有链路。

### 2.3 实际运行例子

以“运行 100 个 LongMemEval sample”为例：

```text
输入：
  LongMemEval 数据文件

执行：
  1. 取出 100 个 sample
  2. 每个 sample 读取自己的上下文
  3. 每个 sample 独立构建记忆库
  4. 执行检索
  5. answer 模型生成答案
  6. judge 模型评分
  7. 输出整体准确率和题型指标
```

这个阶段的执行单位是 sample。上下文构建和 query 评测没有拆开；如果多个 query 指向相似
history，也无法自动复用构建结果。

### 2.4 解决的问题

- 快速验证 JiuwenMemory 在 LongMemEval 上的效果。
- 链路直观，便于早期探索。
- 可以得到初步 QA 准确率和题型指标。

### 2.5 遗留问题

- 代码耦合高，小改动容易影响整条链路。
- 模型调用、重试、token、缓存和调度缺少清晰分层。
- 断点恢复能力弱。
- 记忆库构建和 query 评测没有分离，重复上下文成本高。
- 观测数据分散，难以定位性能瓶颈。
- 系统只面向 LongMemEval，新增数据集成本高。

### 2.6 进入阶段二的动机

当基础链路跑通后，主要问题从“能不能评测”变成：

- 长时间夜跑是否稳定。
- 模型额度能否被有效利用。
- 失败后能否恢复。
- 缓存能否复用。
- 结果能否被追踪和解释。

因此需要先把单数据集链路工程化，为后续横向扩展打基础。

## 3. 阶段二：针对 LongMemEval 的工程优化

### 3.1 架构

```mermaid
flowchart TD
    A[LongMemEval Dataset] --> B[LongMemEval Adapter]
    B --> C[Scheduler / Sample Attempt]
    C --> D[RunStore + Artifact Store]
    D --> E[Stage Executor / Checkpoint]
    E --> F[Model Access]
    F --> G[LLM / Embedding Gateway]
    E --> H[SUT Adapter]
    H --> I[Memory Store Lifecycle]
    E --> J[Answer / Judge / Metrics]
    J --> K[Reporter]
```

### 3.2 架构特点

阶段二仍然以 LongMemEval 为主，但把运行控制面和基础设施拆开：

| 模块 | 职责 |
| --- | --- |
| Scheduler / Sample Attempt | 管理 sample 级调度、worker、lease 和 attempt 状态 |
| RunStore | 保存 run、task、stage、event 和 lease projection |
| Artifact Store | 保存不可变 artifact 和 hash |
| Stage Executor | 执行 Stage 并发布 checkpoint |
| Model Access | 管理业务 attempt、timeout、retry、backoff 和错误语义 |
| LLM / Embedding Gateway | 管理 key pool、限流、额度轮换、并发和 response cache |
| SUT Adapter | 统一封装 JiuwenMemory API |
| Memory Store Lifecycle | 管理成功保留、失败清理、复用和删除审计 |
| Reporter | 输出单数据集运行结果和诊断 |

### 3.3 实际运行例子

仍然运行 100 个 LongMemEval sample，但执行方式不同：

```text
输入：
  同一个 LongMemEval 数据文件

执行：
  1. Scheduler 管理 100 个 sample attempt
  2. 每个 attempt 有 RunStore 状态和 artifact
  3. 模型调用经过 Gateway
  4. extraction / dedup / answer / judge 可命中 response cache
  5. 429、quota、auth、parse failure 有明确错误分类
  6. 失败后按 checkpoint 恢复
  7. SUT memory store 有生命周期管理
  8. 报告包含 cache、请求、失败和性能指标
```

和阶段一相比，输入没有变，仍然是 100 个 LongMemEval sample；变化在于运行方式：

- 批处理链路变成可恢复的 attempt/stage 执行。
- 模型调用有统一代理和 key 调度。
- 缓存减少重复请求。
- 失败可归因。
- 记忆库资源有保留、清理和审计策略。

### 3.4 解决的问题

**运行稳定性**

- RunStore、ArtifactStore 和 Stage checkpoint 提供状态、产物和恢复能力。
- attempt 和 stage 有明确终态，不再依赖日志猜测结果。

**模型调用效率**

- key pool 支持限流、额度轮换和并发调度。
- response cache 覆盖 extraction、dedup、answer、judge 等阶段。
- 业务重试和 Gateway 转发职责分离。

**可观测性**

- business audit 记录业务 attempt、timeout、retry、cache status 和 parse result。
- gateway audit 记录 upstream request、429、quota、auth 和 timing。
- cache hit/miss 和节省调用可统计。

**SUT 管控**

- SUT Adapter 统一 Memory API 边界。
- observer 采集 extract、dedup、index、retrieve 等内部观测。
- memory store lifecycle 管理成功保留、失败清理、只读复用和删除审计。

**控制变量**

- 模型、prompt、reasoning effort、数据集和方法代码进入 method fingerprint。
- key、并发、timeout、日志路径等运维参数不进入 method fingerprint。

### 3.5 遗留问题

- 系统仍以 sample 为中心。
- 主链路仍面向 LongMemEval。
- 题型分布主要由 LongMemEval 决定，不能按实验目标主动配置。
- 不同数据集的原始题型无法统一表达。
- Answer/Judge/Evaluate 仍与 runner 有一定耦合。
- 多数据集结果难以统一管理和分组比较。
- 新增数据集仍需要侵入式修改，而不是通过标准化 adapter 接入。

### 3.6 进入阶段三的动机

当单数据集链路稳定后，需求变成：

- 同时评测 LongMemEval、LoCoMo、PersonaMem、BEAM。
- 按题型控制采样。
- 不同数据集的题型能统一映射和比较。
- answer、judge、evaluate 可以按协议复用。
- 多个 feature arm 可以共享基础设施并隔离报告。

因此需要把数据、题型、协议和调度抽象成标准契约。

## 4. 阶段三：多数据集横向扩展架构

### 4.1 架构

```mermaid
flowchart TD
    A[YAML Benchmark Config] --> B[Task Family Map]
    A --> C[Source Registry]
    C --> D1[LongMemEval Adapter]
    C --> D2[LoCoMo Adapter]
    C --> D3[PersonaMem Adapter]
    C --> D4[BEAM Adapter]
    C --> D5[Future Dataset Adapter]
    D1 --> E[Canonical Benchmark Bundle]
    D2 --> E
    D3 --> E
    D4 --> E
    D5 --> E
    B --> E
    E --> F[Query-first Selection]
    F --> G[Selected Benchmark Bundle]
    G --> H[History Build / Query Eval Scheduler]
    H --> I[SUT Adapter + Observer]
    H --> J[Task Protocol Registry]
    J --> K[Answer / Judge / Evaluate]
    K --> L[Metrics / Reporter]
    L --> M[Campaign Controller]
```

### 4.2 核心模块

| 模块 | 职责 |
| --- | --- |
| Task Family Map | 把各数据集原始题型映射为 canonical family |
| Source Registry | 显式注册数据集来源，禁止动态插件扫描 |
| Dataset Source Adapter | 把原生数据集转换为统一 History/Query 契约 |
| Canonical Benchmark Bundle | 保存完整 materialize 后的 histories 和 queries |
| Query-first Selection | 按 family query quota 采样，在最小 history 集合内均分并优先复用 history |
| Selected Benchmark Bundle | 保存选中的 histories、queries 和 selection diagnostics |
| History Build Scheduler | 同一 history 只构建一次 memory store |
| Query Eval Scheduler | 每个 query 独立执行 answer/judge/evaluate |
| Task Protocol Registry | 按 family/source/domain/global 解析 answer、judge、evaluate 协议 |
| SUT Adapter + Observer | 统一 SUT 边界并采集内部观测 |
| Metrics / Reporter | 按 source、family、protocol、topK、feature arm 分组输出 |
| Campaign Controller | 管理多 run admission 和 worker budget |

### 4.3 实际运行例子

评测目标不再从“选择 LongMemEval”开始，而是从“构造覆盖多能力、多数据集的 benchmark”开始：

```text
评测目标：
  覆盖多个 canonical family，并从多个数据集取数

配置：
  LongMemEval 提供：
    single fact recall
    temporal reasoning
    abstention

  LoCoMo 提供：
    multi fact synthesis
    temporal reasoning
    inferential reasoning

  PersonaMem 提供：
    preference personalization
    sensitive protection
    forget compliance
    ownership attribution

  BEAM 提供：
    contradiction resolution
    instruction compliance
    summarization

执行：
  1. YAML 声明每个 source 的 family_query_quotas
  2. Source Adapter 输出候选 histories / queries
  3. Task Family Map 统一题型
  4. Query-first Selection 按 quota 采样 query
  5. 选择最小 history 集合并在集合内均分题型配额
  6. History Build 只执行一次
  7. Query Eval 独立执行 answer / judge / evaluate
  8. Reporter 按 source、family、protocol、topK、arm 输出
```

这个例子体现阶段三的核心变化：

- 不是“先选一个数据集，再接受它的 sample 分布”。
- 而是“先定义评测目标，再从多个数据集抽取符合条件的 query”。
- 同一 history 上的多个 query 不重复构建记忆库。
- 不同数据集可以在统一题型口径下比较。

### 4.4 解决的问题

- **数据集横向扩展：** 新数据集通过 Dataset Adapter 接入，主链路不增加数据集特殊分支。
- **题型统一：** 多数据集原始题型映射到 canonical family。
- **采样可配置：** YAML 控制 source、context profile 和 family quota。
- **调度粒度优化：** history build 和 query eval 分开，history 可复用，query 可独立恢复。
- **协议解耦：** answer、judge、evaluate 由 Task Protocol Registry 管理。
- **报告隔离：** 不同 source、family、protocol、topK、arm 不混成一个总分。
- **Campaign 能力：** 支持多 run、多 feature arm 共享 Gateway/cache，但隔离状态和报告。

### 4.5 当前边界

Phase 25-31 的核心组件、四个 Source Adapter、canonical coordinator、Phase 34 replay 和
Phase 35 四数据集 Answer/Judge parity 已经实现。Phase 35 完成了 390 query 的真实 replay，
但正式产品化仍有 Phase 33 工作：

- 把 canonical coordinator 切换到 `mem2-lme start` 日常入口，并删除旧 sample-only 入口。
- 在正式部署上完成四源 smoke、daily、shard、release 验收。
- 完成 baseline 与 feature arm campaign。

Phase 36 的 Schema/Temporal 全量测评仍为 `ready`。因此，当前状态应表述为“多数据集 canonical
核心链路和官方评分协议已实现并完成 replay 验证，正式 campaign 和日常入口切换待 Phase 33”，
不应表述为“多数据集正式 campaign 已全部验收”。

## 5. 三阶段对比

| 维度 | 阶段一：原始系统 | 阶段二：工程优化 | 阶段三：横向扩展 |
| --- | --- | --- | --- |
| 核心目标 | 跑通 LongMemEval | 稳定、高效、可追踪 | 多数据集、多题型扩展 |
| 数据集支持 | LongMemEval 专用 | LongMemEval 为主 | 多数据集 Source Adapter |
| 调度主体 | sample | sample attempt | history job + query job |
| 数据契约 | 数据集私有结构 | 部分规范化 | canonical History / Query |
| 采样逻辑 | 数据集自然分布 | sample 导向 | family query quota 驱动 |
| Answer/Judge | 与 runner 耦合 | 配置化增强 | Task Protocol Registry |
| 缓存与 Gateway | 耦合或早期代理 | 独立 Gateway 和 cache | 多 run 共享 Gateway/cache |
| 恢复能力 | 弱 | Stage/checkpoint 强 | history/query 粒度恢复 |
| 报告能力 | 单数据集结果 | 单数据集强化报告 | 多维度分组报告 |
| 扩展成本 | 高 | 仍高 | 通过 adapter 显著降低 |

## 6. 评测逻辑变化

### 6.1 阶段一逻辑

```text
选择 LongMemEval 数据
  -> 按数据集顺序或 sample id 取样本
  -> 每个 sample 独立执行完整链路
  -> 输出单数据集结果
```

### 6.2 阶段二逻辑

```text
仍然基于 LongMemEval sample
  -> 增加 method fingerprint
  -> 增加 cache
  -> 增加 checkpoint 和状态管理
  -> 增加观测和资源生命周期
```

### 6.3 阶段三逻辑

```text
定义评测目标和题型 quota
  -> 从多个 source 中找符合题型的 query
  -> 统一映射 canonical family
  -> 在最小 history 集合内均衡选择 query 并优先复用 history
  -> history 只构建一次
  -> query 独立 answer / judge / evaluate
  -> 按维度分组输出报告
```

核心变化是从“数据集主体”转向“题型主体”：

- 原来：先选数据集，再接受它的 sample 和题型分布。
- 现在：先定义要评测的能力，再从多个数据集采出符合条件的 query。

## 7. YAML 配置样例

当前采样配置的真实入口是 `sampling.sources`。正式配置把固定 `selection_key` 写在 YAML 中；
CLI 若额外传入不同的 key，`parse_sampling_config` 会失败，避免同一次实验的采样结果漂移。

```yaml
sampling:
  selection_key: example-v1
  sources:
    longmemeval:
      context_profile_id: longmemeval_s
      options:
        evaluation_profile: longmemeval-cleaned-2025-09
        qa_prompt_profile: daily-native-v1
      family_query_quotas:
        single_fact_recall: 20
        multi_fact_synthesis: 10
        temporal_reasoning: 10
        knowledge_update: 10
        preference_personalization: 10
        abstention: 10

    locomo_refined:
      context_profile_id: full
      options:
        evaluation_profile: locomo-refined-v1.0.0
        qa_prompt_profile: daily-native-v1
      family_query_quotas:
        single_fact_recall: 20
        multi_fact_synthesis: 10
        temporal_reasoning: 10
        inferential_reasoning: 5

    personamem:
      context_profile_id: 32k
      family_query_quotas:
        preference_personalization: 120
        forget_compliance: 40
        sensitive_protection: 40
        ownership_attribution: 40
      options:
        evaluation_profile: personamem-v2-official-mcq
        qa_prompt_profile: daily-native-v1
        profile_policy: official_system_profile

    beam:
      context_profile_id: 1m
      options:
        evaluation_profile: beam-b2da22e-official-rubric
        qa_prompt_profile: daily-native-v1
      family_query_quotas:
        single_fact_recall: 10
        multi_fact_synthesis: 10
        temporal_reasoning: 20
        knowledge_update: 10
        preference_personalization: 10
        abstention: 10
        contradiction_resolution: 10
        instruction_compliance: 10
        summarization: 10
```

字段解释：

- `sources`：参与本次评测的数据集。
- `context_profile_id`：上下文档位，必须显式声明，不允许静默回退。
- `family_query_quotas`：按 canonical family 控制采样数量。
- `options.profile_policy`：数据集特有选项，例如 PersonaMem 是否使用 system profile。
- `options.evaluation_profile`：选择数据集原生评分语义；缺失或未知值直接失败。
- `options.qa_prompt_profile`：选择 `daily-native-v1` 或 `aml-competition-v1`。协议由
  `(source_id, evaluation_profile, qa_prompt_profile)` 三元键精确解析，不允许隐式 fallback。

关键规则：

- quota 超出 source 容量时 fail closed。
- 每个 query 只属于一个 canonical family 和一个 history。
- 同一 history 的多个 query 只构建一次记忆库。
- 不同 source 的结果不直接合并成一个总准确率。

## 8. 规范化数据集长什么样

横向扩展的关键不是把不同原始文件“改几个字段”，而是把它们转换成同一套 canonical contract。
当前核心契约在 `template/evaluation/contracts/benchmark.py` 中定义。

### 8.1 核心对象

#### ContextProfile

描述上下文档位，而不是隐式使用某个文件：

```json
{
  "profile_id": "longmemeval_s",
  "source_variant": "s",
  "token_budget": null,
  "description": "LongMemEval official S split"
}
```

#### HistoryEvent

一条历史上下文中的事件。不同数据集的消息、turn 或 session 都会被转换成这个结构：

```json
{
  "event_id": "user-42:s1:t1",
  "turn_id": "user-42:s1:t1",
  "session_id": "s1",
  "role": "user",
  "content": "I moved to Shanghai in 2022.",
  "timestamp": "2022-05-01T10:00:00",
  "assets": [],
  "metadata": {
    "speaker": "Alice"
  }
}
```

#### HistoryCase

一份可构建记忆库的完整 history。多个 query 可以指向同一个 `history_id`：

```json
{
  "history_id": "user-42",
  "dataset_id": "longmemeval",
  "source_version": "longmemeval-s-v1",
  "context_profile_id": "longmemeval_s",
  "scope_org": "eval-campaign-v1",
  "scope_user": "user-42",
  "events": [],
  "metadata": {
    "question_type": "single-session-user"
  }
}
```

`scope_org` 和 `scope_user` 用于 SUT 记忆隔离。同一 run 内不同 history 不应共享记忆库。

#### QueryCase

一条独立评测 query。它通过 `history_id` 引用 history，通过 `evidence_event_ids`
引用证据事件：

```json
{
  "query_id": "longmemeval:s:q001",
  "history_id": "user-42",
  "question": "Where does Alice live?",
  "canonical_family": "single_fact_recall",
  "raw_family": "single-session-user",
  "response_contract": "open_ended",
  "question_time": "2026-01-01T00:00:00",
  "evaluation": {
    "profile_id": "longmemeval-cleaned-2025-09",
    "reference_answers": ["Shanghai"],
    "rubric_items": [],
    "answer_options": [],
    "metadata": {
      "question_type": "single-session-user",
      "abstention": false
    }
  },
  "evidence_event_ids": [
    "user-42:s1:t1"
  ],
  "answer_session_ids": [
    "s1"
  ],
  "tags": {
    "question_type": "single-session-user",
    "abstention": false
  },
  "metadata": {
    "mapping_rule_id": "longmemeval-single-user"
  }
}
```

### 8.2 Canonical Benchmark Bundle 示例

下面是一个讲解用示例。字段名与当前代码契约一致，具体 ID 值由各 Source Adapter 根据原生
数据生成：

```json
{
  "source_id": "longmemeval",
  "source_version": "longmemeval-s-v1",
  "mapping_version": "memory-task-map-v1",
  "context_profile": {
    "profile_id": "longmemeval_s",
    "source_variant": "s",
    "token_budget": null,
    "description": "LongMemEval official S split"
  },
  "histories": [
    {
      "history_id": "user-42",
      "dataset_id": "longmemeval",
      "source_version": "longmemeval-s-v1",
      "context_profile_id": "longmemeval_s",
      "scope_org": "eval-campaign-v1",
      "scope_user": "user-42",
      "events": [
        {
          "event_id": "user-42:s1:t1",
          "turn_id": "user-42:s1:t1",
          "session_id": "s1",
          "role": "user",
          "content": "I moved to Shanghai in 2022.",
          "timestamp": "2022-05-01T10:00:00",
          "assets": [],
          "metadata": {
            "speaker": "Alice"
          }
        },
        {
          "event_id": "user-42:s2:t1",
          "turn_id": "user-42:s2:t1",
          "session_id": "s2",
          "role": "assistant",
          "content": "Got it. I will remember that you moved to Shanghai.",
          "timestamp": "2022-05-02T09:00:00",
          "assets": [],
          "metadata": {}
        }
      ],
      "metadata": {
        "question_type": "single-session-user"
      }
    }
  ],
  "queries": [
    {
      "query_id": "longmemeval:s:q001",
      "history_id": "user-42",
      "question": "Where does Alice live?",
      "canonical_family": "single_fact_recall",
      "raw_family": "single-session-user",
      "response_contract": "open_ended",
      "question_time": "2026-01-01T00:00:00",
      "evaluation": {
        "profile_id": "longmemeval-cleaned-2025-09",
        "reference_answers": ["Shanghai"],
        "rubric_items": [],
        "answer_options": [],
        "metadata": {
          "question_type": "single-session-user",
          "abstention": false
        }
      },
      "evidence_event_ids": [
        "user-42:s1:t1"
      ],
      "answer_session_ids": [
        "s1"
      ],
      "tags": {
        "question_type": "single-session-user",
        "abstention": false
      },
      "metadata": {
        "mapping_rule_id": "longmemeval-single-user"
      }
    }
  ]
}
```

### 8.3 不同数据集如何映射到同一契约

不同数据集的原始题型被映射到 canonical family 后，才能跨数据集比较：

| Source | 原始字段 | Canonical family |
| --- | --- | --- |
| LongMemEval | `single-session-user` | `single_fact_recall` |
| LongMemEval | `single-session-assistant` | `single_fact_recall` |
| LongMemEval | `multi-session` | `multi_fact_synthesis` |
| LongMemEval | `temporal-reasoning` | `temporal_reasoning` |
| LongMemEval | `knowledge-update` | `knowledge_update` |
| LongMemEval | abstention 标记 | `abstention` |
| LoCoMo | category `1` | `multi_fact_synthesis` |
| LoCoMo | category `2` | `temporal_reasoning` |
| LoCoMo | category `3` | `inferential_reasoning` |
| LoCoMo | category `4` | `single_fact_recall` |
| PersonaMem | `sensitive_info` | `sensitive_protection` |
| PersonaMem | `ask_to_forget` | `forget_compliance` |
| PersonaMem | owner 为 others | `ownership_attribution` |
| PersonaMem | 默认 preference | `preference_personalization` |
| BEAM | `abstention` | `abstention` |
| BEAM | `contradiction_resolution` | `contradiction_resolution` |
| BEAM | `event_ordering` | `temporal_reasoning` |
| BEAM | `information_extraction` | `single_fact_recall` |
| BEAM | `instruction_following` | `instruction_compliance` |
| BEAM | `knowledge_update` | `knowledge_update` |
| BEAM | `multi_session_reasoning` | `multi_fact_synthesis` |
| BEAM | `preference_following` | `preference_personalization` |
| BEAM | `summarization` | `summarization` |
| BEAM | `temporal_reasoning` | `temporal_reasoning` |

以 LoCoMo 为例，原生 `category=4` 的 question 会被转换成类似结构：

```json
{
  "source_id": "locomo_refined",
  "source_version": "8870911",
  "mapping_version": "memory-task-map-v1",
  "context_profile": {
    "profile_id": "full",
    "source_variant": "conversations.jsonl",
    "token_budget": null,
    "description": "Complete LoCoMo conversation history"
  },
  "histories": [
    {
      "history_id": "11",
      "dataset_id": "locomo_refined",
      "source_version": "8870911",
      "context_profile_id": "full",
      "scope_org": "locomo_refined",
      "scope_user": "11",
      "events": [
        {
          "event_id": "D1:3",
          "turn_id": "D1:3",
          "session_id": "D1",
          "role": "user",
          "content": "[Alice]: I will join the photography club.",
          "timestamp": "2023-03-01 10:00:00",
          "assets": [],
          "metadata": {
            "speaker": "Alice",
            "has_multimodal_context": false
          }
        }
      ],
      "metadata": {
        "session_count": 20
      }
    }
  ],
  "queries": [
    {
      "query_id": "11:4:q001",
      "history_id": "11",
      "question": "Which club did Alice decide to join?",
      "canonical_family": "single_fact_recall",
      "raw_family": "4",
      "response_contract": "open_ended",
      "evaluation": {
        "profile_id": "locomo-refined-v1.0.0",
        "reference_answers": ["photography club"],
        "rubric_items": [],
        "answer_options": [],
        "metadata": {
          "category": "4",
          "is_multi_modality": false
        }
      },
      "evidence_event_ids": [
        "D1:3"
      ],
      "tags": {
        "category": "4",
        "is_multi_modality": false
      },
      "metadata": {
        "mapping_rule_id": "locomo-category-4"
      }
    }
  ]
}
```

### 8.4 BenchmarkBundle 与 SelectedBenchmarkBundle

Source Adapter 先输出完整的 `BenchmarkBundle`：

```text
source_id
source_version
mapping_version
context_profile
histories
queries
```

Query-first Selection 再输出 `SelectedBenchmarkBundle`：

```text
source_id
source_version
mapping_version
context_profile
sampling_algorithm_version
histories        # selected and deduplicated
queries          # selected by family quota
diagnostics      # requested / eligible / actual / history reuse
```

`BenchmarkBundle` 是数据源 materialize 后的完整候选集合；`SelectedBenchmarkBundle`
是本次 campaign 实际执行的集合，并携带采样诊断。

### 8.5 数据边界

规范化后的数据有明确边界：

- History build 输入只使用 `HistoryCase` 和 `ContextProfile`。
- `evaluation.reference_answers`、rubric、MCQ 正确答案映射和 evidence 保留在 `QueryCase`，不进入记忆构建输入。
- `evidence_event_ids` 和 `answer_session_ids` 用于诊断、召回指标和内容安全治理。
- `Task Protocol` 根据解析出的协议构造 answer/judge 输入。
- Source Adapter 不调用 SUT、模型、Gateway、RunStore 或 Task Protocol。

## 9. 系统边界

当前架构的职责边界如下：

- **Source Adapter：** 只负责原生数据到 canonical bundle 的转换。
- **Task Family Map：** 只负责原始题型到 canonical family 的映射。
- **Query-first Selection：** 只负责按 quota 选择 query 和复用 history。
- **Scheduler：** 只负责 history/query job 依赖、lease 和执行，不理解数据集内部格式。
- **Task Protocol Registry：** 只负责 answer、judge、evaluate 协议解析。
- **Model Access：** 只负责业务 attempt 和模型调用语义。
- **Gateway：** 只负责认证、准入、key 调度、单次转发和 response cache，不读取 prompt、
  不判断业务阶段、不做业务重试。
- **SUT Adapter：** 只负责 JiuwenMemory 公共 API 边界和 observer。
- **Metrics / Reporter：** 只做确定性聚合和派生报告，不是状态源。
- **Campaign Controller：** 只负责多 run admission 和 worker budget，不管理 provider key 调度。

## 10. 总结

三个阶段的价值不同：

- 阶段一证明 JiuwenMemory 可以在 LongMemEval 上评测。
- 阶段二把运行、模型、缓存、SUT 和观测分层，让夜跑和长链路变得可控。
- 阶段三把数据、题型、协议和调度标准化，让系统具备多数据集横向扩展能力。

当前系统的核心能力：

- 多数据集可插拔。
- 题型可配置。
- history 可复用。
- query 可独立评测。
- answer / judge / evaluate 可协议化。
- 多 run campaign 可扩展。
- 结果可按 source、family、protocol、topK 和 feature arm 追踪。

当前仍待正式产品化完成：

- 把 canonical coordinator 接入 `mem2-lme` 日常入口。
- 完成四数据集正式部署 smoke。
- 完成 baseline 与 feature arm campaign。
- 完成 daily、shard、release 验收。
- 完成 Phase 36 Schema/Temporal 全量测评。

本地日评工作台支持进程内 SDK 和任务托管的原生 MCP 服务。两者采用同一组冻结样本、构建与评分协议。MCP 客户端使用 Streamable HTTP 跨进程调用，命名实例和实际存储分配在服务端装配，报告保留接入方式与工具调用证据。详见[任务托管 MCP 服务](../development/phase-62-task-mcp.md)。

两种接入方式及 canonical 的 Agent Memory 检索均按数据集提问时刻限制消息可见性。在召回前应用 `t_message <= 提问时刻`，包含同一毫秒的消息，版本读取采用当前回放状态。无提问时刻的题使用完整给定历史。LoCoMo Refined 的首场会话日期仅作提示词参考。详见[回放评测的消息可见时间](../development/phase-63-message-time-visibility.md)。
