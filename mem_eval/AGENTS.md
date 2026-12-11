# `mem_eval` — Pure Evaluation Core

顶层包 1：纯净评测内核（零 Web/UI/Gateway 内部实现耦合）。

## 模块地图

| 路径 | 职责 |
| --- | --- |
| `common/` | 共享基座：contracts、异常、哈希、原子 IO、时间格式化、仓库 URL、脱敏日志、配置装配与 Ports 协议 |
| `benchmark/` | 多数据集适配、题型映射、query-first 与定向采样及 `SourceRegistry` |
| `storage/` | SQLite WAL + `PRAGMA user_version` 存储（`RunStore`、`EvaluationJobStore`、`TurnCheckpointStore`、`ArtifactStore`、`SUTJournal`） |
| `model_access/` | 业务层单次代理调用、重试/退避矩阵、错误分类、审计与数据集任务协议 |
| `sut/` | `JiuwenMemory` 与竞品统一适配器、observer、后端探测与 MCP/HTTP 客户端 |
| `metrics/` | IR / QA / 延迟 / 缓存 / 根因诊断纯指标计算（零 DB/网络依赖） |
| `engine/` | 纯内核身份/指纹、方法配置、DAG 调度、CanonicalLauncher、存储生命周期、重放、对比与 worker |

## 行为铁律

- 严禁反向导入 `mem_eval_workbench` 或 `mem_eval_gateway`。
- 所有生产模块须遵守 `<= 600` 行上限、行宽 100、位置参数 `<= 5`、复杂度 `<= 12` 与完整类型标注。

## 与其他子目录的边界

- 上层 `mem_eval_workbench` 可以依赖 `mem_eval` 公开接口；`mem_eval` 内部保持 `common <- layer2 <- engine` 单向依赖。
