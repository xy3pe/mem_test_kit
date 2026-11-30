# Phase 40: 多 SUT 对比接入设计

状态：ready

本轮按以下冻结决策开始实现。跨进程 SUT 统一使用 JSON 协议 `mem2-sut-v1`；JiuwenMemory
通过同协议的进程内实现保持公共控制面类型中立，第三方使用 HTTP。首版每个 history 的
SQLite store 由独立服务目录承载，metadata 表保存 receipt、task、span 和 attempt。
query 结果使用 schema 4 的逐 N artifact；同一 query job 串行执行 N，job claim 保证同
history 只有一个活动 query。实施完成后按第 10 节更新实际证据。

## 1. 权威上下文

- [最终架构](../architecture/longmemeval-final-architecture.md)：第 3.2 节分层、
  第 4.10 节 comparison run、第 5.1 节方法身份、第 5.10–5.11 节 store 与 observer。
- [实施计划](../architecture/longmemeval-implementation-plan.md)：第 1.1 节开发门禁、
  第 10 节 SUT 生命周期、第 12 节 Campaign。
- [工程结构](../architecture/engineering-structure.md)：第 4–5 节依赖方向与文件归属。
- [多数据集架构](../architecture/evaluation-system-architecture-evolution.md)：
  第 8–9 节 canonical 输入与模块边界。
- 前置能力：Phase 23 MemOS 独立 LoCoMo bridge、Phase 25–31 canonical 契约与调度、
  Phase 33 coordinator、Phase 35 数据集 Task Protocol、Phase 39 QA prompt profiles。
  引用这些能力不代表相关正式 run 已验收。
- 开发基线：`codex/phase-7-scheduler-campaign` 的已提交版本
  `d1b268b862ea7e1f3a3b0313fef3243eeb392368`；新分支 `codex/multi-sut-comparison`。
  本次无冲突快进合入 QA prompt profile 提交，保留已有方案文件；原工作区未提交改动未合入。

## 2. 目标与不变量

目标是增加与数据集维度正交的 SUT 维度：相同冻结样本分别评测 JiuwenMemory、Resurface、
Mnemotree，复用 canonical history/query 调度、Task Protocol、Answer/Judge 与报告链路。

**主扩展点是 `evaluation/sut`。** 在 `contracts` 定义厂商无关的数据契约，`control` 装配
执行并管理生命周期，`model_access` 承接模型业务调用，`infra` 部署第三方服务。
不把厂商分支放入 Source Adapter、Task Protocol、Gateway 或旧 `core`。

```mermaid
flowchart TD
    A[冻结的 SelectedBenchmarkBundle] --> B[Control: history_build / query_eval]
    B --> C[Contracts: SUT 写入与检索契约]
    C --> D[SUT: JiuwenMemory adapter]
    C --> E[SUT: Resurface HTTP adapter]
    C --> F[SUT: Mnemotree HTTP adapter]
    D --> G[有序 evidence items + provenance + capability]
    E --> G
    F --> G
    G --> H[相同数据集 Task Protocol / Answer / Judge]
    H --> I[按 SUT 和协议分组的配对报告]
```

必须保持：

- 相同 `selection_digest`、query/history ID、family 映射、输入历史与数据集协议；gold、rubric、
  evidence 标注不进入 SUT 写入与检索输入。MCQ 选项属于公开题面，按统一规则处理。
- 一致性限定为 add 内容、请求 TopN 和指标口径一致；不强制同一构建 / embedding 模型或
  内部算法。首组 `mem2-comparison-v1` 冻结为 Top100，每个 query 只发一次真实 Search(100)。
- 效果指标为 Recall@N、Precision@N、Hit@N 和数据集原生 QA 分数；成本指标覆盖构建
  LLM / embedding usage、真实异步构建延时、检索延时及返回 / Answer 上下文 token。
- 每个 SUT 是独立 run，隔离 RunStore、artifact、store 和报告；共享模型 Gateway 总容量。
- 厂商内部默认 chunk、融合、邻居扩展、packing、rerank 属于被测方法；adapter 不重写它们。
- 公共 API 返回内容与顺序原样送入评测，provenance 转换不能改变内容、排序或得分。
- 缺失观测、不可映射来源、超出能力上限分别显式标记；不伪造空 store、零耗时或零召回。
- 模型业务 attempt、SDK retry、Gateway request 必须可逐一归因；禁止重试整次非幂等写入。

非目标：本轮不实现 adapter、不安装第三方包、不部署服务、不启动或修改 run；不复现上游
榜单分数。三臂必须提供可验证的 completion / usage 观测，不要求复制 Jiuwen 私有 observer。

## 3. 当前事实

### 3.1 本仓库的耦合位置

