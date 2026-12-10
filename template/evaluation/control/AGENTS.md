# Evaluation Control

`evaluation.control` 负责 run 身份、Stage 编排、恢复决策、doctor 和 retained memory store
生命周期。

## 边界

- `identity.py` 读取 config、Git 和部署文件，构造 canonical identity；不得调用模型或启动进程。
- `jiuwen_config.py` 生成并校验 Jiuwen 三组有效配置、Add infer、rewrite 布尔值与
  Schema 内容摘要；不得启动任务或以重建 history 冒充跨 run store 复用。
- `identity_cli.py` 只解析参数、调用 control API 和输出结果。
- method、deployment、policy、state 四层身份必须分别计算和持久化。
- key 值不得写入 identity；key-pool revision 只能保存 opaque digest。
- runtime state、queue、inflight 和 key health 不得参与 restart/resume 判定。
- `stage_graph.py` 只定义 Stage DAG、依赖和确定性 execution id。
- `stage_executor.py` 负责 lease、handler 执行、artifact 发布和 event/state 同事务提交。
- `sample_pipeline.py` 编排 ingest、retrieve、answer、judge 和 finalize；SUT/LLM 副作用只在
  Stage handler 中发生。
- `run_status.py` 从 RunStore projection 生成状态、sample 导出/验收和 strict-complete 校验；
  marker 只能作为导出投影，不能作为新 formal run 的恢复真源。
- `doctor.py` 校验 artifact 和 projection，只从 append-only terminal events 修复派生 state。
- `memory_store_lifecycle.py` 记录 allocation、seal、active reference、人工删除 intent 和逐 backend
  结果；成功 attempt store 保留，failed/blocked attempt store 在终态清理并保留审计。
- `memory_store_reuse.py` 只读解析 terminal `completed|failed` source run 中被选 sample 的 sealed
  store/ingest 证据，恢复 scope/locator 并实时校验三后端；验证失败必须 fail closed，不得回退重新 ingest。
- `audit_observability.py` 只读聚合 per-attempt business audit、Gateway audit 和 diagnostic capture；
  聚合结果不是 RunStore 状态源，不得修复或重写 audit。
- `cache_doctor.py` 默认只读溯源审计日志与 SQLite 响应缓存（`trace`/`scan`）；离线清理（`evict`）默认 dry-run，必须指定筛选条件并显式确认后才可执行删除。
- `canonical_comparison.py` 只读多个 terminal canonical report；先验证 selection/query/frozen
  manifest 一致，再输出按 source/family/N 分组的效果、成本、延迟、上下文和相邻 arm 差值。
- `native_comparison.py` 校验原 A/B/C 冻结输入、模型和 Prompt，装配隔离原生 smoke；不重写正式结果。
- `dedup_feasibility.py` 只读分析 raw audit 和完整 diagnostic capture，生成 dedup cache 的
  go/no-go 报告；不得启用 cache profile、修改 fingerprint 或把缺失 capture 误报为可行。
- `history_query_scheduler.py` 编排 string history build/query eval job；同一 history 只有一个
  build job，query 依赖 history 成功状态。
- `canonical_query_recovery.py` 只对终态失败 run 核对逐题 HTTP 429 证据、保存失败日志并申请重排。
- `turn_checkpointing.py` 只在 SUT turn 成功后写 completed；pending/failed 不能作为 resume skip 依据。
- `content_policy_governance.py` 将倒排 incident 归因为 exclude/quarantine；无法精确归因时不得删除单个 turn。
- `content_policy_registry.py` 是 append-only canonical incident 清单，不是 run 状态源。
- control 不直接调度 provider key 或转发 upstream 请求。
- control 不读取旧 `run_fingerprint`，不提供兼容 shim。

## 文件

