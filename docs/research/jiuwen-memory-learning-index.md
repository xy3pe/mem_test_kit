# JiuwenMemory 学习指南：从历史信息到可用记忆

调研日期：2026-11-05。面向读者：第一次接触记忆引擎、希望理解原理及源码的人。

## 1. 阅读入口与版本依据

建议依次阅读：

1. 本文：先理解共同概念、默认行为和能力地图。
2. [记忆构建篇](jiuwen-memory-construction-learning.md)：原始信息怎样变成记忆，怎样分类、更新、建立索引。
3. [记忆检索篇](jiuwen-memory-retrieval-learning.md)：问题怎样变成检索请求，怎样找回、排序和组织记忆。

本次分析的是 **JiuwenMemory 官方开发分支的固定快照**，不是本评测仓库正在使用的生产版本：

| 项目 | 本次核验结果 |
| --- | --- |
| 官方仓库 | `https://gitcode.com/openJiuwen/agent-memory.git` |
| 分支 | `mem2.0` |
| 分析提交 | `e76828da5b8a67bfa27761cedde54a23de97e5c2` |
| 提交时间 | 2026-11-05 10:32:43 +08:00，即 2026-11-04 18:32:43 -08:00 |
| 本次本地源码目录 | `/tmp/jiuwen-memory-study-20261105`，独立于评测仓库 |
| 最新性核验 | 本次重新 fetch 后，`HEAD`、`origin/mem2.0`、`FETCH_HEAD` 一致 |
| 分析方法 | 设计文档说明目的；当前实现确认行为；工厂装配、默认配置和调用参数确认启用条件 |

“最新”仅指本次核验时上述远端分支的最新提交，不表示所有发布版本、部署实例都已经使用它。没有修改远端部署、切换本项目的 SUT 版本或启动评测。

两篇正文中的源码路径都以官方仓库根目录为起点；章节末的依据列出文件和关键类/方法。示例中的人名、项目和模型输出是**教学示意，不是实际执行结果**。YAML 是覆盖配置片段，不是完整的生产配置。

## 2. 第一性原理：记忆引擎到底解决什么问题

假设助手今天知道：

```text
10 月 1 日：用户说，支付服务现在部署在北京。
10 月 20 日：用户说，已经迁到杭州，北京实例已经下线。
11 月 5 日：用户问，支付服务现在在哪里？之前怎么迁的？
```

如果把所有历史直接塞进模型输入，会遇到四件事：

1. 历史持续增长，超出模型能一次接收的长度。
2. 许多句子只是寒暄、重复或未经确认的建议。
3. 新旧事实可能冲突，“以前在北京”不能被当成“现在在北京”。
4. 相关信息散落在多次对话、工具执行记录或视频中。

因此可以把记忆引擎理解为一个带来源、时间和权限约束的信息系统：

```text
历史输入
  -> 筛出/保留值得记的信息
  -> 转成有结构的记忆
  -> 保存记忆本体
  -> 建立便于查找的索引

当前问题
  -> 理解查什么、在哪个范围查
  -> 找回候选记忆
  -> 去掉不可见/失效/不相关的内容
  -> 排序并组织返回内容
  -> 由上层 Agent/LLM 依据证据回答
```

**检索不等于生成回答。** 本指南中的 `PipelineRetriever` 返回记忆条目，不负责替用户回答“杭州”。Query Rewrite、抽取和摘要虽然可能调用 LLM，但它们分别在处理检索词、记忆事实和记忆表示，不是最终问答。

原理上的收益需要实测。拥有某个模块，不等于召回率一定提高；抽取遗漏、模型误判、错误配置和额外延迟都可能抵消收益。

## 3. 先理解八个词

