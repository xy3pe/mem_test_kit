# Phase 开发流程

本目录把 `docs/architecture/longmemeval-implementation-plan.md` 中的一个 Phase 展开成可直接执行
的开发指南。

新测评系统的统一 Phase 顺序、依赖和状态以
[new-evaluation-system-implementation-roadmap.md](new-evaluation-system-implementation-roadmap.md)
为准。本文件只定义单个 Phase 的开发门禁和执行流程。

## 当前阅读顺序

如果目标是使用系统而不是开发新 Phase，先读根目录 [README](../../README.md) 和
[多数据集架构](../architecture/evaluation-system-architecture-evolution.md)。需要了解当前功能状态时，按以下顺序阅读：

1. [新测评系统统一路线图](new-evaluation-system-implementation-roadmap.md)：Phase 25-36 状态和依赖。
2. [daily 多数据集采样](daily-multi-dataset-sampling.md)：13 family、390 query 和四源配额。
3. [Phase 33 canonical launcher](phase-33-feature-campaign-formal-acceptance.md)：coordinator 命令、smoke、resume 和报告。
4. [Phase 35 dataset parity](phase-35-dataset-evaluation-parity.md)：四源 Answer/Judge 官方口径。
5. [Phase 36 Schema Temporal](phase-36-canonical-schema-temporal-full-evaluation.md)：下一阶段全量测评和恢复边界。

多 SUT 扩展的接入调查与实施草案见
[Phase 40 多 SUT 对比](phase-40-multi-sut-comparison.md)：以 SUT adapter 为扩展点，
定义相同 add / TopN 下的质量与成本指标、异步观测和逐 N 结果封存，并衔接 Phase 39
QA prompt profiles。三个真实引擎的接入见
[Phase 41](phase-41-third-party-native-suts.md)，可执行步骤见
[统一模型对比运行指南](third-party-sut-comparison.md)。

Mnemotree 全局操作锁的并发改造见
[Phase 42 原生 SUT 并发与准确观测](phase-42-native-sut-observation-concurrency.md)：
按 store 互斥、operation 上下文隔离、观测持久化屏障，以及 64 路并发和指标对账验收。

竞赛检索配置对齐实验见
[Phase 43](phase-43-aml-aligned-retrieval-experiment.md)：主 rerank、Schema 选择、
强制 Temporal 的 history/range 视图，以及独立建库的 60 worker 配对测评。

每任务独立 3-in-1 检索后端容器、固定时间优雅截止与评测提速见
[Phase 44](phase-44-ephemeral-backend-timebox-and-speedup.md)：SQLite 缓存加固（修复 `extract-v1` 漏存 +
拆分 `provider-admission.sqlite3`）与 `workers=32` 提速、独立进程组防孤儿 + 默认 8h 软截止自动出报告、
`YYYY-MM-DD_HH-MM-SS` 带时间戳独立报告路径、以及双架构每任务临时 3-in-1 容器（跑完即删容器与临时卷、0 磁盘增长）（`implemented`）。

统一 LLM 响应缓存为 `exact-chat-v1`、彻底移除历史 UUID 规范化与补齐拒写审计见
[Phase 45](phase-45-exact-chat-cache-only.md)：收缩 Gateway 缓存为单一 `exact-chat-v1`、删除
`uuid_normalization.py` 与 `source_id_normalization.py`、全阶段统一精确缓存并补齐主干 Gateway 与
`local-mini8` 的 `cache_write_rejected` 审计（`implemented`）。

缓存并发可靠性、临时容器回收与 8h 超时/时间戳报告链路加固见
[Phase 46](phase-46-runtime-cache-and-report-hardening.md)：修复 `ResponseCacheStore` 写线程 `_STOP` 死锁与
多进程丢写、Embedding/Admission 锁优化、命名 volume + `daily_prune` 临时容器联动、竞品 8h Timebox 优雅出报告、
`batch_id`/`run_date` 分离、单题损坏报告容错及 HTML 报告排版/连续分语义色徽章（`implemented`）。

研发闭环与例行稳定性加固见 [Phase 47](phase-47-diff-trend-and-update-resilience.md)：新增 `daily.sh diff` 同题配对归因与回归门禁告警、`daily-trend.html` 零 CDN 跨天趋势可视化看板，以及 `daily_update` 非 SUT 远端网络超时降级与 PyPI 离线重装兜底（`implemented`）。

四类每日 HTML 报告统一视觉设计系统与微可视化升级见 [Phase 48](phase-48-unified-report-design-system.md)：抽离共享零 CDN 主题模块 `report_theme.py`，统一 `daily_report`、`daily_summary`、`daily_trend_html` 与 `daily_diff` 的深浅色模式、毛玻璃面包屑顶栏、内联得分条、双向 Delta 条与堆叠比例条（`implemented`）。

