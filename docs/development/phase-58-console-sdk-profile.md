# Phase 58 控制台开源 SDK 配置

状态：implemented

## 边界和接口

沿用[评测目标架构](../architecture/longmemeval-final-architecture.md)、[实施计划](../architecture/longmemeval-implementation-plan.md)和[工程结构](../architecture/engineering-structure.md)。在 Phase 57 日评配置旁支持一套完整的 SDK 配置。输入基准为仓库已有的 `infra/competition_search_concurrency/simulation/runtime/memory.open-source.yml`。

- `evaluation/control/console_sdk_profile.py` 提供按组件分组的字段目录、类型与引用校验、YAML 解析和序列化、任务绑定及 SDK 配置组装。仅允许登记的参数和指定角色的凭据引用。存储名称按任务和历史隔离，Schema 使用指定 SUT 自带的已知资源并冻结内容摘要。
- `daily_console.py` 读写可选的 `sdk_profile`。未选开源配置的任务继续使用原有参数树。开源配置独立编辑全量方法；引擎、检索深度和评测设置沿用任务字段。`console.py` 提供只读转换接口，启动时分别接收各角色临时凭据。
- `console-ui/` 复用现有树编辑器和展开行为。SDK 字段与 YAML 双向转换，错误输入保留草稿，保存时只提交当前配置模式。LLM、Embedding、精排凭据不进入 YAML、任务、日志和报告。
- `local-mini8/run.py` 在正常 prepare/run 路径组装配置和方法身份，`daily_query.py` 传递强制时序参数。部署地址、资源分配与方法设置分开。单题使用独立任务存储和缓存，核对冻结配置、实际存储和查询证据。
- 沿用评测适配器的传输重试策略。实体抽取器在一次业务调用内只调用模型适配器一次，Schema 内容的校验次数仍由 YAML 控制。

## 验收和回滚

验证全部 YAML 路径可表示、类型和引用限制、YAML 往返、两种模式保存、引擎和 Schema 装配、任务隔离，使用浏览器核对图形和文本。运行独立的一题并检查运行报告与特性证据。回滚时保留新增模式的任务快照。未决事项为零。

## 实施与验证

Phase 58 初版配置图的编辑视图沿用同一份字段目录。当前插件画布见[Phase 59](phase-59-plugin-flow-canvas.md)。引擎下分出流程插件、实例依赖、插件参数和全局配置。实现选择对应命名实例的 `target`，依赖按 SDK 工厂实际读取的实例引用归类，其他实例参数只在所属插件下编辑。全局值保留独立入口。重排只影响显示和导航，验证每个 YAML 叶子恰有一个编辑控件、跨分支定位、草稿导入和导出。

- 对附件和仓库参考 YAML 逐叶比对，15 个顶层键下的 124 个叶子在图中各有一个控件。浏览器实测将精排实例超时改为 37 秒后导出，全局超时仍为 300 秒。再从 YAML 导入 43 秒并切到 overlap，API 参数变为禁用。切回 api 后保留了 43 秒。已验证从检索器依赖定位到精排实现及其参数。
- Python 3.11 固定依赖环境下，控制台和自托管 Embedding 相关的 18 项回归通过。全量 749 项中 727 项通过、16 项跳过，2 项失败和 4 项错误与变更前基线一致。
- 单题选用 PerLTQA 中文偏好问题、完整历史和独立存储。1024 维 Embedding、ES 索引和 Milvus 集合自定义前缀均在真实服务核对。使用同题数据的独立只读检索关闭了依赖 LLM 的改写，记录到外部 HTTP 精排和时序检索阶段。该核验单独保存，未写入评测结果。
- 单题验收限制：指定 LLM 服务在 Schema 抽取阶段连续断开连接，完整实体抽取、问答及评分仍待服务恢复后核验。
