# LongMemEval 特性效果测评执行计划

状态：draft（方案对齐和执行拆解阶段）
更新日期：2026-10-29

## 1. 文档用途

本文是 JiuwenMemory 新特性效果测评的执行总索引，用于管理事项顺序、依赖、完成状态和阶段产物。
新测评系统从设计到正式 campaign 的 Phase 25-33 顺序见
[new-evaluation-system-implementation-roadmap.md](new-evaluation-system-implementation-roadmap.md)。
具体事项开始执行时，再分别形成开发指南、配置说明或 runbook；本文不替代：

- `docs/architecture/longmemeval-final-architecture.md`
- `docs/architecture/longmemeval-implementation-plan.md`
- `docs/architecture/engineering-structure.md`

测评目标是观察新特性相对固定 baseline 带来的效果变化。它不是单次“跑完整 500 题”，而是受控实验、
数据治理、缓存复用、运行观测和容量管理的组合。

## 2. 已确认的总体约束

- baseline 方法固定为 `infer=true`，待测评的新特性默认关闭。
- baseline 的 Redis、ES、Milvus 等实际组成以 JiuwenMemory 当前实现为准，完整 memory store
  作为一个不可拆分的逻辑资源处理。
- baseline 对应的 memory store 保留，供后续特性 run 和控制变量复用。
- treatment 的 memory store 至少在全部依赖 run、消融和报告完成后再删除，不在 sample 完成时立即删除。
- 构建和检索侧 LLM 统一使用 `Qwen3.8-Flash`，thinking 关闭，reasoning effort 为空。
- embedding 模型统一使用 `BAAI/bge-m3`。
- Answer 和 Judge 模型统一使用 `GLM-5.2`，thinking 关闭，reasoning effort 为空。
- 模型、prompt、reasoning、temperature、token 语义、数据集和 SUT commit 都必须进入 method identity。
- key 数量、token 身份、并发、队列、retry、timeout、cache reader/writer 和存储位置属于运行参数，
  不进入 method fingerprint。
- extraction response cache 的目标是跨 run 复用。缓存是复现资产，不做运行期间 LRU/TTL 自动淘汰；
  清理必须在确认无 active consumer 后人工执行。
- 所有 arm 对同一 sample ID 做配对比较。切分只用于控制执行规模，不改变 sample 的方法语义。

## 3. Baseline 和固定变量

Baseline 不能只记录“`infer=true`”。执行前必须形成完整 baseline manifest，并明确以下字段。

| 类别 | 必须固定或记录的字段 | 当前状态 |
| --- | --- | --- |
| SUT | official `mem2.0@c64e5644d582cde3381e38c44f1268151c6d9146`，独立 clean worktree | 已冻结 |
| 数据集 | 原始文件 SHA256、清洗流程版本、输出文件 SHA256、sample ID 清单 hash | 待确定 |
| 基础能力 | `infer=true` | 已确认 |
| 检索主路径 | ES BM25 + Milvus vector + weighted RRF vector2/keyword1/k20；无 graph/rerank/rewrite | 已确认 |
| 分层索引 | `layers_index_enabled` 是否属于 production baseline | 已决定 baseline 关闭：`layers_index_enabled=false` |
| 抽取 | `Qwen3.8-Flash`，thinking disabled，reasoning 空；官方 fact extractor | 已确认 |
| Embedding | model、dimension、normalize、batch、query/ingest 参数 | 待冻结配置 |
| Answer | `GLM-5.2`，thinking disabled，reasoning 空，temperature 0 | 已确认模型，prompt 待冻结 |
| Judge | `GLM-5.2`，thinking disabled，reasoning 空，temperature 0 | 已确认模型，prompt 待冻结 |
| 代码 | method allowlist、protocol version、request contract version | 待冻结 |

执行规则：

1. 在一个 campaign 内固定 SUT commit，不每天追逐上游最新提交。
2. 上游最新代码先用只读方式梳理，形成候选版本；确认后才进入 campaign manifest。
3. 如果上游最新提交只是稳定性修复，先做回归验证，不自动认定为“带来效果增益”的新特性。
4. baseline manifest 中的每个开关都必须有明确值，不能依赖隐式代码默认值。
5. baseline 变化后，旧 treatment 结果不得继续与新 baseline 直接比较。

