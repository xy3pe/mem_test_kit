# JiuwenMemory 记忆构建篇：历史信息怎样变成可检索记忆

阅读前置：[总览与配置约定](jiuwen-memory-learning-index.md)。配套：[检索篇](jiuwen-memory-retrieval-learning.md)。

版本依据：2026-11-05 核验的官方 `mem2.0`，提交 `e76828da5b8a67bfa27761cedde54a23de97e5c2`。所有源码路径相对官方仓库根目录；例子是教学示意。

## 1. 构建不只是保存聊天记录

构建阶段需要回答六个问题：

1. 输入是什么，如何转成统一文本和资产引用？
2. 什么值得记，是否需要把省略句变成独立事实？
3. 这是事件、偏好还是操作经验？
4. 它是新增、重复、补充，还是推翻旧事实？
5. 保存在哪里，怎样保留来源、时间和权限边界？
6. 怎样建立索引，让以后能找回来？

本篇先解释数据，再依次介绍输入处理、抽取、演进、索引和高级构建。每项均按“原理与价值 -> 场景例子 -> 数据与代码流 -> 开启方法 -> 边界”展开。

## 2. 一条记忆到底长什么样

### 2.1 普通记忆样本

下面是便于阅读的 JSON 示意，表达 `MemoryUnit` 字段含义，不是官方序列化协议的逐字复制：

```json
{
  "id": "memory-region-02",
  "scope": {
    "org": "demo-org",
    "space": "",
    "user": "alice",
    "agent": "assistant",
    "session": "session-02"
  },
  "tier": "semantic",
  "segments": [
    {
      "content": "支付服务已迁到杭州，北京实例已下线。",
      "source": "text",
      "assets": []
    }
  ],
  "layers": {
    "l0": "",
    "l1": ""
  },
  "source_ref": "message-02",
  "provenance": ["message-02"],
  "supersedes": "memory-region-01",
  "temporal": {
    "t_message": "2026-10-20T09:00:00+08:00",
    "t_event": "2026-10-20T00:00:00+08:00",
    "t_ingest": "2026-10-20T09:01:00+08:00",
    "t_valid": "2026-10-20T09:01:00+08:00",
    "t_invalid": null
  },
  "tags": ["支付服务", "部署"],
  "entities": [],
  "system_metadata": {},
  "user_metadata": {
    "ticket_id": "OPS-42"
  },
  "lifecycle": "active",
  "vectors": []
}
```

| 字段 | 自包含解释 | 后续作用 |
| --- | --- | --- |
| `id` | 当前记忆版本的标识 | 回读、更新、去重与引用 |
| `scope` | `org` 组织、`space` 共享空间、`user` 用户、`agent` 代理、`session` 会话 | 归属与访问范围；空字符串语义由 Engine/数据面决定，不能一律理解为通配符 |
| `segments` | 正文分段；每段包含可索引文本、模态、原始资产引用 | 多来源/多模态可统一表达 |
| `content` | 上面未单列；它是所有 `segments.content` 用换行合并的只读属性 | 普通索引和检索使用的 L2 正文，不应再独立写一份 L2 |
| `tier` | 认知类别，如事件 episodic、事实 semantic、做法 procedural | 分类、治理及部分索引准入 |
| `layers.l0/l1` | 同一条记忆的摘要、要点；为空合法 | 分层索引和返回内容 |
| `source_ref` | 主要来源引用 | 追溯原始输入 |
| `provenance` | 产生该记忆所依据的记忆 ID 列表 | 表达多来源抽取、合并与抽象的血缘 |
| `supersedes` | 当前版本替代的上一版本 ID | 追踪更正链；不同于 provenance |
| `temporal` | 消息时间、事件时间、摄入时间和事实有效期 | 时间检索、回溯、版本有效性 |
| `tags` | 主题标签 | 收窄检索、分类 |
| `entities` | 人名/项目名等实体文本 | 上游填好后，实体索引才能消费 |
| `system_metadata` | 内核解释的控制信息及内部状态 | 如 infer、Schema 标记；部分保留键禁止调用方伪造 |
| `user_metadata` | 调用方自己的业务注记 | 可存储、过滤、返回，但内核不解释业务含义 |
| `lifecycle` | active、superseded、archived、forgotten | 决定默认检索可见性及治理 |
| `vectors` | 文本切片的数字向量投影 | 不一定在所有路径预填；由相应构建器/数据面维护 |
| `hierarchy` | 树身份和父子引用，普通记忆可为空结构 | TIME 树使用，样本为简洁省略 |
| `tree_memory` | 父节点可保存的完整叶事实材料 | 避免用压缩摘要冒充完整事实，样本为简洁省略 |

不要把样本中的所有字段都当成调用者应当填写的入参。ID、生命周期、版本关系、Schema 标记等通常由引擎构造。

### 2.2 五个时间怎么区分

假设用户 10 月 20 日说：“10 月 18 日已经搬到杭州”，系统 10 月 21 日导入这句话：

| 字段 | 含义 | 示例 |
| --- | --- | --- |
| `t_message` | 这句话是什么时候说的 | 10 月 20 日，由 `occurred_at` 传入 |
| `t_event` | 这句话描述的事情什么时候发生 | 10 月 18 日 |
| `t_ingest` | 系统什么时候接收并记录它 | 10 月 21 日 |
| `t_valid` | 系统从什么时候起把这条记录视为有效知识 | 普通摄入初始为摄入时刻；演进可按版本语义设置 |
| `t_invalid` | 系统从什么时候起不再视其为有效版本 | 开放有效期为空；被替代时可关闭 |

两条主要查询时间轴是“事情何时发生”和“系统在某时刻认为什么成立”。时间字段不是都填同一个日期，更不能用消息时间自动替代事件时间。

普通 `SimpleIngestor` 只从正文识别**首个绝对日期**作为初始 `t_event`，不是完整事件抽取器；多事件输入或相对日期需要后续专用抽取。

依据：`common/type_def/memory.py::MemoryUnit/Temporal/Segment`、`ingest/ingestor_impl/simple_ingestor.py::ingest`、`construction/extractor_impl/llm_extractor.py::_build_units`。

## 3. 先看完整构建路线

```text
MemoryAPI.add/add_async
  -> 校验内容、身份、写权限，确定 Scope
  -> Engine.write
  -> RawPayload
  -> Ingestor.ingest
  -> 一个或多个原始 MemoryUnit
       |
       +-- 默认 infer=false
       |     -> Classifier（已装配时）
       |     -> IndexBuilder.build
       |
       +-- infer=true
       |     -> Evolver.EXTRACT
       |     -> /messages/ 最近原文缓存
       |     -> Extractor
       |     -> 可选路由/分层标注
       |     -> 去重与版本决策
       |     -> IndexBuilder
       |
       +-- procedural=true（优先，支持的 Engine 中）
       |     -> 本轮过程汇总 -> 直接建索引，不走普通去重
       |
       +-- infer=true + middle=true（支持的 Engine 中）
             -> WORKING 本体和索引 -> 定时分批抽取 -> 归档原中期记忆
```

