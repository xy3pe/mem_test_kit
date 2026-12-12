# `mem_eval.engine` — Pure Evaluation Engine

纯净评测执行引擎：身份与方法指纹、配置与策略治理、阶段图与调度器、标准评测启动器、完成态校验与收口、记忆库生命周期/复用/快照缓存、诊断与对比、QA 截断回放以及无状态 Worker。

## 模块地图

| 路径 | 职责 |
| --- | --- |
| `identity/` | `method_fingerprint`、部署契约、运行身份构建/校验/续跑决策与 CLI |
| `method_profile/` | 开放式纯方法配置模型（Base Preset + Feature Packs + 稀疏覆写）、YAML 往返与 `memory_api` 编译 |
| `sut_config.py`, `jiuwen_config.py`, `sut_schema.py` | SUT 运行配置、Jiuwen 对比臂配置与静态声明式配置 Schema 加载 |
| `content_policy.py`, `turn_checkpointing.py` | 内容策略治理/事故登记与逐轮断点检查点 |
| `stage_graph.py`, `stage_executor.py`, `sample_pipeline.py` | 阶段有向图、事务型阶段执行与可续跑样本流水线 |
| `scheduler.py`, `history_query_scheduler.py`, `campaign.py`, `run_status.py` | 多 Worker 租约调度、历史-查询调度、实验编排准入与样本完成态查询 |
| `launcher/` | `CanonicalLauncher`、清单冻结、引导装配与失败查询定向恢复 |
| `finalize/` | 样本尝试健康度/完整性校验、收口报告与发布门禁 |
| `lifecycle/` | 记忆库分配/封存/审计清理、只读复用校验与历史库快照 LRU 缓存 |
| `doctor.py`, `cache_doctor*.py`, `audit_observability.py`, `dedup_*.py` | RunStore 投影修复、响应缓存诊断/驱逐、审计可观测性与去重可行性分析 |
| `comparison/` | 跨实验臂标准对比与原生 SUT 冒烟对比 |
| `replay/` | QA 截断回放数据源投影、多截断重跑与报告构建/渲染 |
| `workers/` | Canonical Job Worker（历史/查询/IO/重试/启动）、Scheduler Worker、E2E/IR Runner 与 `evalctl` 后端操作 |

## 行为铁律

- **单向依赖**：仅允许导入 `mem_eval.{common,benchmark,storage,model_access,sut,metrics}` 及标准库/第三方依赖；**严禁**导入 `mem_eval_gateway`、`mem_eval_workbench`、`template`、`evaluation` 或 `local_mini8`。
- **零路径偷导**：禁止 `sys.path.insert` / `sys.path.append` / `spec_from_file_location`。
- **规模与质量**：生产 `.py <= 550` 行、函数复杂度 `C901 <= 12`、参数数 `<= 5`、零 `assert` / `TODO` / 硬编码密钥或真实 IP，日志统一 `%s` 懒插值。
- **离线可导入**：`jiuwen_memory` / `jiuwen_memory_entry` 等可选 SUT 依赖保持函数内延迟导入，保证纯内核模块离线即可加载。

## 对外契约

- 上层 `mem_eval_workbench` 通过 `mem_eval.engine` 公开门面（`CanonicalLauncher`, `identity`, `method_profile`, `lifecycle`, `comparison`, `replay`, `workers.canonical_worker`, `workers.evalctl_ops`, `workers.evalctl_commands` 等）调用评测内核能力。
- `engine` 和 `workers` 的公开门面按需导入。新增导出名时同步类型声明和运行时映射。
- 同一进程内空闲 worker 共享一次队列探测，任务完成即唤醒。跨进程仍靠持久化租约和定时探测，调度错误必须传回启动方。
- Jiuwen 新建的历史快照按紧凑 JSON 写入。身份、样本编号、`persisted_unit_count` 与 `allocation` 放在 `key2ids` 前，供检视索引限量读取。条数取自同次写入的 `persisted_units`。
