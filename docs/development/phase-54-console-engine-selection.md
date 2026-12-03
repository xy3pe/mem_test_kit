# Phase 54 控制台记忆引擎选择

状态：implemented

## 边界与契约

沿用[目标架构](../architecture/longmemeval-final-architecture.md)的方法身份、[实施计划](../architecture/longmemeval-implementation-plan.md)第 1 节和[工程结构](../architecture/engineering-structure.md)的控制面与 SUT 边界。Phase 50 的树描述一套对话评测方法。当前任务快照未声明引擎，SDK 在 f70df2a 的默认装配表中选择 in_memory。

- 在 `template/evaluation/configs/console_engines.yml` 登记三个 SDK 工厂名、显示信息、既有对话评测所需的具名依赖。三种引擎使用同一日评存储与模型配置。AgentEngine 采用这套对话写入配置，文档记忆需另外装配 Markdown 与影子索引。
- `template/evaluation/control/daily_console.py` 在 Agent Memory 任务增加必选枚举字段 `engine`，旧任务按 in_memory 读取。服务端对 create、save、start 与 suite 校验选项，竞品沿用原 schema。配置随任务冻结。
- `local-mini8/console-ui/memory-editor.js` 将互斥单选组置于树首，选项切换保留右侧共有方法设置。配置与任务详情显示同一引擎名称。
- `local-mini8/run.py` 在写入不可变 mini8-memory.json 前通过 `memory_overrides.py` 生成 memory_api.engine.default.target 及 params。绑定具名 retriever、evolver 等组件，使查询配置和评测演进器在全部模式生效。引擎进入 system_params、方法指纹和日报的配置组。已有 suite 缺少该字段时沿用其原始 SDK 配置。

## 验收与回滚

在 `tests/integration/local_mini8/test_daily_console.py` 验证三种选择的保存、复制、恢复、套件生成、原生配置/报告输入、未知值及竞品隔离。用当前工作台 SUT 和隔离测试数据装配三个实际类型并验证写入与检索，在浏览器检查互斥、切换和回显。先运行专项再全量回归。回滚时保留旧任务快照和完成的报告。未决事项为零。

## 验证结果

- 项目 uv 测试环境的 `python -m unittest tests.integration.local_mini8.test_daily_console tests.integration.local_mini8.test_daily_pipeline` 共 33 项通过。全量 `python -m unittest discover -s tests -v` 共 733 项，711 项通过、16 项跳过，2 项失败、4 项报错与 Phase 53 的基线相同。
- 在工作台使用的 SDK 提交 f70df2a 中，以每种引擎的真实套件装配 SUTAdapter，替换外部存储和模型为进程内测试组件。三次均校验了实际引擎类型和 EvaluationEvolver，各写入一条文本并成功召回。
- 浏览器验证初始选中 InMemoryEngine，切换 CloudEngine 和 AgentEngine 后检索深度保留，保存再编辑与任务详情均显示所选 AgentEngine。两个受影响的 JS 通过 node --check。