Schema、视频和文档是有额外条件的专用路径，不能把这张普通路径图原封不动套过去。

Engine 差异：`InMemoryEngine` 和 `CloudEngine` 均有 procedural/middle 写入路径；前者要求 `scope.space=""`，后者支持非空协作空间。`AgentEngine` 的 write 当前只有直写与 infer，主要面向文本，不执行 procedural/middle 语义。不要因为名字叫 in_memory 就认为仅换 Redis 后端就能改变它的 Scope 规则。

依据：`api/memory_api_impl/write_ops.py::add_async`、`control/engine_impl/in_memory_engine.py::write/_ensure_local_scope`、`control/engine_impl/agent_engine.py::write`。

## 4. 输入规约和长文本预切分

### 4.1 原理、收益与场景

后续算子需要统一输入，否则每个模块都要分别理解聊天、文档和视频。规约的职责是把输入变成可治理的文本投影和资产引用，不是决定所有内容都值得长期记忆。

另一个物理限制是模型一次能接收多少文本。一个 50 万字符日志若整段送给分类模型，会增加延迟、费用和超时风险。先切成若干受控大小的 MemoryUnit，让后续每次处理的输入有界。

**例子：** 一份 2 万字符的事故复盘，按段落聚合成多个不超过 8000 字符的源单元；极长的单段再硬切。每片保留相同来源和消息日期，并记录 `_part/_parts`。

### 4.2 数据流与代码流

```text
content + source + assets + occurred_at
  -> Engine 构造 RawPayload
  -> SimpleIngestor.ingest
  -> 检查 Normalizer 是否支持该模态
  -> normalizer.normalize(payload)
  -> split_within_limit
  -> Segment + Temporal + source_ref
  -> list[MemoryUnit]
```

注意两种切分不是一回事：这里切成**多个 MemoryUnit**以控制抽取输入；后续向量索引把一条 MemoryUnit 切成**多个 chunk**，只是增加查找入口。

### 4.3 如何配置

```yaml
globals:
  max_unit_chars: 8000
ingestor:
  default:
    target: simple
    params:
      normalizer: default
```

默认阈值为 8000 字符，不是 8000 token。`max_unit_chars<=0` 关闭预切分。非法布尔值或非整数会报校验错误。

默认 Normalizer 是 passthrough；**声明某个 Modality 枚举存在，不等于默认配置能读 PDF、理解图片或识别视频**。专用模态要配对应 Normalizer 和依赖。

依据：`ingest/ingestor_impl/simple_ingestor.py::ingest/_split/_parse_max_unit_chars`、`common/text_split.py`、`common/normalizer/base.py`。

## 5. 普通直写与分类

### 5.1 原理、收益与例子

不是所有输入都需要抽取。已经整理好的事实或操作手册，再经 LLM 改写可能丢细节。直写保留原始正文，适合可信知识片段、人工整理经验、希望原文可搜索的材料。

**例子：** 输入“回滚需先停止新消费者，再切回旧路由，最后恢复消费”，直写后它仍是这段文字，而不是自动抽成三条事实。

`Classifier` 只为现有记忆分配 tier 和 tags；它不是 Extractor，不把一段对话自动转换成多个独立事实。

### 5.2 数据流与代码流

```text
Ingestor 产出的原始 MemoryUnit
  -> Classifier.classify(units)（若存在）
  -> IndexBuilder.build(units)
  -> 本体 /memory/{id} + 全文/向量等索引
```

### 5.3 如何配置

不传 `system_metadata.infer`，或将它设为 false，就是普通路径。内置默认 `classifier.default.target=llm`；因此“直写不抽取”**不等于完全不调用 LLM**。

```yaml
classifier:
  default:
    target: llm
    params:
      llm: default
```

API 要求合法 `security` 和 Scope。此处只展示构建参数，不提供绕过认证的示例。普通直写不会自动执行去重、L0/L1 标注或周期总结。

依据：`control/engine_impl/in_memory_engine.py::write`、`construction/classifier_impl/llm_classifier.py`、`config/defaults.py`。

## 6. 对话抽取：从一句话变成可独立理解的事实

### 6.1 第一性原理

检索面对的是未来的问题，原始对话却经常依赖上下文：“就按那个办”“下周再去”。若原样保存，后来单独召回这句也不知道“那个”是什么。

抽取的目标不是把所有话写短，而是保留可复用的信息，补齐必要主语、对象、日期和来源，同时过滤无长期价值内容。

### 6.2 场景与例子

```text
历史：助手问，要不要把支付服务迁到杭州？
当前用户：就迁杭州，周五执行；我还是希望书面交接。
```

合理的 agent 记忆示意：

```text
1. 用户决定把支付服务迁到杭州，计划于具体日期执行。
2. 用户偏好书面交接。
```

“具体日期”需要根据真实消息日期解析，不能根据导入日期随意猜测。助手尚未被用户采纳的建议，不应直接成为“用户已决定”的事实。

### 6.3 数据流

```text
本轮原始 MemoryUnit
  -> 读取最近原文，保存本轮到 /messages/，淘汰过老缓存
  -> 构造 ExtractContext：
       recent_originals：通常最多 10 条历史原文，用于指代/语境
       related_memories：通常最多 10 条相关已有记忆，用于避免重复
  -> Extractor.extract
  -> 生成派生 MemoryUnit：
       独立正文 + tier/tags + 来源引用 + 血缘 + 时间/置信度等
  -> 可选 Router
  -> 可选 LayerAnnotator
  -> Dedup 决策
  -> IndexBuilder
```

**原文缓存不是完整历史档案。** `/messages/` 受保留条数限制，且不建普通检索索引。默认普通 infer 路径只把派生记忆写入 `/memory/`；不能保证抽取漏掉的细节仍能靠普通搜索找到。

### 6.4 源码调用链

```text
WriteOpsMixin.add_async
  -> MemoryCommandService.write
  -> InMemoryEngine.write
  -> OrchestratingEvolver.evolve(EXTRACT)
  -> _evolve_extract
  -> _persist_and_maintain_messages
  -> _maybe_collect_extract_context
  -> Extractor.extract
  -> _route / _annotate_layers / _dedup_batch
  -> _apply_decision / IndexBuilder
```

### 6.5 如何开启

对于用户与助手对话，显式选择专用抽取器：

```yaml
extractor:
  default:
    target: agent_llm
    params:
      llm: default
      extractor_language: cn
evolver:
  default:
    target: orchestrating
    params:
      extractor: default
      abstractor: default
      associator: default
      index_builder: default
      message_store: default
      dedup: default
      llm: default
```

写入请求中的触发字段：

```json
{
  "system_metadata": {"infer": true},
  "occurred_at": "2026-10-20T09:00:00+08:00"
}
```

