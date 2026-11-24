# JiuwenMemory 记忆检索篇：问题怎样找到正确的历史信息

阅读前置：[总览与配置约定](jiuwen-memory-learning-index.md)、[构建篇](jiuwen-memory-construction-learning.md)。

版本依据：2026-11-05 核验的官方 `mem2.0`，提交 `e76828da5b8a67bfa27761cedde54a23de97e5c2`。源码路径以官方仓库根目录为起点；例子是教学示意，不是本次检索日志。

## 1. 第一性原理：找到“像”的内容还不够

用户问“之前那个迁移方案怎么回滚”，引擎必须解决四层问题：

1. **语义正确**：那个方案指什么？“回滚”和“撤销发布”是否相关？
2. **范围正确**：能搜索谁的记忆、哪些项目和空间？
3. **时间正确**：要最新做法，还是某个历史时刻的做法？
4. **呈现合适**：给摘要、要点、全文，还是父事件及证据片段？

因此检索不是一次向量最近邻搜索，而是“理解 -> 多路找候选 -> 取真源复核 -> 融合排序 -> 组织结果”的受约束流程。

最终返回的是证据。上层 Agent/LLM 才负责基于它回答；没有结果时不应由检索器编造答案。

## 2. 查询与结果样本

### 2.1 查询数据长什么样

下面是内部 `RetrievalQuery` 的易读字段示意，不是公共 HTTP 请求的逐字协议；公开 API 会把 `query/context` 等参数转换成此对象：

```json
{
  "text": "之前那个迁移方案的回滚步骤是什么？",
  "top_k": 5,
  "disclosure": "l2",
  "max_tokens": 2000,
  "with_trajectory": true,
  "channels": ["keyword", "vector"],
  "rerank": true,
  "as_of": null,
  "include_archived": false,
  "query_context": [
    "用户：我们在讨论支付服务迁移。",
    "助手：从 PaymentClient 切换到 PaymentGateway。"
  ],
  "extensions": {}
}
```

| 字段 | 意义及作用 |
| --- | --- |
| `text` | 自然语言查询，即“找什么” |
| `top_k` | 最终结果数上限；树查询中父子合计也受它约束，不是每个通道只召回这么多 |
| `disclosure` | 希望以 l0 摘要、l1 要点、l2 全文或 adaptive 预算策略呈现 |
| `max_tokens` | 披露/展开预算；不是 LLM 改写的 max_tokens，也不是数据库读取字数上限 |
| `channels` | 显式选择通道；省略则由配置/Parser 决定，空列表会报错 |
| `rerank` | 当前请求是否要求精排；仍需实际装配 Reranker |
| `with_trajectory` | 是否返回阶段、候选数量、耗时等轨迹 |
| `as_of` | 按知识有效期回溯的时刻，不是事件时间 |
| `include_archived` | 当前查询是否允许归档记录；不等于任意已遗忘内容可见 |
| `query_context` | 调用方提供的近期上下文；内部类型是 tuple，JSON 数组只是示意 |
| `filters` | 字段过滤条件，实际为规范的树形 FilterExpr；样本省略 |
| `schema_temporal` | 实体属性时序视图的可选查询计划；普通查询省略 |
| `hierarchy_kind/role` | 查询哪种树及哪一级节点 |
| `span_start/span_end` | 树节点跨度条件，不应混同普通事件时间字段 |
| `rollup` | 允许叶子/子节点得分上卷到父节点 |
| `expand_depth` | 命中根后展开多少层后代 |
| `extensions` | API 解释保留键后，供特定扩展读取的选项 |

**Scope 不在 RetrievalQuery 内。** 它是另一个显式参数，回答“在谁的范围找”。公开 API 还需要可信安全上下文；query 和上下文中的文字不能自行修改 Scope 或权限。

### 2.2 返回结果长什么样

```json
{
  "items": [
    {
      "unit_id": "migration-runbook-01",
      "score": 0.86,
      "abstract": "支付迁移回滚流程。",
      "overview": "停止新消费者，切回旧路由，验证后恢复。",
      "content": "完整回滚步骤及验证条件……",
      "level": "l2",
      "parent_id": "",
      "system_metadata": {},
      "user_metadata": {"ticket_id": "OPS-42"}
    }
  ],
  "trajectory": [
    {
      "stage": "parse",
      "candidate_count": 5,
      "cost_ms": 12.0,
      "detail": {"rewrite": "used"}
    }
  ],
  "errors": []
}
```

`score` 是当前融合/精排链路的排序数，不是可靠性概率，不能直接解释为“事实 86% 正确”。`abstract/overview/content` 三字段可同时出现，具体填充和截断由 Discloser 决定；`level` 标记本次披露主层级。

`unit_id` 通常是 MemoryUnit ID；Schema Temporal 的正式时间线视图中可变成稳定 Entity ID，不能一律拿它当记忆 ID 调 get。

依据：`retrieval/types.py::RetrievalQuery/RetrievedItem/RetrievalResult`、`common/type_def/retrieval.py::ParsedQuery/ScoredUnit/ChannelError`。

## 3. 标准检索全链路