## 4. 特性清单和依赖

截至 2026-10-29 的初步盘点，候选能力如下。各开关的最终名称、默认值和依赖关系必须以冻结 SUT
commit 的代码和 feature 文档为准。

| ID | 特性 | 主要配置 | 依赖或说明 | 状态 |
| --- | --- | --- | --- | --- |
| F00 | 同步抽取 baseline | `infer=true` | baseline 基础路径 | 已确认，配置待冻结 |
| F01 | Memory hierarchy/time tree | `hierarchy.enabled`、`hierarchy.auto_derive` | 构造和检索都可能受影响 | 待代码核验 |
| F02 | Entity/schema 抽取 | `schema_enabled` | schema annotation 是下游能力前置 | 待代码核验 |
| F03 | Schema TemporalEntity 检索 | `schema_temporal_enabled` | 依赖 F02 产出的 temporal entity | 待代码核验 |
| F04 | Context-aware query rewrite | `rewrite_enabled` | 主要影响检索；可能新增 LLM 调用 | 待代码核验 |
| F05 | Entity-linked recall | `entity_enabled` | 依赖上游 `unit.entities`，通常与 F02 组合 | 待代码核验 |
| F06 | L0/L1/L2 layered memory | `layers_index_enabled`、`layer_annotator` | 当前 evaluation config 未装配 annotator，单独开启不生成分层内容 | baseline 关闭；作为 treatment 时需同时装配 annotator |
| F07 | Absolute-date event handling | 以冻结 SUT 配置为准 | 方法完整性和时序题处理 | 待代码核验 |
| F08 | Fusion variants | RRF、`score_max`、`BM25_scored_fusor` | 检索消融，不混入普通 feature arm | 待代码核验 |
| F09 | Document memory | `write_document` | 存储拓扑和产品语义变化较大 | 独立实验，暂不进入主矩阵 |

不属于主效果实验、但仍需回归验证的能力：

- medium-term memory。
- dreaming。
- collective space。
- auth/encryption。
- MCP lifecycle。
- large-text write path 和 prompt guard。

## 5. Feature bundle 规则

存在硬依赖的下游开关不能在缺少前置产物时单独测试，否则结果通常是无效的 no-op。

初始筛选采用以下 bundle：

```text
B0     = baseline
TS     = B0 + schema_enabled + schema_temporal_enabled
ES     = B0 + schema_enabled + entity_enabled
```

Bundle 第一阶段回答“这组能力整体是否有效”。只有在 bundle 有正向信号且需要确认具体贡献时，再拆成
增量 arm：

```text
B0     = baseline
S      = B0 + schema_enabled
S+T    = S + schema_temporal_enabled
S+E    = S + entity_enabled
```

增量解释：

- `S - B0`：schema extraction 本身的贡献。
- `(S+T) - S`：已有 schema 产物时，temporal retrieval 的边际贡献。
- `(S+E) - S`：已有 schema 产物时，entity recall 的边际贡献。

完整候选栈和消融由后续阶段决定：

```text
FULL   = baseline + admitted feature set
A-i    = FULL without feature i
```

## 6. 数据集和切分策略

### 6.1 数据分层

| 数据集 | 规模 | 用途 | 是否作为正式结论 |
| --- | --- | --- | --- |
| smoke | 12-20 题 | 链路、配置、缓存和 adapter 冒烟 | 否 |
| daily | 固定 100 题 | 每日趋势、特性筛选、快速回归 | 否 |
| shard | 按固定规则切分的 5 份，每份 100 题 | 分片执行和最终聚合 | 聚合前否 |
| release | 完整 500 题 | 正式验收和最终汇报 | 是 |

该表描述旧 LongMemEval 单数据集 pipeline 的 smoke/shard/release。新 canonical 多数据集 daily 使用
`template/evaluation/configs/multi_dataset_sampling.daily.yml`：13 family 各 30 题，共 390 题，配置和
分配规则见 [daily-multi-dataset-sampling.md](daily-multi-dataset-sampling.md)；两套 daily 趋势不能混用。

