# `mem_eval_workbench.server` — FastAPI Web Workbench Server

基于 FastAPI + Pydantic v2 + Uvicorn 的评测工作台服务端，提供任务管理、每日例行调度与触发、方案/模型配置、定向采样、存储记忆检视及运维接口，并同源托管 `mem_eval_workbench/frontend/` 静态前端资产。

## 目录结构

| 路径 | 职责 |
| --- | --- |
| `config.py` | 不可变 `WorkbenchConfig` 配置与 `public_origin` 解析 |
| `errors.py` | 领域 HTTP 异常层级与统一错误响应信封 `{"error": {"code", "message", "request_id"}}` |
| `middleware.py` | `X-Request-ID`、严格 CSP/安全头、同源 `Origin`/`Host` 校验、ETag 与路径穿越防护 |
| `app.py` | `create_app(config)` 应用工厂、生命周期管理、路由挂载与静态资源服务 |
| `schemas/` | Pydantic v2 请求与响应模型 |
| `routes/` | 按领域拆分的 FastAPI `APIRouter`（`health`/`tasks`/`daily`/`profiles`/`eval_sets`/`storage`/`ops`） |
| `services/` | 无 Web 框架耦合的领域服务层（单文件 `<= 550` 行） |

## 行为铁律

- 禁止硬编码真实生产主机 IP 或明文 API Key；默认模型端点为 `https://llm.example.invalid/v1` 或来自 `API_BASE`。
- 禁止使用 `sys.path.insert` / `spec_from_file_location` 或全局 `ContextVar` 注入后端工厂。
- 所有写操作必须通过同源 `Origin`/`Host` 校验；所有文件路径拼接必须经过 `safe_resolve_under()` 校验。
- `mem_eval_workbench.daily.*` 属于并行模块，采用延迟导入并严格遵循公开契约。