| 位置 | 当前事实 | 接入影响 |
| --- | --- | --- |
| `template/evaluation/contracts/benchmark.py` | 已有 HistoryCase / HistoryEvent / QueryCase | 继续复用，数据集无须逐厂商改写 |
| `template/evaluation/contracts/specs.py` | MemorySpec 已有 memory_id / version / config_sha256 | 扩展现有身份，不另造平行 fingerprint |
| `template/evaluation/sut/harness.py` | SUTAdapter 直接 assemble JiuwenMemory，依赖 Config / Context 和私有观察点 | 保留为 JiuwenMemory 具体实现，外侧增加中立边界 |
| `template/evaluation/scripts/canonical_job_worker.py` | 顶层 import JiuwenMemory；加载其 Config、Scope、DisclosureLevel，执行 history/query 业务 | 业务迁至 control，脚本只保留参数和装配；按需加载具体 adapter |
| `template/evaluation/core/harness.py` | ingest、search、inspect、来源映射依赖 JiuwenMemory | 通用新逻辑进入目标模块，不向旧 core 增加厂商判断 |
| `template/evaluation/control/canonical_launcher.py` | `_job_environment` 分配 Redis / ES / Milvus；worker 只接收 memory config | 增加明确 SUT spec，后端分配交由具体 adapter 提供 |
| `template/evaluation/control/identity.py` | memory_id、mem2.0 版本与 prompt/source 位置写死 | 分离公共 Answer/Judge 身份与具体 SUT 方法来源 |
| `template/evaluation/contracts/memory_store.py` | store allocation / manifest 固定 Redis、ES、Milvus | 需要正式引入按后端类型区分的资源契约 |
| `template/evaluation/sut/memos_api.py`、`memos_locomo.py` | 已有 HTTP adapter，但服务独立服务器 LoCoMo 路径 | 可参考边界，不能宣称已有 canonical 多 SUT 执行器 |
| `template/evaluation/metrics/evaluation_report.py` | 报告可承载多个 cutoff；当前 comparison profile 冻结为 Top100 | 第三方能力进入同一 Top100 可用性与报告分母 |
| `template/evaluation/contracts/benchmark.py`、`model_access/dataset_protocols/registry.py` | 已按 source / evaluation profile / QA prompt profile 三元绑定 | 直接复用 daily / AML 选择与校验，不增加第二套 profile 机制 |
| `template/evaluation/scripts/canonical_job_worker.py`、`control/canonical_launcher.py` | 按 evaluator profile 真实调用；只收完整成功 job 的结果 | 当前 profile 只调用 Top100，先封存 evidence，QA 失败仍保留 IR 与成本 |
| `template/evaluation/storage/evaluation_jobs.py` | claim 只等待 history 成功 | 在事务内实现同 history query 互斥与固定顺序 |
| `template/evaluation/contracts/task_protocol.py` | AnswerInput 只有原始 contexts 与完整 prompt | 增加同次渲染的 context fragments，保持 prompt 字节不变 |

### 3.2 上游源码核对

核对日期：2026-11-28。以下为调查快照；正式 release 仍需记录源码、镜像和配置证明。

| 项目 | 固定调查 commit | 已确认接口与行为 |
| --- | --- | --- |
| Resurface | `2e56bdbc9908b3798b08fde87f03a17ef9e4bc7a` | `/add`、`/search`、`/health`；SQLite；user_id 是检索隔离字段；消息时间用 Unix 毫秒；公开 HTTP 无 list/get/delete |
| Mnemotree | `6571649e7006bc30c721f708ca3336fbd9a9f196` | `/v1/memories/add`、`search`、`get`、`list`、`stats`、`delete`；SQLite / FTS5 / sqlite-vec；user_id namespace；消息时间用 Unix 毫秒 |

证据：

