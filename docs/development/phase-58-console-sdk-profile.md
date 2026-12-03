# Phase 58 控制台开源 SDK 配置

状态：ready

## 边界和接口

沿用[评测目标架构](../architecture/longmemeval-final-architecture.md)、[实施计划](../architecture/longmemeval-implementation-plan.md)和[工程结构](../architecture/engineering-structure.md)。在 Phase 57 日评配置旁支持一套完整的 SDK 配置。输入基准为仓库已有的 `infra/competition_search_concurrency/simulation/runtime/memory.open-source.yml`。

- `evaluation/control/console_sdk_profile.py` 提供按组件分组的字段目录、类型与引用校验、YAML 解析和序列化、任务绑定及 SDK 配置组装。仅允许登记的参数和指定角色的凭据引用。存储名称按任务和历史隔离，Schema 使用指定 SUT 自带的已知资源并冻结内容摘要。
- `daily_console.py` 读写可选的 `sdk_profile`。未选开源配置的任务继续使用原有参数树。开源配置独立编辑全量方法；引擎、检索深度和评测设置沿用任务字段。`console.py` 提供只读转换接口，启动时分别接收各角色临时凭据。
- `console-ui/` 复用现有树编辑器和展开行为。SDK 字段与 YAML 双向转换，错误输入保留草稿，保存时只提交当前配置模式。LLM、Embedding、精排凭据不进入 YAML、任务、日志和报告。
- `local-mini8/run.py` 在正常 prepare/run 路径组装配置和方法身份，`daily_query.py` 传递强制时序参数。部署地址、资源分配与方法设置分开。单题使用独立任务存储和缓存，核对冻结配置、实际存储和查询证据。

## 验收和回滚

验证全部 YAML 路径可表示、类型和引用限制、YAML 往返、两种模式保存、引擎和 Schema 装配、任务隔离，使用浏览器核对图形和文本。运行独立的一题并检查运行报告与特性证据。回滚时保留新增模式的任务快照。未决事项为零。
