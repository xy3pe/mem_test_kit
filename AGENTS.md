# Mem2 Evaluation Kit

多数据集记忆评测、每日评测工作台、双进程模型网关与评测控制面的代码仓库。本文件是 Agent 进入项目后的第一入口；更具体的模块约束由各目录最近的 `AGENTS.md` 提供。

## 先读什么

1. [全景工程整改设计方案](docs/architecture/engineering-overhaul-design.md)（三顶层包演进方向与六阶段迁移）。
2. [编码与工程规范](docs/architecture/coding-standards.md)（Lint、规模棘轮、异常/API 契约、安全与留存红线）。
3. [评测系统演进与当前多数据集架构](docs/architecture/evaluation-system-architecture-evolution.md)。
4. [最终目标架构](docs/architecture/longmemeval-final-architecture.md)与[工程结构](docs/architecture/engineering-structure.md)。
5. 修改目录下的最近一级 `AGENTS.md`。

文档冲突时：运行/评测语义以最终目标架构为准，工程目录与代码规范以整改方案和编码规范为准。`.assistant-artifacts/` 是未跟踪临时材料，不可作为开发依据。

## 项目地图

```text
AGENTS.md                         项目唯一总入口
pyproject.toml / .codecheck.cfg   统一依赖、ruff/mypy/pytest 与 CodeCheck 配置
docs/architecture/                canonical 架构、整改蓝图与编码规范
docs/development/                 Phase 执行指南、门禁与验收记录
template/evaluation/              评测控制面（contracts/control/model_access/storage/sut/benchmark/metrics/scripts）
template/gateway/                 LLM/BGE 双进程 Gateway（独立于业务语义）
local-mini8/                      现行日评、报告与 Web 工作台（过渡期，Stage 3–4 归位至 mem_eval_workbench/）
infra/                            Docker 与基础设施配置（Stage 4 收编至 deploy/）
scripts/check.sh                  本地一键质量门禁（语法 + ruff + 架构护栏 + 单测）
tests/                            architecture / unit / integration / e2e 分层测试
mem2-eval-launch-gate/            项目本地启动前评测规格与门禁 skill
mem2-run-health/                  项目本地只读运行健康检查 skill
```

过渡期禁区：`template/evaluation/core/` 属于待合并的过渡层（只减不增）；第一代夜跑套件（根 `mem2-lme` + `*.sh`、`template/runtime_tools/`、`template/bootstrap_bootstrap/`）已在 Phase 75 退役；所有新能力按整改方案归属目标模块，禁止继续堆入巨型文件。

## 架构不变量

- 一个 business attempt 只发一次本地 proxy request；一个 proxy request 最多发一次 upstream request（cache hit 不产生 upstream）。
- 业务层独占重试、timeout、backoff、错误分类与语义日志；Gateway 只做认证、准入、key 调度、单次转发与 response cache，禁止读取 prompt、判断 stage 或修改 payload。
- Response cache 仅以完整 canonical request key 命中；派生 hash 只用于索引和审计。
- 所有 worker 共享 Gateway token pool；并行 comparison run 共享同一 Gateway/cache，但 RunStore、artifact 与报告隔离。
- `method_fingerprint` 仅包含影响方法论与模型输入/输出语义的变量；deployment、runtime policy、runtime state 严格分离。
- RunStore state projection 是正常读路径，event replay 仅用于 doctor 修复；artifact file + hash 是 Stage 内容的唯一权威。
- SUT memory store（Redis/ES/Milvus）成功保留、失败封存 manifest 后自动清理，人工删除前必须校验无 active consumer。
- 正式 run、probe、replay 结果隔离；不保留旧 fingerprint/marker/proxy 的双读兼容层，不留重导出 shim。

## 开发与质量门禁

- 架构/跨模块改动先建 `docs/development/phase-N-<slug>.md` 并达到 `ready` 再编码；局部 bug 先补最小回归测试。
- 严格遵守 [编码与工程规范](docs/architecture/coding-standards.md)：生产 `.py <= 600` 行（测试 `<= 800`）、`.js <= 450`、`.css <= 400`；存量超标文件只许缩小不许增长（`tests/architecture/size_baseline.json`）。
- 禁止新增 `sys.path.insert` / `spec_from_file_location` 偷导内部模块，禁止反向导入（由 `tests/architecture/` 自动拦截）。
- 不把 API key、secret、真实主机 IP、runtime state、SQLite、cache、artifact、日志或报告写入 Git。
- 不修改运行中的 sealed deployment；未获用户明确要求时不得启动、停止、恢复、重配或发布远端 run。
- 读到与代码不一致的文档或 `AGENTS.md` 时，以代码为事实并在同一改动中同步修正。

## 测试与检查

Python 环境统一由 `uv`（Python 3.11）管理；测试兼容 `pytest` 与 `unittest`，配置见 `pyproject.toml`。

```bash
# 1. 快速本地门禁（离线：Shell/JS 语法 + ruff 增量 + 架构护栏）
bash scripts/check.sh --fast

# 2. 启用本地 pre-commit 文档与护栏钩子
git config core.hooksPath .githooks

# 3. 含锁定 SUT 依赖的完整测试（无 config.env 时回退 config.env.example）
SUT_COMMIT=$(sed -n 's/^FORMAL_BASE_COMMIT=//p' config.env 2>/dev/null)
SUT_COMMIT=${SUT_COMMIT:-$(sed -n 's/^FORMAL_BASE_COMMIT=//p' config.env.example)}
uv run --no-project --python 3.11 \
  --with 'pyyaml==6.0.3' --with 'httpx==0.28.1' --with 'pytest>=8,<9' --with 'tiktoken==0.12.0' \
  --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@${SUT_COMMIT}" \
  python -m pytest tests/unit
```

规则：单元测试严禁访问真实网络、模型、Redis/ES/Milvus 或远程服务器；每个架构不变量必须有可失败的针对性测试；修改 `.py` 后须运行本地 CodeCheck 预检清零。

## 项目本地 Skills

- **Mem2 Evaluation Launch Gate**（`mem2-eval-launch-gate/SKILL.md`）：规划、配置或复核新评测 run / feature arm 前必须先读此 skill 冻结规格与门禁（只读，不擅自启停）。
- **Mem2 Run Health**（`mem2-run-health/SKILL.md`）：查询当前/最新 run 状态、进度或网关重试统计时，先读该 skill 并运行 `python3 mem2-run-health/scripts/check_mem2_run.py`（隔离 run 传 `--config <remote config.env>`），只读不改状态。勿将这两个本地 skill 暴露给无关仓库。

## 完成标准

- 行为符合需求，核心不变量有最小充分回归测试，`bash scripts/check.sh --fast` 与相关单测通过。
- 模块归属、依赖方向与规模棘轮符合规范，无新增兼容 shim 或敏感信息泄漏。
- canonical 文档、`AGENTS.md`、代码与测试描述一致；最终回复写明改动、验证命令与未执行项。
