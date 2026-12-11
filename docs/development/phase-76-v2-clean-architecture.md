# Phase 76: v2 全仓彻底重构（零中间态 / 零基线清零）

状态：`implemented`

## 目标

一次性彻底收口工程整改 Stage 2–5，跳过双目录并存过渡态与兼容垫片（shim），直接交付最终干净的三顶层包架构与零基线自动化质量门禁：

1. **三顶层包物理隔离**：
   - `mem_eval/`：`common`（含 `contracts`、`ports`、`settings`、`errors`、`hashing`、`atomic_io`、`timefmt`、`repo_url`、`logging_utils`）、`benchmark`、`storage`（SQLite WAL + `PRAGMA user_version`）、`model_access`、`sut`、`metrics`、`engine`（纯内核调度/启动/生命周期/重放/对比/worker）。
   - `mem_eval_gateway/`：独立双进程网关（`shared`、`config/`、`cache/`、`runtime/`、`llm_gateway`、`embedding_gateway`、`rerank_gateway`、`public_relay`），支持端点无关逻辑模型缓存命名空间与 SQLite `PRAGMA user_version` 迁移，与评测业务零 Python import 耦合。
   - `mem_eval_workbench/`：`daily/`（日评编排、时间盒、留存裁剪与孤儿进程回收、竞品运行）、`reporting/`（拆解原万行报告/汇总/Diff/趋势脚本，静态 JS/CSS 全部外置至 `assets/`）、`server/`（**FastAPI + Pydantic v2 + Uvicorn**，统一错误信封、同源校验、CSP、`/healthz` & `/readyz`）、`mcp/`、`frontend/`（70 个原生 ES Module 与分层 CSS，零 Node 构建链，含静态 ESM 导入图防循环测试）、`cli/`（`mem-eval`、`mem-daily`、`mem-workbench`）。
2. **彻底删除旧目录与退役资产**：
   - 删除 `local-mini8/`、`template/`（含 `template/locomo/`、`template/evaluation/core/`）、`infra/`（含 6 个 `competition_*` overlay 与 `infra/memos/` 及 MemOS 适配/测试）。
   - 脱敏并归位配置与部署资产至 `configs/` 与 `deploy/`（`backend/`、`compose/`、`systemd/`、`nginx/`、`release.sh` 不可变单目录发布与自动回滚脚本）。
3. **零基线硬门禁**：
   - 删除 `size_baseline.json`、`sys_path_baseline.json`、`import_boundary_baseline.json`，全仓执行零例外硬门禁：生产 `.py <= 600`、测试 `.py <= 800`、`.js/.cjs/.mjs <= 450`、`.css <= 400`、`.sh <= 200`、`AGENTS.md <= 180`、`sys.path.insert/append` 与 `spec_from_file_location` 均为 0、单向依赖违规为 0。

## 验证摘要

- `uv sync --python 3.11` 生成锁定依赖 `uv.lock` 并注册 `mem-eval` / `mem-daily` / `mem-workbench` CLI 入口。
- `tests/architecture/` 零基线门禁全绿（14/14）。
- `ruff check` 与 `ruff format --check` 全仓 500+ Python 文件 0 告警。
- `node --check` 与 `node --test` 前端 ESM 语法、核心逻辑与导入图检查全绿（16/16）。
- `pytest tests/unit tests/integration` 全量离线单测与集成测试（含 FastAPI `TestClient`）全绿。
- openLiBing CodeCheck 本地增量与全行预检 0 问题。