- `identity.py`：method/release/deployment/policy identity、overlay manifest、resume decision、verify。
- `identity_cli.py`：`build`、`fields`、`decide`、`verify`、`state-check` 命令。
- `stage_graph.py`：Stage DAG 和确定性 execution id。
- `stage_executor.py`：fenced lease、artifact、event 和 state 提交。
- `sample_pipeline.py`：单 sample 正式 Stage pipeline 与失败 attempt seal。
- `run_status.py`：run/sample 状态、导出、验收和完成校验。
- `daily_console.py` 管理本地日评任务草稿、进程锁与配置冻结，校验所选测试对象的配置，读取 RunStore 进度及单组报告。Agent Memory 和竞品分别委派给对应的日评执行器。
- 纯文本配置转换复用草稿的 Agent Memory 参数校验，接口只返回引擎、对话参数和覆盖项。
- `memory_overrides.py` 定义有来源的配置树、父子激活关系与参数边界，在方法身份计算前组装有效 Jiuwen 配置。
- `console_sdk_profile.py` 提供 SDK 插件、实例字段与有向依赖目录，校验完整开源 SDK 文档并将其绑定到任务的模型、Schema 与隔离存储。
- `canvas_features.py` 将组件目录的类型、结构化规则与依赖映射成 SUT 启动配置；认证、传输和 TLS 选择归入部署身份。
- `console_profiles.py` 管理四维正交的 `SystemProfile`（保存时必填的模型预设引用、逐行 YAML 对比、版本号、纯方法 `config_fingerprint`、结构化 diff、1D 安全变体展开）与 5 角色 `ModelProfile`（语义/传输/Judge 指纹分离、仅保存环境变量别名，禁止明文密钥落盘）。
- `canonical_method_profile.py` 定义 Agent Memory 单一开放式纯方法真源（`base_preset + feature_packs + sparse overrides`），支持 8 个能力包联动/互斥、完整 YAML 与相对基线 Diff 双向同步、画布投影及 `run.py` 统一编译。
- `sut_schema.py` 以零代码执行方式只读解析被测仓静态 `config_schema.json`（过滤部署与密钥字段），缺失或损坏时回退内置 Schema。
- `console_ops.py` 封装 `daily_prune` 磁盘清理（默认 dry-run）与回归门禁 Webhook 策略持久化及环境变量透传。
- `feishu_report_webhook.py` 接收现有完成事件，核对批次归档并将定时日报链接发送至飞书群。
- 控制台选择的引擎属于任务方法配置。装配时校验工厂名、绑定同一套评测组件，存储后端由任务环境另行提供。
- `console_sampling.py` 从日评 YAML 读取样本目录，校验所选来源和维度的配额，并构造独立的子集抽样契约。
- `console_environment.py` 读取控制台部署目录、解释器元信息和竞品 checkout，校验任务的执行机、Python 环境与后端组合。
- 控制台缓存统计只读取已登记目录的文件元数据。`daily_console.py` 将环境默认值复制到新任务，并将任务自身的两个开关映射为运行器缓存模式。
- `scheduler.py`：RunStore persistent job claim/finish、lease renewal、tail 顺序和 worker pool。
- `campaign.py`：多 run active admission、共享 Gateway 校验和 worker budget 分配。
- `finalize.py`：attempt validation、Gateway/cache 门禁和 run terminal finalize。
- `doctor.py`：artifact integrity、projection 对账和 event replay。
- `memory_store_lifecycle.py`：memory store allocation/seal/inventory record/delete audit。
- `console_explorer.py`：只读解析工作台任务的分配清单、记忆快照与执行日志，绑定单个任务范围或显式配置的回环 MCP Explorer。
- `memory_store_reuse.py`：terminal run 的逐样本 source resolver、read-only reuse provenance 和 live backends gate。
- `history_store_cache.py`：ephemeral-docker 的纯构建指纹（`construction_fingerprint`）、不可变 3-in-1 存储快照归档、活跃 consumer 锁、磁盘 LRU 淘汰与只读 history 复用物化（Phase 73）。
- `audit_observability.py`：run health 的 append-only audit 只读聚合和窗口统计。
- `cache_doctor.py`：SQLite 响应缓存的只读样本溯源、完整性/协议扫描与受控离线清理。
- `canonical_comparison.py`：多个 canonical report 的兼容性校验、配对汇总和 Markdown 渲染。
- `dedup_feasibility.py`：raw/shadow key 复用统计、capture/audit/hash 校验和 feasibility 决策。
- `qa_replay_report.py`：只读导出已完成 QA replay 的统一 report/CSV/JSONL/run metadata；不重建指标状态或修改源结果。
- `history_query_scheduler.py`：history/query dependency scheduler 和 worker pool。
- `turn_checkpointing.py`：turn begin/execute/complete/fail 状态机。
- `content_policy_governance.py`、`content_policy_registry.py`：incident 持久化、影响分析和 cleaned bundle。

## 测试

纯身份、Stage graph 和 projection 规则放在 `tests/unit/evaluation/control/`；真实 Git、CLI、
临时 SQLite、artifact 原子性、Stage resume、doctor 和 memory store lifecycle 放在
`tests/integration/evaluation/control/`。任何身份字段、Stage commit、恢复或删除保护变化都必须
先更新 Phase 指南并补对应不变量测试。

工作台 MCP 任务通过 `mcp_services.py` 管理与历史存储绑定的回环服务。连接信息按任务隔离，凭据仅在运行期间可用。接入方式随配置冻结，控制层不调用记忆工具。

`native_profiles.py` 在原生配置和画布控件间转换，任务使用冻结的命名实例装配 SDK 或 MCP。方案版本和任务运行目录分别持有独立的配置文件。
