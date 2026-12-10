# `mem_eval_workbench.cli` — Thin CLI Entrypoints

面向终端与自动化脚本的统一薄命令行入口层，与 `pyproject.toml` 中的 `[project.scripts]` 严格一一对应：

| 命令 | 模块 | 职责 |
| --- | --- | --- |
| `mem-eval` | `eval_cli.py` | 转发至 `mem_eval.engine.workers.*`、`cache_doctor` 与 `identity.cli` |
| `mem-daily` | `daily_cli.py` | 转发至 `mem_eval_workbench.daily.*`（`run`/`target`/`prune`/`update`）与 `reporting.*`（`diff`/`summary`/`trend`） |
| `mem-workbench` | `workbench_cli.py` | `serve` 启动 Uvicorn FastAPI 工作台，`worker` 执行单个任务目录 |

## 行为铁律

- 仅做参数解析、薄分发与统一退出码映射（`ExitCode`：0 成功、1 运行错误、2 配置/参数错误、3 超时熔断、4 锁冲突），不编写核心业务逻辑。
- 禁止 `sys.path` 注入或硬编码真实主机 IP / 凭据。