```text
MemoryAPI.search/recall
  -> 校验、认证授权、确定可见 Scope 和过滤谓词
  -> Engine.recall / profile 选择
  -> PipelineRetriever.retrieve
       1. 校验 top_k、预算、树参数；空 query 短路
       2. QueryParser：清洗、可选改写、分词、关键词/向量/特征/时间窗
       3. 合并用户过滤与系统过滤
       4. 计算每路召回宽度和精排预算
       5. DomainStore 多路召回，回读 MemoryUnit 并复核
       6. Fuser 融合
       7. 截取精排候选预算，可选 Reranker
       8. 可选父节点得分上卷
       9. 阈值过滤 -> 最终 top_k
      10. Discloser 组织内容
      11. 可选树展开
      12. 可选 Schema Temporal 属性视图投影
  -> RetrievalResult
```

这不是说每个选项都默认运行。普通查询走普通链；树和 Schema 等分支有显式开关与查询条件。

依据：`retrieval/retriever_impl/pipeline_retriever.py::PipelineRetriever.retrieve`、`api/memory_api_impl/query_ops.py`、`control/application/query.py`。

## 4. QueryParser 与上下文感知改写

### 4.1 原理、价值与场景

索引里写的是明确名称，而用户常说“那个”“它”。若直接嵌入“它怎么回滚”，向量并不知道“它”是什么；寒暄和长篇转述也会稀释关键词。

改写将当前问题变成简洁、自包含的检索表达，不生成答案。

```text
当前：之前那个迁移方案的回滚步骤是什么？
上下文：支付服务；PaymentClient -> PaymentGateway

改写示意：PaymentClient 到 PaymentGateway 的支付迁移方案 回滚步骤
```

### 4.2 数据与代码流

```text
公共 Context.extensions["query_context"]
  -> API 校验 list/tuple[str]，转换为内部 tuple
  -> RetrievalQuery.query_context
  -> SimpleQueryParser.parse
       sanitize 当前 query
       -> 取最近 5 段上下文，合计末尾最多 8192 字符
       -> LLM 严格 JSON 改写
       -> rewritten
       -> tokenizer / feature extractor / embedder
       -> ParsedQuery
  -> 召回和 Reranker 使用 rewritten
```

系统**不自动读取 session 历史或消息表**。调用方需要决定哪些近期上下文相关且已获授权。

改写返回两种合法语义：

```json
{"rewritten": "支付迁移 回滚步骤"}
```

```json
{"rewritten": null}
```

null 表示当前只是“谢谢，知道了”等无检索意图，后续召回短路。非法 JSON、缺字段、空串、超长输出或模型异常则回退清洗后的原 query，不等同于无意图。

### 4.3 如何开启

```yaml
query_parser:
  default:
    target: simple
    params:
      llm: default
      tokenizer: default
      embedder: default
      feature_extractor: default
      rewrite_enabled: true
```

还需真实 LLM。调用侧传 `Context.extensions["query_context"]`；直接构造内部 RetrievalQuery 时使用 `query_context` tuple，不要把内部字段名机械当成所有外部入口的顶层参数。

### 4.4 设计边界

改写只改变软召回和精排信号，不改 Scope、权限、filters 或 as_of。普通事件时间窗仍从清洗后的原始 query 规则解析，不接受 LLM 随意生成新的时间约束。

一次 Parser 调用至多做一次改写，但跨空间或多模态请求可能调用多个 Parser，所以一次外部搜索不保证只发一次改写模型调用。

依据：`retrieval/query_parser_impl/simple_query_parser.py`、`api/memory_api_impl/query_ops.py`、`docs/features/retrieval/F08-query-rewrite.md`。

## 5. 权限、字段过滤和双时间约束

### 5.1 第一性原理与例子

相关性只决定“像不像”，不能决定“能不能看”。用户 A 的资料即使与用户 B 的问题完全相关，也不应该被 B 搜到。

时间同样重要：

```text
问题 A：2026 年 10 月 18 日发生了什么？
问题 B：站在 2026 年 10 月 18 日，系统当时知道服务在哪里？
```

A 按事件时间筛选；B 按知识有效期回溯。这两个问题可以得到不同记录。

### 5.2 数据与代码流

```text
可信身份/Scope/空间成员事实
  -> API 生成授权和范围约束
用户 FilterExpr + 系统 lifecycle/as_of/event-time 谓词
  -> AND 包裹，保留用户 OR 子树
  -> 下推各召回后端
  -> 回读真源再复核
  -> 有效候选再参与最终结果选择
```

先过滤再截断非常重要：否则大量无权或过期候选先占满 top-k，最后删掉它们会造成“库里有答案却返回不足”。

### 5.3 如何配置或请求

普通过滤没有一个“全局开启筛选”开关，依靠正确 Scope、安全配置和请求条件：

| 要求 | 输入 |
| --- | --- |
| 搜自己的/某个获准空间 | 可信 Scope、安全上下文及空间事实 |
| 只看某业务标签 | 使用规范 FilterExpr 指定 tags/user_metadata 等 |
| 回到某个知识时点 | `as_of` |
| 事件发生时间窗 | 普通 Parser 从 query 规则提取；内部 ParsedQuery 为 time_from/time_to |
| 包含归档记忆 | 调用 `include_archived=true`，仍受其他规则约束 |

