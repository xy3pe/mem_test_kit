# 新测评系统统一功能路线图

**状态：** current
**日期：** 2026-11-19
**定位：** 把已完成的测评架构重构、现有增量 Phase、P00-P16 特性测评事项以及多数据集/query-first 新架构统一到一张后续实施路线图中。

本文件是路线图和阶段依赖的唯一总索引，不替代单个 Phase 开发指南。任何 Phase 开始编码前，仍必须复制
[phase-template.md](phase-template.md)，创建 `phase-N-<slug>.md`，完成完备性门禁并进入 `ready`。

## 1. 当前基线

| 范围 | 当前状态 | 说明 |
| --- | --- | --- |
| 核心架构 Phase 0-7 | implemented | 契约、身份、Model Access、Gateway、cache、RunStore、SUT、scheduler 已落地 |
| 增量 Phase 8-23 | implemented / validated / deployed | Answer/Judge、query rewrite、store reuse、内容安全、LoCoMo、竞赛检索能力等已落地 |
| Phase 24 | ready | 竞赛 LLM Gateway 蓝绿路由与多上游切换；尚未实现 |
| 新测评系统功能 | implemented | Phase 25-31 的合同、selection、source、protocol、adapter、checkpoint、governance 和 reporter 已完成 |
| QA replay 与评测口径 | implemented | Phase 34 QA cutoff replay 和 Phase 35 四数据集官方口径对齐均已完成 |
| 特性效果测评 P00-P16 | draft | `P01/P05a` 完成；`P00/P03/P04/P07` 部分完成；其余 pending |

权威输入：

- [最终目标架构](../architecture/longmemeval-final-architecture.md)
- [原架构实施计划](../architecture/longmemeval-implementation-plan.md)
- [工程结构](../architecture/engineering-structure.md)
- [多数据集整体架构](../research/multi-dataset-memory-evaluation-architecture.md)
- [题型分类与映射表](../research/memory-task-family-taxonomy.md)
- [JiuwenMemory 特性效果测评方案](../research/jiuwen-memory-feature-evaluation-upgrade-plan.md)
- [Phase 开发流程](README.md)
- [P00-P16 特性测评执行计划](longmemeval-feature-evaluation-program.md)

Phase 24 是竞赛服务独立轨道，不阻塞 Phase 25。新测评系统继续使用 25 以后的编号，避免重排历史 Phase。

## 2. 目标架构

```text
Benchmark Config
  -> TaskFamilyMap
  -> Family Query Quotas
  -> Source Registry
  -> Source Adapters
  -> Canonical Benchmark Bundle
  -> Query-first Selection
  -> SelectedBenchmarkBundle
       histories[]  (unique by history_id)
       queries[]    (one family, one history)
  -> Run Plan Compiler
       History Build Jobs
       Query Eval Jobs
  -> SUT Adapter + Observer
  -> Task Protocol Registry
       answer / judge / evaluate
  -> Metrics / Cache / Reporter
  -> Feature Campaign
```

固定不变量：

- query 是第一采样主体，history 是 query 的承载和去重单位。
- 每条 query 恰有一个 `canonical_family` 和一个 `history_id`。
- 每条 query 只属于一个 Phase 的 production path，不建立双读兼容层。
- 同一 history 的多个 query 只构建一次 memory store。
- Source Adapter 不调用 SUT、模型、Gateway、RunStore 或 Task Protocol。
- answer/judge/evaluate 由 Task Protocol 负责；Gateway 只做单次转发和缓存。
- `task_family_map`、source version、sampling algorithm 和 profile policy 进入方法身份。
- formal 结果按 source、canonical family 和 protocol 分组，不直接合并成一个总准确率。

## 3. Phase 总览