| 概念 | 小白可以怎样理解 | 在引擎里的作用 |
| --- | --- | --- |
| MemoryUnit | 一张有编号、有来源的记忆记录 | 构建、存储、检索共同使用的数据对象 |
| 真源/记忆本体 | 系统真正保存并回读的完整记录 | 不能把搜索分数或摘要索引当成事实本身 |
| 索引 | 从正文或属性派生出的查找结构 | 按关键词、向量、关系等方式快速定位记忆 |
| Scope | 记忆属于哪个组织、空间、用户、代理和会话 | 决定存储归属及查询范围，不是自然语言相关性 |
| Extractor | 从原始输入提取可独立理解的信息 | 例如把“就选第二个方案”补全成具体决定 |
| Evolver | 记忆演进的编排者 | 调抽取、去重、版本更新、抽象或关联等算子 |
| Recaller | 某一种“找候选”的方法 | 关键词、向量和图等召回 |
| Reranker/Discloser | 候选复核排序器/返回内容组织器 | 前者决定先看谁，后者决定给多少细节 |

“向量”是把文本映射为数字列表的表示。“向量相似”表示模型认为内容接近，不代表事实相同。

“token”是模型处理文本的计数单位，不等于字数。这里的 token 预算估计不能当成任意模型精确的输入 token 数。

依据：官方 `jiuwen_memory/common/type_def/memory.py`、`common/type_def/scope.py`、`construction/evolver.py`、`retrieval/types.py`、`retrieval/retriever_impl/pipeline_retriever.py`。

### 3.1 阅读代码流时会遇到的工程词

| 术语 | 在本文中的意思 |
| --- | --- |
| API / SDK | API 是程序调用的接口；SDK 是把接口包装成易调用对象的软件包 |
| HTTP / CLI / MCP | 分别是网络请求、命令行、供 Agent 接入工具的协议入口；不是三套记忆算法 |
| Engine | 协调一次写入或检索的引擎对象，决定采用哪条处理路径 |
| Runtime | 管理引擎及后台任务生命周期的宿主；程序退出后，进程内任务也不会继续执行 |
| 算子/组件 | 只承担一个步骤的对象，例如抽取器、向量模型、精排器 |
| 工厂/装配/依赖注入 | 工厂按配置创建对象；装配把对象连接起来；依赖注入是把模型、存储等交给需要它们的组件 |
| target / 具名实例 | target 是算法实现名；default、video 等具名实例是可被其他组件引用的一份配置 |
| profile | 为某类请求预先连接的一组组件，例如文本与视频各用一组；不是用户画像 |
| KV | 键值存储，例如用 `/memory/某个ID` 这个键读取完整记忆 |
| chunk / embedding | chunk 是文本片段；embedding 是模型把片段转成数字向量的过程或结果 |
| Scope / security | 前者描述数据范围；后者提供可信身份和授权依据。声明“我是 Alice”不等于证明有权读取 Alice 的数据 |
| fallback / best effort | 失败时走替代方案 / 尽力处理；都不表示原能力执行成功，须观察错误和轨迹 |

## 4. 一张全链路图

```text
SDK / HTTP / CLI / MCP
          |
          v
MemoryAPI：校验参数、认证授权、确定写入/检索范围
          |
          v
MemoryEngine：选处理路径；可按 profile 选择一套组件
          |
     +----+-------------------------------+
     |                                    |
     v                                    v
构建路径                                检索路径
RawPayload                             RetrievalQuery + Scope
  -> Ingestor                            -> QueryParser
  -> MemoryUnit                          -> DomainStore 多路召回
  -> 直写 或 Evolver                     -> 回读记忆本体、复核过滤
  -> IndexBuilder                        -> Fuser
  -> 真源 + 派生索引                     -> Reranker
                                         -> 披露/树展开/可选属性时间线
                                         -> RetrievalResult
                                                  |
                                                  v
                                         上层 Agent/LLM 组织回答
```

这里有两个容易忽略的角色：

| 角色 | 负责什么 | 为什么需要 |
| --- | --- | --- |
| StoreManager | 统一提供 KV、全文、向量、图、实体、文档等具名存储端口 | 保证写入侧和读取侧访问同一套数据 |
| DomainStore | 提供面向记忆的读写和召回操作 | 让上层不用分别操纵每一个数据库 |

`IndexBuilder` 是建索引记忆的统一写入口，不只是“生成一个 embedding”。在普通路径中它同时交付记忆本体和检索索引。`/messages/` 抽取上下文缓存是例外，由 Evolver 直接维护，不属于普通可检索记忆。