### 5.4 必须知道的时间边界

知识有效期通常是半开区间 `[t_valid, t_invalid)`。未填写 `t_invalid` 表示开放有效期，不应因索引缺值而被误排除。

普通事件窗对未知 `t_event` 采取保守保留，而不是一律过滤；源码用未知时间哨兵与 OR 条件配合后置复核。因此自然语言里带一个日期，不保证结果全部具有该日的精确事件时间。

`include_archived` 不意味着 FORGOTTEN 内容会复活，当前查询与历史回溯也不是同一条生命周期规则。若旧版本已经从普通检索索引物理移出，仅知道 as_of 参数并不保证所有后端仍能召回它；必须检查保留和索引治理策略。

依据：`retrieval/retriever_impl/pipeline_retriever.py`、`common/type_def/memory_filter.py`、`common/type_def/memory.py::T_INVALID_OPEN/T_EVENT_UNKNOWN`、`docs/features/retrieval/F03-metadata-filtering.md`。

## 6. 多路召回：关键词、向量与图各找什么

### 6.1 关键词召回

**原理与价值：** 真实名称、代码标识、工单号通常需要精确词项匹配。“PaymentGateway”不应轻易被语义相近但不同的系统替代。

**例子：** 查询“OPS-42 回滚”，全文索引优先找到包含该工单号的记录。

```text
ParsedQuery.keywords
  -> KeywordRecaller.recall
  -> FulltextStore.search(TextQuery)
  -> 按 unit_id 聚合 chunk/层记录
  -> ScoredUnit
```

外部 Elasticsearch 使用 BM25 相关性；内存全文实现是词重叠模拟，不是完整生产 BM25。

默认具备 keyword。中文应核实 tokenizer，例如配置 `tokenizer.default.target=jieba`，并保证写入和查询口径一致。只换查询分词、不重建已有索引，不保证兼容。

依据：`storage/domain_store_impl/keyword_recaller.py`、`storage/fulltext_impl/in_memory_fulltext_store.py`、`storage/fulltext_impl/elasticsearch_fulltext.py`。

### 6.2 向量召回

**原理与价值：** 用户问题和正文未必使用相同词。语义向量把近义表达放到较近的数字空间。

**例子：** “如何撤销这次发布”召回“回滚步骤”，即使二者词面重合较少。

```text
query 文本
  -> 与写入侧共享 Embedder
  -> query.vector
  -> VectorStore ANN 搜索
  -> 多 chunk 命中按 unit_id 取最高分（MaxP）
  -> ScoredUnit
```

ANN 即近似最近邻查找；MaxP 即多个片段命中同一条记忆时取最强证据，不把它们算成多条记忆。

`globals.vector_enabled=true` 默认打开，但默认 hashing 不是真正语义模型。必须配置真实 Embedder、相同向量维度和相容度量；写入和检索不能使用不同模型空间。

依据：`storage/domain_store_impl/vector_recaller.py`、`construction/index_builder_impl/vector_index_builder.py`。

### 6.3 图召回

**原理与价值：** 有时需要顺关系找内容，而不是只看当前句子。事故、修复和验证可能分成不同节点。

**例子：** 从“证书失效故障”节点沿关系找到“权限修复步骤”和“reload 验证结果”。

```text
关键词/实体种子
  -> GraphStore 查种子
  -> BFS 多跳遍历
  -> 关联记忆节点候选
```

BFS 是逐层遍历：先找一跳邻居，再找两跳邻居。它不是 LLM 的任意多跳推理保证。

需要 `graph_enabled=true`、GraphStore 和已实际写入的节点/边。默认打开图能力不代表图非空；普通 add 不自动执行 ASSOCIATE。空图返回空候选，不影响其他通道。

依据：`storage/domain_store_impl/graph_recaller.py`、`construction/evolver_impl/orchestrating_evolver.py::_persist_graph`。

### 6.4 如何选择通道

普通单次请求可以指定 keyword/vector/graph 的子集，或省略使用默认建议。**枚举中存在 ENTITY/TEMPORAL，不代表默认已经装配两个独立召回器。** 当前实体扩展在 keyword L2 内部，普通时间限制主要通过过滤，不能按枚举名称推断实际链路。

## 7. 实体关联扩展：由命中的记忆找到同实体其他记忆

### 7.1 原理、价值与例子

两条正文可能不共享足够多关键词，但谈的是同一个人或项目：

```text
u1：支付服务使用杭州区域。entities=["晨星项目"]
u2：发布回滚必须先暂停消费者。entities=["晨星项目"]
query：杭州区域
```

先命中 u1，再沿共同实体找到 u2，可能帮助补全背景。这是扩展召回，也可能引入无关内容，所以需要频率抑制和候选上限。

### 7.2 数据与代码流

```text
KeywordRecaller 的 L2 全文 batch1
  -> 从命中记录 metadata.entities 取实体明文
  -> 同写入侧归一化 + sha256
  -> EntityStore 找关联 memory_ids
  -> 过滤已命中 ID
  -> 按实体 IDF 贡献评分
  -> 预筛至最多 20 个扩展候选
  -> 回读真源并过滤
  -> 与 batch1 取 MaxP 合并，限制 top_k
```