这个 JSON 只展示请求中与特性相关的字段，不是完整 add 请求；SDK 的 `occurred_at` 使用 datetime 类型。

必须把 `llm.default` 换成真实模型。官方支持 `llm`、`dynamic_llm`、`agent_llm` 等不同 Extractor；**默认 target 是 dynamic_llm，不是 agent_llm**。默认 dynamic_llm 在没有调用级策略时委托 keyword fallback，不能认为只加 infer 就已经执行真实 LLM 抽取。

`agent_llm` 还会给出 `memory_class`：

| 类别 | 记录什么 | 文档模式用途 |
| --- | --- | --- |
| user_profile | 稳定身份、习惯、偏好 | USER.md |
| long_term_memory | 跨会话事实、项目决定、知识 | MEMORY.md |
| daily_memory | 短期计划、当日事项 | 按日期文件 |

它只产出类别，不等于执行跨空间归属路由。普通 `llm`/`agent_llm` 抽取当前也不自动填充 `MemoryUnit.entities`，不可仅凭开启抽取就期待实体关联召回生效。

依据：`construction/evolver_impl/orchestrating_evolver.py::_evolve_extract/_persist_and_maintain_messages`、`construction/extractor_impl/agent_llm_extractor.py`、`construction/extractor_impl/llm_extractor.py`。

## 7. 过程记忆：把执行过程保存为以后可参考的做法

### 7.1 原理、价值与场景

“知道部署在哪”是事实；“遇到部署失败应该怎么排查”是做法。Agent 运行轨迹包含尝试、错误、工具结果和最终解决步骤，若只抽实体事实，会损失操作顺序。

**例子：** 一次证书更新记录：

```text
检查过期时间 -> 更新证书 -> reload 失败 -> 修复文件权限
-> reload 成功 -> 验证新证书指纹
```

过程抽取希望保留“做过什么、先后顺序、失败原因和结果”，而不是只留下“证书已更新”。

### 7.2 数据与代码流

```text
本轮完整执行记录
  -> Engine 识别 procedural=true
  -> Evolver.EXTRACT 的 procedural 分支
  -> Extractor 过程汇总
  -> PROCEDURAL 记忆
  -> 可选路由、L0/L1
  -> 直接 IndexBuilder 落盘
```

此分支不收集普通最近上下文，不走普通 Dedup；原始过程也不保存为普通 `/messages/` 档案。LLM 过程抽取目标通常是一条汇总，但最终数量仍取决于选用的 Extractor 契约。

### 7.3 如何开启与边界

```json
{"system_metadata": {"procedural": true}}
```

选择支持过程提示词的 Extractor，例如已连接真实 LLM 的 agent_llm/llm，并使用支持此写入分支的 Engine。`InMemoryEngine` 和 `CloudEngine` 支持；`AgentEngine.write` 当前不执行 procedural 分流。`procedural` 在支持的普通 Engine 路径中优先于 infer。默认 dynamic_llm 的 keyword fallback 不能代替过程汇总模型。

**这不是自动学会新技能。** 它保存文本经验；Agent 以后是否召回、遵循或执行这些步骤，属于上层行为。由于不做普通去重，重复写入同一次轨迹可能得到多份经验。

依据：`control/engine_impl/in_memory_engine.py::write`、`construction/evolver_impl/orchestrating_evolver.py::_is_procedural/_evolve_extract`、`construction/extractor_impl/llm_extractor.py::_extract_procedural`。

## 8. 去重、补充与版本演进

### 8.1 第一性原理

历史不是只增不变的事实清单。用户会重复信息，也会补充或更正。只追加会让旧事实与新事实竞争；简单相似度去重又会把“不再使用北京”误判为“使用北京”的重复。

设计上先找相似记忆，再判断两条信息的逻辑关系。

### 8.2 四种结果与例子

| 决策 | 含义 | 示意例子 |
| --- | --- | --- |
| ADD | 新增独立事实 | 已有“服务在杭州”；新增“负责人是李红” |
| UPDATE | 合并补充已有信息 | 已有“迁到杭州”；新增“使用华东可用区 B” |
| SUPERSEDE | 新版本取代旧版本 | “还在北京”被“已迁到杭州，北京下线”取代 |
| NOOP | 没有新增信息 | 再次说“支付服务在杭州” |

当前普通 Evolver 中，**UPDATE 合并并原位更新已有 ID**，同时更新来源与消息时间；**SUPERSEDE 创建新 ID**，记录 supersedes 并关闭旧版有效期。不能把两者都描述为“产生新版本”。它们是去重演进决策，也不同于公共 update 请求的模式选择。

### 8.3 数据与代码流

```text
新候选 MemoryUnit
  -> Dedup.recall：找相关已有记忆及相似度
  -> 低相似：ADD
  -> 高相似且无实质变化：NOOP
  -> 中间区间/存在纠正、否定或日期变化：语义判断
  -> _apply_decision
       -> 新增/合并/替代
       -> 旧版生命周期和有效期更新
       -> 新版 supersedes / provenance
       -> IndexBuilder 同步本体与索引
```

默认阈值是 0.7 和 0.9，但它们是特定相似度空间下的工程参数，不是“70%/90% 概率”。高相似直跳过之前还有实质差异检查。

### 8.4 如何配置

普通 `orchestrating` 抽取链路已连接 Dedup；直写路径不自动经过它。

```yaml
evolver:
  default:
    target: orchestrating
    params:
      extractor: default
      abstractor: default
      associator: default
      index_builder: default
      message_store: default
      dedup: default
      llm: default
      dedup_medium_similarity: 0.7
      dedup_high_similarity: 0.9
```

真实语义能力需要真实 Embedder 和 LLM。Schema 属性不沿用这套普通文本 Dedup；有专用属性合并规则，见第 13 节。

**边界：** 多个存储后端是顺序写入，不是一个跨库原子事务。异常可能留下部分写入；不能把“原文已经保存”解释为所有索引和版本状态都成功。

### 8.5 最新实现的重要补充：不能用导入顺序冒充事实新旧

假设先导入用户 10 月 20 日的“已迁杭州”，后补导入 10 月 1 日的“部署北京”。如果总把后导入内容当最新，旧事实反而会覆盖新事实。

最新普通 Evolver 在模型判断 UPDATE/SUPERSEDE 后，还调用 `compare_validity` 做时间保护：

```text
模型提出修改关系
  -> 检查新旧知识有效区间是否合法、是否相交
  -> 用有时区的 t_message 比较陈述先后
  -> 缺时间/同时间/未来消息/不可靠时区：保守保留为 ADD
  -> 更旧陈述：不能直接覆盖当前新陈述
  -> 确认更新：再执行合并或替代
```

`t_event` 是事件时间，不能独立证明“这句话比另一句话更新”。系统也不会把消息日期直接倒填为 t_valid。未来计划不应只因正文含未来日期就立即替换当前状态。