### 6.2 切分要求

- 切分必须以冻结的 question/sample ID 清单为输入，结果可重复。
- 同一 sample 在所有 arm 中必须属于同一 shard。
- 分层至少考虑题型和 abstention；稀有题型不能在第一层筛选时全部消失。
- 五等分主要作为执行分片。`single-session-preference` 总量只有 30 题，每片固定 6 题；
  单折仍不能替代完整 500 题结论。
- 已生成 `subsets-v1`：固定 salt 为 `longmemeval-5x100-v1`，按题型与 abstention 分层，使用
  question ID 的 SHA256 分配，并在题型内交换可答/拒答样本，使每片恰好 100 题、6 个
  abstention。每片同时生成 question ID 清单、0..99 sample 清单、SHA256 和分布 manifest。
- daily 数据集固定为 100 题，按题型和 abstention 分层并保持 sample ID 可重复；不与其他规模的
  daily 集混用同一趋势。
- 完整 500 题发布前，必须汇总全部 shard，不能只凭表现较好的 shard 下结论。
- 跨题重复 session 不是训练意义下的数据泄漏，因为每题使用独立 memory scope；它主要影响缓存热度和
  运行时间，仍需在报告中记录复用情况。
- `subsets-v1` 只改变执行分片和 sample 文件中的本地序号，不修改任何源记录字段；每个 shard 的
  dataset SHA256、question ID 清单 SHA256 和 sample 清单 SHA256 都必须进入运行 manifest。

### 6.3 数据产物

每个 campaign 至少冻结：

```text
sample-manifest.json
  source_dataset_sha256
  cleaning_version
  cleaned_dataset_sha256
  full_sample_ids
  smoke_sample_ids
  daily_sample_ids
  shard[0..4]
  excluded_sample_ids
  exclusion_reasons
```

## 7. 内容安全治理

内容安全拒绝可能发生在 ingest、extract、dedup、answer 或 judge，不能只按“导入 session 失败”处理。
每个 incident 至少记录：

当前已实现 session provenance、答案会话判断和业务审计双写，设计与验证见
[Phase 15](phase-15-content-policy-session-provenance.md)。数据清洗器尚未实现。

- run、sample、stage、attempt、correlation ID。
- question type。
- 输入 hash、prompt/method identity。
- 候选 session ID。
- 实际可归因的 session ID；无法归因时明确为 `unknown`。
- 是否涉及 answer session。
- provider 状态码、错误 marker、retry 次数和终态。
- 原 session content hash，不记录不必要的敏感正文。

清洗规则：

1. answer session 被拒绝：排除整个 sample。
2. 非 answer session 被拒绝：形成新的 canonical dataset version，删除对应 session。
3. 无法确认因果 session：进入 quarantine，不进入正式分数。
4. 不因少量个例删除整个题型；只有题型结构性不可用时才标记该题型无效。
5. 清洗后的 baseline 和 treatment 必须使用同一数据集 hash。
6. run 内不做破坏性数据清洗；清洗结果必须可审计、可重复生成。
7. 代理层不对内容安全错误做多层重试；业务层设置明确上限，终态失败直接记录。

## 8. 缓存和 memory store 复用

### 8.1 LLM response cache

- Cache 跨 run 共享，以完整 canonical request key 命中。
- 修改 extraction prompt、model、reasoning、sampling 或实际进入 prompt 的输入会使对应缓存 miss。
- 只修改 answer/judge prompt 时，extraction cache 可以继续复用。
- 修改 query rewrite prompt 不会命中 extraction cache；query rewrite 使用自己的业务语义和观测。
- prompt hash 维度用于统计和审计，不允许跳过完整 key 做唯一种子返回。

### 8.2 Memory store 复用

每个 feature arm 进入矩阵前必须标记：