IDF 在这里体现“过于常见的实体区分力低”。例如“公司”关联上千条记录，不能和一个只关联两条记录的具体项目获得同样扩展权重。

### 7.3 如何开启与边界

配置见构建篇实体索引段：`entity_enabled=true`、EntityStore 和上游 entities 缺一不可。默认关闭。该能力不自行对 query 执行 NER，也不在普通抽取漏 entities 时自动补抽。

扩展是 **keyword L2 内部** 的第二批候选，不是可独立选的 ENTITY 路；L0/L1 不做同样扩展。batch1 已达到当前召回 top_k 时可跳过扩展。

hash 归并是规范化后的精确匹配，“Alice”和“爱丽丝”不会自动合并。它与 Schema Resolver 的 canonical 实体身份统一是两套职责不同的机制。

依据：`storage/domain_store_impl/keyword_recaller.py::_expand_by_entities`、`construction/index_builder_impl/entity_index_builder.py::EntityLinkService`、`docs/features/retrieval/F06-entity-recall-channel.md`。

## 8. 分层召回：从正文、要点或摘要都能找到同一条记忆

### 8.1 原理、价值与场景

长文中的局部细节可能适合细粒度问题，摘要更适合主题性问题。只索引正文，用户问整体主题时可能被细节稀释；只索引摘要，又会丢具体参数。

**例子：** “支付迁移总体结论”可能命中 L0；“停消费者后是否先回切路由”可能命中正文 chunk。

### 8.2 数据与代码流

```text
关键词 L2 / L0 / L1
向量   L2 / L0 / L1
  -> 同一个 unit_id 的多个索引入口
  -> layered_merge：同逻辑通道内取 MaxP
  -> 跨 KEYWORD/VECTOR/GRAPH 通道融合
```

**不能把六个物理入口当成六种独立共识。** 同一条记忆既有 L0 又有 L1，不应因此平白得到三次关键词投票。

### 8.3 如何开启

构建端生成 L0/L1、写入相应端口，检索端保持 `layers_index_enabled=true`。默认支持分层入口，但只有空 layers 时不会产生额外有效候选。

不能只开检索层开关而不做构建标注；更不能混用不同 embedding 维度或把不同方向的距离分数直接 MaxP。

依据：`storage/store_manager_impl/composite_store_manager.py`、`storage/domain_store_impl/composite_domain_store.py`、`retrieval/fuser_impl/layered_merge.py`。

## 9. 候选回读与三种存储检索路径

### 9.1 原理与价值

搜索引擎返回的通常是 ID 和分数；完整事实、有效期、来源和权限属性在记忆本体里。回读真源后才能可靠复核，也能发现搜索结果已陈旧或原记录已删除。

不同存储可能一次就返回本体，或内置融合；不必强迫所有后端拆成相同数量的请求。

### 9.2 三种路径

| `preferred_retrieval_pipeline` | 调用流 | 谁做融合 |
| --- | --- | --- |
| recall_get_rank | recall 得 ID -> get 本体 -> 复核 -> fuse | Retriever |
| recall_and_get_rank | recall_and_get 得本体 -> 复核 -> fuse | Retriever |
| retrieve | DomainStore.retrieve 内部召回/取本体/融合 -> Retriever 再复核 | DomainStore 按注入 Fuser |

它们表达数据访问职责，不是三种不同记忆算法。内置默认是 recall_get_rank。

### 9.3 如何配置

```yaml
store_manager:
  default:
    target: composite
    params:
      domain_stores:
        default:
          kv_store: default
          preferred_retrieval_pipeline: recall_get_rank
          keyword_recaller: keyword
          vector_recaller: vector
          graph_recaller: graph
          keyword_l0_recaller: keyword_l0
          keyword_l1_recaller: keyword_l1
          vector_l0_recaller: vector_l0
          vector_l1_recaller: vector_l1
```

修改嵌套数据面配置时，应完整保留所用的 recaller 引用。写入构建器和检索器必须选同一数据面/端口，不能一边写 default、一边读另一套空库。

依据：`retrieval/retriever_impl/pipeline_retriever.py::retrieve`、`common/type_def/retrieval.py::RetrievalPipeline`、`config/defaults.py`。

## 10. 融合：把不同找法得到的候选排成一份名单

### 10.1 原理与场景

关键词分数和向量分数不在同一个量纲上，不能简单相加。RRF 只比较“在哪个通道排第几”，避免直接比较原始分值。

```text
关键词：A 第 1，B 第 2
向量：  B 第 1，C 第 2

B 在两路都靠前，融合后可能排在前面。
```

普通 RRF 的每通道贡献为 `1 / (k + rank)`，再跨独立通道相加；`k` 是平滑常数，不是最终 top_k。

### 10.2 数据与代码流

```text
每路已物化、已复核候选
  -> 分层按通道归并
  -> Fuser.fuse
  -> unit_id 去重后的排序列表
  -> 附带 ChannelEvidence：通道、名次、原分、贡献
```

### 10.3 可选实现及配置