依据：`api/memory_api_impl/write_ops.py::WriteOpsMixin.add_async`、`control/engine_impl/in_memory_engine.py::write`、`construction/index_builder_impl/hybrid_index_builder.py::build`、`storage/store_manager_impl/composite_store_manager.py`。

## 5. 四种“层级”不能混为一谈

| 维度 | 例子 | 是什么关系 |
| --- | --- | --- |
| 认知类别 `tier` | episodic 事件、semantic 事实、procedural 做法 | 一条记忆“记的是什么” |
| 同条记忆的内容层 `layers` | L0 摘要、L1 要点、L2 正文 | **同一个 MemoryUnit** 的不同表示 |
| 跨条记忆的 TIME 树 | Snapshot -> TimeSpan -> Scene -> Event | 多个 MemoryUnit 的父子结构 |
| 视频记忆粒度 | CLM 片段级、ELM 事件级 | 从同一个视频产生的不同粒度记录 |

此外，`memory_class=user_profile/long_term_memory/daily_memory` 是 agent 抽取和文档分类使用的归属类别，不等同于 `tier`，也不等同于生命周期。

例如：“用户偏好书面交接”可同时是 `tier=semantic`、`memory_class=user_profile`，并拥有自己的 L0/L1；它不因此自动成为某棵树的父节点。

依据：`common/type_def/memory.py`、`common/type_def/hierarchy.py`、`construction/extractor_impl/agent_llm_extractor.py`、`construction/extractor_impl/video_memory_extractor.py`。

## 6. 能力地图与默认状态

“默认”专指 `config/defaults.py::default_config_dict()` 的内置装配，不代表 Docker、agent 插件或本项目评测 profile 的默认值。

| 阶段 | 能力 | 内置默认状态 | 还需要什么 |
| --- | --- | --- | --- |
| 构建 | 普通原文直写、索引 | 默认路径 | 合法 Scope 和安全上下文 |
| 构建 | 长文本预切分 | 默认超过 8000 字符切分 | 可用 `max_unit_chars` 调整 |
| 构建 | 对话事实抽取 | 组件已装配，不自动执行 | 调用时 `system_metadata.infer=true`；真实模型和合适 Extractor |
| 构建 | 过程记忆 | 按调用触发 | `procedural=true`；支持该路径的 Engine |
| 构建 | 中期记忆转长期 | 按调用触发 | `infer=true`、`middle=true`、周期调度器和 JobFactory |
| 构建 | 语义去重与版本演进 | 普通抽取链路会经过 | 实际效果依赖 embedding、LLM 和阈值 |
| 构建 | 动态抽取/巩固编排 | 默认 Evolver 不选 dynamic | 显式选择 `evolver.target=dynamic`、定义并引用 prompt |
| 构建 | 高层抽象、关系关联 | 算子存在，不随每次 add 自动执行 | 显式 CONSOLIDATE/ASSOCIATE 任务或定时注册 |
| 构建 | L0/L1 标注 | 默认未装配 Annotator | 配置 `layer_annotator`；仅在接入的演进路径生效 |
| 构建 | L0/L1 索引 | 支持默认打开 | 必须实际有 L0/L1 内容和对应存储端口 |
| 构建 | Schema 属性抽取/身份统一 | 默认关闭 | Schema 开关、专用 Extractor/Evolver、Schema 文件 |
| 构建/检索 | 文档记忆 | 默认关闭 | 文档开关、正确 Constructor、Markdown/Shadow 端口 |
| 构建/检索 | TIME 层级记忆 | 默认关闭 | 总开关、有效叶节点、显式或已注册的建树任务 |
| 构建/检索 | 群体记忆与归属路由 | 默认不启用完整组合 | CloudEngine、空间治理、Router、成员事实和可信坐标 |
| 构建/检索 | 视频 CLM/ELM | 非默认专用 profile | 视频依赖、Normalizer/Extractor/Retriever/profile |
| 检索 | 关键词/向量/图 | 向量和图能力默认打开 | 相关索引中必须有数据 |
| 检索 | 上下文感知 Query Rewrite | 默认关闭 | `rewrite_enabled=true`、真实 LLM；上下文由调用方提供 |
| 检索 | 实体关联扩展 | 默认关闭 | `entity_enabled=true`、EntityStore、写入前填好 entities |
| 检索 | 融合 | 默认 RRF | 可按场景选择其他 Fuser |
| 检索 | 精排 | 默认装配 overlap | 真实语义精排需 BGE 或 API Reranker |
| 检索 | 权限、有效期、事件窗等过滤 | 标准流程具备 | 正确 Scope/权限事实、时间字段和显式过滤条件 |
| 检索 | 预算自适应披露 | 默认不是完整自适应实现 | 选择 structured Discloser，调用时请求 ADAPTIVE |
| 检索 | Schema Temporal 属性时间线 | 默认关闭 | 构建好属性记忆、开启扩展、提供查询计划或启用自动分支 |
| 检索 | 过程轨迹、部分失败信息 | 支持 | 轨迹需 `with_trajectory=true`；errors 不依赖该开关 |