所以，**可靠传入 occurred_at 不只是方便展示时间，还决定修改型决策是否能安全生效**。缺失消息时间时看到两条都保留，可能是刻意保守，而非 Dedup 没有执行。

依据：`construction/evolver_impl/orchestrating_evolver.py::_dedup_batch/_dedup_single/_apply_decision`、`construction/evolver_impl/dedup_direct_noop.py`、`construction/evolver_impl/temporal_validity.py`。

## 9. 动态抽取与巩固编排：可换策略，但当前反思是空操作

### 9.1 原理与使用场景

不同内容需要不同抽取规则。用户偏好应保留稳定倾向，事故轨迹应保留步骤与原因。把 prompt 做成具名策略，可以在同一套组件中明确选择处理口径。

另一项设计是先完成候选判断，再决定持久化，给检查候选提供插入位置。

**例子：** 一批文本按 `preference` 策略抽偏好，再用同名 consolidation 策略判断是否与旧偏好冲突。

### 9.2 数据与代码流

```text
DynamicEvolver._evolve_extract
  -> _extract_step：抽取、路由、分层标注
  -> _consolidate_step：只产生 ConsolidateDecision，不落盘
  -> _reflect_step：当前基类直接 return candidates
  -> _persist_decisions：执行决策
```

**关键事实：当前 `_reflect_step` 没有调用 LLM。** 配置 reflect prompt 不会凭空得到自我反思；需要真实实现覆盖这个扩展点。因此本特性不能宣传为已具备自动反思纠错。

### 9.3 如何开启

```yaml
evolver:
  default:
    target: dynamic
    params:
      extractor: default
      abstractor: default
      associator: default
      index_builder: default
      message_store: default
      dedup: default
      llm: default
extractor:
  default:
    target: dynamic_llm
    params:
      llm: default
      fallback: legacy
prompts:
  extract:
    preference: '仅抽取用户偏好，返回 JSON 数组，每项含 source_id、content、tier、tags。'
  consolidate:
    preference: '比较候选和已有记忆，返回 JSON 对象，含 decision、existing_id、reason。'
```

调用级策略引用示意：

```json
{
  "system_metadata": {
    "infer": true,
    "_extract_prompt_preference": "preference",
    "_consolidation_prompt_preference": "preference"
  }
}
```

左边键名里的 `preference` 是策略名，右边是 `prompts` 对应阶段中的 prompt key。metadata 存的是名字，不是整段提示词。教学 prompt 不是完整的生产抽取协议，正式使用应保留字段和输出契约。

默认虽有 dynamic_llm Extractor，**默认 Evolver 仍是 orchestrating**。不选择 dynamic，就不会自动进入这套分阶段流程。dynamic 缺少对应 consolidation prompt 时，中间相似度候选走保守 ADD，不应假定与普通 orchestrating 的默认判断等价。

依据：`construction/evolver_impl/dynamic_evolver.py::_judge/_reflect_step`、`construction/extractor_impl/dynamic_llm_extractor.py`、`construction/prompt_strategy.py`、`construction/prompt_registry.py`。

## 10. 中期记忆：先记住正在发生的事，再批量转为长期信息

### 10.1 原理、价值与场景

每来一句话就做长期抽取，可能缺上下文且调用频繁；完全等对话结束，又会让刚发生的信息不可查。中期路径先保存可检索的 WORKING 记忆，再将连续内容成批抽取。

**例子：** 用户分三次说“准备迁移”“先同步配置”“已经验证通过”。任务将相关片段放在同批里，提炼出较完整的迁移事实；成功后原始 WORKING 退出默认检索。

### 10.2 数据与代码流

```text
Engine._write_middle_path
  -> 创建并校验 MiddleToLongJob
  -> 原始 unit.tier = WORKING
  -> system_metadata.middle = "true"
  -> IndexBuilder：原文先可检索
  -> Scheduler.submit
  -> MiddleToLongJob：
       按摄入时间读取候选
       -> LLM 判断相邻对话连续性
       -> 按上限切批，并发抽取
       -> 成功批生成长期记忆
       -> 原始中期记忆 ARCHIVED，移出默认检索
```

失败批保留，供后续再处理，不应当把失败批也归档。

### 10.3 如何开启

```yaml
scheduler:
  default:
    target: async_timer
    params:
      tick_interval: 10
job_factory:
  default:
    target: default
    params:
      evolver: default
      lifecycle: default
      index_builder: default
      llm: default
      middle_interval: 50
      middle_max_fetch: 100
      middle_batch_size: 10
      middle_concurrency: 4
```

```json
{
  "system_metadata": {
    "infer": true,
    "middle": true,
    "middle_interval": 50
  }
}
```

时间单位为秒；`middle_interval` 不能小于周期调度器允许的 tick。内置默认 `in_process` 不能代替常驻周期调度器。Engine 还要引用正确的 `job_factory`、Evolver 和 IndexBuilder。

只传 middle、不传 infer，在对应普通 Engine 路径中会报错。`AgentEngine` 当前不执行中期语义。中期原文不参与普通归属路由，不要期待携带 coords 就自动分流到项目空间。

依据：`control/engine_impl/in_memory_engine.py::_write_middle_path`、`control/jobs_impl/middle_to_long_job.py`、`control/engine_impl/middle_support.py`。

## 11. 高层抽象、关系关联和定时演进

### 11.1 原理和三个不同动作

多次事实可以支持更高层认识，但“总结内容”和“建立关系”不是一件事。

| 动作 | 输入与输出 | 例子 |
| --- | --- | --- |
| EXTRACT | 原始片段 -> 独立事实 | “就按书面来” -> 书面交接决定 |
| CONSOLIDATE | 多条已有记忆 -> 新的高层记忆 | 多次选择书面交接 -> 稳定偏好总结 |
| ASSOCIATE | 多条已有记忆 -> 关系 | 某事故与某次修复关联，建立可遍历边 |

高层总结可减少以后注入的内容数量，但可能过度概括。来源血缘必须保留，不能把推测直接当事实。

### 11.2 数据与代码流

```text
evolve(CONSOLIDATE)
  -> Abstractor.abstract
  -> L0/L1 标注（可选）
  -> Dedup
  -> IndexBuilder 保存派生记忆

evolve(ASSOCIATE)
  -> Associator.associate
  -> Relation 列表
  -> _persist_graph 写入节点和边
  -> 以后 GraphRecaller 可遍历
```

### 11.3 如何启用

```yaml
abstractor:
  default:
    target: llm
    params:
      llm: default
      feature_extractor: default
associator:
  default:
    target: llm
    params:
      llm: default
      feature_extractor: default
      embedder: default
```

配置只决定算法；还必须显式提交对应 mode 的 evolve 任务，或注册定时演进。默认是 concat Abstractor 和 keyword Associator，不是上面的 LLM 实现。

**Dreaming 是调度方式，不是新记忆算法。** 它表示“以后定期执行某种 evolve”，并不自动决定要总结什么：