| target | 主要思想 | 适用提醒 |
| --- | --- | --- |
| rrf | 用名次融合 | 默认，适合原分数不可直接比较 |
| weighted_rrf | 不同通道赋不同权重 | 需要用数据验证权重 |
| score_max | 按实现约定取分数最大信号 | 先理解原分数口径及实现边界 |
| BM25_scored_fuser | 对候选正文重新算词法相关信号并参与融合 | 不是替代全文后端建库；注意 target 大小写 |

```yaml
fuser:
  default:
    target: rrf
    params:
      k: 60
```

只改融合算法不会增加召回库中根本没有的候选。它也不是神经网络精排，不能修复所有 query 理解错误。

依据：`retrieval/fuser_impl/rrf_fuser.py`、`weighted_rrf_fuser.py`、`score_max_fuser.py`、`bm25_scored_fuser.py`、`layered_merge.py`。

## 11. 超采样、精排与阈值：召回宽度和返回数量分开

### 11.1 第一性原理

只找最终 5 条候选，可能把真正相关的第 6 条永远挡在门外；但把一万条都交给重模型精排，延迟和费用又不可接受。因此先宽召回，再控制精排预算，最后返回少量结果。

### 11.2 一个具体计算例子

默认参数下，如果 `top_k=5`：

```text
每路召回宽度 = max(5 × 4, 60) = 60，再受 recall_max=100 限制
精排候选预算 = max(rerank_max=60, top_k=5) = 60
最终返回 <= 5
```

多个通道可以先合并出更多候选，融合后再限制精排预算。top_k 很大时也可能受 recall_max 限制，结果不足不是必然会自动补足。

### 11.3 数据与代码流

```text
Fuser 结果
  -> 截取 budget_n
  -> query.rewritten + 每条 unit.content
  -> Reranker.rerank
  -> 按精排分重排
  -> 可选父节点上卷
  -> apply_threshold
  -> [:top_k]
```

### 11.4 如何配置

```yaml
globals:
  rerank_enabled: true
retriever:
  default:
    target: pipeline
    params:
      reranker: default
      query_parser: default
      fuser: default
      discloser: default
      over_fetch_factor: 4
      over_fetch_floor: 60
      recall_max: 100
      rerank_max: 60
      min_score: 0.0
      min_score_ratio: 0.0
      min_score_ratio_uncalibrated: 0.0
      min_results: 0
reranker:
  default:
    target: api
    params:
      reranker_base_url: https://rerank.example.invalid/v1/rerank
      reranker_model: REPLACE_WITH_MODEL
      reranker_api_key: REPLACE_WITH_SECRET
```

API 地址是占位符，真实服务的 URL、返回协议和 `reranker_dialect` 应与实现匹配；本地还可选择 bge_reranker。默认 overlap 只是词重叠。

内部请求 `rerank=true` 不能代替装配 Reranker。公共 search 没有把所有内部选项都平铺暴露，切勿直接添加不存在的顶层参数。后端不可用的可识别 BackendError 会留下降级轨迹并保留原排序；不是所有任意异常都承诺吞掉。

默认 policy 表中虽有 `rerank.enabled`，标准检索器当前不读取它。要控制实际精排，使用这里的 `globals.rerank_enabled` 和实际请求/装配链，不要仅修改 policy 同名键。

绝对阈值只在当前实现视作已精排/校准的路径适用；这不是统计学意义的概率校准保证。未精排路径不应拿 RRF 的小分值直接套语义精排阈值。默认相对阈值关闭，避免最高分变化误杀尾部候选。

依据：`retrieval/retriever_impl/pipeline_retriever.py::retrieve/apply_threshold`、`common/reranker/reranker_impl/api_reranker.py`、`bge_reranker.py`、`overlap_reranker.py`。

## 12. 渐进披露：找到之后，给多少信息

### 12.1 原理、价值与例子

找到 20 段相关历史，不代表都应该全文送给回答模型。摘要有利于控制上下文，全文有利于保留条件、数字和否定。披露器在预算和证据完整性之间做选择。

```text
问题：之前是否做过支付迁移？
可先看 L0：支付服务已迁到杭州。

问题：停消费者和回切路由哪个先做？
需要 L1/L2：明确步骤顺序和前提条件。
```

### 12.2 数据与代码流

```text
排序后的候选 + 已回读 MemoryUnit
  -> Discloser.disclose
  -> 优先用 unit.layers.l0/l1，缺失时用规则替代
  -> 预算/截断
  -> RetrievedItem.abstract / overview / content / level
```

### 12.3 如何开启真正的预算自适应

```yaml
discloser:
  default:
    target: structured
```

调用选择 `disclosure=adaptive` 并设置 `max_tokens`。

**默认是 truncating，不是 structured。** 默认 truncating 对 ADAPTIVE 确定性采用 L0 语义，不是动态地在三层之间求最优。structured 实现才按预算进行分层升级和内容组织。

这些预算主要是披露估计，不是数据库 I/O 上限。特别是默认 truncating 即使标记 L0，仍在 `content` 返回完整正文，且不按 max_tokens 严格裁剪全文。调用者仍需按 `level` 选 abstract/overview/content 并按自己的模型预算控制注入，不能仅看 level 就认为响应已变短。

