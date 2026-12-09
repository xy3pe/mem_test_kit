# Phase 71 原生方案与任务快照

状态：implemented

依据 [最终架构](../architecture/longmemeval-final-architecture.md) 第 5 节、[实施计划](../architecture/longmemeval-implementation-plan.md) 和[工程结构](../architecture/engineering-structure.md)。延续 Phase 69、70 的画布和启动门禁。

## 存储与编辑

Agent Memory 方法的内容文件是 SDK 顶层命名空间 YAML。方案目录的 JSON 索引保存名称、版本、接入方式、评测档位、模型预设和内容摘要。先原子写入按摘要命名的 YAML，再在原有方案锁内提交索引。方法和历史版本引用内容文件。首次读取已有 JSON 方法时在同一把锁内迁移。竞品以自己的原生参数表示。凭据只接受环境引用。回滚时从部署备份恢复索引与对应代码。

画布和纯文本共享一份原生文档。导入保留命名实例、环境引用和画布未识别的参数。评测调度字段只由工作台管理。比较使用持久化的原生内容。方法语义进入方法指纹，时间、文件位置和部署凭据不参与方法指纹。

## 冻结与读取

单任务在启动前、批次在派发前将选定版本复制到目标专属运行目录，记录文件名、时间、名称和 SHA-256。执行器校验冻结内容，模型传输、服务地址和每次运行的存储隔离仍在运行时绑定。报告配置组在新窗口打开该目标的只读配置，读取同一份快照。旧报告只展示当时归档的字段。

只读页面与编辑页共用工作台外壳、组件目录、画布、参数检查器和纯文本对话框。离线报告内嵌展示代码和归档数据，只启用浏览交互。控制台按任务报告和经校验的快照生成同一详情页。历史任务可读取与报告摘要匹配的旧 SDK 配置，只有摘要时标明数据范围。启动元数据另存方案说明、例行选择、接入方式和模型角色的展示值，供检查器离线查看。回归对照同一方案的节点、检查器和原文，并验证浏览快照不发出配置写请求。

## 改动和验证

切换向量或键值存储实现时，用新实现的原生实例刷新检查器、纯文本和保存基线。保留适用的公共参数及其他命名实例，清除原实现专属参数。回归覆盖双向切换、纯文本重载和 SDK 运行绑定。

控制层涉及 `console_profiles.py`、`daily_console.py`、`daily_trigger.py`；工作台涉及 `console.py`、`profile-editor.js` 和插件画布。报告由 `daily_report.py`、`report_config.py` 展示。最小回归涵盖原生文本往返、旧方案迁移、引用与内容一致、单任务与批次冻结、快照校验、只读报告和竞品。使用项目锁定的 uv 环境，临时目录隔离所有数据。

## 验证记录

- 使用项目 `uv_test` 环境执行 `python -m unittest discover -s tests -v`。全仓回归中的八个失败项在未修改的 master 副本上复现，涉及竞品并发和精排、LongMemEval 样本文件、日评趋势归类。随后补充的旧 SDK 方案迁移用例通过定向回归。
- 定向回归覆盖 `test_native_profile_snapshots`、`test_console_profiles`、`test_daily_console`、`test_canvas_source_inventory`、`test_daily_report` 和 `test_failure_diagnosis`。60 个用例中 59 个通过，源码 Atlas 对照用例因未提供 Atlas 输入跳过。布尔开关矩阵使用功能清单提交 `fb3170e0` 的工作流模板和项目锁定的 SDK，覆盖 87 项开关的开、关状态及 SDK、MCP 两种接入方式。锁定 SUT 的示例目录缺少 `config_experience.yml`，使用经验流程时会提示缺失的文件。
- 执行 `node --test tests/unit/local_mini8/test_plugin_canvas_layout.js`，8 项通过。Chrome 在临时控制台中导入原生 YAML、修改并保存命名实例，再从旧报告打开新窗口，确认只读画布仍显示原始实例参数。本轮验证使用测试数据，未启动正式评测。
- 只读详情变更通过 50 项配置、报告及控制台定向回归和 8 项画布测试。Chrome 对照编辑页与任务快照的 25 个节点及命名实例检查器，修改测试方案后再次打开报告，确认归档值保留、表单只读。另验证竞品原生参数、旧 SDK 归档和仅含摘要的历史报告。
