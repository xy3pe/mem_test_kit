# `mem_eval_workbench` — Daily Runner, Reporting, FastAPI Server, MCP, Frontend & CLI

顶层包 3：上层接入与展示形态，统筹每日评测编排、报告引擎、FastAPI 工作台、MCP 宿主、原生 ES Module 前端与薄 CLI 入口。

## 模块地图

| 路径 | 职责 |
| --- | --- |
| `daily/` | 日评套件编排、时间盒优雅收尾、留存裁剪与孤儿进程回收、临时后端容器、SUT 源码检出与竞品执行 |
| `reporting/` | 单对象日评报告、多对象汇总、同题配对 Diff、跨天趋势看板、`migrations.py` 与外置 `assets/` |
| `server/` | FastAPI + Pydantic v2 + Uvicorn 工作台服务端（统一错误信封、同源校验、CSP、`/healthz` & `/readyz`） |
| `mcp/` | 任务专属 loopback MCP 宿主与 `TaskMemoryServices` 生命周期管理 |
| `frontend/` | 原生 ES Modules + 分层 CSS 前端工作台与 `explorer/` 存储浏览器（零构建链） |
| `cli/` | 注册至 `pyproject.toml` `[project.scripts]` 的薄 CLI（`mem-eval`、`mem-daily`、`mem-workbench`） |

## 行为铁律

- 可以依赖 `mem_eval` 公开接口，严禁让 `mem_eval` 或 `mem_eval_gateway` 反向依赖本包。
- 所有 `.js`/`.cjs`/`.mjs` 资产必须通过 `node --check`，单 `.css <= 400` 行，单 `.js <= 450` 行，单生产 `.py <= 600` 行。

## 与其他子目录的边界

- 本包是唯一的对外接入层与运维编排层，不得重新引入旧目录兼容壳或 `sys.path` 注入。