```text
dreaming=true + mode + interval + candidate
  -> API 注册定时声明
  -> 每 tick 复验注册者授权
  -> CandidateResolver 选本轮记忆
  -> 提交普通一次性 EvolveJob
  -> 执行该 mode
```

调用级相关参数示意：

```json
{
  "mode": "consolidate",
  "dreaming": true,
  "interval": 3600,
  "candidate": {"type": "predicate", "window": 86400}
}
```

该示例表示每小时处理最近一天摄入的候选；不是完整请求。`dreaming=null` 表示一次性，false 表示注销该 Scope+mode 的定时声明。需要 `async_timer`、持久化注册存储、持续安全上下文复核和运行中的宿主；跨实例还要配置领导权/锁。

不要把“每次 add 后自动形成画像/关系图”当成默认承诺，也不要把本项目的测评 scheduler 与引擎内部 scheduler 混为一谈。

依据：`construction/evolver_impl/orchestrating_evolver.py::_evolve_consolidate/_evolve_associate/_persist_graph`、`api/memory_api_impl/dreaming.py`、`control/jobs_impl/candidate_resolver.py`、`docs/features/F04-dreaming.md`。

## 12. L0/L1/L2：同一条记忆的不同长度表示

### 12.1 原理、价值与例子

未来检索可能只需要一个短摘要，也可能需要完整操作证据。如果每次都返回全文，会占用不必要的模型上下文；临时截断又可能切掉关键结论。

因此可以在构建时预生成：

```text
L0：杭州迁移已完成，回滚需先停消费者。
L1：迁移目标、验证结果、三个回滚要点。
L2：完整事故及迁移记录。
```

这是**同一条 MemoryUnit**，不是三条独立事实。

### 12.2 数据与代码流

```text
Extractor / Abstractor 产生派生 unit
  -> Evolver._annotate_layers
  -> LayerAnnotator.annotate
  -> unit.layers.l0 / l1
  -> Dedup / 持久化
  -> FulltextIndexBuilder / VectorIndexBuilder
       L2 正文索引
       L0、L1 各自独立存储端口
```

默认仅对正文长度 **大于 512 字符**的记录标注。短文本留空；标注失败是 best effort，通常保留空层继续。普通 Engine 直写路径没有自动接入 LayerAnnotator，显式修改正文也不能一律假定会自动重做摘要。

### 12.3 如何开启

```yaml
globals:
  layers_index_enabled: true
layer_annotator:
  default:
    target: llm
    params:
      llm: default
      layer_annotator_threshold: 512
evolver:
  default:
    target: orchestrating
    params:
      extractor: default
      abstractor: default
      associator: default
      index_builder: default
      message_store: default
      dedup: default
      llm: default
      layer_annotator: default
```

规则版可把 target 改为 keyword。默认配置已经声明内存型 L0/L1 全文和向量端口，但没有默认 Annotator；所以“默认可建层索引”不等于“默认已经生成摘要”。

部署到外部库时，要为 `fulltext_store.layers_l0/layers_l1` 和 `vector_store.layers_l0/layers_l1` 配置相应索引/collection，保证各层的分词与向量度量可比较。默认内存端口不会自动变成外部库的派生表。

依据：`construction/layer_annotator_impl/llm_layer_annotator.py`、`keyword_layer_annotator.py`、`construction/evolver_impl/orchestrating_evolver.py::_annotate_layers`、`construction/index_builder_impl/fulltext_index_builder.py`、`vector_index_builder.py`。

## 13. Schema 属性记忆：把自由文本拆成可治理的实体属性

### 13.1 第一性原理

自由文本方便表达，但业务可能需要稳定回答“某人的工作地点如何变化”“某项目历次负责人是谁”。若属性名称完全由模型自由生成，同一个含义可能写成 city、location、所在地，难以统一检索和演进。

Schema 是事先约定的实体类型及属性目录，例如“person 可以有居住地、工作信息、生活事件”。它约束能抽什么以及如何命名，不是要求模型补齐所有字段。

本节例子对应的最小 Schema 结构如下；它是抽取规则，不是已经抽到的用户数据：

```json
[
  {
    "entity_type": "person",
    "entity_description": "对话中有明确身份的人。",
    "entity_instruction": "只记录原文明示的事实，保留时间、地点及姓名，不猜测缺失内容。",
    "search_weight": 1.0,
    "static_property": {
      "name": "人的姓名或明确标识"
    },
    "dynamic_property": {
      "residence": {
        "type": "string",
        "order": 1,
        "desc": "居住地或迁居事实，每个值是包含人物、地点和已知时间的完整句子。",
        "example": "陈静在 2026 年 8 月从北京搬到杭州。"
      }
    }
  }
]
```

`entity_type` 是实体类别；`entity_description/instruction` 告诉模型哪些对象算这一类、如何抽取；`static_property` 描述身份类字段；`dynamic_property` 声明可以形成属性记忆的事实槽位。`type` 是值类型，`order=1` 表示一阶事实；`desc/example` 约束事实的含义与表达。`search_weight` 是 Schema 中可携带的检索权重声明，不能据此假定每个检索分支都会读取它。字段出现在 Schema 中，不意味着对应事实一定会被生成。

这与官方 `examples/persona.json` 使用同样的配置形状，但属性名不同：官方文件主要用 `user/location_event` 等。本节的 `person/residence` 例子需要匹配自己的 Schema，不能与后面的官方示例路径混用。当前 `schema_for_generation()` 会排除 `episodes` 类型和 `order>=2` 的高阶属性；即使原文件声明了画像推断或 episode 规则，也不表示本轮会生成它们。

### 13.2 场景、输入和产物

```text
源消息：陈静 2026 年 8 月搬到杭州，9 月加入晨星项目。

Source s1：保留上述原文，可独立检索。
Property p1：陈静在 2026 年 8 月搬到杭州。
Property p2：陈静在 2026 年 9 月加入晨星项目。
```

Property 是普通 MemoryUnit，但每条只表达一个属性事实：

```json
{
  "id": "property-01",
  "segments": [
    {"content": "陈静在 2026 年 8 月搬到杭州。", "source": "text", "assets": []}
  ],
  "entities": [],
  "source_ref": "source-01",
  "provenance": ["source-01"],
  "system_metadata": {
    "extraction_mode": "schema",
    "schema_entity_type": "person",
    "schema_entity_name": "陈静",
    "schema_entity_id": "canonical-person-uuid",
    "schema_entity_key": "canonical-person-uuid",
    "schema_property_name": "residence",
    "schema_event_precision": "month",
    "schema_event_start": "2026-08-01T00:00:00+08:00",
    "schema_event_end": "2026-09-01T00:00:00+08:00"
  },
  "temporal": {"t_event": null}
}
```

`residence` 在此只是教学用属性名，实际必须使用所选 Schema 中定义的名字。年/月只保存真实精度的区间，**不伪造“8 月 1 日发生搬家”**。Property 的 entities 为空；实体名回填到支持它的 Source 上，用于普通实体反向关联。

