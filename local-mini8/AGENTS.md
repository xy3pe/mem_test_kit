# Local Daily Evaluation & Web Workbench (Transition Zone)

本目录是当前线上主力日评执行器、报告生成引擎、竞品评测、MCP 宿主、临时 Docker 后端与 Web 工作台的运行入口。
按 [全景工程整改设计方案](../docs/architecture/engineering-overhaul-design.md)，本目录将在 Stage 3–4 拆解并归位至 `mem_eval_workbench/`，过渡期内必须遵守以下硬边界。

## 模块地图

| 路径 | 职责 | 整改去向 |
| --- | --- | --- |
| `run.py`、`launch.py`、`deepseek_worker.py` | 单任务与日评执行入口、冻结装配、worker 进程 | `mem_eval.engine` + `mem_eval_workbench.cli` |
| `daily_runner.py`、`daily_suite.yml`、`backend_container.py` | 日评批次编排、目标配置、ephemeral-docker 3-in-1 后端 | `mem_eval_workbench.daily` |
| `daily_report.py`、`daily_summary.py`、`daily_diff.py`、`daily_trend_html.py` | 报告统计聚合、HTML/MD/Diff/Trend 渲染 | `mem_eval_workbench.reporting`（拆解单体 + 外置静态资产） |
| `console.py` | Web 工作台 HTTP Server 入口 | `mem_eval_workbench.server`（按领域拆路由与服务） |
| `daily_mcp_host.py` | 工作台 MCP 接入宿主 | `mem_eval_workbench.mcp` |
| `console-ui/`、`console-ui/explorer/` | Web 工作台前端与存储浏览器 | `mem_eval_workbench.frontend`（原生 ES Modules + 分层 CSS） |
| `competitors/` | 第三方竞品评测适配与评分 | `mem_eval.sut` + `mem_eval.engine.workers` |

## 行为铁律

- 本目录现有巨型文件（`daily_report.py`、`console.py`、`daily_runner.py`、`daily_summary.py`、`daily_diff.py`、`run.py`、`console.js`、`memory-inspector.js`、`console.css`、`profile-workbench.js` 等）进入规模棘轮管理：**只允许拆小，禁止新增功能继续堆入**。
- 新抽离的工具函数必须进入统一公共模块，不再复制 `_sha256_file`、原子写、仓库名解析或时区格式化。
- 严禁向 `local-mini8/reports/` 提交新的运行报告或日志；前端改动必须通过 `node --check`，严禁在 HTML 拼接中漏掉 `escapeHTML()`，严禁存储或回显明文 API Key。
- 禁止在未授权的情况下直接修改远端评测主机的运行状态或删除历史报告。

## 与其他子目录的边界

- 本目录可以调用 `template/evaluation/`（未来 `mem_eval/`）公开接口，不得反向让 `evaluation` 内核依赖 `local-mini8/`。
- 后端容器与缓存策略只属于运行时与部署层，不得污染 `method_fingerprint`。
- 更详细的前端视图规则见 [console-ui/AGENTS.md](console-ui/AGENTS.md)。
