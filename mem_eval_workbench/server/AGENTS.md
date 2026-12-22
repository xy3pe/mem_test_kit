# `mem_eval_workbench.server` — FastAPI Web Workbench Server

基于 FastAPI + Pydantic + Uvicorn 的评测工作台服务端，提供任务管理、日评与周评的独立调度和补跑、方案/模型配置、定向采样、存储记忆检视及运维接口，并同源托管 `mem_eval_workbench/frontend/` 静态前端资产。

## 目录结构

| 路径 | 职责 |
| --- | --- |
| `config.py` | 不可变 `WorkbenchConfig` 配置与 `public_origin` 解析 |
| `errors.py` | 领域 HTTP 异常层级与统一错误响应信封 `{"error": {"code", "message", "request_id"}}` |
| `middleware.py` | `X-Request-ID`、严格 CSP/安全头、同源 `Origin`/`Host` 校验、ETag 与路径穿越防护 |
| `app.py` | `create_app(config)` 应用工厂、生命周期管理、路由挂载与静态资源服务 |
| `schemas/` | Pydantic 请求与响应模型 |
| `routes/` | 按领域拆分的 FastAPI `APIRouter`（`health`/`tasks`/`daily`/`routines`/`profiles`/`eval_sets`/`storage`/`ops`） |
| `services/` | 无 Web 框架耦合的领域服务层（单文件 `<= 550` 行） |

## 行为铁律

- `services/routine_plans.py` 管理两套计划和各自的定时历史。定时与手动执行均读取已保存的选题、运行方案和四仓代码来源（评测工具、Agent Memory、Resurface、mnemotree 默认按分支拉取最新代码并在隔离检出中执行），禁止用临时参数覆盖计划。手动执行不得修改定时历史。批次的 `routine_plan` 表示计划归属，`trigger` 表示实际触发方式，历史来源由 `daily/routine_origin.py` 只读解析。
- 计划、手动批次和对比实验共用启动锁。日评和周评共用选题校验，各自保存选题。周评默认选择 LoCoMo Refined 全量，修改题集后仍按周评归档，保持 `is_official_main=false`。
- 报告目录、趋势 API 和趋势文件支持 `period=daily|weekly`。指定周期时使用该计划的报告摘要实时构建，周评含定时与补跑，排除对比实验和冒烟批次。
- 趋势图与归档共享按文件版本缓存的摘要（含 `suite.json` 与 `profile_suite` 任务索引的 stat 级缓存），大报告只解析摘要需要的字段。记忆检视优先读取历史快照头部，缺少计数或布局不匹配时从完整 JSON 提取元数据。详情接口仍需校验任务和 scope。
- 指定周期且带 `revision=true` 的报告目录返回 `trend_revision`（覆盖入选报告 inode/mtime/size 与 HTML/MD/汇总链接状态）。`/api/daily-reports` 与指定周期的 `/daily-reports/daily-trend.{ext}` 均返回 ETag（`private, no-cache`）支持 304 协商，周期趋势渲染结果按根目录/周期/格式/嵌入模式/版本/模板指纹有界缓存。记忆检视任务题目索引带 `compact=true` 时省略与 `items` 重复的 `questions` 数组。两个接口的默认返回结构保持不变。
- 服务启动时在内存快照中按源码顺序合并入口连续引用的普通同目录样式表，保留原始文件与相对 URL。合并资源沿用版本化静态路径、ETag 和不可变缓存。

- 禁止硬编码真实生产主机 IP 或明文 API Key；默认模型端点为 `https://llm.example.invalid/v1` 或来自 `API_BASE`。
- 禁止使用 `sys.path.insert` / `spec_from_file_location` 或全局 `ContextVar` 注入后端工厂。
- 所有写操作必须通过同源 `Origin`/`Host` 校验；所有文件路径拼接必须经过 `safe_resolve_under()` 校验。
- `mem_eval_workbench.daily.*` 属于并行模块，采用延迟导入并严格遵循公开契约。
- `services/daily_process.py` 组装进程环境与命令，`profile_validation.py` 校验方案，`job_progress.py` 读取 SQLite 进度，`report_projection.py` 提取报告摘要。
- 批次停止请求必须携带活动接口返回的 `batch_id` 和 `instance_id`。进程已创建但状态写盘失败时，按实例恢复启动回执，禁止清理可能仍在运行的目录。