依据：`retrieval/discloser_impl/truncating_discloser.py`、`structured_discloser.py::_adaptive_disclose`、`retrieval/types.py::RetrievedItem`。

## 13. 文档模式检索：搜的是 SQLite，不是逐个读 Markdown

### 13.1 原理与场景

Markdown 是人类视图；机器仍需要全文/向量检索和结构字段。因此文档模式统一由 ShadowRecaller 查影子索引。

**例子：** 用户手动改了 USER.md 的偏好，Runtime 看门狗同步后，新的查询从 Shadow 读到更新结果，而不是在每次 search 时解析 USER.md。

### 13.2 数据与代码流

```text
PipelineRetriever 文档模式
  -> 补入 DOCUMENT 通道
  -> ShadowRecaller
       FTS5 全文命中
       + 可选 sqlite-vec 向量命中
       -> 内部 RRF 合并
  -> shadow.get_units 回读完整 MemoryUnit
  -> 标准过滤、融合/精排、披露
```

两路原始分数方向和量纲不同，所以内部用 RRF，而不是简单取原分数最大。

### 13.3 如何开启与边界

沿用构建篇的 `write_document=true`、document Constructor、Markdown/Shadow 端口配置；不需要伪装成普通 fulltext/vector 多库路径。缺少 sqlite-vec 或 Embedder 时只有全文能力。

当前代码会在文档模式补入 DOCUMENT，即使调用方显式 channels 未包含它也可能被补入；不要把显式 `channels=["vector"]` 理解为文档模式一定只查普通向量端口。

文档检索对 session 的范围与点查/list 不完全相同，支持跨会话召回；项目收窄采用其专用规则。不能用“某条不在当前 list 中”直接推断它不应被 search 命中。文档模式也不能假定具备普通 L0/L1 多表、实体扩展和图的所有相同组合。

依据：`storage/domain_store_impl/shadow_recaller.py`、`storage/shadow_impl/sqlite_shadow_index.py`、`retrieval/retriever_impl/pipeline_retriever.py`、`docs/features/storage/F08-document-memory.md`。

## 14. TIME 树的上卷与展开

### 14.1 原理、价值与例子

用户问“上周迁移阶段有哪些关键活动”，正文命中的可能只是一次验证日志。上卷把相关子节点的信号带到整体活动；展开则把父摘要的证据细节带回来。

```text
命中 Snapshot：错误率验证通过
  -> rollup：让对应 TimeSpan/Scene 成为候选
  -> 选中父活动
  -> expand：返回父摘要及相关子证据
```

上卷和展开方向相反：上卷是“由细节找到概览”，展开是“由概览查看细节”。

### 14.2 数据与代码流

```text
普通召回/精排
  -> rollup_candidates（MaxP 得分传播）
  -> 阈值 / 选根
  -> prepare_expansion
  -> complete_expansion：BFS 读取后代
  -> 按统一 top_k 和内容预算选择父子
```

结构异常如缺节点、环、不可见后代，会跳过相应分支并记录诊断；查询是只读操作，不会修复坏树。

### 14.3 如何开启

首先完成构建篇的 TIME 总开关和建树。公共 search 在总开关打开时有 TIME/time_span、rollup=true、expand_depth=1 的接口预设；内部 `RetrievalQuery` 自身默认仍是无树、rollup=false、expand_depth=0。

显式查询字段含义：

| 字段 | 例子 | 作用 |
| --- | --- | --- |
| hierarchy_kind | time | 查询 TIME 结构 |
| hierarchy_role | time_span | 选择父层级 |
| rollup | true | 允许子信号提高父候选 |
| expand_depth | 1 | 向下展开一级 |
| top_k | 10 | 最终父子合计最多 10 条 |
| max_tokens | 2000 | 展开/披露共同使用的内容预算 |

没有有效父树时不自动回退成普通搜索。关闭树功能时公开 API 会清除相应树语义；开启后可显式 False/0 覆盖上卷/展开。不要在没有树数据时只开策略并期待结果不变。

依据：`retrieval/retriever_impl/hierarchy_rollup.py`、`retrieval/expansion.py`、`common/type_def/hierarchy_query.py`、`api/memory_api_impl/query_ops.py`、`docs/features/common/F08-memory-tree.md`。

## 15. Schema Temporal：按实体组织属性时间线

### 15.1 第一性原理

普通检索可能找到三条居住地记录，却不知道用户要“当前”“某时点”还是“变化历史”。Schema Temporal 在已构建的实体属性上生成明确的只读时间视图。

```text
陈静：
2026 年 1 月：居住北京
2026 年 8 月：搬到杭州

latest：最新记录是什么？
snapshot：站在某个事件时点，之前最近的状态是什么？
history：有哪些变化记录？
range：哪些属性事实与某段事件时间重叠？
```

这些模式选择记录，不等于证明现实中状态连续保持；snapshot 按已存事件锚点选择此前最近记录，而不是凭空补出状态持续区间。

### 15.2 数据与代码流