| Phase | 名称 | 状态 | 优先级 | 依赖 | 主交付 |
| --- | --- | --- | --- | --- | --- |
| 25 | Task Family Map 与 Query-first Selection | implemented | P0 | Phase 0；题型映射研究稿 | 唯一题型映射、family quota、贪心选样、overlap 门禁 |
| 26 | Source Registry 与 Canonical Benchmark Bundle | implemented | P0 | Phase 25 | 数据集工厂、HistoryCase/QueryCase、LongMemEval 迁移 |
| 27 | History Build / Query Eval Scheduler | implemented | P0 | Phase 26、现有 Phase 5/7 | history 去重构建与 query 独立评测 |
| 28 | Task Protocol Registry | implemented | P0 | Phase 25-26 | 多数据集 answer/judge/evaluate 协议解析 |
| 29 | LoCoMo / PersonaMem / BEAM Adapters | implemented | P0 | Phase 26、28 | 三个数据集的正式 Source Adapter 和 evidence 归一化 |
| 30 | SUT Observer、Turn Checkpoint 与数据治理 | implemented | P0 | Phase 27、29 | add/search 细粒度 trace、幂等恢复、内容安全清洗 |
| 31 | 多数据集 Cache、Metrics、Reporter 与 Campaign | implemented | P0 | Phase 29-30 | canonical report、metrics、cache/usage 与 campaign 装配能力 |
| 32 | 多模态与编程 Domain 扩展 | planned | P2 | Phase 29-31 | AssetRef、多模态协议和独立 coding domain |
| 33 | 特性效果 Campaign 与正式验收 | planned | P0 | Phase 35 | P00-P16 campaign、daily/shard/release 结果 |
| 34 | QA Cutoff Replay | implemented | P0 | Phase 31 | 固定 construction/retrieval 的 top-k answer/judge replay |
| 35 | Dataset Evaluation Parity | implemented | P0 | Phase 29-31、34 | 四数据集 build/search/answer/judge/evaluate 官方口径对齐 |
| 36 | [Schema Temporal 全量测评](phase-36-canonical-schema-temporal-full-evaluation.md) | ready | P0 | Phase 33、35 | 原生 Source 写入、冻结全量、五档 QA/Recall、Add 用量 |

执行主链：

```text
25 -> 26 -> 27 --------------\
          \-> 28 -> 29 -> 30 -> 31 -> 34 -> 35 -> 33
                                \-> 32 (独立扩展)
```

里程碑：

- **M1 选样契约可用：** 已完成，Phase 25 implemented。
- **M2 单数据集 canonical 路径可用：** 已完成，Phase 26-28 implemented。
- **M3 多数据集测评可运行：** Phase 29-31 组件已完成；Phase 34 提供固定检索的 QA replay。
- **M4 数据集官方口径对齐：** Phase 35 完成；未完成前不得启动正式特性结论 campaign。
- **M5 特性结论可发布：** Phase 33 完成。
- **M6 多模态/编程扩展：** Phase 32 完成，不阻塞 M5 的文本主分数。

## 4. Phase 25：Task Family Map 与 Query-first Selection

**状态：** implemented（2026-11-12）。
**依赖：** Phase 0 canonical contracts；[题型映射表](../research/memory-task-family-taxonomy.md)。

### 目标

把原始标签稳定映射为唯一 canonical family，并实现 family quota 驱动的 query-first 均衡选择。

同时冻结跨数据集统一的 `ContextProfile` 契约和 profile id 命名，使上下文长度成为显式采样配置。

### 核心工作

- 定义版本化 `task_family_map` schema、rule id、raw metadata 和 mapping hash。
- 定义 `ContextProfile(profile_id, source_variant, token_budget, description)`；id 统一使用
  lower-case、数字、下划线和 k/m 后缀。
- 统一 profile 命名：`evidence_only`、`full`、`32k`、`100k`、`128k`、`500k`、`1m`、`10m`；
  无损数字映射不成立时使用 `<dataset>_<variant>`。
- 实现 Persona precedence、LongMemEval abstention override、BEAM Python-literal probe 解析契约。
- 实现 `history_id -> family -> queries` 和 `family -> history -> queries` 索引。
- 实现 family quota 校验、稀少 family 优先、history 亲和性、最小上下文集合内均分和确定性平局。
- 严格校验每条 query 只有一个 family、一个 history。
- 输出 `SelectedBenchmarkBundle`，history 按 `history_id` 去重。
- 将 mapping、sampling algorithm 和 quota profile 纳入 fingerprint。

### 验收门禁

- 8,382 条现有研究数据映射后总数与 source 行数一致。
- 同一 query 进入多个 family 的数量为 0。
- 题面文本相同但 `query_id`/history 不同的记录不会被错误去重。
- 相同 campaign/source/map 产生完全相同的 selection digest。
- quota 超出 capacity 时 formal selection fail closed。

### 不包含

- 不接入 scheduler。
- 不实现数据集 HTTP/文件 adapter。
- 不调用 answer、judge 或 SUT。

## 5. Phase 26：Source Registry 与 Canonical Benchmark Bundle