### 13.3 数据与代码流

```text
SchemaOrchestratingEvolver
  -> 先保存并索引 Source
  -> EntitySchemaExtractor
       可选 Schema Selection：本轮相关哪些类型/属性
       -> 用选中 Schema 生成属性
       -> 校验属性白名单、来源、说话者、时间
  -> 每属性一个候选 MemoryUnit
  -> SchemaEntityResolver：名称/别名匹配、候选判断、统一 canonical id
  -> Property Merge Planner：可选合并/取代/显式删除
  -> IndexBuilder 保存 Property
  -> 同步可重建 Entity Registry
  -> 把已落盘属性所属实体名回填 Source.entities
  -> 更新 Source 本体及索引
```

Source-first 的价值：属性抽取失败时，原文仍已保存并可检索。普通 infer 不具备同样的原文检索保底。

身份与属性事实是不同数据：`/schema/entities/` Registry 是可从属性重建的实体身份投影，不是第二套属性真源。

最新源码还通过 `SchemaPropertyIndexingBuilder` 维护**实体到 Property 的反向索引**，供属性加载使用。它不是 Source 到 Property 的反向索引；显式 Source 更新协调仍有按 Scope 查找关联属性的成本，不能把两者混淆。

### 13.4 如何开启

```yaml
globals:
  schema_enabled: true
  schema_entity_resolution_enabled: true
  schema_entity_merge_decision_enabled: true
  use_property_merge: false
extractor:
  default:
    target: entity_schema
    params:
      llm: default
      schema_path: examples/persona.json
      enable_schema_selection: true
      schema_validation_attempts: 3
evolver:
  default:
    target: schema_orchestrating
    params:
      extractor: default
      abstractor: default
      associator: default
      index_builder: default
      message_store: default
      dedup: default
      embedder: default
      llm: default
```

`schema_path` 应指向可读取的 Schema 文件。当前 `_resolve_schema_path()` 把相对路径拼到 `entity_schema.py` 上两级的包根目录，而不是进程工作目录；源码检出时恰好是仓库根目录，安装后则不保证附带 examples。自定义文件建议使用绝对路径。仍需在写入时 `infer=true` 才走抽取。

三个必要条件不能缺：**总开关、专用 Extractor、专用 Evolver**。Schema Selection 本身也是单独参数，默认不应假定始终执行。

`use_property_merge=false` 默认以追加为主，但显式 delete 仍被消费。开启后只在充分确认冗余、取代或同属性同事件纠错时修改旧属性；模型失败时倾向保守追加。

### 13.5 更新能力与边界

如果 Source 从“陈静负责推荐算法”改成“李红负责推荐算法”，专用 Source 更新协调会重新抽取、规划新旧属性及实体变化，再逐条鉴权提交。不会简单合并旧 entities，留下陈静的错误关联。

但它不是跨后端原子事务，不提供持久化更新计划、自动断点恢复或防旧证据再次抽取的永久保护。部分失败后要核查 Source、Property 和各索引；同样正文再次提交不保证自动补齐上次残留。

Schema 属性不自动变成知识图谱关系边；当前不包含通用 relation/episode 事实体系。Schema Evolver 当前未接普通 Router 归属判定，属性沿用 Source Scope。

依据：`construction/entity_schema.py::EntitySchemaCatalog/_resolve_schema_path`、`construction/evolver_impl/schema_orchestrating_evolver.py`、`construction/extractor_impl/entity_schema_extractor.py`、`construction/evolver_impl/schema_entity_resolver.py`、`schema_update.py`、`construction/index_builder.py::SchemaPropertyIndexingBuilder`、`storage/_schema_property_index.py`。

## 14. 索引构建：同一份记忆，几种不同找法

### 14.1 原理、价值与例子

保存正文只能保证“东西在”，不能保证“找得到”。用户可能问准确的工单号，也可能说一个近义表达，或沿关系问相关事件。不同检索入口各有所长。

| 结构 | 保存/表达什么 | 适合的查询 |
| --- | --- | --- |
| 正排/真源 | ID -> 完整 MemoryUnit | 已知 ID 回读、过滤复核 |
| 全文索引 | 词项 -> 包含它的记录 | “OPS-42”“PaymentGateway” |
| 向量索引 | chunk 的数字表示 -> 相近 chunk | “发布撤销”找“回滚步骤” |
| 图 | 节点与关系边 | 从某故障找到相关修复经验 |
| 实体反向索引 | 归一实体 hash -> 相关记忆 ID | 从命中记录扩展到同实体其他记忆 |

实体反向索引本身不执行 NER。NER 即“识别人名、项目名等实体”；上游没填 entities，反向索引就没有原料。

### 14.2 数据与代码流

```text
HybridIndexBuilder.build
  -> ForwardIndexBuilder：先交付本体
  -> FulltextIndexBuilder：写正文和非空 L0/L1 投影
  -> VectorIndexBuilder：
       chunker -> embedder -> 向量记录
       可选 L0/L1 整段向量
  -> EntityIndexBuilder（已启用且有端口）：
       unit.entities -> 归一化 -> sha256
       -> 实体反向链接
```

图的关系主要由 ASSOCIATE 等相应流程生成，**普通 HybridIndexBuilder 不会仅凭 `graph_enabled=true` 自动理解并写出因果图**。

### 14.3 如何开启

内置已经连接全文、向量和 hybrid；更换为真实语义向量可覆盖：

```yaml
embedder:
  default:
    target: openai
    params:
      embedder_base_url: https://embedding.example.invalid/v1
      embedder_api_key: REPLACE_WITH_SECRET
      embedder_model: REPLACE_WITH_MODEL
      embedder_dim: 1024
globals:
  vector_enabled: true
  chunk_size: 120
```

地址和模型是不可直接使用的占位符，`1024` 也只是示意，必须等于模型真实输出维度，并与所有向量 collection 一致。这里描述的是第三方兼容接口的仓库实现，不是某一供应商 API 使用教程。

中文通常还需要合适的分词器，例如已有的 `jieba` target，而不是默认 whitespace。

实体扩展的构建前提：

```yaml
globals:
  entity_enabled: true
entity_store:
  default:
    target: elasticsearch
    params:
      hosts: [http://127.0.0.1:9200]
      index: memory-entities
```

还必须实际有上游填充的 `unit.entities`。Schema 会把实体名写回 Source；自定义抽取器也可产出。仅修改 YAML 不会给已有记忆补实体，不会自动重建历史索引。

**重要限制：** 尽管“索引可由真源重建”是设计原则，当前 hybrid/fulltext/vector 等 `rebuild()` 最小实现仍是 no-op；没有现成的一键全量重建保障。

依据：`construction/index_builder_impl/hybrid_index_builder.py`、`forward_index_builder.py`、`fulltext_index_builder.py`、`vector_index_builder.py`、`entity_index_builder.py`、`common/embedder/embedder_impl/openai_embedder.py`。

