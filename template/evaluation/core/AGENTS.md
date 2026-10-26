# Mem2 Evaluation Core (Migration Zone)

`core/` 是当前可运行的评测实现，但也是迁移期混合区。新架构能力不得继续堆入本目录。

## 当前文件归属

| 文件 | 当前职责 | 目标归属 |
| --- | --- | --- |
| `types.py` | 数据集、query、case、metric、run 数据契约 | `contracts/`，Dataset 接口可归 `benchmark/` |
| `harness.py` | jiuwen-memory 装配、写入、检索和观测 | `sut/` 与 `control/` |
| `runner.py` | sample/query 编排和指标装配 | `control/` |
| `report.py` | RunResult JSON/Markdown 投影 | `metrics/` 或 `control/` 的报告投影 |
| `audit_artifacts.py` | artifact JSON、hash 和目录写入 | `storage/` |

`no_source.py` 已迁移到 `evaluation/sut/no_source.py`，不得在 `core/` 恢复旧转发模块。

## 本地规则

- 只修复当前正式路径继续运行所必需的缺陷，不顺带扩展职责。
- 不新增 fingerprint、event、retry、cache、lease、scheduler 或 Gateway 逻辑。
- 不把新的跨模块 dataclass 放进 `types.py`；目标契约直接落到 `contracts/`。
- Harness 对官方内核私有字段的访问必须逐步收敛到 `sut/`，不得扩散到 runner、metrics 或 scripts。
- 删除已迁移文件时同步更新 import、测试和本映射，不保留转发模块。

## 测试

- 修改现有路径时先运行对应模块测试，再跑全量 unittest；不要用无关 smoke 替代回归。
- 新增行为不在 `core/` 创建新测试目录；测试按目标模块路径命名。