**状态：** implemented（2026-11-12）。
**依赖：** Phase 25；现有 LongMemEval adapter 和 RunStore。

### 目标

建立显式 Source Registry 和 canonical bundle，先迁移 LongMemEval，保持 formal 行为和方法学不变。

### 核心工作

- 定义 `Capability`、`DatasetSource`、`SourceSelectionRequest`、`SourceSelection`。
- `Capability.context_profiles` 声明数据集可用上下文档位；请求必须显式选择 profile，且不能
  silent fallback。
- 定义 `HistoryCase`、`HistoryEvent`、`QueryCase`、`TaskBinding`。
- 定义 history/query 稳定 ID、scope identity、source version 和 artifact hash。
- 实现显式 `SOURCE_REGISTRY.register()`，禁止动态插件扫描。
- 将 LongMemEval 当前 adapter 包装为目标 Source Adapter。
- 输出唯一 history 集和引用这些 history 的 query 集。
- 删除被替代的数据集分支；不留旧新双读。

### 验收门禁

- LongMemEval 正式 sample 的 query、evidence、scope 和 fingerprint 不漂移。
- 同一 source 重复 materialize 产生相同 ID、顺序和 hash。
- gold answer/evidence 不进入 history build payload。
- 不支持 family 返回显式 diagnostic，不静默变成 `other`。

### 不包含

- 不实现 LoCoMo、PersonaMem、BEAM。
- 不改变 answer/judge prompt。
- 不改变 SUT memory store 数据格式。

## 6. Phase 27：History Build / Query Eval Scheduler

**状态：** implemented（2026-11-12）。
**依赖：** Phase 26；现有 Phase 5 RunStore/SUT 和 Phase 7 scheduler。

### 目标

把当前 sample job 拆成 history build job 和 query eval job，让 query-first 选择结果可以直接断点续跑。

### 核心工作

- 一个 `history_id` 只生成一个 history build job。
- 每个 `query_id` 生成独立 query eval job，引用已完成的 history artifact。
- scheduler 支持 history/query 两级依赖、claim、lease、finish、resume 和 drain。
- 保持两阶段人工 checkpoint 能力，但不再依赖伪 sample 状态。
- selection、history build 和 query eval 使用同一 method fingerprint 和 source bundle hash。
- partial completion 按 history/query 粒度报告，不能伪造 sample 完成。

### 验收门禁

- 多 query 共享 history 时只调用一次 add/build。
- history 未完成时 query job 不可 claim。
- history 完成、query 部分完成时 resume 只补 query，不重建 history。
- answer/judge 参数变化可只重跑 query eval，不重建 history。
- 旧 scheduler task 不允许被新 architecture resume。

## 7. Phase 28：Task Protocol Registry

**状态：** implemented（2026-11-12）。
**依赖：** Phase 25-26。

### 目标

把 answer、judge、evaluate 从数据集和 runner 中拆出，按协议注册和解析。

### 核心工作

- 定义 `TaskProtocol` 的 build-answer-input、parse-answer、judge、evaluate 接口。
- 注册 `open_qa`、`abstention`、`temporal`、`mcq4`、`personalized_response`、`conflict_clarification`、`sensitive_guard`、`forget_compliance`、`instruction_compliance`、`grounded_summary` 等协议。
- 实现 family 显式 binding、source default binding、domain default 和全局 default 的解析顺序。
- 每次 fallback 记录 requested/resolved protocol 和原因。
- 将 response contract 与 canonical family 分离。
- 所有协议共享 Model Access Adapter，但使用独立 prompt、parser 和 judge。

### 验收门禁

- 每个 family 可以解析到唯一 protocol 或显式跳过。
- gold 不进入 answer input。
- MCQ、open-ended、clarification、abstention 和 summary 使用不同 judge。
- protocol 回退不改变 history 构建输入。
- Persona 正向偏好与 forget/negative preference 不会共用错误 judge 分支。

### 不包含

- 不在 adapter 中执行模型调用。
- 不增加全局“万能 judge prompt”。

## 8. Phase 29：LoCoMo / PersonaMem / BEAM Adapters

**状态：** implemented（2026-11-12）。
**依赖：** Phase 26、28。

### 目标

正式接入三个数据集，建立稳定 history/query/evidence/gold 映射和实际协议绑定。

### 工作流 A：LoCoMo Refined