- Resurface 固定版本 [README](https://github.com/lilysttail/Resurface/blob/2e56bdbc9908b3798b08fde87f03a17ef9e4bc7a/README.md)、
  [HTTP 实现](https://github.com/lilysttail/Resurface/blob/2e56bdbc9908b3798b08fde87f03a17ef9e4bc7a/app/main.py)、
  [构建与降级语义](https://github.com/lilysttail/Resurface/blob/2e56bdbc9908b3798b08fde87f03a17ef9e4bc7a/core/engine.py)、
  [Embedding 接口](https://github.com/lilysttail/Resurface/blob/2e56bdbc9908b3798b08fde87f03a17ef9e4bc7a/app/embedder.py)。
- Mnemotree 固定版本 [README](https://github.com/kurcontko/mnemotree/blob/6571649e7006bc30c721f708ca3336fbd9a9f196/README.md)、
  [HTTP 实现](https://github.com/kurcontko/mnemotree/blob/6571649e7006bc30c721f708ca3336fbd9a9f196/src/mnemotree/service/app.py)、
  [请求上限](https://github.com/kurcontko/mnemotree/blob/6571649e7006bc30c721f708ca3336fbd9a9f196/src/mnemotree/service/schemas.py)、
  [服务默认检索策略](https://github.com/kurcontko/mnemotree/blob/6571649e7006bc30c721f708ca3336fbd9a9f196/src/mnemotree/service/presets.py)、
  [Embedding retry](https://github.com/kurcontko/mnemotree/blob/6571649e7006bc30c721f708ca3336fbd9a9f196/src/mnemotree/providers/embeddings.py)。

不能忽略的语义差异：

1. Mnemotree 服务将 `top_k` clamp 到 100，`SearchOptions.limit` 也有上限；默认保留
   8,000-token packing、邻居合并。当前比较档位正好为 Top100，保留候选池 / packing 策略；
   返回不足记录 shortfall，不填充。Resurface 同样贯穿请求 Top100。
2. 两个项目无 embedder 的本地默认路径都可能是 lexical；固定并披露实际方法和模型，不能仅凭
   服务存活认定 dense 已启用。Resurface 当前 HTTP 装配固定 DashScope `text-embedding-v4`；
   不强制统一为 BGE-M3。
3. Resurface 写入遇 embedding 错误会保留原文并记录 pending，检索也可能跳过失败 dense path。
   Add 200 不能证明后台完成。观测原生任务终态、覆盖率及降级，保留 fallback / backfill；
   可查询的原生降级单列，不能伪标全量 dense 成功，也不以统一索引策略替换原生完成语义。
4. Mnemotree OpenAIEmbedder 默认最多 6 次 attempt，示例部署配置为 3 次；不能直接叠加现有
   业务重试。需要 `max_attempts=1` 并把后续 retry 交给 evaluation Model Access。
5. Resurface 忽略 MCQ options，Mnemotree 将其用于检索。首版统一只传 question；若评测需要
   带选项检索，作为独立且跨 SUT 一致的 retrieval-input profile。
6. Mnemotree 的 source_ids 可映射至写入事件；Resurface 普通 hit ID 来源是 batch key + 原始
   消息位置，邻居 ID 还包含 anchor。必须使用有版本且经过 fixture 测试的厂商 parser，不能
   用文本相似度猜来源。无法证明映射时仅 QA 可用，IR/session 指标为 unavailable。

## 4. 设计与契约

### 本地 Jiuwen 三组配置校验补充

- `control/jiuwen_config.py` 统一加载 canonical 使用的 Jiuwen 配置，将字符串
  `true|false` 明确转换为 bool，其他非 bool 值拒绝；`globals.add_infer` 为必填构建语义。
  worker 不再写死 infer，所有事件使用同一个已校验值。
- `scripts/prepare_jiuwen_arms.py` 从 `longmemeval_0804.yml` 和明确的 schema 文件生成
  `jiuwen-st.yml`、`jiuwen-st-rewrite.yml`、`jiuwen-raw.yml`。三组分别固定
  infer/schema/temporal/rewrite 为 `true/true/true/false`、`true/true/true/true`、
  `false/false/false/false`。配置记录 arm，加载时校验组件引用及开关，拒绝配置漂移。
- S+T 使用原生 entity_schema/schema_orchestrating；schema_entities 使用已分配且禁用
  layers 的 L0 ES/Milvus 物理资源，纳入现有 allocation/manifest，不使用进程内 memory
  后端。Schema 文件内容摘要写入配置并在每次加载核验。
- raw 使用原生 keyword classifier/extractor、concat abstractor、keyword associator，
  禁用 graph/rerank/layers/secondary rank/hierarchy/schema/entity/property merge。
  infer=false 不等于关闭 LLM classifier，因此必须同时校验具体组件装配。
- 定向测试覆盖配置布尔归一化、非法值、三组组件、真实原生 rewrite 对 tokenizer/embedder
  输入的影响，以及真实公共 Add 的 infer/raw 分流。所有后端与模型用进程内 fixture，
  不启动正式测评。配置和测试通过不代表 Schema 真实产物或线上模型调用已验收。
- B 的 canonical 跨 run 复用使用同一 history/query job 入口：launcher 显式接收 source
  state root 与 source run id；history worker 对每个 A 成功 history 只做 sealed build
  artifact、manifest、SUT commit、scope/locators、source unit content 和 Redis/ES/Milvus
  的只读核验，原子写出带 source artifact hash 与 live measurement 的 B build artifact。
  query worker 从该 artifact 恢复 A 的 scope 和 locators，再执行真实 Search/QA。B run 不调用
  Add、不复制源 RunStore 状态、不改写 A artifact；source run 可因少量失败处于 `failed`，
  但每个被复用的 history 必须有自己的成功 build 和完整 store。任一核验失败时该 history
  fail closed，对应 query 保持 blocked，不能回退到重新 ingest。
- 准备配置不会 enqueue、运行或发布任何任务。
- canonical CLI 在 enqueue 前校验所选 memory config 与冻结 method config 摘要、rewrite
  身份一致；S+T schema 内容摘要由配置绑定并逐次校验。移除 memory identity 中已失真的
  固定 `infer`/`retain-source=false` 标签，infer 语义由配置摘要承载。生成配置需放入
  各自新 deployment 的 `evaluation/configs/longmemeval_0804.yml` 后重新生成身份。


### 4.1 接口与数据

在 `contracts/sut.py` 定义纯 dataclass：SUTSpec、SUTCapabilities、SUTScope、AddRequest、
IngestReceipt、SearchRequest、EvidenceItem、SearchResult、StoreStatus；观测 schema 放
`contracts/sut_observation.py`。它们不 import 厂商 SDK 或执行 IO。

- SUTSpec 包含 kind、repository、commit、adapter_contract、语义配置 hash 与 capability。
- AddRequest 包含 store_id、request_id 和单个 canonical event；只复制 role/content/
  timestamp/event_id/session_id。逐事件有序提交，内部允许原生批处理，不删空消息或伪造时间。
- EvidenceItem 包含 native_id、content、score、source_event_ids、source_session_ids；
  provenance 带 supported/unavailable 状态，native response 另存原始 artifact。
- SearchResult 记录请求数量、有效能力上限、实际数量、public wall time、降级状态。
  内部耗时、持久化单元数等不可测项为 null + unsupported，不填零。
- MemorySUT protocol 放在 `sut/protocol.py`，操作为 create/add/seal/status/search/
  observations/delete/close；HTTP 协议 `mem2-sut-v1` 对应 `/v1/stores/create`、
  `/v1/memories/add`、`/v1/stores/seal`、`/v1/stores/status`、`/v1/memories/search`、
  `/v1/observations/read`、`/v1/stores/delete`；全部 POST，observations 按 sequence 分页只读。
  Add 202 只代表 accepted；seal 关闭输入后等待原生 eager 任务和 usage watermark，
  不能以 health、队列瞬时为空或固定 sleep 代替 completion barrier。
- 小型静态 factory 放在 `sut/factory.py`，只装配三种明确 kind；不引入动态插件发现。
  HTTP adapter 使用现有 httpx，不将第三方实现代码复制到本仓库。

### 4.2 身份与公平性

复用 MethodManifest.memory / MemorySpec，明确固定 commit；adapter、输入映射、chunk、
embedding model/dimension、tokenizer、packing、邻居、rerank、检索输入规则均进入方法身份。
endpoint、鉴权、挂载路径、并发、timeout、retry budget 属于 deployment/runtime policy。

第一轮优先比较各项目固定方法的端到端表现，分别报告实际 embedding 与构建模型，不能称为
只改变记忆算法的因果实验。统一 embedding 的研究作为另一组方法，尤其不能通过改模型 ID
冒充 Resurface 已支持 BGE-M3。Answer/Judge、数据集协议、selection 与 cutoff 在同组内一致。
报告增加 evidence 字符/token 数和实际 item 数；8K packing 差异属于方法，不能被隐藏。

同 query 三臂必须匹配 evaluation profile 与 qa_prompt_profile_id；sampling YAML 的
`options.qa_prompt_profile` 是唯一选择入口，evaluator 配置不得覆盖。保留 Phase 39 的
selection hash 绑定、prompt 源码 digest 和 replay 逐 query profile 映射。daily / AML 分组，
PersonaMem MCQ 无 Judge、BEAM batch / individual 成本分别呈现。

### 4.3 配置与热更新

拟增加 `configs/sut.jiuwen.yml`、`sut.resurface.yml`、`sut.mnemotree.yml`，统一显式
`kind` 与 commit；无 kind 不猜默认。schema 同步定义语义配置与 deployment 字段，密钥只用
secret 引用。配置确定后须同步 canonical 架构、工程结构、AGENTS 和脱敏模板。
正式 run 固定 SUT spec，不热切换厂商或方法。现阶段尚未新增这些配置文件。
公共入口统一增加 `--sut-config` / `--evaluator-config`。当前纵向切片继续使用
`--memory-config` 取得统一 Answer/Judge 策略，并供现有 Jiuwen harness 构建；第三方 SUT
不从该文件读取内部构造参数。新增
`configs/evaluator.comparison.yml` 冻结 TopN、question-only、公共计数与 Answer/Judge 配置。

### 4.4 错误、重试和模型接入

HTTP SUT adapter 不自动重试整个 add/search；request_id 稳定绑定 store/event，重放前
先核验持久 receipt。同 ID 异 payload 冲突，同 payload 不重复 enqueue。
HTTP 401/403、协议错误、参数错误直接失败；timeout/5xx 是否重放由 receipt/reconcile 决定。

SUT HTTP 请求和模型 business attempt 是不同层级。第三方内部 embedding 调用必须经过
evaluation Model Access，再到共享 Embedding Gateway；网关不新增厂商 prompt/stage 判断。
已有 provider SDK 的透明 retry 必须关闭，原生 rewrite / fallback 等策略调用保留。
复用 LLMCall / EmbeddingCall，提取厂商无关 EmbeddingClient；公共包按需导出 Jiuwen facade，
第三方进程不安装 JiuwenMemory。稳定 task context 在 enqueue 时写 metadata，跨进程显式
恢复；usage 以 business_attempt_id / gateway_request_id 去重，包含后台、失败和迟到成本。

### 4.5 状态、store 与恢复

RunStore 与 artifact 继续作为作业状态和内容真源，沿用先提交文件/hash、再提交事务的顺序。
每个 run/history/attempt 分配唯一 namespace；同一 history 的 query 复用对应 store。

store allocation / manifest schema=2：backend 为 JiuwenBackendSet 或 SQLiteHistoryStore；
Jiuwen 记录 Redis/ES/Milvus，第三方每 run/history/attempt 一个 SQLite store，另有本地
metadata DB 保存 receipt / task / usage。scope、资源名包含 store_attempt，API 不接收真实路径。
统一服务提供独立 store 删除；delete 必须检查所有 active consumer，不删除其他 store。
SQLite 运行中备份须使用一致性机制；不能简单复制主文件遗漏 WAL。

成功 store 保留；failed/blocked 封存后仅清理可安全独立回收的资源。无法证明安全时阻断清理并
记录原因，不能把 cleanup 成功伪造为状态完成。HTTP 幂等 receipt 不自动证明整个 history 已
完成，恢复时还要核验全部 event receipt、原生 completion 与 usage watermark。seal 后允许
原生 search-time lazy 写入，记录 mutation revision，不能覆盖已封存的 build snapshot。

每 query job 按 N 升序真实检索。query_result / query_execution schema=4，逐 query/N/
execution 先写 retrieval artifact，再独立写 QA 与 cost；通过现有 RunStore lease fencing
发布 hash 索引。IR / QA / cost 各自有状态，单 N 或 QA 失败不丢已成功结果。
同 run/history query 在 EvaluationJobStore 的原子 claim 内互斥，按 query_id 字典序执行；
不同 history 可并行。lease 过期后必须先 reconcile 旧 native operation，防止副作用重叠。
每 query/N 唯一正式投影、全部 attempt 成本保留；resume 使用封存结果，QA replay 绑定确切
query/N retrieval hash、method、generation 与 prompt profile，不从大 N 切片或 live store 补内容。

审查后补充的执行约束：

- worker 从 `--sut-config` 读取显式 kind；Jiuwen 保持现有 harness 后端，第三方使用
  `MemorySUT` HTTP 后端。两种路径共享同一 add/search 输入、TopN 列表和结果 schema。
- HTTP client 必须拒绝与请求不一致的 TopN、非法 capability/boolean 和无法解析的观测；
  shortfall 只能通过返回数量与原因表达，不能改写请求 N。
- 每完成一个 N 的检索即原子写入该 N 的 retrieval snapshot 和 query aggregate，再执行 QA。
  QA 成功、失败和成本分别写入；job 最终失败时，launcher 仍读取已经封存的 IR 结果。
- 报告只把实际请求的 N 作为有效 IR cutoff。`Recall@N`、`Precision@N`、`Hit@N` 使用同一
  retrieval mask；QA 使用独立 mask；cost 汇总全部实际 attempt，不能用成功样本平滑失败成本。
- Source/TopN 汇总可以包含同一协议内不同 canonical family 的原生主指标，例如 BEAM 的
  rubric mean 与 event-order tau。不同量纲不得求均值：此类汇总的 `primary_score` 明确为
  `multiple/null`，并在 `primary_scores` 中按指标名分别给出 count、mean 和 aggregation；
  canonical-family 分组仍要求组内只有一个显式主指标。
- Answer 上下文计数必须来自与同次 Answer prompt 完全相同的连续渲染片段。部署契约新增的
  listener 字段必须同时由 setup/schema 生成。
- schema 4 replay 从 aggregate 的逐 N retrieval snapshot 读取内容和 session，并校验该 N 的
  retrieval artifact hash；禁止从更大 N 截断。

### 4.6 迁移和删除

保留现有 JiuwenMemory adapter 作为一个具体实现；移除 canonical worker 对其类型、工厂和
三后端分配的硬编码。迁移的 canonical history/query 业务从脚本删除，唯一实现放入 control。
不在 `core` 增加第三方分支，不保留旧参数双读或默认回退。旧 sealed release 用于回滚，
旧 run 不在新 schema 下 resume。MemOS 独立入口本期不扩展；其统一迁移另立需求。

## 5. 文件变更

实际修改范围如下；接口细节已经冻结，按真实实现落位。

| 目标路径 | 职责 |
| --- | --- |
| `template/evaluation/contracts/sut.py`、`sut_observation.py`、`specs.py`、`memory_store.py` | 中立调用、观测、方法身份、store schema=2 |
| `template/evaluation/contracts/task_protocol.py`、`model_access/task_protocol_runner.py`、`model_access/dataset_protocols/{locomo_refined,longmemeval,personamem,beam,qa_prompt_profiles}.py` | AnswerInput 必填 rendered_context_fragments；同次渲染观测、请求字节 parity |
| `template/evaluation/sut/protocol.py`、`factory.py` | 静态装配与 capability 接口 |
| `template/evaluation/sut/http_client.py`、`http_service.py`、`store_receipts.py`、`observer.py` | HTTP 映射、幂等、任务与 usage completion |
| `template/evaluation/sut/jiuwen.py`、`resurface.py`、`mnemotree.py` | 三种具体 adapter；Jiuwen 包装现有 harness |
| `template/evaluation/control/canonical_jobs.py` | 从 worker 脚本迁出的通用 history/query 业务 |
| `template/evaluation/control/canonical_launcher.py`、`identity.py` | SUT spec 传递、分配、方法来源选择 |
| `template/evaluation/storage/evaluation_jobs.py`、`sut_observations.py` | 同 history claim 互斥、逐 N 索引、持久观测与去重 |
| `template/evaluation/control/qa_replay_source.py`、`qa_cutoff_replay.py` | 精确逐 N source 与 Phase 39 profile guard |
| `template/evaluation/control/memory_store_lifecycle.py`、`memory_store_reuse.py` | backend lifecycle 与跨 consumer 保护 |
| `template/evaluation/scripts/canonical_job_worker.py`、`run_canonical_eval.py` | 薄参数入口与装配 |
| `template/evaluation/model_access/embedding_client.py`、`embedding_adapter.py`、`__init__.py`、`common_call.py`、`sut_integration.py`、`llm_call.py`、`embedding_call.py`、`qa_adapter_factory.py` | 公共 client、具体类型按需加载、稳定任务关联及失败 usage |
| `template/evaluation/metrics/context_tokens.py`、`sut_cost.py`、`add_usage.py`、`evaluation_report.py` | 精确上下文计数、全部 attempt 成本、IR / QA 独立分母 |
| `template/evaluation/configs/sut.*.yml` | 三种显式配置及 schema 对应模板 |
| `infra/resurface/`、`infra/mnemotree/` | 固定源码/镜像与独立 durable store；创建时同时写 AGENTS |
| canonical 文档与受影响目录 `AGENTS.md` | 在实施时同步真实边界和迁移状态 |

## 6. 实施顺序

1. 冻结中立契约、方法身份和 store 生命周期，补针对性测试；将 JiuwenMemory 接到新边界，
   验证现有 canonical 行为、payload、排序与结果不变。这是第一条可工作的纵切。
2. 接 Resurface：增加统一 HTTP、输入 / TopN / 观测最小补丁；验证隔离、幂等、模型业务
   调用、原生 completion 和降级；固定源码 + fake Gateway 跑通整链路。
3. 在已经工作的链路上接 Mnemotree，统一请求 Top100，保留原生 8K packing / query
   策略，验证 source_ids、真实上下文计数与单业务 attempt，不为第三个厂商重建调度系统。
4. 冻结公共 selection，先串行获取小样本证据，再使用现有 Campaign admission；cold-cache
   arm 显式占用配额，不能假设不同厂商可复用 Jiuwen extraction cache。
5. 真实部署和 smoke 使用单独 launch gate；正式 run 需用户明确启动授权。

## 7. 最小充分测试

| 风险/不变量 | 层级 | 拟测试文件 |
| --- | --- | --- |
| 厂商 commit / 语义配置改变 fingerprint，endpoint / worker 不改变 | unit | `tests/unit/evaluation/contracts/test_sut_identity.py` |
| history 输入无 gold，时间/role/顺序不变，同 N 与真实 shortfall | integration | `tests/integration/evaluation/sut/test_comparison_contract.py` |
| 精确返回 token、日期 / 标签 / 空占位符，daily / AML prompt 字节不变 | unit | `tests/unit/evaluation/metrics/test_context_tokens.py`、`tests/unit/evaluation/model_access/test_context_render_observation.py` |
| IR / QA 独立分母，profile 不混算，失败 generation / attempt 成本不丢 | unit | `tests/unit/evaluation/metrics/test_multi_sut_report.py`、`test_sut_cost.py` |
| 公共 canonical 路径不加载 JiuwenMemory，history/query 跨进程复用 store | integration | `tests/integration/evaluation/control/test_multi_sut_jobs.py` |
| 写入响应丢失后幂等、同 ID 异文冲突 | integration | `tests/integration/evaluation/sut/test_store_receipts.py` |
| 202 后任务、子任务及 late usage 归账，原生降级可见 | integration | `tests/integration/evaluation/sut/test_async_build_observation.py` |
| 模型 retry 不叠乘、一 attempt 一 Gateway 请求 | integration | `tests/integration/evaluation/model_access/test_sut_embedding_client.py` |
| 同 history 双进程互斥、不同 history 并发、lease 恢复 | integration | `tests/integration/evaluation/storage/test_same_history_query_claim.py` |
| Top100 真实返回、部分失败 / overflow 保留 IR、resume 不重复检索 | integration | `tests/integration/evaluation/control/test_multi_sut_jobs.py` |
| replay 精确 query/N 快照与防交换 profile | unit | `tests/unit/evaluation/control/test_qa_cutoff_replay.py` |
| failed store 不删除其他 store 或 active consumer | integration | `tests/integration/evaluation/control/test_multi_sut_lifecycle.py` |
| 固定上游源码 Top100、原生 fallback / packing / 改写保持 | integration | `tests/integration/evaluation/sut/fixed_source_resurface.py`、`fixed_source_mnemotree.py` |
| JiuwenMemory 接入新接口后保留现有 payload / 顺序 / 观察边界 | integration | 复用 `tests/integration/evaluation/sut/test_sut_adapter_observer.py` 并补必要 parity case |

实施后定向测试和全量 unittest 使用根 AGENTS 定义的 `uv_test`，新增 tiktoken==0.12.0 时
同步测试 / 部署依赖。固定源码测试不匹配默认 discover，需在各自固定依赖镜像内显式离线运行；
默认 suite 使用 fake engine，不能冒充固定源码验收。实际执行结果见第 10 节。

## 8. 验收与回滚

- 行为验收：三种 SUT 走同一 canonical 作业/协议链，结果保留来源和 capability。
- 配对验收：相同 selection/query/history/family、evaluation / QA prompt profile 和 Answer/
  Judge；报告全部计划题目、完成率、IR / QA 独立分母，以及共同成功题 paired delta。
- 状态验收：跨进程 query 可访问已封存 history store；crash/retry 不重复写，active consumer
  保护生效；正式、smoke、replay 完全隔离。
- 指标验收：两类指标分别成表。构建 wall 从首 add 发出到真实 completion，内部异步 span
  同 clock domain 计时；search 响应延时与后台尾部完成延时分列。LLM / embedding 的逻辑
  usage、cache hit 和实际 upstream 成本分账，失败和未知用量保留覆盖率。返回文本统一用
  tiktoken==0.12.0/cl100k_base 计数；Answer 上下文在同次渲染记录连续片段，同片段整体编码、
  跨消息片段分别编码求和，不包含 question/system，也不冒充 provider 完整 input usage。
  不裁短上下文；QA overflow 保留 IR。来源缺失为 null + reason，不伪造召回率。
  Runner.execute 必填 observe_answer_input 回调，由 control 在请求前封存和计数；runner
  不反向依赖 metrics / storage，所有调用方一并更新。
- 回滚：本轮删除草案即可；实施后通过旧 sealed release 回滚，新旧 run/schema 不混用。

## 9. 风险与未决事项

无未决开发事项。固定源码补丁与第三方 producer / consumer 装配作为发布镜像的构建输入；
本地契约测试使用 fake service，真实固定源码验收在各自镜像中显式运行。三臂实际模型、
dataset selection、不可变 image / deployment 和容量预算属于正式 run 门禁；这些证据缺失
不阻止开发和 CI，但阻止启动真实测评。

## 10. 本轮结果与启动门禁

- 已完成第一阶段纵切：`mem2-sut-v1` 契约、严格 HTTP client/service、三种 kind 的静态配置、
  evaluator TopN 配置、精确上下文 token 计数、AnswerInput 同次渲染观测、worker 逐 N 真检索、
  同 history query claim 互斥，以及 schema 4 逐 N 结果内容。
- 审查修订已完成：canonical launcher/worker 已接收并验证 `--sut-config` 与
  `--evaluator-config`；Jiuwen 继续使用现有 harness，第三方 kind 进入 HTTP `MemorySUT`
  add/search/status/observations 路径。HTTP 客户端拒绝 TopN 错配、无原因 shortfall 和
  非法 boolean；每个 N 的 retrieval snapshot 在 QA 前原子落盘；IR、QA、cost 使用独立
  mask；报告只输出实际请求 N 的 Recall / Precision / Hit；schema 4 replay 校验 artifact hash。
- JiuwenMemory 当前既有 harness 路径继续工作；第三方服务可经同一 HTTP 契约接入，固定源码
  adapter 及其镜像属于下一实施切片，尚未完成，不能据此启动第三方 run。
- 启动门禁：**BLOCKED**。尚无第三方部署 manifest、有效模型配置、冻结 selection、store
  readiness、模型业务桥测试或真实 smoke 证据，不能启动正式对比。
- proposed experiment：三个独立 SUT run，共享一份只读 selection、相同数据集 Answer/Judge，
  新建各自 store；模型 cache 只按完整 request key 命中，不承诺跨 SUT warm-cache。
- evidence：第 3 节的本仓库文件和上游固定源码。没有 run ID、批准启动命令或运行成功声明。
- 定向回归：2026-11-28 使用根 AGENTS 的 uv / Python 3.11 / 固定 Jiuwen commit 环境，
  105 项相关测试全部通过。
- 全量回归：604 项中 585 项通过、2 failures、4 errors、13 skipped。失败仍只落在仓库原有的
  `aml_adapter` / competition service 缺失、competition rerank fallback 夹具和 LongMemEval
  样本文件缺失，没有出现本切片的定向失败，但不能宣称全量通过。

```bash
uv_test python -m unittest \
  tests.unit.evaluation.model_access.test_task_protocol_registry \
  tests.unit.evaluation.model_access.test_task_protocol_runner \
  tests.unit.evaluation.model_access.test_locomo_refined_protocol \
  tests.unit.evaluation.model_access.test_longmemeval_protocol \
  tests.unit.evaluation.model_access.test_personamem_protocol \
  tests.unit.evaluation.model_access.test_beam_protocol \
  tests.unit.evaluation.control.test_qa_cutoff_replay \
  tests.unit.evaluation.control.test_qa_replay_source \
  tests.unit.evaluation.control.test_identity \
  tests.integration.evaluation.control.test_canonical_launcher -v
```

- 未执行：第三方运行环境安装、固定源码 adapter/镜像、真实模型调用、smoke、正式测评和
  PR 提交。当前服务协议和 worker 调用路径可供第三方镜像接入，但真实三臂启动仍被部署与
  固定源码证据阻塞。

### Jiuwen 三组配置验证结果（2026-11-28）

- 修复 canonical infer 写死为 true、rewrite 字符串未归一、raw 默认 LLM classifier；
  公开第三方 Add 仍使用原始 canonical event，不附带 Jiuwen 控制 metadata。
- 52 项定向回归通过，覆盖三组配置、原生 Schema Add→时间视图 Search、rewrite 输出进入
  tokenizer/embedder、raw Add 保留内容并绕过 LLM/evolver、身份与 HTTP 契约。
- 全量 unittest 611 项：582 passed、2 failures、4 errors、13 skipped。失败类别与前次
  全量相同；无本轮定向失败。之后追加的 A/B 同构建、B 拒绝重复 Add 断言和移除失真
  身份标签，已纳入 52 项定向测试；未重复全量。
- 本地配置已生成但不代表 deployment 已封存。B 的跨 run store 复用已在后续实现，见下节；
  四源 Schema、持久后端 smoke 和正式运行证据以运行清单为准。

### Jiuwen A/B/C 连续测评支持（2026-11-29）

- `run_canonical_eval.py` 新增成对的 `--reuse-result-root`、`--reuse-run-id`；
  `jiuwen-st-rewrite` 缺少二者时直接失败，非 rewrite arm 传入二者也直接失败。
- `memory_store_reuse.py` 新增 canonical history resolver：只接受 terminal source run 的唯一
  成功 history job，校验 source history/job hash、sealed manifest、allocation、Content hash、
  SUT commit 和完整 Add metrics；live 校验 Redis、ES、Milvus 任一非空失败即阻断。
- B history job 写 schema 3 `readonly_reuse` build artifact 和 source artifact hash，不实例化
  `EvalHarness`、不调用 Add、不创建新 store。B query job 在装载 memory config 前恢复 A 的
  Scope 与三后端 locators，然后执行真实 Search/Answer/Judge。
- query business usage 现按 stage 汇总，并分别记录逻辑 token、cache 与非 hit 的真实 upstream
  token、请求数、失败和耗时；顶层报告新增 `query_costs`。B 报告另将 A 已发生的构建成本
  作为 `reuse` inherited cost，避免把“未发生 Add”误报为零成本。
- `canonical_comparison.py` 与 `scripts/compare_canonical_runs.py` 从各 arm 的
  `report.json` 生成双方/三方 JSON + Markdown：先校验 selection、query manifest 与 frozen
  manifest 完全一致，再按 source/family/N 对比 recall、precision、hit、主 QA 指标、
  context token、search/storage/QA 时延和逻辑/upstream token，并输出相邻 arm 差值。
- 新增回归证明 rewrite history reuse 不调用 `EvalHarness`/Add、query 恢复 source
  scope/locators、resolver 接受唯一成功 sealed build、rewrite token 与 upstream token
  分开计数。对比器另有 2 项 unit test；相关 34 项 canonical/reuse、28 项
  evaluator/scheduler 和 2 项基础设施测试通过；评测单元目录 267 项中仅既有
  `longmemeval_s_cleaned_sample60.json` 缺失导致 1 个环境错误，其余通过。
- 运行中预验收发现 Jiuwen 在 layers 关闭时不会创建 `_l1` index/collection，原 inventory
  对所有 tiers 做一次 all-or-nothing 查询，导致真实 L0/L2 数据被 `incomplete`。修复后
  Elasticsearch 的 combined stats 遇到可按 tier 确认的 404 时逐个复测，Milvus 同样跳过明确的
  `collection not found`；测量 source 记录 `missing=N`。权限错误、连接错误及其他异常仍失败，
  且复用要求三个 backend 的现存对象计数均非零。7 个完成 store 复测得到 Redis `2341..3270`、
  ES `695..971`、Milvus `1744..2793` 个对象，均满足复用门禁。
- tier 404 回归、inventory、lifecycle 与 canonical reuse 共 32 项定向测试通过；权限/连接等
  非 404 错误继续保留为 `error`，不会被 optional tier 规则吞掉。
- B 全量复用预检发现 resolver 仍校验旧 observer schema 1，而 A 的 history artifact 已按当前
  `ArtifactObserver.snapshot()` 写入 schema 2。resolver 现直接以共享的当前 schema 常量校验
  `extractions`、`retrievals`、`stages` 三个数组及其计数，不再接受旧 schema；新增
  `stage_count` 不一致回归。定向 reuse 测试 17 项通过，并用 A 的真实产物重新解析全部
  94 个 history：`resolved=94`、`failed=0`、`unique_store_ids=94`。
- C 的首次真实启动暴露 extractor observer 只支持 LLM/entity extractor 的
  `_build_units(candidates, source_units)`，而 raw 的 `KeywordExtractor` 使用公开的
  `extract(units, *, context)`，导致 94 个 history 在 Add 前统一失败。adapter 现按实际
  extractor 接口安装 observer-only 包装；两种边界保持原参数、返回对象和控制流，并写入同一
  schema 2 extraction/stage 证据。新增回归证明 raw 输出不变且 extraction observation 包含
  boundary、source units 和 derived memory units。
- 三组报告的 canonical family 汇总仍保留 raw-family 子组；最终比较器此前用
  `(source, canonical_family, N)` 作为唯一键，BEAM 的 `event_ordering` 与
  `temporal_reasoning` 同属 `temporal_reasoning` 时被误判为重复。比较键现包含
  `raw_family`，Markdown 同时展示 canonical/raw family；这样保留 BEAM rubric 与
  event-ordering 两类主指标的独立分母和分布，不做不安全的跨指标合并。

### Jiuwen A/B/C 正式结果（2026-11-29）

- A、B、C 均使用相同的 94 个 history、390 个 query 和 Top100 请求。A 为
  `infer/schema/temporal=true, rewrite=false`，B 只读复用 A 的 94 套 store 并只开启
  rewrite，C 为 `infer=false` 且关闭 schema、temporal 与 rewrite。
- A/B/C 的 QA 终态分别为 `389/1`（成功/失败）、`387/3`、`388/2`。失败均按用户授权保留：
  A 为 1 个 BEAM Answer 长度截断；B 为 2 个缓存成本校验边界和 1 个 PersonaMem Answer
  截断；C 为 2 个 PersonaMem Answer 截断。没有 history、retrieval 或存储失败。
- 三组各保存 390 个真实 Top100 retrieval snapshot；requested N 统一为 100，A/B/C
  实际出现 75/76/0 个 shortfall，C 全部返回 100。1,170 个 artifact 的 SHA256、实际
  returned count、context token、public search wall 与 storage recall wall 已逐一复算，
  无缺失、无 padding；所有 `event Recall/Precision/Hit` 使用实际返回单元及独立 retrieval
  mask，QA 失败不删除已成功保存的检索结果。
- B 的 94/94 history artifact 为 `readonly_reuse`，`turns=[]`，没有新 Add；A 的当前
  Redis/ES/Milvus live measurement 分别为 2,301–7,995、695–2,361、1,744–6,390 个对象。
  C 在 Milvus flush 后复核 94/94 套独立 store，分别为 388–1,378、194–689、291–1,133，
  所有本应使用的后端均非零。C 的 Add usage 只有 embedding，construction LLM 为 0。
- query cost 从每 job 的 `api_audit.jsonl` 重算，A/B/C 均为
  `observed_query_count=390, unmapped=0, unmatched=0, malformed=0`。A 由
  embedding/answer/judge 组成；B 另含 query_rewrite；C 由 embedding/answer/judge 组成。
  cache hit、实际 upstream token、失败 attempt、缺失 usage 与延迟分别保留，不把逻辑 token
  等同于上游成本。
- 最终比较器以 `(source, canonical_family, raw_family, N)` 分组，避免 BEAM 的
  `event_ordering` 与 `temporal_reasoning` 混算，共输出 35 个完整分组。比较器同时修复
  直接传入 `<run>/experiment` 时丢失 run root 的问题，因此会优先从原始 query artifacts
  和 worker audit 重算成本；新增回归覆盖旧报告 `query_costs={}` 的场景。
- 最终产物为 `work/local-daily-v1/final-comparison.json` 与
  `work/local-daily-v1/final-comparison.md`；当前 JSON SHA256 为
  `250b7a2f827d2cc6f4634214dde698c4507b622c67d5ab1a48434d47547686aa`，
  Markdown SHA256 为
  `96f6df48a4263e1cd2fa70f45a1eba2516a141e84d334bba700ce5d26e50597e`。
- 成本审计按 `(source, canonical_family, raw_family)` 归属 query，避免同一 canonical
  family 的多个 raw family 行各自重复整个大类成本。回归同时检查 raw family 的逻辑 token、
  upstream 请求和 arm 总成本守恒；定向回归 5/5 通过。17 个细分题型行成本已重新计算，
  效果、延迟、arm 总成本和正式 run 产物不变。旧派生报告保存在本地
  `work/local-daily-v1/final-verification/previous-comparison-raw-family/`。
- 完整运行证据与逐小时修复记录在
  `.assistant-artifacts/local-daily-v1-jiuwen-run-checklist.md`；该临时运行材料不进入提交。

### 失败 query 的隔离 QA 恢复（2026-11-29）

- A/B/C 的正式报告保持不可变。失败 query 的恢复使用已校验的 Top100 retrieval snapshot，
  只重跑 Answer/Judge；输出写入 `work/local-daily-v1/failed-query-rerun/`，不得覆盖正式
  query-result、report、store 或 completion marker。
- `run_qa_cutoff_replay.py` 增加显式的失败源 partial replay 门禁：只有同时给出
  `--allow-failed-source` 和至少一个 `--query-id` 时，才接受 `EXPERIMENT_FAILED` 源；
  仍要求 report、query artifact、query execution 和 retrieval artifact 的 count/hash 对齐。
  未指定该选项时，原有“仅接受完整成功 run”的行为必须失败。
- 本批共重跑 6 题：A 的 `instruction_following`；B 的 LongMemEval
  `single-session-user`、LoCoMo `multi_fact_synthesis`、PersonaMem `neutral_preferences`；
  C 的 PersonaMem `ask_to_forget`、`health_and_medical_conditions`。
- 截断题使用隔离配置显式设置输出上限，B 的两个原成本校验失败也以新 request 重跑，避免
  依赖原缓存结果。恢复 manifest 记录源 run、query ID、retrieval SHA256、模型参数、token
  上限和 cache 统计；恢复成功不能改写原 run 的 `failed` 终态。
- 最小测试覆盖：完整成功源继续被接受；失败源在未授权时被拒绝；失败源在显式 partial
  模式下可加载指定 query，且查询子集完整性由 replay CLI 校验。
- 恢复完成：6/6 题 `succeeded`，使用原 Top100 retrieval snapshot，retrieval SHA256 全部
  与源 query execution 一致；正式 A/B/C report、RunStore、store 和 completion marker 未改写。
  A 的 BEAM instruction-following 在 `answer_max_tokens=32768` 下正常 `finish_reason=stop`；
  B 的 LongMemEval single-session-user 评为 1，LoCoMo category 1 与 PersonaMem
  neutral-preferences 评为 0；C 的 PersonaMem ask-to-forget 与
  health-and-medical-conditions 均评为 0。
- 恢复共发生 9 次实际 upstream Answer/Judge 请求，prompt `93,564` tokens、completion
  `2,419` tokens，upstream elapsed 求和 `60,907.569 ms`；逻辑 cache replay token 与
  upstream token 分开记录。A 第一次结果组装暴露 item→event→session 行数不对齐，修复后
  复用已缓存模型输出完成；3 条组装错误日志保存在隔离的 `assembly-history`。
- 定向 replay 回归 12/12 通过。最终统一摘要为
  `work/local-daily-v1/failed-query-rerun/summary.md` 和 `verification.json`。