| 变更类型 | 是否复用 baseline store | 说明 |
| --- | --- | --- |
| 只改检索、融合、cutoff、answer/judge | 是 | construction 不变时优先复用 |
| query rewrite | 是 | 复用已构建 store，只改变查询路径 |
| 修改 extraction prompt/model/reasoning | 否 | 构造产物可能变化 |
| hierarchy/schema/entity annotation 改变落库内容 | 否 | 需要独立 store |
| 修改 SUT commit 且无法证明存储兼容 | 否 | 不允许静默复用 |

复用前必须验证：

- source run 已到 terminal 状态。
- 目标 sample 成功且 store manifest 完整。
- Redis、ES、Milvus 实际可读且非空。
- SUT commit、dataset、scope 和 content hash 满足复用条件。
- consumer 引用会被记录，删除保护覆盖所有引用者。

### 8.3 保留和删除

- baseline store 在 campaign 期间保留。
- treatment store 默认保留到其依赖的消融、QA replay 和报告全部完成。
- 删除必须通过 inventory 和删除审计执行。
- Redis、ES、Milvus 的删除结果分别记录；部分失败不能标记为 deleted。
- 在决定物理拓扑前，先统计 store 数、object 数、磁盘、内存和重建成本。

## 9. 基础设施隔离

当前召回链路会同时使用 Redis、ES 和 Milvus，不能用“共享一个数据库容器”概括。

推荐目标：

- 可以在同一台主机或同一组共享后端服务上承载多个 run。
- 每个 run/sample 必须有独立 namespace，例如 Redis DB/scope prefix、ES index family、
  Milvus collection 或 partition key。
- 不能通过一个未加过滤条件的共享 collection 承载所有 experiment。
- 每个 run 必须有 worker、连接、内存、磁盘、队列和对象数配额。
- 容量不足时优先限制 treatment 并行数，不牺牲 baseline 和正式 run。
- 单机共享必须保留故障域边界和可观测性，至少分别监控 Redis、ES、Milvus 和 Gateway。

## 10. 指标和观测

每个 sample 至少保留：

- QA correctness，以及理由摘要和 method identity。
- 各 topK 下 answer session 是否被召回。
- answer session 的排名、富集度、MRR 和 nDCG。
- 召回上下文和最终回答使用的 session 映射。
- extraction、dedup、answer、judge 的请求数和 attempt 数。
- cache hit/miss、upstream request、429、quota、parse failure、content policy。
- stage 耗时、sample 耗时、检索端到端时延。
- MemoryUnit 数量、候选数量、落库数量和空输出数。

报告至少包含：

- baseline 和 treatment 的 sample-level paired delta。
- 总体结果、六题型结果和 abstention 结果。
- 置信区间或不确定性说明。
- 失败、排除、quarantine 和缺失样本数量。
- 不能把 `75/100` 这类 daily 结果标成正式 500 题指标。

## 11. 事项顺序和完成状态

状态含义：

- `completed`：已有可复核产物，不只是讨论过。
- `partial`：已有初步结论，但尚未固化到配置、文档或代码。
- `pending`：尚未开始。
- `blocked`：存在必须由外部条件或用户决策解除的阻塞。