- 固定 `8870911` source version 和 questions/conversations hash。
- 声明 `full` context profile，source variant 为完整 conversation history。
- 映射 category 1-4 到 canonical family，保留 evidence message ID。
- 文本测试显式处理 `is_multi_modality`；图片资产能力不足时 fail closed 或明确排除。
- 每个 conversation 一个 history，多 query 共享。

### 工作流 B：PersonaMem-v2

- 固定 GitHub 与 HF revision，校验 200 个 32K 和 200 个 128K history。
- 声明 `32k`、`128k` 两个 context profile，并绑定各自的 history path 字段。
- 映射 `pref_type`、`who`、`updated`、`sensitive_info` 和 precedence。
- 冻结 `profile_policy=official_system_profile|dialogue_only`，进入方法身份。
- 一个 persona 一个 history，5,000 query 共享 200 个 history。
- 同时支持 MCQ 与 open-ended response contract。

### 工作流 C：BEAM

- 固定 GitHub commit、100K/500K/1M/10M Parquet hash。
- 声明 `100k`、`500k`、`1m`、`10m` 四个 context profile，profile 与长度档一一对应。
- 使用结构化解析器读取 Python-literal `probing_questions`，禁止 `json.loads`。
- 十个 ability 映射到 canonical family，保留原始 subtype tags。
- 按长度档保留独立分组，不把 10M 与短档混算。
- 每个 conversation 一个 history，每个 probe 一条 query。

### 验收门禁

- 三数据集的所有 query 都有唯一 history、唯一 family 和可解析 protocol。
- 数据量、source hash、query hash、history hash 均可复算。
- Persona system profile 是否进入 memory 有显式记录。
- BEAM 10M 的额外字段和长度档不会破坏 canonical schema。
- LoCoMo evidence、Persona related snippet 和 BEAM source_chat_ids 保留为诊断数据。

### 不包含

- 不下载或生成新的外部多模态资产。
- 不实现 coding task。
- 不运行正式 benchmark。

## 9. Phase 30：SUT Observer、Turn Checkpoint 与数据治理

**状态：** implemented（2026-11-12）；执行记录见 `phase-30-sut-observer-turn-checkpoint-data-governance.md`。
**依赖：** Phase 27、29。

### 目标

把 add/search 内部观测、turn checkpoint 和内容安全影响链做成正式 artifact。

### 核心工作

- observer-only instrumentation：extract、dedup、embedding、index write、rewrite、retrieve、rerank、merge。
- `turn_id + method_fingerprint + memory_store_id + stage_input_hash` checkpoint。
- 完整 turn 落库后才写 completed，部分写入不能标记成功。
- 内容安全 incident 归因到 evidence turn、answer session 或 noise turn。
- 建立 `content_policy_registry`，按 dataset/history/session/turn 记录影响。
- 实现 P05b 数据清洗器：answer session 命中排除 query/sample；noise turn 可稳定删除；无法归因则 quarantine。
- failed/blocked store 按现有 Phase 16 规则清理并保留审计。

### 验收门禁

- 任意 turn 失败可追溯到受影响 query/session。
- resume 不重跑完整 history。
- noise turn 失败不会误删整个 history。
- answer session 失败不会静默进入正式分数。
- 清洗前后 dataset hash、exclude manifest 和原因可复核。

## 10. Phase 31：多数据集 Cache、Metrics、Reporter 与 Campaign

**状态：** implemented（2026-11-12）；执行记录见 `phase-31-multidataset-cache-metrics-reporter-campaign.md`。
**依赖：** Phase 29-30。

### 目标

交付可日常运行的多数据集测评最小完整产品，不包含最终特性结论。

### 核心工作

- cache key 覆盖完整 canonical request；source、family、history 不替代 request hash。
- 统计 extraction/dedup/answer/judge cache hit/miss、upstream request 和 token。
- Metrics 统一计算 Recall@k、MRR、nDCG、Hit、rank distribution、session enrichment、Answer/Judge、QA accuracy。
- Reporter 按 source、canonical family、protocol、raw family、topK、feature arm 输出。
- Query-first diagnostics：requested/eligible/actual quota、candidate history、selected history、reuse。
- Campaign Controller 限制 active run 和 worker budget，所有 run 共用 Gateway/cache。
- 基础设施 namespace、容量、store retention 和删除保护按 P06-P08 契约落地。
- 提供 smoke、daily 和 shard 的配置装配，不启动完整 release。

### 验收门禁