## 15. 文档记忆：可读 Markdown 与机器索引分工

### 15.1 第一性原理

把所有记忆存在数据库里，机器好查，人却不容易检查和编辑。“记忆应该让用户看得见”是文档模式的出发点。

但 Markdown 不适合直接承载所有结构化字段和高效搜索。因此设计分成两部分：

| 部分 | 保存什么 | 扮演什么角色 |
| --- | --- | --- |
| Markdown 文件 | 标题和正文 | 人类可读、可编辑视图 |
| SQLite Shadow Index | 全量 unit_json、元数据及检索投影 | 机器读写和检索的权威数据 |

不能理解成每次搜索都去重新解析 Markdown。

### 15.2 场景例子与数据流

```text
user_profile       -> USER.md
long_term_memory   -> memory/{project}/MEMORY.md
daily_memory       -> memory/{project}/daily_memory/YYYY-MM-DD.md
机器索引            -> memory/.shadow/shadow.db
```

没有 project 时，长期/每日记忆落在不含项目目录的对应位置；这不等于放开 Scope 权限。

```text
DocumentIndexBuilder
  -> DomainStore.add 的文档分支
  -> 正文规整成单行
  -> LocalMarkdownStore.write：追加可读块，回填 md_filename
  -> SqliteDocumentShadowIndex.insert_units：
       memory_unit 全量记录
       memory_fts 全文
       memory_vec 向量（依赖齐全时）
```

外部编辑的反向流程：

```text
用户修改 md
  -> LocalWatchdog 文件事件
  -> 按正文 hash 找新增/删除差异
  -> 增量同步 Shadow Index
```

### 15.3 如何开启

```yaml
globals:
  write_document: true
  watch_document: true
constructor:
  default:
    target: document
markdown_store:
  default:
    target: local
    params:
      root: /absolute/path/to/memory-notes
shadow_index:
  default:
    target: sqlite
    params:
      embedder: default
      tokenizer: default
```

这里不仅有开关，还**显式把 `constructor.default` 切为 document**：内置 Engine/Evolver 引用该具名实例，不能只改 globals 却仍引用 hybrid。完整部署还需安全配置允许相应磁盘位置，及可选依赖。

watch 默认随文档开启，但必须由 Runtime 的生命周期真正启动监听；短命进程不会在退出后继续监听。**Shadow 工厂只有在自己的 params 显式写了 embedder 时才注入它**，所以示例保留 `embedder: default`；仅顶层配置了 Embedder 仍可能是纯全文模式。向量能力还依赖可加载的 sqlite-vec，否则降级到全文。

### 15.4 必须知道的边界

外部改某行正文，当前看门狗通常按“删除旧记录、新建 UUID”同步，不是保留原 ID 的版本修订，可能中断旧血缘或版本关系。

Markdown 不保存完整 metadata，不能当成可无损恢复全库的备份。文档与 SQLite 之间也不是跨文件原子事务；有写窗口和尽力补偿，但仍可能需要对账。

文档分流目录、Scope 权限、项目过滤是三个不同维度；文件名不是安全边界。agent 抽取的 memory_class 也不会自动使 Scope 发生路由。

依据：`config/document_flag.py::resolve_index_builder_default`、`construction/index_builder_impl/document_index_builder.py`、`storage/domain_store_impl/composite_domain_store.py`、`storage/markdown_impl/local_markdown_store.py`、`storage/shadow_impl/sqlite_shadow_index.py`、`storage/watchdog_impl/local_watchdog.py`。

## 16. TIME 层级记忆：由零散瞬间组织活动和事件

### 16.1 原理、价值与场景

一条事实能回答局部问题，却很难描述“过去一周为这次迁移做了什么”。跨多次输入构造父节点，可形成从细节到概览的访问路径。

```text
Event：支付服务迁移
  -> Scene：验证与切流阶段
     -> TimeSpan：某天两小时内的连续活动
        -> Snapshot：修改路由
        -> Snapshot：验证错误率
```

父节点是独立 MemoryUnit，有自己的摘要、时间跨度和子引用；叶子保留原始事实。`tree_memory` 逐层保存完整事实材料，避免上层只能看到一再压缩后的摘要。

### 16.2 数据与代码流

```text
有合法时间的原始输入
  -> 开关启用时接入 Snapshot 身份
  -> 显式 HIERARCHY 任务 或已注册 HierarchyDeriveJob
  -> TIME Composer
       TimeSpan 分组/摘要
       -> Scene 分组/摘要
       -> Event 分组/摘要
  -> 校验父子关系和完整性
  -> 保存父节点、叶引用、结构边和索引
```

预设包括 TimeSpan 约 2 小时的跨度/静默条件，Scene 最大跨度 14 天，Event 相似度阈值 0.65。自动任务要等待相应尾组静默封口，显式任务不需要等同样的静默周期。

### 16.3 如何开启

以下策略表保留当前默认的其他必要键：

```yaml
globals:
  policies:
    rerank.enabled: "true"
    lifecycle.expired_active.target: forgotten
    lifecycle.superseded.target: forgotten
    scope.require_space: "false"
    hierarchy.enabled: "true"
    hierarchy.auto_derive: "true"
scheduler:
  default:
    target: async_timer
    params:
      tick_interval: 10
job_factory:
  default:
    target: default
    params:
      evolver: default
      lifecycle: default
      index_builder: default
      llm: default
      hierarchy_derive_interval: 1800
      hierarchy_derive_lookback: 604800
      hierarchy_max_leaves: 5000
      hierarchy_page_size: 200
```

配置之外必须做的事：

1. 写入可靠的 `occurred_at`，或提供合法 Snapshot 时间提示；缺时间不会凭空成为有效叶子。
2. 显式提交有界区间的 HIERARCHY 任务；或者由宿主调用 `runtime.start_background_jobs(home, security=...)` 注册自动任务。
3. 保持宿主运行，并检查 job 完成状态及完整性诊断。

`home` 是树驻留的 Scope 范围，不是文件目录或单棵树 ID。自动注册当前不是持久化后自动恢复的任务声明，不要与 Dreaming 的恢复机制混用。

**边界：** 只开总开关、没有建树，就没有父节点可搜。启用树后公共 search 有 TIME/TimeSpan、上卷和一级展开预设；没有有效父树时不会悄悄改回普通全文结果。部分结构写入失败会报告修复需求，不自动修树。

依据：`ingest/hierarchy_hints.py`、`construction/hierarchy_composer_impl/`、`construction/hierarchy_composer_impl/parent_enrichment.py`、`control/jobs_impl/hierarchy_derive_job.py`、`control/evolution/background.py`、`docs/features/common/F08-memory-tree.md`。

## 17. 群体记忆：内容归属与访问权限必须配套

### 17.1 第一性原理与例子

一个项目组可能希望共享工程经验，又不能把某个用户的私人偏好公开给所有成员。“谁说的”和“这条信息属于谁”不是同一个问题。

