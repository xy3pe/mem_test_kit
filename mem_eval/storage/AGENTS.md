# `mem_eval.storage` — Transactional RunStore, Job Queues & Immutable Artifacts

评测控制面的持久化层：SQLite WAL 事务投影、带租约围栏的阶段提交、作业队列、不可变产物仓与 SUT 日志。

## 模块地图

| 模块 | 职责 |
| --- | --- |
| `schema.py` | SQLite DDL、`PRAGMA user_version`、WAL/`busy_timeout` 连接与事务原语、错误与记录契约 |
| `task_repo.py` | `runs`、`tasks`、`memory_store_references` 仓储 |
| `event_repo.py` | 追加只读 `events`、`stage_states`、`artifacts` 原子提交与事件重放修复 |
| `lease_repo.py` | 带 fencing epoch 的资源租约获取与校验 |
| `schedule_repo.py` | `run_schedules` 与 `scheduler_jobs` 调度队列仓储 |
| `run_store.py` | 统一 `RunStore` 门面，组合四个仓储对外提供稳定 API |
| `evaluation_jobs.py` | 历史建库 / 题目评测 DAG 依赖作业队列（`EvaluationJobStore`） |
| `turn_checkpoints.py` | 同 run 轮次级断点恢复（`TurnCheckpointStore`） |
| `artifact_store.py` | 内容寻址、不可变原子发布产物仓（`ArtifactStore`） |
| `canonical_artifacts.py` | 规范尝试产物冻结与最终哈希清单 |
| `profile_yaml.py` | 内容寻址 YAML 与任务不可变配置快照 |
| `sut_journal.py` | 原生 SUT 持久回执、溯源与观测日志（`SUTJournal`） |

## 行为铁律

- 仅依赖 Python 标准库（含 `sqlite3`）、`pyyaml` 与 `mem_eval.common.*`。
- 严禁导入 `engine`、`sut`、`mem_eval_gateway` 或 `mem_eval_workbench`。
- 正常读路径始终读取投影表；事件重放仅用于显式修复。
- `evaluation_jobs.py` 在写事务内领取可运行的查询，同一段历史最多同时执行一道题。没有可运行的查询时优先构建待答题数多的历史，同数按历史 ID 排序。