矩阵依据：`config/defaults.py`、`control/policy_impl/dict_policy_manager.py` 及两篇正文对应章节的装配源码。

## 7. 读配置前必须知道的约定

### 7.1 组件配置：选择“谁来做”

```yaml
extractor:
  default:
    target: agent_llm
    params:
      llm: default
      extractor_language: cn
```

逐层解释：

| 配置部分 | 含义 |
| --- | --- |
| `extractor` | 组件类型的命名空间 |
| `default` | 这类组件的一份具名实例，不代表算法名称 |
| `target: agent_llm` | 选择注册名为 agent_llm 的实现 |
| `params` | 传给这份组件的参数和依赖引用 |
| `llm: default` | 引用 llm 命名空间的 default 实例，共享同一对象 |
| `extractor_language: cn` | 选择该实现的中文提示词 |

**索引构建器的命名空间叫 `constructor`，不是 `index_builder`。** 其他组件通过 `params.index_builder: default` 引用 `constructor.default`。

### 7.2 三种启用条件，缺一类都可能不生效

| 条件类型 | 例子 | 生效方式 |
| --- | --- | --- |
| 装配配置 | `schema_enabled`、`write_document`、`rewrite_enabled` | 构建组件时决定；通常需重新装配 |
| 运行策略 | `hierarchy.enabled`、`hierarchy.auto_derive` | PolicyManager 管理；只有组件实际读取的键才生效 |
| 每次调用参数 | `infer`、`middle`、`channels`、`schema_temporal` | 只影响当前请求，不能随意移到 globals 里 |

周期任务还多一道条件：**宿主程序必须注册任务并保持 Runtime 存活**。只写 scheduler 配置不会凭空开始定期总结。

**组件按整份具名实例替换，不递归合并 params。** 例如重新声明 `evolver.default`，旧的 target 和全部 params 都被换掉；必须写 target，并重列要保留的 `extractor: default`、`llm: default` 等引用。否则可能创建匿名 fallback 组件，而不是使用已配置的真实模型。这也是正文 YAML 中反复显式列依赖的原因。

`globals` 按第一层 key 覆盖；其中自定义 `globals.policies` 会替换整张默认策略表，应保留仍然需要的键。不要在同一 YAML 中重复写顶层 `globals` 或 `evolver`，后写的键可能覆盖前写内容。

默认策略表虽然保留 `rerank.enabled`，但本次源码的标准 PipelineRetriever 没有读取该策略键。真正控制精排的是装配配置 `rerank_enabled` 和内部请求的 `rerank`；不要仅修改同名 policy 就认为已切换精排。

SDK 直接装配使用本指南的顶层组件结构；官方服务配置示例常把这整段放在 `memory_api:` 下面。环境变量占位符的展开由相应入口负责，不要假定所有 SDK 配置读取器都会替换 `${...}`。

依据：`config/context.py`、`common/factory/factory.py`、`config/defaults.py`、`construction/index_builder.py::IndexBuilderProducer.TOP_NAME`、`control/policy_impl/dict_policy_manager.py::_build`。

