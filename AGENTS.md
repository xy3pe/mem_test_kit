# Mem Eval Kit

多数据集记忆评测、每日评测工作台（FastAPI + 原生 ES Modules）、双进程模型网关与评测控制面的代码仓库。本文件是 Agent 进入项目后的第一入口；更具体的模块约束由各目录最近的 `AGENTS.md` 提供。

## 先读什么

1. [全景工程整改设计方案](docs/architecture/engineering-overhaul-design.md)（三顶层包架构与依赖方向）。
2. [编码与工程规范](docs/architecture/coding-standards.md)（Lint、规模红线、异常/API 契约、安全与留存红线）。
3. [评测系统演进与当前多数据集架构](docs/architecture/evaluation-system-architecture-evolution.md)。
4. [最终目标架构](docs/architecture/longmemeval-final-architecture.md)。
5. 修改目录下的最近一级 `AGENTS.md`。

文档冲突时：运行/评测语义以最终目标架构为准，工程目录与代码规范以整改方案和编码规范为准。`.assistant-artifacts/` 是未跟踪临时材料，不可作为开发依据。

## 项目地图

```text
AGENTS.md                         项目唯一总入口（<= 180 行）
pyproject.toml / uv.lock          统一依赖、CLI（mem-eval/mem-daily/mem-workbench）、ruff/mypy/pytest
.codecheck.cfg / .editorconfig    openLiBing CodeCheck 与统一代码格式配置
mem_eval/                         评测内核（common/benchmark/storage/model_access/sut/metrics/engine）
mem_eval_gateway/                 独立双进程模型网关与公共中继（零业务语义，独立缓存与 key 调度）
mem_eval_workbench/               接入形态（daily/reporting/server[FastAPI]/mcp/frontend[ESM]/cli）
configs/                          脱敏配置模板（sampling/suites/profiles/sut/environments.example.yml）
deploy/                           部署资产（backend/compose/systemd/nginx/release.sh 不可变发布脚本）
datasets/                         轻量化 canonical 目录索引（大文件不入 Git）
scripts/check.sh                  本地一键质量门禁（语法 + 全仓 ruff + 零基线架构护栏 + 单测 + mypy）
tests/                            architecture / unit / integration / e2e（100% 镜像三顶层包）
mem-eval-launch-gate/            项目本地启动前评测规格与门禁 skill
mem-eval-run-health/                  项目本地只读运行健康检查 skill
```

## 架构不变量

- 一个 business attempt 只发一次本地 proxy request；一个 proxy request 最多发一次 upstream request（cache hit 不产生 upstream）。
- 业务层（`mem_eval.model_access`）独占重试、timeout、backoff、错误分类与语义日志；`mem_eval_gateway` 物理隔离且禁止读取 prompt、判断 stage 或修改 payload。
- Response cache 以完整 canonical request key + 端点无关逻辑模型命名空间（`logical_model_id`）命中；物理 URL 仅写入 provenance 审计列；SQLite 强制 `PRAGMA user_version` + WAL + `busy_timeout`。
- 所有 worker 共享 Gateway token pool；并行 comparison run 共享同一 Gateway/cache，但 RunStore、artifact 与报告隔离。
- `method_fingerprint` 仅包含影响方法论与模型输入/输出语义的变量；deployment、runtime policy、runtime state 严格分离。
- RunStore state projection 是正常读路径，event replay 仅用于 doctor 修复；artifact file + hash 是 Stage 内容的唯一权威。
- SUT memory store（Redis/ES/Milvus）成功保留、失败封存 manifest 后自动清理，人工删除前必须校验无 active consumer。
- 正式 run、probe、replay 结果隔离；不保留旧目录（`local-mini8/`、`template/`、`infra/`）或兼容垫片（shim）。

## 开发与质量门禁

- 严格遵守 [编码与工程规范](docs/architecture/coding-standards.md)（零基线硬拦截）：生产 `.py <= 600` 行（测试 `<= 800`）、`.js/.cjs/.mjs <= 450`、`.css <= 400`、`.sh <= 200`。
- 全仓禁止 `sys.path.insert` / `sys.path.append` / `spec_from_file_location`，禁止跨层反向导入（由 `tests/architecture/` 零例外拦截）。
- 不把 API key、secret、真实主机 IP、runtime state、SQLite、cache、artifact、日志或报告写入 Git。
- 不修改运行中的 sealed deployment；未获用户明确要求时不得启动、停止、恢复、重配或发布远端 run。
- 读到与代码不一致的文档或 `AGENTS.md` 时，以代码为事实并在同一改动中同步修正。

## 测试与检查

Python 环境统一由 `uv`（Python 3.11 + `uv.lock`）管理；测试统一使用 `pytest`。

```bash
# 1. 同步锁定环境（含 CLI：mem-eval / mem-daily / mem-workbench）
uv sync --frozen --python 3.11

# 2. 快速本地门禁（离线：Shell/JS 语法 + Node ESM 单测 + 全仓 ruff + 架构护栏 + 全量单测）
bash scripts/check.sh --fast

# 3. 完整离线门禁（含 integration 测试与 FastAPI TestClient 路由测试）
bash scripts/check.sh --full

# 4. 单独复现 CI 分组（依赖准备见 README.md）
bash scripts/check.sh --stage static  # 也可选 unit、integration、jiuwen、browser

# 5. 启用本地 pre-commit 文档与护栏钩子
git config core.hooksPath .githooks
```

规则：单元测试严禁访问真实网络、模型、Redis/ES/Milvus 或远程服务器；每个架构不变量必须有可失败的针对性测试；修改 `.py` 后须运行本地 CodeCheck 预检清零。

## 项目本地 Skills

- **Mem Eval Launch Gate**（`mem-eval-launch-gate/SKILL.md`）：规划、配置或复核新评测 run / feature arm 前必须先读此 skill 冻结规格与门禁（只读，不擅自启停）。
- **Mem Eval Run Health**（`mem-eval-run-health/SKILL.md`）：查询当前/最新 run 状态、进度或网关重试统计时，先读该 skill 并运行 `python3 mem-eval-run-health/scripts/check_mem_eval_run.py`（隔离 run 传 `--config <remote config.env>`），只读不改状态。勿将这两个本地 skill 暴露给无关仓库。

## 完成标准

- 行为符合需求，核心不变量有最小充分回归测试，`bash scripts/check.sh --full` 与 openLiBing CodeCheck 预检均 0 问题通过。
- 模块归属、单向依赖与零基线规模门禁全部通过，无兼容 shim 或敏感信息泄漏。
- canonical 文档、`AGENTS.md`、代码与测试描述一致；最终回复写明改动、验证命令与未执行项。