- LoCoMo、PersonaMem、BEAM 均能完成 smoke 全链路。
- 不同 dataset/run 报告隔离，不能被平均成一个总准确率。
- cache hit 不产生 upstream request。
- history build 只发生一次，query eval 可独立 replay。
- daily run 可暂停、resume、恢复 cache 和复用 sealed store。
- 所有正式结果可追溯到 dataset、SUT commit、method fingerprint、deployment、artifact hash。

## 11. Phase 32：多模态与编程 Domain 扩展

**状态：** planned，优先级 P2，不阻塞 Phase 33 文本主 campaign。
**依赖：** Phase 29-31。

### 目标

通过 capability 扩展多模态资产和编程任务，不污染文本 QA 主链路。

### 核心工作

- 定义 `AssetRef`：asset type、sha256、storage path、metadata。
- preflight 校验 SUT、answer model 和 judge 是否支持所需 asset。
- LoCoMo 外部图片下载、缓存、hash 和缺失策略。
- 编程任务若仍为“历史经验 -> 检索 -> 回答”，复用 memory QA；若要求代码修改/工具执行/测试，使用独立 domain StageGraph。
- 建立多模态/编程独立报告，不与文本总榜混合。

### 验收门禁

- 缺 asset 的 query fail closed 或按显式数据版本排除。
- text-only model 不会收到图片输入。
- coding domain 不伪造文本 QA gold。
- 资产和测试执行产物不进入 Git。

## 12. Phase 33：特性效果 Campaign 与正式验收

**状态：** planned，尚未创建 Phase 指南。
**依赖：** Phase 35；文本主路径不依赖 Phase 32。

### 目标

把 P00-P16 转成可执行 campaign，完成 baseline、feature arms、daily/shard 和正式 release。

### 核心工作

- 冻结 campaign SUT commit、baseline manifest、模型、prompt、reasoning、token 和 embedding。
- 固定 smoke/daily/shard/release 的 query quotas、dataset hash 和 selection digest。
- 运行 B0、TS、ES、schema/temporal/entity/rewrite/hierarchy 等按依赖分组的 arms。
- 只在签名正向时拆边际贡献；FULL 和 A-i 消融按需执行。
- 执行 daily 诊断、5×100 shard 和完整 release。
- 报告 paired delta、置信区间、失败/排除/quarantine、cache/store 成本和安全风险。
- 完成 store inventory、人工删除审计、campaign 归档和结论发布。

### 验收门禁

- P00-P16 每项都有完成事实或明确 blocked 原因。
- 五个 shard 汇总完整，无未解释 missing。
- formal 500 题不混入 daily/smoke 结果。
- 相同 query 在 baseline/treatment 中 ID 一致。
- 特性 UI 提升与 retrieval 机制提升分别报告。
- 最终报告可追溯到固定 SUT、source、mapping、selection、Gateway 和 artifact。

## 13. Phase 34：QA Cutoff Replay

**状态：** implemented（2026-11-19），执行记录见 `phase-34-qa-cutoff-replay.md`。
**依赖：** Phase 31。

### 目标

在已完成的 canonical run 上固定 construction、retrieval 和 ranked unit membership，只重跑 Answer/Judge 的 top-k cutoff，并输出与 formal run 隔离的 replay 报告。

### 验收门禁

- 每个 cutoff 严格截取源 ranked unit，不重新排序或重建 memory。
- 成功结果可 resume，完整 replay 才写 `REPLAY_COMPLETE`。
- replay 不覆盖源 run 的 method fingerprint、RunStore 或 memory store。
- 当前案例：`20261118_daily-v1_full_r3` 的 top10/20/50/100 共 1,560 个 Answer/Judge 组合完成。

## 14. Phase 35：Dataset Evaluation Parity

**状态：** implemented（2026-11-19）；执行指南见 `phase-35-dataset-evaluation-parity.md`。
**依赖：** Phase 29-31、34。

### 目标

把 LongMemEval、LoCoMo Refined、PersonaMem-v2 和 BEAM 的 build、search、answer、judge 与 evaluate 对齐固定官方版本，禁止 formal run 落入通用 13 类短 prompt。

### 核心工作

- 引入 `EvaluationSpec`、prompt-owned answer input 和 multi-call/deterministic judge plan。
- 修复 LoCoMo 多 gold 和时间解析、PersonaMem official system profile/MCQ、BEAM rubric 和 time anchor。
- judge 不接收 retrieved memories，避免错误证据覆盖 gold 或 rubric。
- 按 source 计算 primary score，不合并不同评测口径。
- 将真实协议 prompt、rubric 和评分代码纳入 method fingerprint。