### 7.3 内置默认是简化栈，不是生产语义能力

| 组件 | 内置实现 | 必须理解的限制 |
| --- | --- | --- |
| LLM | echo | 回显输入，不是真正推理模型 |
| Embedder | hashing，64 维 | 确定性词项投影，不等于语义 embedding 模型 |
| Reranker | overlap | 词重叠排序，不等于神经网络语义精排 |
| Tokenizer | whitespace | 按空白切词，连续中文检索不一定适合 |
| KV/全文/向量/图 | memory | 主要是进程内演示数据，不等于持久化部署 |
| Abstractor | concat | 拼接，不等于 LLM 生成高质量画像 |
| Associator | keyword | 规则关联，不等于任意因果推理 |
| Extractor | dynamic_llm，fallback 指向 keyword | 没有调用级抽取策略时，默认实际委托规则抽取，不自动变成 LLM 事实抽取 |

学习阶段可以靠它看对象和流程；判断实际记忆质量时，应先确认使用的真实模型、中文分词、持久化存储以及运行 profile。

真实 LLM 接线示意如下。地址、模型与密钥均为占位，必须替换；密钥不应提交进仓库。

```yaml
llm:
  default:
    target: openai
    params:
      llm_base_url: https://llm.example.invalid/v1
      llm_api_key: REPLACE_WITH_SECRET
      llm_model: REPLACE_WITH_MODEL
      llm_temperature: 0.0
```

这里的 `openai` 是仓库里兼容接口适配器的 target 名，不代表只能连接某一家服务。各消费者还须通过 `params.llm: default` 引用它。

## 8. 如何验证自己真的理解并启用了能力

不要只看“没有报错”。对每个特性，至少检查：

1. **输入**：当前 Engine 是否支持；请求是否携带了正确触发参数。
2. **中间数据**：是否产出了预期 `MemoryUnit`、`layers`、`entities` 或 Schema 属性。
3. **持久化**：写到了正确真源和 Scope；不是只留在临时 `/messages/`。
4. **索引**：相关索引端口是否存在且已写入；空图、空实体表不会自动补全。
5. **检索**：轨迹显示正确通道和分支；结果是否符合权限、时间和预算预期。
6. **降级**：是否回退原始 query、跳过 L0/L1、缺少向量能力或发生部分写入。

文档中的代码流是对固定提交的静态分析，不是本次运行日志；本次没有执行真实模型、数据库集成或端到端性能评测。因此不提供未经测量的耗时、成本或质量提升百分比。

## 9. 原始材料导航

以下均是官方仓库内路径。设计文档可能保留历史“未实现”或旧装配路径，须结合最新源码和文档末尾的交付记录阅读。

| 阅读目的 | 主要材料 |
| --- | --- |
| 总体接口和控制 | `docs/specs/S02-memory-api.md`、`S03-control.md` |
| 构建/检索契约 | `docs/specs/S05-construction.md`、`S04-retrieval.md` |
| 数据结构与配置 | `docs/specs/S07-common.md`、`S08-config.md` |
| 默认装配 | `jiuwen_memory/config/defaults.py` |
| 对话抽取 | `docs/features/construction/F09-agent-llm-extractor.md` |
| Schema | `docs/features/construction/F08-entity-schema-extension.md` |
| 内容分层/TIME 树 | `docs/features/common/F01-memory-layer.md`、`F08-memory-tree.md` |
| 文档记忆 | `docs/features/storage/F08-document-memory.md` |
| 群体记忆 | `docs/features/control/F07-collective-memory-design.md` |
| Query Rewrite/实体扩展 | `docs/features/retrieval/F08-query-rewrite.md`、`F06-entity-recall-channel.md` |
| Schema 时序检索 | `docs/features/retrieval/F07-schema-temporal-entity.md` |
| 视频 | `docs/features/construction/F05-construction-spec-multimodal-design.md` |
| 定时演进 | `docs/features/F04-dreaming.md` |

这组文档是**外部引擎学习材料**，不替代本项目的 canonical 架构，不对本项目当前部署行为作承诺。