| ID | 事项 | 前置 | 完成标准 | 状态 |
| --- | --- | --- | --- | --- |
| P00 | 拉取并盘点上游特性和依赖 | 无 | 形成冻结 commit 的特性、开关和依赖表 | partial |
| P01 | 冻结 campaign SUT commit | P00 | official `mem2.0@c64e5644`，独立 clean worktree | completed |
| P02 | 形成 baseline manifest | P01 | 所有方法字段显式记录，无隐式默认值 | pending |
| P03 | 冻结模型、prompt、reasoning 和 token 配置 | P01 | 模型和 thinking 已定，prompt/token 仍待冻结 | partial |
| P04 | 建立 smoke/daily/shard/release 数据清单 | P02 | manifest 和 SHA256 固定，sample 可重复选取；5×100 shard 已完成，daily/release 清单待补 | partial |
| P05a | 记录内容安全 incident 和 session provenance | 无 | extraction exact、Answer/Judge context 可审计，双写一致 | completed |
| P05b | 基于 incident 生成 cleaned dataset | P04、P05a | answer session 拒绝可排除 sample，非 answer session 可稳定删除 | pending |
| P06 | 核验 cache 和 store 复用矩阵 | P02、P03 | 每个 arm 明确 read/write/reuse 策略 | pending |
| P07 | 完成日志、指标和报告 schema | P06 | 指标口径已对齐；构建侧细粒度埋点仍待补 | partial |
| P08 | 核验基础设施容量和 namespace | P04、P06 | 容量预算、配额、删除和保护规则确定 | pending |
| P09 | 执行 smoke 和全链路验证 | P05b、P06-P08 | smoke 完成，内容/检索/answer/judge 均通过 | pending |
| P10 | 执行 baseline daily run | P09 | baseline 配对集完成且 artifact 可复查 | pending |
| P11 | 执行首批 bundle treatment | P10 | schema+temporal、schema+entity 有结果 | pending |
| P12 | 拆分有效 bundle 的边际贡献 | P11 | 需要时完成 S、S+T、S+E 增量 arm | pending |
| P13 | 评估其余独立特性 | P10 | hierarchy、rewrite 等按优先级完成 | pending |
| P14 | 执行完整候选栈和必要消融 | P12、P13 | FULL 和 A-i 结果可比较 | pending |
| P15 | 执行完整 500 题正式验收 | P14 | 全 shard 聚合、无未解释缺失 | pending |
| P16 | 发布报告、清理 store 和关闭 campaign | P15 | 报告归档，删除审计完成，结论可追溯 | pending |

## 12. 阶段门禁

### Gate A：实验定义完成

必须完成 P01-P03。

- SUT commit 和 baseline manifest 已冻结。
- 模型、prompt、reasoning 和 token 语义已冻结。
- baseline 的 `layers_index_enabled` 等有争议字段已经判定。
- 未决事项清零。

### Gate B：数据可用

必须完成 P04、P05b。

- smoke、daily、shard、release 清单可重复生成。
- 内容安全 quarantine 流程可用。
- 清洗前后数据集 hash 均可追溯。

### Gate C：运行正确

必须完成 P06-P09。

- cache 和 store 复用策略逐 arm 明确。
- 日志能追踪真实请求、响应、session 和 topK 指标。
- smoke 不出现未解释的 adapter、parser、retrieval 或 empty-output 失败。

### Gate D：正式结论

必须完成 P15-P16。

- 完整 500 题都有终态。
- 排除样本和失败样本有明确原因。
- 报告区分 daily 诊断结果和 formal release 结果。
- 所有结论可追溯到 dataset、SUT commit、method fingerprint、run ID 和 artifact hash。

## 13. 当前未决事项

以下事项需要在进入具体执行前逐项确认：

1. campaign 采用哪个 `jiuwen-memory` commit；是否只选当前上游最新提交，还是冻结一个经过回归验证的提交。
2. ~~`layers_index_enabled` 属于 production baseline，还是作为独立 treatment。~~ baseline 已决定关闭。
   若作为 treatment，必须同时装配 `layer_annotator` 并冻结其类型、阈值和模型参数。
3. hierarchy、schema、entity 在每个冻结 commit 上的准确配置字段、默认值和前置产物。
4. daily 100 题的六题型和 abstention 具体分配规则。
5. ~~五折按纯题型比例，还是同时保证每折有最小 abstention 和稀有题型覆盖。~~ 已确定为题型与
  abstention 分层，每片 100 题、6 个 abstention，并尽量保持六题型比例。
6. answer session 被拒绝时排除 sample；非 answer session 被拒绝时删除 session 的规则是否最终采用。
7. Redis、ES、Milvus 最终采用共享后端加 namespace，还是部分阶段使用独立后端实例。
8. treatment store 的 campaign 级保留周期和全局容量上限。
9. 每个特性的成功标准是 QA 提升、检索指标提升，还是两者同时满足。
10. 多特性同时有效时，完整栈采用什么准入顺序和互斥规则。

## 14. 下一步

先执行 P00 的收尾和 P01，不启动 run。P01 完成后再逐项展开 P02 和 P03，因为 baseline manifest
和模型配置会决定后续 cache key、method fingerprint、store 复用和所有 treatment 的可比性。