**例子：** 用户说“我喜欢书面交接；晨星项目统一使用杭州区域”。前者属于用户，后者属于项目。若按整个对话统一落一个空间，要么项目知识无法共享，要么私人画像被过度共享。

### 17.2 数据与代码流

```text
API 可信身份 + 调用方业务 coords + 空间成员事实
  -> 算出当前有写权的候选空间
  -> 原文直写：API 对内容判定
     infer/procedural：抽取后逐条判定派生 unit
  -> Router 选 memory_class / owner / 窄化标签
  -> 修改派生 unit.scope.space
  -> IndexBuilder 保存
```

Router 只能在授权候选集中选择，不能靠 LLM 生成一个任意可写空间。检索侧也要在授权空间中 fan-out，并按相同坐标标签收窄。

### 17.3 如何开启

不是单一开关，至少需要：

| 配置/运行事实 | 作用 |
| --- | --- |
| `engine.default.target=cloud` | 使用支持非空协作空间的数据面 |
| `authorizer.default.target=space_aware`，并显式 delegate 到具名 standard | 最新生产路径的空间授权，读取成员与角色事实 |
| `router.default.target=llm`、`params.llm=default` | 装配真实归属判定器 |
| `coord_entities` | 声明 project/team 等业务坐标 |
| `memory_classes` | 每类的 owner、space_template 等判定表；恰有一个 fallback |
| `narrow_dims` | 声明 session/project/agent 等条目收窄维 |
| 已登记空间、成员和合法安全上下文 | 提供真实权限依据 |
| 写入 `system_metadata.coords` / 检索 `Context.extensions.coords` | 显式请求本次路由/坐标收窄 |

最新授权装配片段：

```yaml
authorizer:
  standard:
    target: standard
    params:
      grant_store: default
      delegation_store: default
  default:
    target: space_aware
    params:
      delegate: standard
```

这仍不是全部协作配置，必须配合上表的 CloudEngine、Router、成员事实和安全 Runtime。**不能只把旧 permission target 改成 space_aware。** 本提交已把生产内容读写判定收敛到 Authorizer；旧示例 `examples/config_template.yml` 的 permission 开启说明尚未完全同步，单照抄可能装配失败。Router 判定表字段可参考该示例，但空间授权以最新 `assembly.py` 和 SpaceAwareAuthorizer 为准。

只开启 Router、不配空间治理，会在装配阶段拒绝。仅开启空间治理而不启用路由是合法组合。Schema Evolver 尚未接普通 Router；中期记忆也不按该路由分流。`agent_llm` 输出 memory_class 不等同于开启群体记忆。

依据：`api/memory_api_impl/write_ops.py::_routes_by_decision/_write_target`、`api/memory_api_impl/assembly.py::_reject_routing_without_space_authorization/_warn_inert_permission_namespace`、`construction/router_impl/llm_router.py`、`control/collective/`、`common/security/authorization/authorization_impl/space_aware_authorizer.py`。

## 18. 视频构建：可定位片段与事件摘要

### 18.1 原理、场景与例子

视频里既有说了什么，也有屏幕展示了什么。只保留语音转写会漏掉视觉步骤；只保留一个全片摘要又不能定位证据。

例如一段排障演示：

```text
00:30 展示错误日志
01:10 修改证书权限
02:00 reload 成功
```

CLM 是片段级记忆，回答“哪个位置展示了修改”；ELM 是事件级记忆，回答“这次排障整体做了什么”。

### 18.2 数据与代码流

```text
视频 URI + Scope
  -> submit_ingest：后台任务，返回 job_id
  -> 后台调用一次 add
  -> RoutingNormalizer -> VideoNormalizer
       ASR 语音转写 + 视觉场景处理
       -> clips/events 结构化 JSON 文本
  -> SimpleIngestor 的源 MemoryUnit
  -> video profile 的 OrchestratingEvolver
  -> VideoMemoryExtractor：
       clips -> CLM MemoryUnit
       events -> ELM MemoryUnit
  -> 原生去重/保存/索引
```

每条仍是 MemoryUnit，附带 `modal_type=multimodal`、`memory_level=clm/elm`、媒体来源和定位信息。CLM/ELM 不是 L0/L1，也不是 TIME 树。

### 18.3 如何开启

以官方 `examples/config_multimodal.yml` 为配置依据，必须同时连接：

1. `normalizer.default.target=routing`，video 路由到 video Normalizer。
2. ASR、文本 LLM 和视觉 LLM 的具名端口。
3. `extractor.video.target=video_memory`。
4. `evolver.video` 引用 video Extractor。
5. `pipeline.default.target=metadata`，把 `pipeline=video` 路由到 video profile。
6. `retriever.multimodal` 用于后续检索。

调用必须使用视频模态、正确 profile 及抽取路径；普通文本直写不自动成为视频记忆。需要多模态可选依赖、系统 `ffmpeg/ffprobe`、可访问且获准的媒体 URI/本地根目录。当前 AgentEngine 是文本路径，不能套用。

视频 profile 示例明确 `layer_annotator: null`，避免把媒体 CLM/ELM 与普通 L0/L1 混用。静音视频可走视觉及固定窗口路径，不必因无 ASR 内容就全部失败。

依据：`examples/config_multimodal.yml`、`common/normalizer/normalizer_impl/video_normalizer.py`、`video_pipeline.py`、`construction/extractor_impl/video_memory_extractor.py`、`control/job_impl/ingest_job.py`、`docs/features/construction/F05-construction-spec-multimodal-design.md`。

## 19. 从零选择一条构建路线

| 手里有什么 | 首先考虑 | 先核实的风险 |
| --- | --- | --- |
| 人工整理好的知识片段 | 普通直写 | 原文是否已适合检索、分类器是否需要真实模型 |
| 多轮用户-助手聊天 | infer + agent_llm | 角色、消息日期、上下文补全与抽取遗漏 |
| 一次完整执行轨迹 | procedural | Engine 支持、原始轨迹另行留档、重复写入 |
| 持续进行的会话 | middle | 常驻调度、连续性切批、失败归档边界 |
| 需要稳定属性和时间线 | Schema | Schema 覆盖、身份统一、Source-first、属性版本 |
| 希望直接检查和编辑记忆 | 文档模式 | Constructor/Shadow 对齐、外部编辑的 ID 变化 |
| 希望按活动层层回顾 | TIME 树 | 可靠时间、实际建树、查询预设与完整性 |
| 需要团队共享并保护私人信息 | 群体记忆 | 先建立真实空间权限，再配内容归属 |
| 视频回忆与证据定位 | 视频 profile | 模型/媒体依赖、异步状态、CLM/ELM 粒度 |

可以组合的能力也不应一次全开。先观察输入实际变成什么 MemoryUnit，再确认落盘和索引，最后用配套的检索路径验证，这比只检查 YAML 中是否写了 true 更可靠。
