# Agent Memory 配置画布特性核对

## 2026-12-07 画布、保存和 YAML 验收

核对上游 `origin/mem2.0@fb3170e0a113`。记忆方案编辑页的「功能清单」与此处使用同一份索引。选择「特性」按原编号查找，选择「原生实现」查看工厂注册目标的可选状态，点击组件名打开画布检查器。[逐项清单](../../template/evaluation/configs/console_feature_inventory.yml)

| 验收项 | 结果 | 核对方法 |
| --- | --- | --- |
| 源码功能能否在画布中找到 | 200 项特性、44 项基础 API、79 个工厂命名空间的 180 个具名实现均可查。200 项中，98 项有配置入口、12 项部分可配、28 项属于请求操作、39 项属于部署或集成、4 项在工作台其他页面、13 项属于上游评测、6 项受上游实现限制。 | 逐行比对 Atlas 的名称和代码标识。从固定提交的 Python 语法树独立提取工厂注册，检查每个画布跳转目标存在。对选定源码另列出 392 个可静态识别的字面量读参名及位置。动态生成的键不在该数字内。 |
| 保存能否发现缺漏或冲突 | 保存前检查字段、具名实例、检索流程、演进模式绑定、特性依赖及模型预设。显式集合维度、精排协议、LLM 实现或推理强度与模型绑定冲突时会报错。修改已保存方案失败时保留原版本。 | 用不存在的参数和检索器、互斥的类型范围、无 Schema 的时序检索、未装配的启动实例和不同维度的模型预设逐项提交。启动时重新核对所选模型。 |
| 文本和画布能否往返 | 「方案 YAML」保存引擎、SDK/MCP 模式、评测档位、模型引用、能力包和显式覆盖；可粘贴并载入。只读「原生配置 YAML」显示按当前源码和模型装配的 `memory_api`，任务启动时再绑定存储、凭据和执行策略。 | 从保存记录导出、解析、重新计算配置指纹；在 Chrome 中载入非默认 CloudEngine/MCP 方案、保存并重开。重复键和有冲突的 YAML 都会提示。 |
| 已保存设置能否到达使用方 | 278 个参数定义。87 个布尔开关按适用组件逐一开关，SDK/MCP 共 **348/348** 组原生读回相符。另取 125 个有非默认可选值的枚举和数值字段，326 组中 318 组按预期读回，8 组模型冲突按预期拒绝。 | 表格、字符串和外部服务的全部取值组合不计入这两组数字。独立用例从导入的方案实例化上游递归分块器并实际分块。用归档的 2020 年事实查询 2023 年，启用归档和完整时间线回退时返回该事实，分别关闭其中一个条件后返回空。 |

本轮新增了 CloudEngine 的三项消息路由参数、三个引擎的演进模式绑定表、分块器和关联器的实现选择、时序检索的归档和回退选项、经验抽取条数、工具调用阈值和分层标注阈值。另用 1536 维模型复核了普通 SDK 的默认、L0、L1 向量集合以及冻结配置的默认、Schema 实体集合，现在都继承所选模型的维度。方案显式选择 OpenAI 兼容 Embedding 时经过评测适配器。

仍需调用方或专门环境的事项：

- 部分可配的 12 项在清单中逐项说明范围。例如存储域有默认域控件，9 个命名空间有具名实例编辑器，原生托管模型的运行时热切换尚未进入评测。
- API 请求、Portal、部署和上游评测程序均可按源码标识查询。模型、数据库、媒体、密钥和权限仍需由实际运行环境提供。
- 本轮验证覆盖方案保存、任务配置生成和选定原生组件行为。没有启动正式单题评测，也没有对每一种物理后端执行真实读写。

复核入口为[来源和开关矩阵回归](../../tests/integration/local_mini8/test_canvas_source_inventory.py)、[任务装配和原生组件回归](../../tests/integration/local_mini8/test_daily_console.py)、[保存失败与往返回归](../../tests/unit/evaluation/control/test_console_profiles.py)和[浏览器回归](../../tests/e2e/local_mini8/test_plugin_library_labels.cjs)。在项目规定的 Python 测试环境中设置 `CANVAS_AUDIT_ATLAS` 为原始 HTML、`CANVAS_AUDIT_SUT` 为清单固定提交的干净检出，再运行对应 unittest，可复核逐项来源和全部布尔开关。

最终验收中，63 个相关 Python 测试和 4 个 Chrome 测试全部通过。全仓 unittest 运行 841 项，16 项跳过，8 项报错或断言失败，均与改动前复现的竞品并发、精排降级、调度样本数据及日评趋势问题一致。

## 2026-12-07 首轮复核（本轮补齐前）

