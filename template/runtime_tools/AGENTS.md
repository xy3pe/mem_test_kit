# Mem2 Runtime Tools (Migration Zone)

本目录只保留启动/终结薄包装、运行状态、发布打包和推理诊断工具。LLM/BGE Gateway、
scheduler、attempt 校验和 canonical freeze 已迁移到 `template/gateway/` 与
`template/evaluation/`；不得在本目录恢复业务实现。

## 当前文件

| 当前文件 | 当前职责 | 目标 |
| --- | --- | --- |
| `launch.sh` | 校验 frozen identity、启动 Gateway、初始化 scheduler、排队并启动 worker/finalizer | 只保留 shell 装配；业务规则在 `evaluation.control` |
| `finalize.sh` | source 冻结的 `run.env` 并调用 `evalctl scheduler finalize` | 长期只保留薄包装 |
| `update_state.py` | 运维 state.json 投影更新 | 后续如继续增长迁入薄 CLI |
| `package_completed_run.py`、`publish_completed_result.sh` | canonical result 打包与发布 | `evaluation.storage` 或发布 CLI |
| `reasoning_mode_probe.py` | reasoning 参数探测 | 控制面诊断 CLI 或测试工具 |
| `samples*.txt` | 固定样本清单输入 | scheduler enqueue 数据文件 |
| `samples_sample60.txt` | 固定 sample60 的 0..59 索引 | 60 题快速对比的 scheduler enqueue 输入 |

## 维护规则

- 不修改运行中的 sealed deployment；先在 Git 中验证，再生成固定 commit release。
- 不新增模型代理、key pool、admission、cache 或 retry 实现。
- 不把 scheduler job、lease、attempt 或 finalize 状态写入新的 shell marker。
- 不读取或打印 API key；运行配置文件权限保持最小。
- shell 只 source 冻结环境、调用 Python CLI 和管理进程，不自行推断 sample 完成情况。
- `MODEL_IO_CAPTURE_*` 是 run 级诊断策略：`launch.sh` 必须显式 export，并在新 run 写入
  `run.env`；resume 从同一份冻结值恢复，不在运行中热改。

## 测试

Gateway 测试位于 `tests/unit/gateway/` 与 `tests/integration/gateway/`。scheduler、
worker、campaign 和 finalize 回归位于 `tests/unit/evaluation/control/`、
`tests/integration/evaluation/control/` 及对应顶格 launcher 契约测试。
