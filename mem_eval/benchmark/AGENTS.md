# `mem_eval.benchmark` — Pure Benchmark Sources, Adapters & Selection

多数据集记忆评测的数据集源、适配器、任务族映射、查询优先确定性采样与源注册表。

## 模块地图

| 路径 | 职责 |
| --- | --- |
| `task_family.py` | 版本化原始标签到规范 `TaskFamily` 的映射规则表 |
| `selection.py` | 查询优先均衡配额采样与选择指纹计算 |
| `registry.py` | 显式 `SourceRegistry`、采样配置解析与 targeted 选择 |
| `sources/` | `LongMemEvalSource`、`LoCoMoRefinedSource`、`PersonaMemSource`、`BEAMSource`、`DailyV1CatalogSource`、`JsonlDataset` |
| `adapters/` | `LongMemEvalDataset`、`LoCoMoDataset` 原生解析适配器 |

## 行为铁律

- 纯领域逻辑：仅依赖 Python 标准库与 `mem_eval.common.*`（以及可选的 `pyarrow` 用于 `BEAMSource.from_parquet`）。
- 严禁导入 `storage`、`sut`、`engine`、`mem_eval_gateway`、`mem_eval_workbench` 或 `jiuwen_memory`。
- 禁止网络调用与数据库 IO。