### 验收门禁

- 四数据集各题型有固定 parity fixture 且 prompt hash 稳定。
- LoCoMo 多 gold 任一命中；LongMemEval 官方题型 judge 命中；PersonaMem MCQ deterministic；BEAM rubric 逐项评分。
- `gold`/rubric/answer option 映射/evidence 不进入 history 或 answer input。
- `judge` prompt 不含 retrieved memories。
- 新 fingerprint 与旧 generic-prompt run 不同，且可用于阻止错误 resume。
- 先完成小样本 Answer/Judge-only replay，再进入 390 query cutoff replay；Phase 33 不得提前启动正式 campaign。

## 15. P00-P16 与 Phase 映射

| 事项 | Phase | 说明 |
| --- | --- | --- |
| P00 上游特性盘点 | 33 | campaign 冻结前完成最终版本 |
| P01 SUT commit | 33 | 依赖用户选择或正式版本准入 |
| P02 baseline manifest | 25-26、33 | 契约在前，campaign 值在 33 冻结 |
| P03 模型/prompt/reasoning | 28、33 | 协议能力在 28，具体值在 33 冻结 |
| P04 数据清单/shard | 25、29、31、33 | query-first quotas、adapter hash、shard 装配 |
| P05a incident provenance | Phase 15 | 已完成 |
| P05b cleaned dataset | 30 | 内容安全影响链与清洗器 |
| P06 cache/store 矩阵 | 31 | 与 Campaign 配置一起验证 |
| P07 日志/指标/report schema | 28、31 | 协议指标与全局 reporting |
| P08 基础设施容量/ns | 31 | 共享后端、namespace、retention |
| P09 smoke 全链路 | 31、33 | 31 提供能力，33 验收 campaign |
| P10 baseline daily | 33 | query-first selected bundles |
| P11-P14 feature arms | 33 | bundle、边际贡献和消融 |
| P15 full 500 release | 33 | 完整正式验收 |
| P16 report/cleanup | 33 | 最终报告、store 和 campaign 关闭 |

## 16. 阶段门禁

### Gate A：选样和方法身份

依赖 Phase 25-26。

- `task_family_map`、sampling algorithm、source version 已冻结。
- query 唯一 family/history，selected bundle 可复现。
- LongMemEval canonical 迁移无行为漂移。

### Gate B：执行控制面

依赖 Phase 27-28。

- history build 与 query eval 分离。
- resume 不重建已完成 history。
- answer/judge/evaluate 协议可显式解析和回退。
- gold 不泄露到 memory build 或 answer input。

### Gate C：多数据集链路

依赖 Phase 29-31。

- 三数据集 smoke 全链路完成。
- query-first daily selection 可重复。
- cache、metrics、report 和 store lifecycle 可用。
- 无未解释的 adapter、parser、retrieval 或 empty output 失败。

### Gate D：正式结论

依赖 Phase 33。
同时要求 Phase 35 已完成。

- P00-P16 完成或显式 blocked。
- 每日诊断与 release 正式结果隔离。
- 所有排除、失败、quarantine 和删除可追溯。
- 结论未经 daily 结果冒充全量。

## 17. 状态维护

- `planned` 仅表示路线图已预留 Phase 编号，尚未创建执行指南，不能编码。
- 创建对应指南后，Phase 自身的状态只使用 `draft|ready|implemented|blocked`。
- 本路线图只维护 Phase 顺序、依赖和状态。
- 单个 Phase 开始前创建对应的 `phase-N-<slug>.md`。
- Phase 指南未达到 `ready` 时，不得编码。
- Phase 完成后，先在执行指南记录测试、偏离和遗留项，再更新本表状态。
- 新需求先判断应进入现有 Phase 还是新增 Phase，不允许把跨阶段逻辑塞进当前实现。
- 已完成的 Phase 0-23 不再重写；如需行为变更，新增后续 Phase 并明确替代关系。
- 若 Phase 32 与文本主链发生依赖冲突，以 Phase 25-31、33 的正式文本结论为准，Phase 32 保持独立扩展轨道。

## 18. 下一步

下一份核心执行指南是：

```text
docs/development/phase-35-dataset-evaluation-parity.md
```

Phase 35 已完成，Phase 33 可以冻结正式 prompt、evaluation profile 和 method fingerprint。Phase 32 可独立并行，不与文本主链共享 pending 工作。