本地日评工作台的实现记录依次为[任务控制台](phase-49-local-task-console.md)、[特性配置](phase-50-memory-feature-config.md)、[多对象配置页](phase-51-console-subject-tabs.md)、[环境目录](phase-52-console-environments.md)、[缓存管理](phase-53-console-cache-controls.md)、[引擎选择](phase-54-console-engine-selection.md)、[存储浏览器](phase-55-console-storage-explorer.md)和[任务报告对比](phase-56-task-report-comparison.md)。

可比时延观测体系、异步写入双口径与防抖性能门禁见 [Phase 57](phase-57-latency-observability.md)：新增 `latency_stats.py`，在 `response_transport.py` 拆分限流排队与上游 RTT，支持异步抽取 `Ack` vs `Ready/Effective` 双口径与冷暖/本地引擎拆解，贯通单报告、汇总、配对 Diff 门禁与趋势看板（`implemented`）。

单对象报告统一逐题工作台、分页排序与 Top-10 热点榜见 [Phase 58](phase-58-unified-question-workbench.md)：保持 `daily_eval_report.json` 全量零破坏，将 HTML/MD 第 3 节升级为融合结果/耗时/Token（含缓存等效）的分页可排序工作台，并将第 4/5 节重复逐题大表收敛为可点击精确跳转的 Top-10 热点榜（`implemented`）。

Agent Memory 工作台配置与接入见 [配置文本编辑](phase-59-memory-config-text.md)、[SDK 配置与 YAML](phase-60-console-sdk-profile.md)、[插件流程画布](phase-61-plugin-flow-canvas.md)、[任务托管 MCP 服务](phase-62-task-mcp.md)、[回放评测消息可见时间](phase-63-message-time-visibility.md)。

新版工作台编辑与对比见[记忆方案画布与逐行对比](phase-69-profile-canvas-workspace.md)。
组件方法字段的归属、快照和运行验证见[画布参数与被测引擎绑定](phase-70-canvas-feature-bindings.md)。

控制台配置架构收口与实验闭环演进见 [四维正交实体与启动器](phase-64-orthogonal-profiles-and-launcher.md)、[单一 Agent Memory 配置真源](phase-65-canonical-agent-memory-profile.md)、[定向题单与实验闭环](phase-66-experiment-closure-targeted-diff-sweep.md)、[静态 SUT Schema 自省及运维收尾](phase-67-static-sut-schema-prune-and-webhook.md) 与 [记忆检视器与报告错题一键闭环](phase-68-memory-inspector.md)（`implemented`）。

## 流程

1. 开始架构 Phase 前，复制 [phase-template.md](phase-template.md) 为 `phase-N-<slug>.md`。
2. 补齐目标、非目标、真实文件变更、接口和数据语义、迁移删除项、最小测试矩阵及验收方式。
3. 执行“完备性门禁”。任何关键项不清楚时保持 `draft`，不写代码。
   Agent 完成自检且未决事项为零后，可以自行把状态改为 `ready`；只有产品取舍或外部条件需要
   用户决定时才停下来询问，不额外设置无意义的审批环节。
4. 状态改为 `ready` 后按指南逐步实现，不在编码过程中临时扩大范围。
5. 先运行直接影响测试；跨模块边界变化再增加最少量集成测试；Phase 收尾运行全量回归。
   所有 Python 测试通过根 `AGENTS.md` 定义的 `uv_test` 环境运行，不直接使用宿主机 `python3`。
6. 完成后更新为 `implemented`，记录实际偏离、测试结果和剩余风险。

## 完备性门禁

- 目标和非目标都明确，不能通过不断扩大范围“顺手完成”。
- 每个新文件、修改文件和删除文件都有唯一职责与实施步骤。
- 跨模块输入输出、错误语义、身份/fingerprint、配置、状态和回滚边界已确认。
- 迁移完成时旧路径、旧配置、旧测试和 shim 的删除动作已列明。
- 每项测试都对应一个具体风险或架构不变量；没有“为了覆盖率全测一遍”的空泛项。
- 必要测试之外不增加重复层级测试；但高风险边界不能只靠手工验证。
- 未决问题为零，或明确标记为不阻塞当前 Phase 并删除出本次范围。

## 最小充分测试

最小测试原则要求“覆盖必要风险的最少测试”，不是减少测试数量本身。

- 新增或修复一个不变量：至少一个能让错误实现失败的针对性测试。
- 纯函数和 schema：单元测试。
- 进程、SQLite、HTTP、artifact 原子性或跨模块协议：增加最小集成测试。
- 只有用户可见完整流程或部署边界无法用集成测试证明时，才使用 E2E。
- 同一不变量已在下层充分证明时，不重复堆叠上层测试。
- 不在每次小改动后都跑整套 E2E；先跑直接测试，Phase 收尾或跨模块合并前再跑全量回归。
- 测试必须证明行为和边界，不断言私有实现细节，不为了“最小”跳过失败恢复和删除旧路径验证。

## 与 bug 修复的边界

单个、低风险、局部 bug 不强制创建 Phase 指南，但仍应先定位现有测试并补一个最小回归测试。
涉及跨模块协议、架构迁移、身份/fingerprint、持久化格式或运行流程的改动必须走 Phase 指南门禁。