```text
普通检索先形成结果
  -> SchemaTemporalPipelineExtension.apply
  -> 解析显式 schema_temporal 或自动时间意图
  -> SchemaTemporalSearcher：
       Entity 与 Property 双路找候选
       -> 按 canonical Entity 聚合属性
       -> 加载属性时间线
       -> knowledge-time 可见性过滤
       -> latest/snapshot/history/range 事件选择
       -> 属性相关性筛选、邻居扩展、可选精排
  -> 格式化每个实体的时间线
  -> 必要时加入 Source 原文保底
  -> SchemaTemporalRetrievalResult
```

它不把“时间线”作为新的永久 MemoryUnit 落盘，而是在查询时拼装。正式 items 通常每个 Entity 一条；`unit_id` 是 Entity ID，并用 `retrieval_view=schema_temporal_entity` 标记。

### 15.3 查询计划字段解释

| 字段 | 意义 |
| --- | --- |
| mode | latest / snapshot / history / range |
| knowledge_as_of | 系统在何时认为某属性记录有效 |
| event_at | snapshot 的事件时点，必填 |
| event_from/event_to | range 的事件区间，至少有一个边界 |
| property_names | 只选择指定属性名，必须与 Schema 一致 |
| include_undated | 是否保留无事件时间的属性 |
| include_archived | 时序视图是否纳入允许的历史/归档版本 |
| fallback_policy | 时间筛选为空时是否明确允许 full_timeline 回退 |
| entity_limit/per_entity_limit | 实体与每实体属性载入上限 |

latest/history 默认保留无事件时间属性；snapshot/range 默认不保留，避免把无日期事实强行放入某个事件时点。

### 15.4 如何开启

先完成构建篇 Schema 属性写入，再开启：

```yaml
globals:
  schema_temporal_enabled: true
retriever:
  default:
    target: pipeline
    params:
      reranker: default
      query_parser: default
      fuser: default
      discloser: default
      schema_temporal_auto_enabled: false
      schema_temporal_source_fallback_enabled: true
      schema_temporal_source_policy: missing_or_incomplete
```

调用时的 extension 示例：

```json
{
  "schema_temporal": {
    "mode": "range",
    "event_from": "2026-08-01T00:00:00+08:00",
    "event_to": "2026-09-01T00:00:00+08:00",
    "property_names": ["residence"],
    "include_undated": false
  }
}
```

公共调用把上述字典放进 `Context.extensions`；内部也可设置 typed `RetrievalQuery.schema_temporal`。`residence` 是示意，需替换为实际 Schema 属性。若希望规则检测到时间意图后自动走 range 分支，再设 `schema_temporal_auto_enabled=true`。

只开启装配开关、却不传计划且不开自动分支，不会让所有查询都变成时序视图。只有原文、没有 Property 时，也不会自动在检索阶段补做 Schema 抽取。

### 15.5 与普通时间过滤的区别

普通事件窗用于筛候选；Schema 时序视图还负责**按实体/属性分组与时间选择**，保留年/月精度区间，并组织成结构化时间线。两者都要区分知识时间和事件时间，但不能用一个 as_of 同时代替二者。

Source fallback 是找回已存原文，不是模型生成缺失属性。时序扩展失败可返回普通结果及结构化错误；调用方应检查 errors，不能仅凭返回非空判断已得到时间线。

依据：`retrieval/schema_temporal/pipeline.py`、`retrieval/schema_temporal/searcher.py`、`retrieval/schema_temporal/model.py::TemporalEntity/SchemaTemporalQuery`、`retrieval/schema_temporal/query.py`、`storage/_schema_property_index.py`。

## 16. 多模态检索：原生文本、视频片段与事件三分支

### 16.1 原理、价值与场景

视频的局部证据和全局事件适合不同问题：

```text
“哪里展示了修复权限？” -> CLM 片段
“整次排障流程是什么？” -> ELM 事件
“与排障相关的工单说明？” -> 原生文本
```

把三者并行查询再融合，可避免只靠全片摘要或只靠局部片段。

### 16.2 数据与代码流

```text
MultimodalRetriever.retrieve
  -> native：排除视频源的原生记忆
  -> multimodal_clip：modal_type=multimodal 且 memory_level=clm
  -> multimodal_event：modal_type=multimodal 且 memory_level=elm
  -> 三路各调用 base_retriever
  -> 按 unit_id 跨分支 RRF
  -> 最终 top_k
```

内部多通道融合与这里的跨分支融合不是同一个层次。

### 16.3 如何开启与边界

```yaml
retriever:
  multimodal:
    target: multimodal
    params:
      base_retriever: default
      clip_top_k: 10
      event_top_k: 10
      rrf_k: 60
```

必须让 Engine/profile 实际引用 multimodal，不是仅声明一个没人使用的实例；构建侧也要已写出 CLM/ELM。完整接线见官方 `examples/config_multimodal.yml`。

该实现不支持 rollup、expand_depth 或 hierarchy_kind 的树查询组合，会显式拒绝。不能把 CLM/ELM 当成 TIME 树。开启 query rewrite 时三分支可能分别调用 LLM；预算不能只按一次 Parser 估算。

各分支失败有降级记录，但该包装器当前没有完整合并所有子结果的 `errors` 列表；不能用最终 errors 为空推断三路全部健康，应同时检查分支轨迹。