上次逐行检查了 200 项特性。Phase 70 随后补充了画布和启动快照，之前的“77 项缺失”是修改前的数字。此次重新获取远程默认分支，固定到 `fb3170e0a113d6c067e53ec0b37357e0f97b1b68`。复核发现一处快照引用错误、四个缺少控件的数值参数，以及下表中仍需单独接入的功能。 [上游提交](https://atomgit.com/openJiuwen/agent-memory/commit/fb3170e0a113d6c067e53ec0b37357e0f97b1b68) · [Phase 70 验收](../development/phase-70-canvas-feature-bindings.md)

| 检查对象 | 本次结果 |
| --- | --- |
| 特性表 | 200 行的引用文件全部存在。194 行至少有一处上下文原样匹配。逐项重新定位了 BGE 半精度（92、94）、批处理错误策略（120）、接续视图（193）、Portal 嵌入来源和标签页会话（195、196）。195 的旧 HTTP 配置键在当前源码中已废弃。 |
| 基础 API | 44 行的引用文件全部存在。43 行的上下文原样匹配，第 12 行已重新定位到 `query_ops.py` 的 `delete`。删除、归档、批处理、接续视图等属于请求操作，日评的写入和检索主路径不能覆盖这些操作。 |
| 工厂注册 | 特性表列出 78 个命名空间。按源码的 `TOP_NAME` 和具名注册扫描，共 79 个命名空间、180 个实现，名单与上次源码核对一致。表外的一个是 `profile_merge`。 |
| 页面配置目录 | 已运行的本机工作台返回 263 个参数定义、39 个画布节点、8 个能力包、3 种引擎。此次新增 4 个数值参数后，工作区版本的目录为 267 个参数。该上游提交没有静态配置目录，工作台仍从内置定义生成控件。 |
| 启动配置 | 对目录中全部 86 个布尔参数分别设为真、假，走 SDK 和 MCP 正常配置生成入口。344 次装配均读回期望值。用 BGE 实现检查 BGE 专用开关，给周期画像整理启用 Markdown，并按原生策略表读取带点键的字符串布尔值。 |
| 枚举和数值 | 另对 119 个可取非默认值的枚举和数值字段做了 316 次装配。真实任务配置合成后，313 次按对应原生路径读回期望值。固定模型预设的 MCP 用例中，模型实现变为 `evaluation_llm`，两组集合的试填维度 1025 均变为模型预设的 1024。此计数覆盖配置传递，未检验每个算子的业务输出。 |
| 代码增量 | 相比上次的上游提交，三个非合并提交分别修复实体 LINK 的 ES 批量写入、按来源坐标隔离集体日记，并增加 Portal 本机 Agent 管理。前两项改变引擎行为，后一项属于部署管理。三项均未新增方法插件注册。 |

### 本次修正

- **演进器引用关联器。** 在普通 SDK 基线中，演进器引用 `associator.default`。在 MCP 和启用实体检索的 SDK 快照中，以前即使显式设置了 `associator_deep_discovery`，也会因缺少引用而创建匿名 `keyword` 关联器。现在编辑默认关联器后，演进器引用具名实例，并保留其 `associate` 模型角色。已有显式引用优先。 [上游依赖解析](https://atomgit.com/openJiuwen/agent-memory/blob/fb3170e0a113d6c067e53ec0b37357e0f97b1b68/jiuwen_memory/common/factory/factory.py#L229) · [评测演进器](../../template/evaluation/model_access/evolver_adapter.py) · [启动装配](../../template/evaluation/control/canvas_features.py)
- **补齐四个阈值。** 关联器新增向量余弦相似度、关键词 Jaccard、实体匹配阈值，原生默认分别为 0.7、0.3、0.8。索引构建器新增实体语义匹配阈值，默认 0.95，启用实体索引时用于决定关联已有实体或插入新实体。回归从公共目录读取字段，经过 YAML 回读，检查两个接入方式生成的实例值。 [关联候选](https://atomgit.com/openJiuwen/agent-memory/blob/fb3170e0a113d6c067e53ec0b37357e0f97b1b68/jiuwen_memory/construction/associator_impl/llm_associator.py#L375) · [实体索引](https://atomgit.com/openJiuwen/agent-memory/blob/fb3170e0a113d6c067e53ec0b37357e0f97b1b68/jiuwen_memory/construction/index_builder_impl/entity_index_builder.py#L334) · [控件定义](../../template/evaluation/configs/console_canvas_features.yml)

### 仍缺失或只支持一部分

| 所属组件 | 已接入 | 本次确认的缺口 |
| --- | --- | --- |
| 记忆引擎 | 可选 InMemoryEngine、CloudEngine、AgentEngine，均绑定命名的构建、检索、调度和演进组件 | CloudEngine 读取的 `message_type_key`、`default_message_type`、`default_pipeline_name` 没有方案控件；按演进模式指定 `mode_evolvers` 也没有编辑器。 [上游引擎装配](https://atomgit.com/openJiuwen/agent-memory/blob/fb3170e0a113d6c067e53ec0b37357e0f97b1b68/jiuwen_memory/control/engine_impl/cloud_engine.py#L1293) |
| Schema 抽取器、时序检索 | 实体识别、合并、属性裁剪、查询模式和无日期属性 | 文件选择限内置两份 Schema。查询没有 `include_archived` 或 `fallback_policy=full_timeline` 的控件和请求绑定。前者决定是否纳入归档属性，后者决定区间没有匹配时是否返回完整时间线。 [请求生成](../../template/evaluation/sut/schema_temporal.py) · [上游时间查询](https://atomgit.com/openJiuwen/agent-memory/blob/fb3170e0a113d6c067e53ec0b37357e0f97b1b68/jiuwen_memory/retrieval/schema_temporal/model.py#L526) |
| 索引构建器、抽取器 | 索引构建器直接选 `hybrid`，另有文档、证据图专项流程。抽取器直接选 4 种实现，经验和视频流程另行装配 | 上游分别注册 7 和 9 种。缺少独立选择 `unified`、`forward`、`fulltext`、`vector` 构建器和 `keyword`、`document_fact`、`dynamic_llm` 抽取器的入口。 |
| 去重器、分块器、关联器 | 去重规则和作用域可设，默认模型关联器可调整；证据关联器可由任务接续启用 | 去重器的 `keyword/project_team/shadow/vector`、分块器的 `fixed_window/recursive`、默认关联器的 `keyword/llm` 均没有独立实现选择器。 |
| 检索器、检索数据面 | 图、向量、分层索引可启用，默认域的检索流程和经验分区可设 | 8 种注册的召回器无法按实例逐路组装。请求级 `channels`、层级结果汇总／展开缺少方案入口。具名域策略只暴露 `domain_stores.default` 两项。 |
| Embedding、图存储、全文存储 | Embedding 可选 OpenAI、BGE-M3。图存储可选内存、KV、nano-graphrag。全文索引使用 Elasticsearch，分片可由专项配置装配 | 缺少独立选择 `hashing`、`neo4j`、openGauss 全文存储的入口。已有 openGauss 选项属于向量存储。 |
| 经验、分层标注、画像整理 | 已有经验流程、标注实现、画像整理周期及模型 | 经验抽取的 `category_write_limit`、经验评估的 `tool_call_threshold`、标注器的 `layer_annotator_threshold` 缺控件。画像可选合并模型，但不能配置 `globals.memory_consolidation.profile_merge` 的具名或内联实例。 [上游画像装配](https://atomgit.com/openJiuwen/agent-memory/blob/fb3170e0a113d6c067e53ec0b37357e0f97b1b68/jiuwen_memory/api/memory_api_impl/assembly.py#L894) |
| 实例管理、模型服务 | 19 个组件实例可设 `new_instance`，9 个命名空间可派生具名实例并在启动时选用，支持按角色冻结模型参数 | 其余命名空间没有通用实例编辑器。冻结快照会把模型绑定为评测适配器 `evaluation_llm`，不能通过原生托管接口在运行中替换模型。 |
| 向量存储、外部精排 | 方案可填默认集合维度、Schema 集合维度和精排协议，模型预设也有相应设置 | 普通 SDK 编译能写入集合维度。任务使用冻结快照时，两组维度都由所选模型预设的 Embedding 维度覆盖；启用并配置外部精排角色时，模型预设也会覆盖画布的 `reranker_dialect`。改模型预设能生效，单独改画布值不能保证生效。 [任务配置合成](../../template/evaluation/control/console_profiles.py) · [快照校验](../../template/evaluation/control/console_sdk_profile.py) |
| 日评请求 | SDK 和 MCP 都构造历史写入和检索请求 | `procedural`、`middle`、`middle_interval` 在日评历史构造时过滤。任务接续的 `task_id/anchor/duty/view_budget` 需要专门请求和样本。单纯添加画布开关不能验证这些能力。 [历史写入](../../template/evaluation/scripts/canonical_job_worker.py) · [MCP 客户端](../../template/evaluation/sut/mcp_client.py) |

### 原特性表逐项复核索引

每个编号只归到一行。“有相关控件”表示有开关、参数或专项装配入口，受上表所列实现、实例和请求限制。完整业务效果仍需相应样本或服务验证。

| 当前归属 | 数量 | 原表编号 |
| --- | ---: | --- |
| 有相关控件或专项装配 | 108 | 1–5、7–14、17–67、76–81、86、89–99、104–115、127–128、139–140、159、171–175、177–179、194 |
| 请求参数或单次操作 | 30 | 116–126、129–138、180–183、190–193、196 |
| 部署、集成和门户 | 39 | 15–16、68–75、87–88、101–103、141–155、176、184–189、197–198 |
| 工作台其他入口或旧编辑器 | 4 | 100、156、161、200 |
| 上游自带评测程序 | 13 | 157–158、160、162–170、199 |
| 原生预留、仅存取或已废弃 | 6 | 6、82–85、195 |

本轮覆盖特性表、工厂注册、控件归属和启动配置生成。历史单题有 SDK 和 MCP 主路径的运行观测；本轮未重新跑题。分片实际存取、非默认数据库、视频输入、画像后台任务、技能发布及模型热更新均不计入本轮运行验证。逐种注册实现的所有私有构造参数也未获得运行验证。

## 2026-12-06 历史基线

核对日期为 2026-12-06。Agent Memory 使用远端默认分支 `origin/mem2.0` 的提交 `3527a4c951f26fc9b82e63124b11237c321c163d`。画布取本机工作台实际返回的配置目录与当前方案编辑器。该目录的参考版本为 `f70df2a80e16`，来源标记为 `bundled_fallback`，列出 111 个参数和 8 个能力包。远端提交也未提供工作台查找的两处静态 `config_schema.json`。选用新源码运行，并不会自动增加画布选项。

核对范围为 `agent-memory-atlas.html#features` 的 200 行。编号沿用原表顺序，同一行列出的子选项仍按一项统计。对照依据包括远端源码、画布控件、方案字段投影及 SDK/MCP 启动装配。下文另列在源码里发现的表外参数、插件实现。此轮验证止于配置解析与装配代码，没有运行模型或采集召回结果。

### 当时的缺口概览

| 特性表分组 | 可配 | 部分 | 缺失 | 请求／操作 | 部署／集成 | 其他入口 | 上游评测 | 上游限制 | 合计 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 索引与检索 | 7 | 3 | 3 | 0 | 0 | 0 | 0 | 1 | 14 |
| 写入与演化 | 0 | 2 | 16 | 0 | 2 | 0 | 0 | 0 | 20 |
| Schema 与时序 | 10 | 0 | 4 | 0 | 0 | 0 | 0 | 0 | 14 |
| 空间、经验与接续 | 0 | 0 | 25 | 0 | 0 | 0 | 0 | 0 | 25 |
| 认证、隐私与审计 | 0 | 0 | 7 | 0 | 14 | 0 | 0 | 4 | 25 |
| 模型与存储 | 2 | 1 | 19 | 0 | 4 | 1 | 0 | 0 | 27 |
| 请求选项 | 1 | 2 | 0 | 30 | 0 | 0 | 0 | 0 | 33 |
| 接入与部署 | 0 | 2 | 0 | 0 | 19 | 0 | 0 | 1 | 22 |
| 评测运行 | 1 | 0 | 0 | 0 | 0 | 3 | 13 | 0 | 17 |
| 装配与配置 | 0 | 0 | 3 | 0 | 0 | 0 | 0 | 0 | 3 |
| 合计 | 21 | 10 | 77 | 30 | 39 | 4 | 13 | 6 | 200 |

“可配”表示表中所说的开关有方案入口和对应配置路径。“部分”表示只能配置一部分，或启动路径会丢失配置。“缺失”指方法、组件或实例装配尚无控件。请求／操作和部署／集成也没有同等的方案入口，分别列出其实际归属。其他入口指工作台另有入口或历史编辑器提供相关字段。上游评测指 Agent Memory 仓自带的评测程序。上游限制包括仅可存取的策略、预留项和废弃项。

| 画布位置 | 已有能力 | 缺少的设置 |
| --- | --- | --- |
| 抽取器、Schema 演进器、时序检索 | Schema 选择、结构化抽取、时序识别、三种排序、格式化和原文回补 | 实体身份解析、合并判定、属性合并和属性裁剪的四个独立开关（34–36、39）；每次查询的归档与无日期策略（127–130） |
| 演进器、去重器 | 写入推理、相似度阈值、同层过滤 | 抽取去重单独启停、作用域过滤、动作集合、关联深挖、分层标注器（18–23）；过程写入和延迟转长期还涉及请求构造（116–117） |
| 检索器、存储 | 图、实体及分层索引开关，Redis、Elasticsearch 和 Milvus 的指定实例 | 独立图后端与图召回器、经验筛选器、域级检索方式和具名流程；文档真源、影子索引、分片、PostgreSQL/openGauss 等后端（2、11–13、25–26、104–114） |
| 分词、Embedding、精排 | jieba/whitespace、OpenAI 接口、API 和词重叠精排 | jieba 模式/HMM、HanLP/spaCy 降级、本地 BGE 精度与归一化、LLM 重排冲突处理（90、92–99） |
| 空间、经验、任务接续 | 可选三个引擎 | 缺少类别路由、层级树、经验整理/技能发布、接续注册表/关系/冲突处理、生命周期策略及隐私规则组件（28–31、46–86、174、177–179） |
| 引擎与接入 | SDK 或每任务独立 MCP 服务 | MCP 固定使用 Streamable HTTP 和 required 认证；stdio、认证模式和 Swarm/MindVault 接入选项没有方案控件（139–155） |

### 当时能保存但未进入启动快照的设置

用本机 `/api/canonical-profile/resolve` 解析一个 MCP 草案，同时给六个参数设置非默认值。两个字段在方案与 SDK 快照中一致，另外四个只存在于方案解析结果中。

| 参数 | 方案解析值 | MCP 使用的 SDK 快照 |
| --- | --- | --- |
| `query_parser.default.params.sanitize_enabled` | true | true |
| `retriever.default.params.min_score` | 0.25 | 0.25 |
| `retriever.default.params.secondary_rank_enabled` | true | 缺键 |
| `query_parser.default.params.sanitize_strip_code` | true | 缺键 |
| `globals.importance_category_prompt_enabled` | true | 缺键 |
| `globals.dedup_tier_filter` | true | 缺键 |

普通 SDK 方法编译逐个写入解析后的方法字段。MCP，以及启用 Schema、实体索引或外部 API 精排的部分 SDK 方案，会走固定字段的 SDK 快照。这条路径只投影 `sdk.BASE` 收录的字段，启动时移除另一条 `memory_overrides` 输入，再从快照装配运行配置。目录中的 111 个参数有 22 个不在快照模板中；上表四个是已用非默认值复核的实例。判断具体字段时还需核查启动时的专门绑定，例如写入推理另由 `infer` 传入。 [方案编译](../../template/evaluation/control/canonical_method_profile.py) · [任务装配](../../template/evaluation/control/daily_console.py) · [运行配置生成](../../local-mini8/run.py)

这 22 个目录参数按对象列在下表，便于复查其余字段的启动绑定。

| 对象 | 未纳入 SDK 固定模板的字段 |
| --- | --- |
| `globals` | `max_unit_chars`、`importance_category_prompt_enabled`、`dedup_top_k`、`dedup_min_similarity`、`dedup_tier_filter` |
| `extractor.default.params` | `extractor_min_confidence` |
| `evolver.default.params` | `dedup_medium_similarity`、`dedup_high_similarity` |
| `query_parser.default.params` | `sanitize_strip_code` |
| `recaller.vector.params` | `min_similarity` |
| `fuser.default.params` | `k`、`bm25_k1`、`bm25_b`、`bm25_lexical_weight` |
| `retriever.default.params` | `rerank_enabled`、`rerank_max_query_chars`、`rerank_max_doc_chars`、`secondary_rank_enabled` |
| `secondary_scorer.default.params` | `score_band`、`importance_weight`、`recency_weight`、`recency_tau_days` |

### 当时在特性表以外的源码发现

| 位置 | 远端支持、画布未单独暴露的配置 | 实现依据 |
| --- | --- | --- |
| 用户画像与周期整理 | `globals.memory_consolidation.enabled`、`interval_seconds`、`profile_merge`、`llm`。画像合并工厂新增 `profile_merge: llm`，要求可用的文档存储。自动整理还检查存储根目录与文档写入，默认周期为四小时。特性表的注册清单没有这个工厂。 | [assembly.py:152](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/assembly.py#L152)、[assembly.py:894](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/assembly.py#L894)、[assembly.py:1107](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/assembly.py#L1107) |
| Schema 抽取 | 每段会话最多实体数、每实体最多属性数、抽取输出 token 上限（`max_entities_per_conversation`、`max_properties_per_entity`、`schema_extract_max_tokens`）。现有控件另行覆盖 Schema 文件、批大小、校验次数。 | [entity_schema_extractor.py:1519](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/extractor_impl/entity_schema_extractor.py#L1519) |
| Schema 演进 | 实体召回 Top K、实体判定重试次数和回退上限、属性合并 Top K 与回退上限，及冲突整理的最小簇大小。 | [schema_orchestrating_evolver.py:369](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/evolver_impl/schema_orchestrating_evolver.py#L369) |
| 时序分支 | `schema_temporal_lookup_batch_threshold`、属性分配系数上下限、实体精排文本上限，以及执行线程数和召回超时。后两项属于执行资源策略。 | [pipeline.py:266](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/pipeline.py#L266)、[pipeline_retriever.py:993](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/retriever_impl/pipeline_retriever.py#L993) |
| 写入上下文 | 使用最近原文的条数 `recent_originals_limit` 与相关记忆数 `related_memories_top_k`。这两项控制演进输入；画布已有的主评 Top K 用于检索评分。 | [orchestrating_evolver.py:2437](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/evolver_impl/orchestrating_evolver.py#L2437) |

### 当时的逐项结果

表中“源码”指上述远端提交的实现。特性表快照中 196 行能在该提交中找到至少一处匹配的带上下文代码片段。其余四行已重新定位（92、94、195、196），其中 195 的行为已经变化。

### 索引与检索

| 原表序号 | 功能与字段 | 画布结论 | 具体边界 | 源码 |
| ---: | --- | --- | --- | --- |
| 1 | 向量检索<br>`globals.vector_enabled` | 可配 | 索引构建器的混合召回能力包可切换向量通道；须同时有 Embedding 和向量端口。 | [composite_domain_store.py:1508](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/domain_store_impl/composite_domain_store.py#L1508)、[document_flag.py:68](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/config/document_flag.py#L68) |
| 2 | 图关系召回<br>`globals.graph_enabled` | 部分 | 有 graph_enabled；组件库缺 graph_store 的实现选择和图召回器的独立装配。 | [composite_domain_store.py:1503](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/domain_store_impl/composite_domain_store.py#L1503) |
| 3 | 分层索引<br>`globals.layers_index_enabled` | 可配 | 支持 layered_index 能力包。L0/L1 专用索引端口沿用装配值。 | [hybrid_index_builder.py:263](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/index_builder_impl/hybrid_index_builder.py#L263)、[composite_domain_store.py:1514](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/domain_store_impl/composite_domain_store.py#L1514) |
| 4 | 按实体扩展关键词检索<br>`globals.entity_enabled` | 可配 | 支持 entity_recall 能力包及 ES 实体存储，须写入实体关联后才能扩展召回。 | [hybrid_index_builder.py:240](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/index_builder_impl/hybrid_index_builder.py#L240)、[keyword_recaller.py:326](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/domain_store_impl/keyword_recaller.py#L326) |
| 5 | 候选精排<br>`globals.rerank_enabled` | 可配 | 检索器有外部 API 和词重叠精排能力包，能设置此总开关。 | [pipeline_retriever.py:942](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/retriever_impl/pipeline_retriever.py#L942) |
| 6 | 精排策略值（仅供读写）<br>`globals.policies["rerank.enabled"]` | 上游限制 | 策略接口可以存取此值。用于 PipelineRetriever 精排的实际开关见 5。 | [dict_policy_manager.py:46](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/policy_impl/dict_policy_manager.py#L46)、[pipeline_retriever.py:942](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/retriever_impl/pipeline_retriever.py#L942) |
| 7 | 按重要度和时效二次排序<br>`globals.secondary_rank_enabled` | 部分 | 检索器暴露同名实例开关，次级排序器有权重字段。MCP 快照未投影开关及权重。 | [pipeline_retriever.py:946](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/retriever_impl/pipeline_retriever.py#L946) |
| 8 | 查询清洗<br>`query_parser.<实例>.params.sanitize_enabled` | 可配 | 查询解析器有清洗开关，在非默认值验证中进入启动快照。 | [simple_query_parser.py:282](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/query_parser_impl/simple_query_parser.py#L282) |
| 9 | 从查询中移除代码块<br>`query_parser.<实例>.params.sanitize_strip_code` | 部分 | 可选清洗时去除代码块。已实测方法解析保留 true，MCP 快照缺键。 | [simple_query_parser.py:283](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/query_parser_impl/simple_query_parser.py#L283) |
| 10 | 查询改写<br>`query_parser.<实例>.params.rewrite_enabled` | 可配 | 查询解析器有必选开关，启动时绑定 rewrite 模型。 | [simple_query_parser.py:284](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/query_parser_impl/simple_query_parser.py#L284) |
| 11 | 经验候选筛选<br>`retriever.<实例>.params.selector_enabled` | 缺失 | 缺少 selector 的经验候选筛选开关和选择器实例。 | [pipeline_retriever.py:954](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/retriever_impl/pipeline_retriever.py#L954) |
| 12 | 存储后端的检索方式<br>`store_manager.<实例>.params.domain_stores.<域>.preferred_retrieval_pipeline` | 缺失 | 缺少域存储的三种检索方式选择，不能对比逐段召回与后端直接检索。 | [composite_domain_store.py:106](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/domain_store_impl/composite_domain_store.py#L106) |
| 13 | 按名称选择检索流程<br>`engine.<实例>.params.retrieval_pipelines / Context.extensions.retrieval_pipeline` | 缺失 | 引擎不能配置具名检索流程表，查询也没有按名称选择流程的入口。 | [config_experience.yml:59](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/examples/config_experience.yml#L59) |
| 14 | 候选结果的最低相关度<br>`retriever.<实例>.params.min_score / min_score_ratio / min_score_ratio_uncalibrated` | 可配 | 检索器分别提供绝对阈值、已精排及未校准的相对阈值。 | [defaults.py:246](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/config/defaults.py#L246) |

### 写入与演化

| 原表序号 | 功能与字段 | 画布结论 | 具体边界 | 源码 |
| ---: | --- | --- | --- | --- |
| 15 | 部署级合并抽取<br>`deployment.merge_extract` | 部署／集成 | 部署选项。合并抽取与跨进程锁均未作为执行环境选项引入。 | [assembly.py:1290](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/assembly.py#L1290)、[local_support.py:201](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/local_support.py#L201) |
| 16 | 多实例写入锁<br>`deployment.multi_instance` | 部署／集成 | 部署选项。合并抽取与跨进程锁均未作为执行环境选项引入。 | [segments.py:131](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/write_orchestrator_impl/segments.py#L131) |
| 17 | 让模型评估重要度类别<br>`globals.importance_category_prompt_enabled` | 部分 | 有重要度类别提示开关；实测 MCP 快照缺键，类别到分数的映射也无控件。 | [defaults.py:61](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/config/defaults.py#L61) |
| 18 | 抽取时去重<br>`evolver.<实例>.params.dedup_extract` | 缺失 | 写入推理可选；常规演进器的独立去重步骤不能单独启停。 | [orchestrating_evolver.py:2443](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/evolver_impl/orchestrating_evolver.py#L2443) |
| 19 | 只在同一记忆层级内去重<br>`dedup.<实例>.params.dedup_tier_filter` | 部分 | 有等效的全局去重层级过滤字段；实测 MCP 快照缺键。 | [vector_dedup.py:176](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/dedup_impl/vector_dedup.py#L176) |
| 20 | 只在指定作用域内去重<br>`dedup.<实例>.params.dedup_scope_filter` | 缺失 | 画布有若干相似度阈值，缺作用域过滤及 DynamicEvolver 的动作集合。 | [vector_dedup.py:177](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/dedup_impl/vector_dedup.py#L177) |
| 21 | 允许的去重动作<br>`evolver.<实例>.params.dedup_decisions` | 缺失 | 画布有若干相似度阈值，缺作用域过滤及 DynamicEvolver 的动作集合。 | [config_experience.yml:86](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/examples/config_experience.yml#L86) |
| 22 | 用模型发现遗漏的关联<br>`associator.<实例>.params.associator_deep_discovery` | 缺失 | 缺少关联器及分层标注器的实现、依赖和相应选择。 | [llm_associator.py:911](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/associator_impl/llm_associator.py#L911) |
| 23 | 分层标注器<br>`evolver.<实例>.params.layer_annotator` | 缺失 | 缺少关联器及分层标注器的实现、依赖和相应选择。 | [config_multimodal.yml:78](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/examples/config_multimodal.yml#L78) |
| 24 | 严格匹配写入路线<br>`pipeline.<实例>.params.strict_routes` | 缺失 | 缺少可组装的写入路由、归一化流程和相应路由策略。 | [metadata_pipeline.py:186](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/pipeline_impl/metadata_pipeline.py#L186) |
| 25 | 用 Markdown 保存记忆正文<br>`globals.write_document` | 缺失 | 缺少 Markdown 真源、影子索引及文件监视的配置组合。 | [document_flag.py:22](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/config/document_flag.py#L22)、[document_flag.py:68](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/config/document_flag.py#L68) |
| 26 | 文档变更监听<br>`globals.watch_document` | 缺失 | 缺少 Markdown 真源、影子索引及文件监视的配置组合。 | [assembly.py:1181](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/assembly.py#L1181) |
| 27 | 周期任务的备用实例接管<br>`globals.dreaming_standby` | 缺失 | 缺少周期任务锁与备用实例接管配置。 | [dreaming.py:339](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/dreaming.py#L339) |
| 28 | 树形记忆<br>`globals.policies["hierarchy.enabled"]` | 缺失 | 分层索引已有开关；建树、自动派生、跨用户及各阶段摘要模式均无入口。 | [dict_policy_manager.py:51](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/policy_impl/dict_policy_manager.py#L51)、[query_ops.py:729](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/query_ops.py#L729) |
| 29 | 周期建树<br>`globals.policies["hierarchy.auto_derive"]` | 缺失 | 分层索引已有开关；建树、自动派生、跨用户及各阶段摘要模式均无入口。 | [background.py:40](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/evolution/background.py#L40) |
| 30 | 跨用户建树<br>`hierarchy_composer.<实例>.params.allow_cross_user` | 缺失 | 分层索引已有开关；建树、自动派生、跨用户及各阶段摘要模式均无入口。 | [default_composer.py:462](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/hierarchy_composer_impl/default_composer.py#L462) |
| 31 | 父节点的摘要生成方式<br>`globals.hierarchy_profiles.<类型>.stage_options.<阶段>.summary_mode` | 缺失 | 分层索引已有开关；建树、自动派生、跨用户及各阶段摘要模式均无入口。 | [defaults.py:71](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/config/defaults.py#L71)、[event_pipeline.py:80](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/hierarchy_composer_impl/event_pipeline.py#L80) |
| 174 | 跨用户内容已脱敏声明<br>`router.<实例>.params.memory_classes[].sanitized` | 缺失 | 缺少可组装的写入路由、归一化流程和相应路由策略。 | [router.py:793](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/router.py#L793) |
| 175 | 视频归一化与检索<br>`normalizer.<实例>.params.routes.video / pipeline.<实例>.params.routes.video` | 缺失 | 缺少可组装的写入路由、归一化流程和相应路由策略。 | [config_multimodal.yml:8](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/examples/config_multimodal.yml#L8)、[config_multimodal.yml:59](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/examples/config_multimodal.yml#L59) |
| 194 | 抽取提示词语言<br>`extractor.<实例>.params.extractor_language` | 缺失 | 缺少 agent_llm/team_llm 实现选择及其提示词语言选项。 | [agent_llm_extractor.py:820](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/extractor_impl/agent_llm_extractor.py#L820) |

### Schema 与时序

| 原表序号 | 功能与字段 | 画布结论 | 具体边界 | 源码 |
| ---: | --- | --- | --- | --- |
| 32 | 结构化记忆<br>`globals.schema_enabled` | 可配 | 有 Schema 总开关与配套演进器、抽取器；现有 SDK 编辑器限定两份 Schema 文件。 | [assembly.py:940](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/assembly.py#L940) |
| 33 | 抽取前筛选 Schema<br>`extractor.<实例>.params.enable_schema_selection` | 可配 | Schema 抽取器提供抽取前的 Schema 选择开关。 | [entity_schema_extractor.py:1515](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/extractor_impl/entity_schema_extractor.py#L1515) |
| 34 | 实体身份解析<br>`globals.schema_entity_resolution_enabled` | 缺失 | Schema 演进器支持身份解析及候选合并判定，方案目前无法分别关闭。 | [schema_orchestrating_evolver.py:369](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/evolver_impl/schema_orchestrating_evolver.py#L369) |
| 35 | 判断候选实体是否合并<br>`globals.schema_entity_merge_decision_enabled` | 缺失 | Schema 演进器支持身份解析及候选合并判定，方案目前无法分别关闭。 | [schema_orchestrating_evolver.py:376](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/evolver_impl/schema_orchestrating_evolver.py#L376) |
| 36 | 属性内容合并<br>`globals.use_property_merge` | 缺失 | Schema 演进器支持属性值合并，方案缺独立开关。 | [schema_orchestrating_evolver.py:389](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/evolver_impl/schema_orchestrating_evolver.py#L389) |
| 37 | 按时间检索实体属性<br>`globals.schema_temporal_enabled` | 可配 | 有时序总开关、强制分支及自动识别开关；实际查询上下文另见 127–130。 | [pipeline.py:219](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/pipeline.py#L219) |
| 38 | 自动识别时间查询<br>`retriever.<实例>.params.schema_temporal_auto_enabled` | 可配 | 有时序总开关、强制分支及自动识别开关；实际查询上下文另见 127–130。 | [pipeline.py:239](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/pipeline.py#L239) |
| 39 | 筛选每个实体的属性<br>`retriever.<实例>.params.schema_temporal_shrink_enabled` | 缺失 | 时序组件可调属性数量，但没有 shrink_enabled 来关闭属性筛选阶段。 | [pipeline.py:286](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/pipeline.py#L286) |
| 40 | 同一实体的属性排序<br>`retriever.<实例>.params.schema_temporal_property_rerank_enabled` | 可配 | 时序组件分别提供这三个重排步骤的开关。 | [pipeline.py:282](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/pipeline.py#L282) |
| 41 | 直接命中的属性排序<br>`retriever.<实例>.params.schema_temporal_direct_property_rerank_enabled` | 可配 | 时序组件分别提供这三个重排步骤的开关。 | [pipeline.py:290](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/pipeline.py#L290) |
| 42 | 时间查询中的实体排序<br>`retriever.<实例>.params.schema_temporal_entity_rerank_enabled` | 可配 | 时序组件分别提供这三个重排步骤的开关。 | [pipeline.py:294](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/pipeline.py#L294) |
| 43 | 时间线格式化<br>`retriever.<实例>.params.schema_temporal_formatting_enabled` | 可配 | 时序组件可配置格式化、原文证据回补及回补策略。 | [pipeline.py:318](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/pipeline.py#L318) |
| 44 | 用原始记录补充属性证据<br>`retriever.<实例>.params.schema_temporal_source_fallback_enabled` | 可配 | 时序组件可配置格式化、原文证据回补及回补策略。 | [pipeline.py:301](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/pipeline.py#L301) |
| 45 | 补充来源证据的条件<br>`retriever.<实例>.params.schema_temporal_source_policy` | 可配 | 时序组件可配置格式化、原文证据回补及回补策略。 | [selector.py:331](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/selector.py#L331) |

### 空间、经验与接续

| 原表序号 | 功能与字段 | 画布结论 | 具体边界 | 源码 |
| ---: | --- | --- | --- | --- |
| 46 | 空间必填<br>`globals.policies["scope.require_space"]` | 缺失 | 引擎可选 CloudEngine；空间准入与自动建兜底空间的策略没有控件。 | [local_support.py:662](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/local_support.py#L662) |
| 47 | 自动创建兜底空间<br>`globals.policies["space.auto_create_fallback"]` | 缺失 | 引擎可选 CloudEngine；空间准入与自动建兜底空间的策略没有控件。 | [pep_ops.py:227](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/pep_ops.py#L227) |
| 48 | 记忆归属路由<br>`router.<实例>.params.memory_classes` | 缺失 | 缺少记忆类别规则编辑器，无法逐类指定匹配、回退和跨用户行为。 | [memory_api.py:175](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api.py#L175)、[config_template.yml:198](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/examples/config_template.yml#L198) |
| 49 | 默认归属类别<br>`router.<实例>.params.memory_classes[].fallback` | 缺失 | 缺少记忆类别规则编辑器，无法逐类指定匹配、回退和跨用户行为。 | [config_template.yml:204](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/examples/config_template.yml#L204) |
| 50 | 仅标记类别<br>`router.<实例>.params.memory_classes[].record_only` | 缺失 | 缺少记忆类别规则编辑器，无法逐类指定匹配、回退和跨用户行为。 | [config_template.yml:180](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/examples/config_template.yml#L180) |
| 51 | 跨用户的记忆类别<br>`router.<实例>.params.memory_classes[].cross_user` | 缺失 | 缺少记忆类别规则编辑器，无法逐类指定匹配、回退和跨用户行为。 | [config_template.yml:130](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/examples/config_template.yml#L130) |
| 52 | 经验存储与整理<br>`globals.experience` | 缺失 | 画布没有经验存储、经验整理与技能发布的配套组件。 | [experience.py:966](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/experience.py#L966) |
| 53 | 生成技能<br>`globals.experience.skill / curated_spaces[].skill` | 缺失 | 画布没有经验存储、经验整理与技能发布的配套组件。 | [experience.py:982](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/experience.py#L982) |
| 54 | 技能发布<br>`globals.experience.skill_release / curated_spaces[].skill_release` | 缺失 | 画布没有经验存储、经验整理与技能发布的配套组件。 | [experience.py:985](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/experience.py#L985) |
| 55 | 经验复现次数的计算方式<br>`globals.experience.repro_unit / curated_spaces[].repro_unit` | 缺失 | 画布没有经验存储、经验整理与技能发布的配套组件。 | [experience.py:988](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/experience.py#L988) |
| 56 | 仅发布技能文件<br>`abstractor.<实例>.params.publish_files_only` | 缺失 | 画布没有经验存储、经验整理与技能发布的配套组件。 | [skill_abstractor.py:1005](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/abstractor_impl/skill_abstractor.py#L1005) |
| 57 | 经验数据分区<br>`store_manager.<实例>.params.domain_stores.<域>.experience_partition` | 缺失 | 画布没有经验存储、经验整理与技能发布的配套组件。 | [composite_domain_store.py:142](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/domain_store_impl/composite_domain_store.py#L142) |
| 58 | 任务接续模式<br>`continuity.default.params.mode` | 缺失 | 缺少 continuity 服务节点，不能设置注册表、连接器、依赖组件或关系类型。 | [service.py:174](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/continuity_impl/service.py#L174) |
| 59 | 限定单个进程写入任务注册表<br>`continuity.default.params.single_writer` | 缺失 | 缺少 continuity 服务节点，不能设置注册表、连接器、依赖组件或关系类型。 | [repository.py:22](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/continuity_impl/repository.py#L22) |
| 60 | 临时注册表<br>`continuity.default.params.allow_ephemeral` | 缺失 | 缺少 continuity 服务节点，不能设置注册表、连接器、依赖组件或关系类型。 | [repository.py:24](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/continuity_impl/repository.py#L24)、[runtime_configuration.py:27](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/runtime_configuration.py#L27) |
| 61 | 可信连接器<br>`globals.continuity_connectors.<连接器>.enabled` | 缺失 | 缺少 continuity 服务节点，不能设置注册表、连接器、依赖组件或关系类型。 | [service.py:1581](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/continuity_impl/service.py#L1581) |
| 62 | 接续任务检索<br>`continuity.default.params.embedder` | 缺失 | 缺少 continuity 服务节点，不能设置注册表、连接器、依赖组件或关系类型。 | [server.yaml:74](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/examples/role_memory/server.yaml#L74) |
| 63 | 从接续记录中抽取记忆<br>`continuity.default.params.derivation_extractor` | 缺失 | 缺少 continuity 服务节点，不能设置注册表、连接器、依赖组件或关系类型。 | [service.py:1777](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/continuity_impl/service.py#L1777) |
| 64 | 证据关系自动发现<br>`continuity.default.params.relation_associator` | 缺失 | 缺少 continuity 服务节点，不能设置注册表、连接器、依赖组件或关系类型。 | [server.yaml:81](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/examples/role_memory/server.yaml#L81) |
| 65 | 证据冲突处理<br>`continuity.default.params.conflict_resolver` | 缺失 | 缺少 continuity 服务节点，不能设置注册表、连接器、依赖组件或关系类型。 | [service.py:1850](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/continuity_impl/service.py#L1850) |
| 66 | 到期记忆处置<br>`globals.policies["lifecycle.expired_active.target"]` | 缺失 | 缺少生命周期策略组件，无法选择过期或已被替代记忆的处置方式。 | [kv_lifecycle_manager.py:55](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/lifecycle_impl/kv_lifecycle_manager.py#L55) |
| 67 | 已有新版本的旧记忆处置<br>`globals.policies["lifecycle.superseded.target"]` | 缺失 | 缺少生命周期策略组件，无法选择过期或已被替代记忆的处置方式。 | [kv_lifecycle_manager.py:56](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/lifecycle_impl/kv_lifecycle_manager.py#L56) |
| 177 | 禁止改写到默认空间<br>`router.<实例>.params.memory_classes[].no_fallback` | 缺失 | 缺少记忆类别规则编辑器，无法逐类指定匹配、回退和跨用户行为。 | [router.py:749](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/router.py#L749) |
| 178 | 关系对称性<br>`continuity.default.params.relation_types.<类型>.symmetric` | 缺失 | 缺少 continuity 服务节点，不能设置注册表、连接器、依赖组件或关系类型。 | [catalog.py:42](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/relations/catalog.py#L42) |
| 179 | 关系传递性<br>`continuity.default.params.relation_types.<类型>.transitive` | 缺失 | 缺少 continuity 服务节点，不能设置注册表、连接器、依赖组件或关系类型。 | [catalog.py:35](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/relations/catalog.py#L35) |

### 认证、隐私与审计

| 原表序号 | 功能与字段 | 画布结论 | 具体边界 | 源码 |
| ---: | --- | --- | --- | --- |
| 68 | 服务入口认证与授权<br>`security.default.target / security.default.params.authenticator` | 部署／集成 | 属于服务安全运行时。选择 MCP 后，画布不提供这些部署策略和组件绑定。 | [runtime.py:242](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/runtime.py#L242) |
| 69 | 启动时检查授权管理能力<br>`globals.require_grant_management` | 部署／集成 | 属于服务安全运行时。选择 MCP 后，画布不提供这些部署策略和组件绑定。 | [assembly.py:1051](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/assembly.py#L1051) |
| 70 | 存储加密<br>`globals.storage_encryption_enabled / STORAGE_ENCRYPTION_ENABLED` | 部署／集成 | 属于服务安全运行时。选择 MCP 后，画布不提供这些部署策略和组件绑定。 | [encryption.py:42](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/config/encryption.py#L42)、[compose.py:451](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/deploy/encryption/compose.py#L451) |
| 71 | 审计链校验<br>`security.default.params.audit_integrity` | 部署／集成 | 属于服务安全运行时。选择 MCP 后，画布不提供这些部署策略和组件绑定。 | [runtime.py:288](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/runtime.py#L288) |
| 72 | 安全运行时加密能力<br>`security.default.params.cryptography` | 部署／集成 | 属于服务安全运行时。选择 MCP 后，画布不提供这些部署策略和组件绑定。 | [runtime.py:277](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/runtime.py#L277) |
| 73 | 允许测试用审计组件<br>`security.default.params.allow_test_only_security` | 部署／集成 | 属于服务安全运行时。选择 MCP 后，画布不提供这些部署策略和组件绑定。 | [runtime.py:305](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/runtime.py#L305) |
| 74 | 密钥文件初始化<br>`key_provider.<实例>.params.create_key_file` | 部署／集成 | 属于服务安全运行时。选择 MCP 后，画布不提供这些部署策略和组件绑定。 | [local_envelope.py:830](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/cryptography/cryptography_impl/local_envelope.py#L830) |
| 75 | 允许网关省略校验密钥<br>`authenticator.<实例>.params.allow_no_gateway_key` | 部署／集成 | 属于服务安全运行时。选择 MCP 后，画布不提供这些部署策略和组件绑定。 | [trusted_authenticator.py:146](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/authentication/authentication_impl/trusted_authenticator.py#L146) |
| 76 | 隐私保护<br>`globals.privacy_enabled` | 缺失 | 缺少 privacy、原文保护存储及本人身份验证配置，无法制作分级写入与披露方案。 | [base.py:177](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/privacy/base.py#L177) |
| 77 | 同时使用内置与自定义隐私规则<br>`privacy.default.params.use_builtin_rules` | 缺失 | 缺少 privacy、原文保护存储及本人身份验证配置，无法制作分级写入与披露方案。 | [static_privacy_classifier.py:117](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/privacy/privacy_impl/static_privacy_classifier.py#L117) |
| 78 | 隐私检测规则<br>`privacy.default.params.rules[].enabled / rule_overrides.<规则>.enabled` | 缺失 | 缺少 privacy、原文保护存储及本人身份验证配置，无法制作分级写入与披露方案。 | [static_privacy_classifier.py:160](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/privacy/privacy_impl/static_privacy_classifier.py#L160) |
| 79 | 按敏感级别处理写入<br>`privacy.default.params.levels[].write` | 缺失 | 缺少 privacy、原文保护存储及本人身份验证配置，无法制作分级写入与披露方案。 | [policy.py:38](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/privacy/privacy_impl/policy.py#L38) |
| 80 | 按敏感级别控制原文显示<br>`privacy.default.params.levels[].reveal` | 缺失 | 缺少 privacy、原文保护存储及本人身份验证配置，无法制作分级写入与披露方案。 | [policy.py:19](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/privacy/privacy_impl/policy.py#L19) |
| 81 | 查看原文时验证本人身份<br>`human_authenticator.default.target` | 缺失 | 缺少 privacy、原文保护存储及本人身份验证配置，无法制作分级写入与披露方案。 | [assembly.py:970](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/assembly.py#L970) |
| 82 | 用模型识别敏感内容（预留）<br>`privacy.default.params.llm_enabled` | 上游限制 | 上游 regex 隐私实现遇到 llm_enabled=true 会拒绝启动。 | [regex.py:730](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/privacy/privacy_impl/regex.py#L730) |
| 83 | 分级同步策略（预留）<br>`privacy.default.params.levels[].sync_mode` | 上游限制 | 上游校验并保存策略枚举，源码明确标注执行逻辑待实现。 | [policy.py:22](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/privacy/privacy_impl/policy.py#L22) |
| 84 | 分级保留策略（预留）<br>`privacy.default.params.levels[].retention_mode` | 上游限制 | 上游校验并保存策略枚举，源码明确标注执行逻辑待实现。 | [policy.py:23](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/privacy/privacy_impl/policy.py#L23) |
| 85 | 分级分享策略（预留）<br>`privacy.default.params.levels[].share_mode` | 上游限制 | 上游校验并保存策略枚举，源码明确标注执行逻辑待实现。 | [policy.py:25](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/privacy/privacy_impl/policy.py#L25) |
| 86 | 文档隐私兼容检查<br>`globals.document_enabled` | 缺失 | 该字段参与隐私与文档模式的兼容性检查。切换 Markdown 正文另见 25。 | [assembly.py:1302](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/assembly.py#L1302) |
| 87 | 后台任务跟踪记录器<br>`globals.trace_jobs.default / globals.trace_jobs.types` | 部署／集成 | 缺少服务级任务跟踪器的选择与级别配置。 | [runtime.py:114](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/trace/runtime.py#L114) |
| 88 | 跟踪记录的详细程度<br>`trace.<实例>.params.level` | 部署／集成 | 缺少服务级任务跟踪器的选择与级别配置。 | [defaults.py:184](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/config/defaults.py#L184) |
| 184 | 日志输出目的地<br>`globals.log_output` | 部署／集成 | 新方案不包含日志目的地、级别、文件和路由筛选。 | [base.py:518](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/log/base.py#L518) |
| 185 | 日志级别<br>`globals.log_level` | 部署／集成 | 新方案不包含日志目的地、级别、文件和路由筛选。 | [base.py:514](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/log/base.py#L514) |
| 186 | 日志文件<br>`globals.log_file` | 部署／集成 | 新方案不包含日志目的地、级别、文件和路由筛选。 | [base.py:398](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/log/base.py#L398) |
| 187 | 日志筛选<br>`globals.log_filters.<路由>.include / exclude` | 部署／集成 | 新方案不包含日志目的地、级别、文件和路由筛选。 | [base.py:180](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/log/base.py#L180) |

### 模型与存储

| 原表序号 | 功能与字段 | 画布结论 | 具体边界 | 源码 |
| ---: | --- | --- | --- | --- |
| 89 | 模型思考模式<br>`llm.<实例>.params.enable_thinking / LLM_ENABLE_THINKING` | 部分 | 画布有 reasoning_effort；外部 SDK 装配可由它派生 thinking_enabled，未提供 DashScope 原生布尔项。 | [dashscope_llm.py:119](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/llm/llm_impl/dashscope_llm.py#L119) |
| 90 | 用模型判断重排结果中的冲突<br>`reranker.<实例>.params.enable_resolve` | 缺失 | 上游 LLM 重排器可做冲突判定，画布仅能选择 api 或 overlap。 | [llm_reranker.py:448](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/reranker/reranker_impl/llm_reranker.py#L448) |
| 91 | 远端精排协议<br>`reranker.<实例>.params.reranker_dialect / RERANKER_DIALECT` | 可配 | 远端精排器实例暴露 cohere 与 dashscope 协议选择。 | [api_reranker.py:213](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/reranker/reranker_impl/api_reranker.py#L213) |
| 92 | BGE-M3 半精度计算<br>`embedder.<实例>.params.embedder_bge_m3_fp16` | 缺失 | Embedding 实现只列 openai，重排器只列 api/overlap；没有本地 BGE 实现及其计算选项。 | [bge_m3_embedder.py:203](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/embedder/embedder_impl/bge_m3_embedder.py#L203) |
| 93 | BGE-M3 向量归一化<br>`embedder.<实例>.params.embedder_bge_m3_normalize` | 缺失 | Embedding 实现只列 openai，重排器只列 api/overlap；没有本地 BGE 实现及其计算选项。 | [bge_m3_embedder.py:207](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/embedder/embedder_impl/bge_m3_embedder.py#L207) |
| 94 | BGE 重排模型半精度计算<br>`reranker.<实例>.params.reranker_bge_fp16` | 缺失 | Embedding 实现只列 openai，重排器只列 api/overlap；没有本地 BGE 实现及其计算选项。 | [bge_reranker.py:156](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/reranker/reranker_impl/bge_reranker.py#L156) |
| 95 | 精排分数归一化<br>`reranker.<实例>.params.reranker_bge_normalize` | 缺失 | Embedding 实现只列 openai，重排器只列 api/overlap；没有本地 BGE 实现及其计算选项。 | [bge_reranker.py:158](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/reranker/reranker_impl/bge_reranker.py#L158) |
| 96 | 分词工作模式<br>`tokenizer.<实例>.params.tokenizer_jieba_mode` | 缺失 | 可选 jieba，但不能调整其分词模式或 HMM。 | [jieba_tokenizer.py:109](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/tokenizer/tokenizer_impl/jieba_tokenizer.py#L109) |
| 97 | 用 HMM 识别新词<br>`tokenizer.<实例>.params.tokenizer_jieba_hmm` | 缺失 | 可选 jieba，但不能调整其分词模式或 HMM。 | [jieba_tokenizer.py:110](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/tokenizer/tokenizer_impl/jieba_tokenizer.py#L110) |
| 98 | HanLP 不可用时改用分词器<br>`feature_extractor.<实例>.params.feature_extractor_hanlp_fallback` | 缺失 | 特征抽取器只作为内置依赖显示，不能选择 HanLP/spaCy 和降级策略。 | [hanlp_feature_extractor.py:403](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/feature_extractor/feature_extractor_impl/hanlp_feature_extractor.py#L403) |
| 99 | spaCy 不可用时改用分词器<br>`feature_extractor.<实例>.params.feature_extractor_spacy_fallback` | 缺失 | 特征抽取器只作为内置依赖显示，不能选择 HanLP/spaCy 和降级策略。 | [spacy_feature_extractor.py:496](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/feature_extractor/feature_extractor_impl/spacy_feature_extractor.py#L496) |
| 100 | 模型服务的 HTTPS 证书校验<br>`globals.llm_ssl_verify / embedder_ssl_verify / reranker_ssl_verify` | 其他入口 | 历史 SDK 配置有 TLS 字段。新记忆方案的纯方法字段过滤了连接设置。 | [config.yml:36](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/deploy/docker/online/config.yml#L36)、[config.yml:57](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/deploy/docker/online/config.yml#L57) |
| 101 | Redis 服务端证书校验<br>`kv_store.<实例>.params.ssl_verify / lock.<实例>.params.ssl_verify / REDIS_SSL_VERIFY` | 部署／集成 | 证书验证属于服务连接配置，新方案无对应字段。 | [config.yml:93](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/deploy/docker/online/config.yml#L93) |
| 102 | Elasticsearch 证书校验<br>`fulltext_store.<实例>.params.ssl_verify / entity_store.<实例>.params.ssl_verify / ES_SSL_VERIFY` | 部署／集成 | 证书验证属于服务连接配置，新方案无对应字段。 | [config.yml:121](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/deploy/docker/online/config.yml#L121) |
| 103 | Milvus TLS<br>`vector_store.<实例>.params.ssl_verify / MILVUS_SSL_VERIFY` | 部署／集成 | 证书验证属于服务连接配置，新方案无对应字段。 | [config.yml:151](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/deploy/docker/online/config.yml#L151) |
| 104 | PostgreSQL / openGauss 证书校验<br>`kv_store.<实例>.params.ssl_verify / vector_store.<实例>.params.ssl_verify / PG_SSL_VERIFY` | 缺失 | 证书验证属于服务连接配置，新方案无对应字段。 | [_opengauss.py:337](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/_opengauss.py#L337) |
| 105 | 自动建表<br>`kv_store.<实例>.params.auto_create_schema / vector_store.<实例>.params.auto_create_schema` | 缺失 | 缺少对应后端或分片组件的选择，以及建表、文件、路由或索引设置。 | [postgres_kv.py:441](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/kv_impl/postgres_kv.py#L441)、[pgvector_vector.py:524](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/vector_impl/pgvector_vector.py#L524) |
| 106 | 自动创建向量扩展<br>`vector_store.<实例>.params.create_extension` | 缺失 | 缺少对应后端或分片组件的选择，以及建表、文件、路由或索引设置。 | [pgvector_vector.py:525](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/vector_impl/pgvector_vector.py#L525) |
| 107 | 元数据索引<br>`vector_store.<实例>.params.create_metadata_index` | 缺失 | 缺少对应后端或分片组件的选择，以及建表、文件、路由或索引设置。 | [pgvector_vector.py:519](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/vector_impl/pgvector_vector.py#L519) |
| 108 | 固定 SQLite 数据文件路径<br>`kv_store.<实例>.params.fixed_path` | 缺失 | 缺少对应后端或分片组件的选择，以及建表、文件、路由或索引设置。 | [sqlite_kv_store.py:513](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/kv_impl/sqlite_kv_store.py#L513) |
| 109 | 自动创建本地目录<br>`fs_store.<实例>.params.create_root / graph_store.<实例>.params.create_root` | 缺失 | 缺少对应后端或分片组件的选择，以及建表、文件、路由或索引设置。 | [local_fs.py:145](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/fs_impl/local_fs.py#L145)、[nano_graphrag_graph.py:383](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/graph_impl/nano_graphrag_graph.py#L383) |
| 110 | 更新时允许记录迁移分片<br>`kv_store.<实例>.params.relocate_on_update` | 缺失 | 缺少对应后端或分片组件的选择，以及建表、文件、路由或索引设置。 | [shard_routed_kv.py:875](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/kv_impl/shard_routed_kv.py#L875) |
| 111 | 未知分片的处理方式<br>`shard_resolver.<实例>.params.on_unknown` | 缺失 | 缺少对应后端或分片组件的选择，以及建表、文件、路由或索引设置。 | [shard_routing.py:168](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/shard_routing.py#L168) |
| 112 | 索引分片模式<br>`vector_store / fulltext_store / entity_store / graph_store.<实例>.params.mode` | 缺失 | 缺少对应后端或分片组件的选择，以及建表、文件、路由或索引设置。 | [shard_routed_graph.py:387](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/graph_impl/shard_routed_graph.py#L387)、[shard_routed_vector.py:546](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/vector_impl/shard_routed_vector.py#L546) |
| 113 | 写入后刷新全文索引<br>`fulltext_store.<实例>.params.refresh` | 可配 | 记忆全文索引和 Schema 实体全文索引各有刷新策略。 | [elasticsearch_fulltext.py:582](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/fulltext_impl/elasticsearch_fulltext.py#L582) |
| 114 | 全文分析器<br>`fulltext_store.<实例>.params.text_analyzer / ES_TEXT_ANALYZER` | 缺失 | 可选 Elasticsearch 和刷新策略，未暴露新建索引时使用的分析器。 | [config.yml:118](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/deploy/docker/online/config.yml#L118) |
| 176 | 语音服务证书策略<br>`asr.<实例>.params.asr_ssl_verify` | 部署／集成 | 证书验证属于服务连接配置，新方案无对应字段。 | [video_asr.py:686](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/normalizer/normalizer_impl/video_asr.py#L686) |

### 请求选项

| 原表序号 | 功能与字段 | 画布结论 | 具体边界 | 源码 |
| ---: | --- | --- | --- | --- |
| 115 | 写入时抽取派生记忆<br>`system_metadata.infer` | 可配 | 写入推理能力包最终控制评测写入每条历史的 infer。 | [agent_engine.py:386](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/engine_impl/agent_engine.py#L386) |
| 116 | 写入时抽取过程记忆<br>`system_metadata.procedural` | 请求／操作 | 工作台构造历史时移除 procedural、middle 等字段，只重新注入 infer。 | [in_memory_engine.py:351](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/engine_impl/in_memory_engine.py#L351)、[agent_engine.py:18](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/engine_impl/agent_engine.py#L18) |
| 117 | 暂存原文后转为长期记忆<br>`system_metadata.middle` | 请求／操作 | 工作台构造历史时移除 procedural、middle 等字段，只重新注入 infer。 | [in_memory_engine.py:353](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/engine_impl/in_memory_engine.py#L353) |
| 118 | 请求级合并抽取<br>`system_metadata.merge_extract` | 请求／操作 | 历史写入没有此请求策略的编辑入口。是否随样本传入由适配器和数据决定。 | [local_support.py:214](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/local_support.py#L214) |
| 119 | 要求抽取结果忠于原文<br>`system_metadata.extraction_fidelity_mode` | 请求／操作 | 历史写入没有此请求策略的编辑入口。是否随样本传入由适配器和数据决定。 | [llm_extractor.py:1097](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/extractor_impl/llm_extractor.py#L1097) |
| 120 | 单项失败后继续处理<br>`batch_add / batch_add_async / batch_update 的 continue_on_error` | 请求／操作 | 属于批量操作失败处理策略；当前画布无批量调用配置。 | [memory_api.py:267](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api.py#L267) |
| 121 | 写入归属与检索范围的业务坐标<br>`system_metadata.coords / Context.extensions.coords` | 请求／操作 | 历史写入没有此请求策略的编辑入口。是否随样本传入由适配器和数据决定。 | [memory_api.py:191](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api.py#L191) |
| 122 | 跨空间检索<br>`Context.extensions.spaces` | 请求／操作 | 属于搜索请求或上下文，启动方案没有对应输入。 | [memory_api.py:337](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api.py#L337) |
| 123 | 个人检索<br>`Context.extensions.personal` | 请求／操作 | 属于搜索请求或上下文，启动方案没有对应输入。 | [memory_api.py:334](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api.py#L334) |
| 124 | 检索结果的详细程度<br>`search.disclosure` | 请求／操作 | SDK/MCP 调用均传递评测用 disclosure，方案不能选择 L0/L1/L2/adaptive。 | [memory_api.py:319](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api.py#L319) |
| 125 | 检索轨迹<br>`search.with_trajectory` | 请求／操作 | SDK/MCP 评测搜索均固定请求轨迹，方案不能关闭。 | [memory_api.py:320](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api.py#L320) |
| 126 | 向父节点汇总与展开子节点<br>`search.rollup / expand_depth / hierarchy_kind / hierarchy_role` | 请求／操作 | 属于搜索请求或上下文，启动方案没有对应输入。 | [memory_api.py:356](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api.py#L356) |
| 127 | 属性时间线的查询方式<br>`Context.extensions.schema_temporal.mode` | 部分 | 部分行为由适配器从题目推导 history/range 及是否包含无日期属性，方案不能逐项选择。 | [model.py:30](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/model.py#L30) |
| 128 | 查询包含无日期属性<br>`Context.extensions.schema_temporal.include_undated` | 部分 | 部分行为由适配器从题目推导 history/range 及是否包含无日期属性，方案不能逐项选择。 | [model.py:81](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/model.py#L81) |
| 129 | 查询包含已归档属性<br>`Context.extensions.schema_temporal.include_archived` | 请求／操作 | 属于搜索请求或上下文，启动方案没有对应输入。 | [model.py:62](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/model.py#L62) |
| 130 | 时段无匹配时返回完整时间线<br>`Context.extensions.schema_temporal.fallback_policy` | 请求／操作 | 属于搜索请求或上下文，启动方案没有对应输入。 | [model.py:39](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/schema_temporal/model.py#L39) |
| 131 | 版本写入方式<br>`UpdatePatch.mode` | 请求／操作 | 属于更新、删除、演进、导出、列表或跟踪请求。当前对话评测画布无此调用入口。 | [types.py:341](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/types.py#L341) |
| 132 | 删除方式<br>`DeleteSelector.mode` | 请求／操作 | 属于更新、删除、演进、导出、列表或跟踪请求。当前对话评测画布无此调用入口。 | [types.py:405](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/types.py#L405) |
| 133 | 演进模式<br>`evolve.mode` | 请求／操作 | 属于更新、删除、演进、导出、列表或跟踪请求。当前对话评测画布无此调用入口。 | [evolver.py:32](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/evolver.py#L32) |
| 134 | 演进任务的调度通道<br>`evolve.channel` | 请求／操作 | 属于更新、删除、演进、导出、列表或跟踪请求。当前对话评测画布无此调用入口。 | [types.py:277](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/types.py#L277)、[memory_api.py:444](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api.py#L444) |
| 135 | 周期演进<br>`evolve.dreaming` | 请求／操作 | 属于更新、删除、演进、导出、列表或跟踪请求。当前对话评测画布无此调用入口。 | [__main__.py:502](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_entry/mcp_server/__main__.py#L502) |
| 136 | 复用已有层级树<br>`evolve.reuse_existing` | 请求／操作 | 属于更新、删除、演进、导出、列表或跟踪请求。当前对话评测画布无此调用入口。 | [hierarchy_job.py:109](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/jobs_impl/hierarchy_job.py#L109) |
| 137 | 导出记录中的审计选项<br>`export_space.include_audit` | 请求／操作 | 属于更新、删除、演进、导出、列表或跟踪请求。当前对话评测画布无此调用入口。 | [memory_api.py:783](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api.py#L783) |
| 138 | 本次请求的跟踪设置<br>`extensions.trace` | 请求／操作 | 属于更新、删除、演进、导出、列表或跟踪请求。当前对话评测画布无此调用入口。 | [trace.py:78](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/trace/trace.py#L78) |
| 180 | 个人记忆列表<br>`list.extensions.personal` | 请求／操作 | 属于更新、删除、演进、导出、列表或跟踪请求。当前对话评测画布无此调用入口。 | [query_ops.py:800](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/query_ops.py#L800) |
| 181 | 个人记忆的各状态计数<br>`list.extensions.personal.include_lifecycle_counts` | 请求／操作 | 属于更新、删除、演进、导出、列表或跟踪请求。当前对话评测画布无此调用入口。 | [personal_memory.py:236](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/application/personal_memory.py#L236) |
| 182 | 个人时间概览<br>`list.extensions.personal.overview_timezone` | 请求／操作 | 属于更新、删除、演进、导出、列表或跟踪请求。当前对话评测画布无此调用入口。 | [personal_memory.py:240](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/application/personal_memory.py#L240) |
| 183 | 审计锚点校验<br>`verify_audit.anchor_policy` | 请求／操作 | 属于更新、删除、演进、导出、列表或跟踪请求。当前对话评测画布无此调用入口。 | [chained_hmac.py:356](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/audit_integrity/audit_integrity_impl/chained_hmac.py#L356) |
| 190 | 指定召回通道（检索器接口）<br>`RetrievalQuery.channels` | 请求／操作 | 属于 RetrievalQuery。公开 MemoryAPI.search 未暴露该同名参数，不能直接在 MCP/SDK 公共搜索请求透传。 | [pipeline_retriever.py:416](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/retriever_impl/pipeline_retriever.py#L416)、[query_ops.py:319](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/query_ops.py#L319) |
| 191 | 指定是否精排（检索器接口）<br>`RetrievalQuery.rerank` | 请求／操作 | 属于 RetrievalQuery。公开 MemoryAPI.search 未暴露该同名参数，不能直接在 MCP/SDK 公共搜索请求透传。 | [pipeline_retriever.py:575](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/retriever_impl/pipeline_retriever.py#L575)、[query_ops.py:319](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/query_ops.py#L319) |
| 192 | 检索已归档记忆（检索器接口）<br>`RetrievalQuery.include_archived` | 请求／操作 | 属于 RetrievalQuery。公开 MemoryAPI.search 未暴露该同名参数，不能直接在 MCP/SDK 公共搜索请求透传。 | [pipeline_retriever.py:406](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/retriever_impl/pipeline_retriever.py#L406) |
| 193 | 职责与接续视图<br>`search.task_id / anchor / duty / view_budget` | 请求／操作 | 属于搜索请求或上下文，启动方案没有对应输入。 | [query_ops.py:331](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/query_ops.py#L331) |
| 196 | 浏览器标签页会话<br>`POST /portal/api/bootstrap 的 embedded` | 请求／操作 | 新版 bootstrap 仍识别 embedded；属于 Portal 会话，不进入评测方法。 | [sessions.py:20](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_entry/portal/sessions.py#L20) |

### 接入与部署

| 原表序号 | 功能与字段 | 画布结论 | 具体边界 | 源码 |
| ---: | --- | --- | --- | --- |
| 139 | MCP 传输<br>`MCP_TRANSPORT` | 部分 | 画布可选 SDK/MCP，任务独立服务固定使用 Streamable HTTP，不能选 stdio。 | [__main__.py:77](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_entry/mcp_server/__main__.py#L77) |
| 140 | MCP 认证模式<br>`JIUWEN_MEMORY_MCP_AUTH_MODE` | 部分 | 任务独立服务固定 required 认证；引擎面板没有 MCP 认证模式选项。 | [__main__.py:82](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_entry/mcp_server/__main__.py#L82) |
| 141 | HTTP 认证模式<br>`--auth-mode / JIUWEN_MEMORY_HTTP_AUTH_MODE` | 部署／集成 | 属于独立 HTTP 服务或 CLI 调用方配置。 | [__main__.py:706](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_entry/http_server/__main__.py#L706) |
| 142 | CLI 调用方式<br>`--server / AGENT_MEMORY_SERVER` | 部署／集成 | 属于独立 HTTP 服务或 CLI 调用方配置。 | [__main__.py:53](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_entry/cli/__main__.py#L53) |
| 143 | CLI 本地身份<br>`--auth-mode` | 部署／集成 | 属于独立 HTTP 服务或 CLI 调用方配置。 | [__main__.py:70](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_entry/cli/__main__.py#L70) |
| 144 | Swarm Provider 接入<br>`AgentMemoryMemoryProvider.base_url` | 部署／集成 | 属于 Swarm Provider 与 Portal 集成，方案没有该接入方组件。 | [agent_memory_provider.py:957](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/jiuwenswarm/agent_memory_provider.py#L957) |
| 145 | Swarm 场景<br>`AgentMemoryMemoryProvider.scene` | 部署／集成 | 属于 Swarm Provider 与 Portal 集成，方案没有该接入方组件。 | [memory_scenes.py:10](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/jiuwenswarm/memory_scenes.py#L10) |
| 146 | Swarm 经验功能<br>`AgentMemoryMemoryProvider.experience_space` | 部署／集成 | 属于 Swarm Provider 与 Portal 集成，方案没有该接入方组件。 | [agent_memory_provider.py:1046](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/jiuwenswarm/agent_memory_provider.py#L1046) |
| 147 | Swarm 整理任务<br>`AgentMemoryMemoryProvider.register_experience_jobs` | 部署／集成 | 属于 Swarm Provider 与 Portal 集成，方案没有该接入方组件。 | [agent_memory_provider.py:1316](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/jiuwenswarm/agent_memory_provider.py#L1316) |
| 148 | Swarm 技能同步<br>`AgentMemoryMemoryProvider.skills_dir` | 部署／集成 | 属于 Swarm Provider 与 Portal 集成，方案没有该接入方组件。 | [agent_memory_provider.py:1319](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/jiuwenswarm/agent_memory_provider.py#L1319) |
| 149 | Swarm 接续工具<br>`AgentMemoryMemoryProvider.continuity_enabled / continuity_mode` | 部署／集成 | 属于 Swarm Provider 与 Portal 集成，方案没有该接入方组件。 | [agent_memory_provider.py:963](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/jiuwenswarm/agent_memory_provider.py#L963) |
| 150 | Swarm 管理界面<br>`AgentMemoryMemoryProvider.portal.enabled` | 部署／集成 | 属于 Swarm Provider 与 Portal 集成，方案没有该接入方组件。 | [agent_memory_provider.py:1212](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/jiuwenswarm/agent_memory_provider.py#L1212) |
| 151 | Swarm 视频摄入<br>`JIUWEN_MEMORY_VIDEO_ROOTS / normalizer.<实例>.params.local_media_roots` | 部署／集成 | 属于 Swarm Provider 与 Portal 集成，方案没有该接入方组件。 | [agent_memory_provider.py:186](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/jiuwenswarm/agent_memory_provider.py#L186)、[agent_memory_provider.py:1431](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/jiuwenswarm/agent_memory_provider.py#L1431) |
| 152 | MindVault 框架驱动<br>`agent_security.framework` | 部署／集成 | 属于 MindVault 接入方的驱动、检测器及交付策略。 | [config.py:35](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/agent_security/config.py#L35)、[config.example.yaml:6](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/agent_security/config.example.yaml#L6) |
| 153 | MindVault 记忆后端<br>`agent_security.memory_backend` | 部署／集成 | 属于 MindVault 接入方的驱动、检测器及交付策略。 | [config.py:16](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/agent_security/config.py#L16)、[config.example.yaml:7](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/agent_security/config.example.yaml#L7) |
| 154 | MindVault 允许审批后交付原文<br>`policy.targets[].allow_original` | 部署／集成 | 属于 MindVault 接入方的驱动、检测器及交付策略。 | [policy.py:132](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/agent_security/policy.py#L132) |
| 155 | MindVault 检测规则<br>`检测器 rules[].enabled / rule_overrides.<规则>.enabled` | 部署／集成 | 属于 MindVault 接入方的驱动、检测器及交付策略。 | [classifier.py:200](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/agent_security/detectors/classifier.py#L200) |
| 188 | MindVault 内置与自定义规则<br>`StaticPrivacyClassifier.use_builtin_rules` | 部署／集成 | 属于 MindVault 接入方的驱动、检测器及交付策略。 | [classifier.py:116](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/agent_security/detectors/classifier.py#L116) |
| 189 | MindVault 对外发送内容的条件<br>`policy.targets[].hooks / actions / max_level` | 部署／集成 | 属于 MindVault 接入方的驱动、检测器及交付策略。 | [policy.py:120](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/agent_security/policy.py#L120) |
| 195 | Portal 嵌入来源<br>`http.portal_frame_origins / portal.allowed_frame_origins` | 上游限制 | 该提交分别对 http.portal_frame_origins 和 Provider 的 allowed_frame_origins 记录已废弃并忽略。 | [__main__.py:199](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_entry/http_server/__main__.py#L199)、[agent_memory_provider.py:969](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/jiuwenswarm/agent_memory_provider.py#L969) |
| 197 | Portal 界面语言<br>`AgentMemoryMemoryProvider.portal.language` | 部署／集成 | 属于 Swarm Provider 与 Portal 集成，方案没有该接入方组件。 | [agent_memory_provider.py:990](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/jiuwenswarm/agent_memory_provider.py#L990) |
| 198 | 共享文档 Portal 实例<br>`AgentMemoryMemoryProvider.portal.instance_id` | 部署／集成 | 属于 Swarm Provider 与 Portal 集成，方案没有该接入方组件。 | [agent_memory_provider.py:976](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory_adapter/jiuwenswarm/agent_memory_provider.py#L976) |

### 评测运行

| 原表序号 | 功能与字段 | 画布结论 | 具体边界 | 源码 |
| ---: | --- | --- | --- | --- |
| 156 | 评测集选择<br>`evaluation/config.yml 的 benchmark / --benchmark` | 其他入口 | 本工作台在发起评测时选择题集；上游 runner 的 benchmark 参数未进入方案。 | [__main__.py:144](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/__main__.py#L144)、[run.py:415](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/memoryagentbench/run.py#L415) |
| 157 | 写入粒度<br>`longmemeval.granularity / --granularity` | 上游评测 | 上游 LongMemEval 可改变写入粒度及会话可见范围，本工作台方案未暴露。 | [run.py:142](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/longmemeval/run.py#L142) |
| 158 | 只写入含答案证据的会话<br>`longmemeval.oracle_sessions / --[no-]oracle-sessions` | 上游评测 | 上游 LongMemEval 可改变写入粒度及会话可见范围，本工作台方案未暴露。 | [adapter.py:192](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/longmemeval/adapter.py#L192)、[__main__.py:85](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/__main__.py#L85) |
| 159 | 评测写入时抽取记忆<br>`longmemeval.infer / --[no-]infer` | 可配 | 写入推理能力包最终控制评测写入每条历史的 infer。 | [__main__.py:88](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/__main__.py#L88)、[adapter.py:515](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/longmemeval/adapter.py#L515) |
| 160 | 模型严格判分<br>`longmemeval.judge_strict / --judge-strict` | 上游评测 | 上游 LongMemEval Judge 的 strict 开关没有对应方案选项。 | [llm_judge.py:88](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/longmemeval/metrics/llm_judge.py#L88) |
| 161 | 专用判分模型<br>`JUDGE_MODEL / JUDGE_BASE_URL / JUDGE_API_KEY` | 其他入口 | 模型预设可独立指定 Judge；画布引用整份预设。 | [run.py:166](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/longmemeval/run.py#L166) |
| 162 | 评测后清理<br>`longmemeval.cleanup_after_run / locomo.cleanup_after_run / --cleanup-after-run` | 上游评测 | 上游脚本的运行后清理、跳过写入选项未作为方法参数暴露。 | [config.yml:16](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/config.yml#L16)、[__main__.py:89](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/__main__.py#L89) |
| 163 | 复用 LoCoMo 已写入的记忆<br>`locomo.skip_write / --skip-write / SKIP_WRITE` | 上游评测 | 上游脚本的运行后清理、跳过写入选项未作为方法参数暴露。 | [run.py:189](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/locomo/run.py#L189) |
| 164 | 抽取结果为空时补写原文<br>`LoCoMo 环境 RAW_FALLBACK` | 上游评测 | 属于上游 LoCoMo 运行器的写入或运行策略，新方案无同名控件。 | [run.py:119](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/locomo/run.py#L119) |
| 165 | 每轮额外保存原文<br>`LoCoMo 环境 RAW_ALWAYS` | 上游评测 | 属于上游 LoCoMo 运行器的写入或运行策略，新方案无同名控件。 | [run.py:121](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/locomo/run.py#L121) |
| 166 | 正文日期前缀<br>`LoCoMo 环境 DATE_PREFIX` | 上游评测 | 属于上游 LoCoMo 运行器的写入或运行策略，新方案无同名控件。 | [run.py:128](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/locomo/run.py#L128) |
| 167 | 断点续跑<br>`LoCoMo 环境 RESUME` | 上游评测 | 属于上游 LoCoMo 运行器的写入或运行策略，新方案无同名控件。 | [run.py:150](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/locomo/run.py#L150)、[entry.py:79](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/locomo/entry.py#L79) |
| 168 | 保存错误明细<br>`LoCoMo 环境 SAVE_ERROR_DETAIL` | 上游评测 | 属于上游 LoCoMo 运行器的写入或运行策略，新方案无同名控件。 | [run.py:265](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/locomo/run.py#L265) |
| 169 | 关闭模型思考模式<br>`LoCoMo 环境 DISABLE_THINKING / LongMemEval 代理 --disable-thinking` | 上游评测 | 属于上游基准程序的模型代理或分阶段执行参数。 | [run.py:135](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/locomo/run.py#L135)、[glm52_chat_proxy.py:882](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/longmemeval/runtime/glm52_chat_proxy.py#L882) |
| 170 | MemoryAgentBench 评测阶段<br>`evaluation.memoryagentbench.run --stage` | 上游评测 | 属于上游基准程序的模型代理或分阶段执行参数。 | [run.py:415](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/memoryagentbench/run.py#L415) |
| 199 | LongMemEval 派生记忆的原文引用<br>`LongMemEval 写入 metadata.retain_source` | 上游评测 | 上游 LongMemEval 适配器控制派生记忆的原文引用，方案无对应策略。 | [adapter.py:513](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/longmemeval/adapter.py#L513)、[no_source.py:26](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/longmemeval/no_source.py#L26) |
| 200 | 题目与会话选择<br>`longmemeval.question_ids / sample_indices / max_questions；locomo.conversation_ids / max_sessions / max_turns / max_qa` | 其他入口 | 本工作台启动页可选题集与 query_ids，未逐一提供上游每种会话和轮次限制。 | [__main__.py:76](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/evaluation/__main__.py#L76) |

### 装配与配置

| 原表序号 | 功能与字段 | 画布结论 | 具体边界 | 源码 |
| ---: | --- | --- | --- | --- |
| 171 | 独立构建实例<br>`<命名空间>.<实例>.new_instance` | 缺失 | 只能选择预定义实例；缺少每个实例独立构建的 new_instance 选项。 | [context.py:267](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/config/context.py#L267) |
| 172 | 当前使用的具名实例<br>`ConfigSource 中 <命名空间>.active` | 缺失 | 不能添加任意具名实例并通过配置源切换 active。 | [active.py:17](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/config/active.py#L17) |
| 173 | 托管模型配置<br>`assemble_managed_runtime / assemble_managed_server_runtime` | 缺失 | 方案的模型预设用于启动绑定，未开放托管运行时和后续配置叠加。 | [assembly.py:1470](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/assembly.py#L1470)、[managed_assembly.py:37](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/api/memory_api_impl/managed_assembly.py#L37) |

### 当时的插件实现对照

从远端 `jiuwen_memory/` 的 Python 工厂读取 `TOP_NAME` 和直接声明的 `@…Producer.register("实现名")`。下表覆盖 79 个命名空间，其中 78 个出现在特性表的注册清单。表内列出静态注册名；评测工程另外注册的实现另行标明。能看到内置依赖、或可编辑少数参数，并不代表允许切换其实现。 [画布目录](../../template/evaluation/control/console_sdk_profile.py) · [方案控件归属](../../local-mini8/console-ui/profile-editor.js) · [评测演进器](../../template/evaluation/model_access/evolver_adapter.py)

| 命名空间 | 远端直接注册的实现 | 当前方案可选或可见 | 源码示例 |
| --- | --- | --- | --- |
| `abstractor` | `concat`、`llm`、`skill` | 无实现选择器 | [concat_abstractor.py:106](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/abstractor_impl/concat_abstractor.py#L106) |
| `appraiser` | `experience` | 无实现选择器 | [experience_appraiser.py:1330](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/appraiser_impl/experience_appraiser.py#L1330) |
| `asr` | `dashscope_filetrans`、`openai_transcription` | 无实现选择器 | [video_asr.py:706](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/normalizer/normalizer_impl/video_asr.py#L706) |
| `associator` | `evidence_llm`、`keyword`、`llm` | 无实现选择器 | [evidence_llm.py:87](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/associator_impl/evidence_llm.py#L87) |
| `audit` | `in_memory`、`sqlite` | 无实现选择器 | [in_memory_audit_logger.py:192](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/audit/audit_impl/in_memory_audit_logger.py#L192) |
| `audit_integrity` | `chained_hmac` | 无实现选择器 | [chained_hmac.py:721](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/audit_integrity/audit_integrity_impl/chained_hmac.py#L721) |
| `authenticator` | `api_key`、`dev`、`local_token`、`trusted` | 无实现选择器 | [api_key_authenticator.py:128](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/authentication/authentication_impl/api_key_authenticator.py#L128) |
| `authorizer` | `allow_all`、`routing`、`space_aware`、`standard` | 无实现选择器 | [allow_all_authorizer.py:57](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/authorization/authorization_impl/allow_all_authorizer.py#L57) |
| `binding_policy` | `loopback` | 无实现选择器 | [loopback_binding.py:76](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/protection/protection_impl/loopback_binding.py#L76) |
| `chunker` | `fixed_window`、`recursive` | 内置引用，缺实现选择 | [fixed_window_chunker.py:64](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/chunker/chunker_impl/fixed_window_chunker.py#L64) |
| `classifier` | `keyword`、`llm` | 在演进器中选 keyword、llm | [keyword_classifier.py:100](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/classifier_impl/keyword_classifier.py#L100) |
| `config_source` | `dict`、`overlay`、`yaml_defaults` | 无实现选择器 | [dict_config_source.py:42](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/config/config_source_impl/dict_config_source.py#L42) |
| `conflict_resolver` | `chain`、`llm`、`recency`、`verification` | 无实现选择器 | [strategies.py:115](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/conflict_resolver_impl/strategies.py#L115) |
| `constructor` | `document`、`evidence_graph`、`forward`、`fulltext`、`hybrid`、`unified`、`vector` | 可直接选择 `hybrid` | [document_index_builder.py:139](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/index_builder_impl/document_index_builder.py#L139) |
| `continuity` | `local` | 无实现选择器 | [service.py:1758](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/continuity_impl/service.py#L1758) |
| `cryptography` | `local` | 无实现选择器 | [local_envelope.py:837](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/cryptography/cryptography_impl/local_envelope.py#L837) |
| `curator` | `experience` | 无实现选择器 | [experience_curator.py:1203](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/curator_impl/experience_curator.py#L1203) |
| `dedup` | `keyword`、`project_team`、`shadow`、`vector` | 内置引用及去重参数，缺实现选择 | [keyword_dedup.py:122](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/dedup_impl/keyword_dedup.py#L122) |
| `delegation_store` | `memory`、`sqlite` | 无实现选择器 | [memory_stores.py:169](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/authorization/authorization_impl/memory_stores.py#L169) |
| `discloser` | `structured`、`truncating` | 内置引用，缺实现选择 | [structured_discloser.py:312](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/discloser_impl/structured_discloser.py#L312) |
| `domain_store` | `composite` | 无实现选择器 | [composite_domain_store.py:1523](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/domain_store_impl/composite_domain_store.py#L1523) |
| `embedder` | `bge_m3`、`hashing`、`openai` | `openai` | [bge_m3_embedder.py:197](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/embedder/embedder_impl/bge_m3_embedder.py#L197) |
| `engine` | `agent`、`cloud`、`in_memory` | 三个引擎均可选 | [agent_engine.py:1104](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/engine_impl/agent_engine.py#L1104) |
| `entity_store` | `elasticsearch`、`legacy`、`memory`、`shard_routed` | `elasticsearch` | [elasticsearch_entity_store.py:694](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/entity_impl/elasticsearch_entity_store.py#L694) |
| `evolver` | `dynamic`、`orchestrating`、`schema_orchestrating` | `schema_orchestrating`、`orchestrating_evaluation`（orchestrating_evaluation 由评测工程注册） | [dynamic_evolver.py:430](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/evolver_impl/dynamic_evolver.py#L430) |
| `executor` | `thread_pool` | 无实现选择器 | [thread_pool.py:101](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/executor_impl/thread_pool.py#L101) |
| `expander` | `default` | 无实现选择器 | [default_expander.py:241](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/expander_impl/default_expander.py#L241) |
| `extractor` | `agent_llm`、`document_fact`、`dynamic_llm`、`entity_schema`、`experience`、`keyword`、`llm`、`team_llm`、`video_memory` | `entity_schema`、`llm` | [agent_llm_extractor.py:806](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/extractor_impl/agent_llm_extractor.py#L806) |
| `feature_extractor` | `hanlp`、`keyword`、`spacy` | 内置引用，缺实现选择 | [hanlp_feature_extractor.py:397](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/feature_extractor/feature_extractor_impl/hanlp_feature_extractor.py#L397) |
| `fs_store` | `encrypted`、`local`、`memory` | 无实现选择器 | [encrypted_fs_store.py:157](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/fs_impl/encrypted_fs_store.py#L157) |
| `fulltext_store` | `elasticsearch`、`memory`、`opengauss`、`shard_routed` | `elasticsearch` | [elasticsearch_fulltext.py:554](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/fulltext_impl/elasticsearch_fulltext.py#L554) |
| `fuser` | `BM25_scored_fuser`、`rrf`、`score_max`、`weighted_rrf` | `weighted_rrf`、`rrf`、`score_max`、`BM25_scored_fuser` | [bm25_scored_fuser.py:242](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/fuser_impl/bm25_scored_fuser.py#L242) |
| `fusion_store` | `memory`、`milvus_graph` | 无实现选择器 | [in_memory_fusion_store.py:120](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/fusion_impl/in_memory_fusion_store.py#L120) |
| `governor` | `in_memory` | 无实现选择器 | [in_memory_governor.py:71](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/governance_impl/in_memory_governor.py#L71) |
| `grant_store` | `memory`、`sqlite` | 无实现选择器 | [memory_stores.py:164](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/authorization/authorization_impl/memory_stores.py#L164) |
| `graph_store` | `kv`、`memory`、`nano_graphrag`、`neo4j`、`shard_routed` | 无实现选择器 | [kv_graph_store.py:244](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/graph_impl/kv_graph_store.py#L244) |
| `hierarchy_composer` | `default` | 无实现选择器 | [default_composer.py:457](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/hierarchy_composer_impl/default_composer.py#L457) |
| `human_authenticator` | `passkey` | 无实现选择器 | [passkey.py:226](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/human_authentication/human_authentication_impl/passkey.py#L226) |
| `ingest_job` | `in_process` | 无实现选择器 | [ingest_job.py:459](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/job_impl/ingest_job.py#L459) |
| `ingestor` | `simple` | 无实现选择器 | [simple_ingestor.py:214](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/ingest/ingestor_impl/simple_ingestor.py#L214) |
| `job_factory` | `default` | 无实现选择器 | [middle_to_long_job.py:484](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/jobs_impl/middle_to_long_job.py#L484) |
| `key_provider` | `local` | 无实现选择器 | [local_envelope.py:822](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/cryptography/cryptography_impl/local_envelope.py#L822) |
| `key_store` | `memory` | 无实现选择器 | [memory_key_store.py:253](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/authentication/authentication_impl/memory_key_store.py#L253) |
| `kv_store` | `encrypted`、`memory`、`postgres`、`redis`、`shard_routed`、`sqlite` | `redis` | [encrypted_kv_store.py:398](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/kv_impl/encrypted_kv_store.py#L398) |
| `layer_annotator` | `keyword`、`llm` | 无实现选择器 | [keyword_layer_annotator.py:91](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/layer_annotator_impl/keyword_layer_annotator.py#L91) |
| `lifecycle` | `kv` | 无实现选择器 | [kv_lifecycle_manager.py:279](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/lifecycle_impl/kv_lifecycle_manager.py#L279) |
| `llm` | `dashscope`、`echo`、`openai` | `openai` | [dashscope_llm.py:90](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/llm/llm_impl/dashscope_llm.py#L90) |
| `lock` | `memory`、`redis` | 无实现选择器 | [in_memory_lock.py:87](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/lock/lock_impl/in_memory_lock.py#L87) |
| `log` | `default` | 无实现选择器 | [default_log_setup.py:17](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/log/log_impl/default_log_setup.py#L17) |
| `markdown_store` | `local` | 无实现选择器 | [local_markdown_store.py:783](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/markdown_impl/local_markdown_store.py#L783) |
| `membership` | `kv` | 无实现选择器 | [kv_membership_resolver.py:110](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/membership_impl/kv_membership_resolver.py#L110) |
| `normalizer` | `passthrough`、`routing`、`video` | 无实现选择器 | [passthrough_normalizer.py:52](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/normalizer/normalizer_impl/passthrough_normalizer.py#L52) |
| `permission` | `allow_all`、`routing`、`space_aware`、`sqlite` | 无实现选择器 | [allow_all_permission_manager.py:51](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/permission_impl/allow_all_permission_manager.py#L51) |
| `pipeline` | `metadata` | 无实现选择器 | [metadata_pipeline.py:168](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/pipeline_impl/metadata_pipeline.py#L168) |
| `policy` | `dict` | 无实现选择器 | [dict_policy_manager.py:55](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/policy_impl/dict_policy_manager.py#L55) |
| `privacy` | `regex` | 无实现选择器 | [regex.py:728](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/privacy/privacy_impl/regex.py#L728) |
| `privacy_store` | `encrypted`、`kv`、`sqlite` | 无实现选择器 | [encrypted_privacy_store.py:141](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/privacy_impl/encrypted_privacy_store.py#L141) |
| `profile_merge` | `llm` | 缺少画像合并组件 | [llm_profile_merge.py:66](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/profile_merge_impl/llm_profile_merge.py#L66) |
| `query_parser` | `simple` | `simple` | [simple_query_parser.py:266](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/query_parser_impl/simple_query_parser.py#L266) |
| `rate_limiter` | `token_bucket`、`unlimited` | 无实现选择器 | [token_bucket_limiter.py:92](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/protection/protection_impl/token_bucket_limiter.py#L92) |
| `recaller` | `graph`、`keyword`、`keyword_l0`、`keyword_l1`、`shadow`、`vector`、`vector_l0`、`vector_l1` | 仅暴露部分召回参数及通道开关 | [graph_recaller.py:82](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/domain_store_impl/graph_recaller.py#L82) |
| `reranker` | `api`、`bge_reranker`、`llm`、`overlap` | `api`、`overlap` | [api_reranker.py:198](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/reranker/reranker_impl/api_reranker.py#L198) |
| `retriever` | `multimodal`、`pipeline` | `pipeline` | [multimodal_retriever.py:204](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/retriever_impl/multimodal_retriever.py#L204) |
| `role_view` | `bounded` | 无实现选择器 | [bounded.py:457](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/role_view_impl/bounded.py#L457) |
| `router` | `llm` | 无实现选择器 | [llm_router.py:237](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/construction/router_impl/llm_router.py#L237) |
| `scheduler` | `async_timer`、`in_process` | 无实现选择器 | [async_timer_scheduler.py:802](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/scheduler_impl/async_timer_scheduler.py#L802) |
| `secondary_scorer` | `default` | 有带宽和权重字段，缺实现选择 | [default_secondary_scorer.py:188](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/fuser_impl/secondary_scorer/default_secondary_scorer.py#L188) |
| `security` | `standard` | 无实现选择器 | [runtime.py:220](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/runtime.py#L220) |
| `selector` | `experience` | 无实现选择器 | [experience_selector.py:236](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/retrieval/selector_impl/experience_selector.py#L236) |
| `shadow_index` | `sqlite` | 无实现选择器 | [sqlite_shadow_index.py:1519](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/shadow_impl/sqlite_shadow_index.py#L1519) |
| `shard_resolver` | `rule_based` | 无实现选择器 | [shard_routing.py:328](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/shard_routing.py#L328) |
| `space` | `kv` | 无实现选择器 | [kv_space_manager.py:695](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/space_impl/kv_space_manager.py#L695) |
| `store_manager` | `composite` | 无实现选择器 | [composite_store_manager.py:831](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/store_manager_impl/composite_store_manager.py#L831) |
| `tokenizer` | `jieba`、`whitespace` | `jieba`、`whitespace` | [jieba_tokenizer.py:102](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/tokenizer/tokenizer_impl/jieba_tokenizer.py#L102) |
| `trace` | `log`、`memory`、`memory_log`、`noop` | 无实现选择器 | [log_trace.py:94](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/trace/trace_impl/log_trace.py#L94) |
| `vector_store` | `memory`、`milvus`、`opengauss`、`pgvector`、`shard_routed` | `milvus` | [in_memory_vector_store.py:163](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/vector_impl/in_memory_vector_store.py#L163) |
| `watchdog` | `watchdog` | 无实现选择器 | [local_watchdog.py:749](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/storage/watchdog_impl/local_watchdog.py#L749) |
| `workload_guard` | `semaphore` | 无实现选择器 | [semaphore_guard.py:58](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/common/security/protection/protection_impl/semaphore_guard.py#L58) |
| `write` | `grouped`、`sequential` | 无实现选择器 | [grouped.py:455](https://atomgit.com/openJiuwen/agent-memory/blob/3527a4c951f26fc9b82e63124b11237c321c163d/jiuwen_memory/control/write_orchestrator_impl/grouped.py#L455) |

### 当时的核对依据

输入特性表为本地提供的 `agent-memory-atlas.html`，SHA-256 为 `81721db5b529593dbced920abb59efc09fc5bcdacf702c8e6be2d86e1dfcc47f`。画布以当前本机工作区版本为准，`profile-editor.js` 的 SHA-256 为 `06aea8c4715c1a6c608121349c0543cecb0a065152943ca67c6de4ed8ef00f03`。

有关请求和接入的判定可分别复核历史消息构造、时序问题上下文、MCP 服务启动和工具调用。 [历史写入](../../template/evaluation/scripts/canonical_job_worker.py) · [时序查询](../../template/evaluation/sut/schema_temporal.py) · [MCP 服务配置](../../template/evaluation/control/mcp_services.py) · [MCP 客户端](../../template/evaluation/sut/mcp_client.py) · [配置目录加载](../../template/evaluation/control/sut_schema.py)