依据：`retrieval/retriever_impl/multimodal_retriever.py`、`examples/config_multimodal.yml`。

## 17. 多空间与 profile：在哪找、用哪套算法，分开理解

### 17.1 原理与例子

“搜索项目共享知识”和“使用视频处理算法”是不同选择：

| 问题 | 负责机制 |
| --- | --- |
| 当前用户有权搜哪些空间？ | 认证授权、空间成员事实、群体记忆 |
| 当前请求用哪套 Extractor/Retriever/IndexBuilder？ | MetadataPipeline profile |

例如用户可以有权搜索项目 A，但应该用文本 Retriever，而不是因为来自某个项目就自动用视频 Retriever。

### 17.2 数据与代码流

```text
权限侧：身份 + 空间成员 + coords
  -> 可读空间集合
  -> 每空间检索
  -> 跨空间选择/结果组织

profile 侧：extensions[route_key]，或必需等值 filters
  -> MetadataPipeline.select_for_recall
  -> PipelineBinding.retriever
```

默认 `route_key=memory_type`，视频示例显式用 `pipeline`。写入侧从 `system_metadata[route_key]` 选 profile，查询侧优先 extensions。它不会自动理解内容并猜该用哪套算法。

### 17.3 如何开启与边界

群体记忆配置见构建篇，不能只配 Router 省掉空间权限。profile 需要声明 `pipeline.default.target=metadata`、profiles、routes 和 fallback，并在 Engine 中真正接入。

Unknown profile 可以回到已配置 fallback 并记录 warning；这不是权限放宽许可。跨空间检索也可能产生多个基础查询，所以模型调用和预算不能按单空间链路简单计算。

依据：`control/pipeline_impl/metadata_pipeline.py`、`api/memory_api_impl/query_ops.py`、`control/collective/`、`docs/features/control/F07-collective-memory-design.md`。

## 18. 轨迹与降级：怎样知道为什么没找对

### 18.1 第一性原理

同样是“没有正确答案”，可能是没抽取、没建索引、问题没消解、候选被过滤、精排丢失或返回摘要太短。只看最终文本无法区分原因。

### 18.2 观察数据

请求 `with_trajectory=true` 后，可检查：

| 阶段 | 主要关注点 |
| --- | --- |
| parse | rewrite 是 off/used/fallback/no_intent；fallback 原因 |
| recall | 各物理入口的候选数、所用 pipeline、通道失败 |
| fuse | 选择的融合策略和候选规模 |
| recheck | 物化及过滤后的候选 |
| rerank | 是否实际执行，是否缺实现或后端不可用 |
| threshold | 使用哪种分数规则，删掉多少候选 |
| disclose | 披露层、预算、是否为树展开准备 |
| rollup/expand/schema_temporal | 高级分支是否进入及完整性 |

`RetrievalResult.errors` 不依赖轨迹开关，应始终检查。轨迹里各路 recall 可能记录的是整段并发召回耗时，不可把每路耗时直接相加当作总耗时。

日志为保护隐私不会完整记录 query、上下文和模型输出；调试应使用获准的输入和受控观察机制，不应为方便而把用户历史全量打到生产日志。

### 18.3 一个排查顺序

```text
先确认库中是否有正确 MemoryUnit
  -> 再确认 Scope、时间与过滤
  -> 再看该 unit 是否进入任一召回路
  -> 再看融合/精排是否保留
  -> 最后看披露是否保留答案细节
```

比如“回滚步骤顺序错了”，先检查构建时是否丢掉先后条件；如果正文正确、只是 L0 过短，就应调整披露，而不是盲目提高向量 top_k。

依据：`retrieval/types.py::TrajectoryStep/RetrievalResult`、`retrieval/retriever_impl/pipeline_retriever.py::record_step`、`retrieval/retriever_impl/multimodal_retriever.py`。

## 19. 把构建与检索配对起来

| 想获得的效果 | 构建前提 | 检索前提 |
| --- | --- | --- |
| 跨表述找到相同知识 | 正确正文、真实 embedding | 同一向量空间、vector 通道 |
| 用户偏好不混入助手建议 | agent_llm 的角色和抽取规则 | 正确用户范围，避免跨人召回 |
| 不把旧事实当最新 | 版本关系、有效期、正确生命周期 | 当前态过滤；回溯时有历史可读路径 |
| 同实体关联记忆 | 上游 entities + 实体反向索引 | keyword L2 实体扩展 |
| 按对象看变化历史 | Schema Property、canonical identity、时间精度 | Schema Temporal 计划 |
| 概览命中后看细节 | 非空 L0/L1 或有效父子树 | 分层召回/披露，或树上卷/展开 |
| 手工修改笔记后可搜 | Markdown/Shadow 同步 | DOCUMENT 数据面 |
| 回忆视频内容并定位证据 | CLM/ELM 与媒体定位信息 | multimodal Retriever |
| 团队共享、私人不泄露 | 正确归属和空间成员事实 | 可信权限过滤、多空间检索 |

记忆效果不是单个检索开关决定的。优先检查“输入信息是否保留、存储和索引是否正确、当前查询是否走了正确路径”，再讨论模型、阈值和预算调优。
