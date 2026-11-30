# Mem2 Evaluation Kit

多数据集记忆评测、LongMemEval 夜跑、模型调用代理和评测控制面的代码仓库。本文件是 Agent 进入项目后的
第一入口；更具体的模块约束由各目录最近的 `AGENTS.md` 提供。

## 先读什么

1. [评测系统演进与当前多数据集架构](docs/architecture/evaluation-system-architecture-evolution.md)。
2. [最终目标架构](docs/architecture/longmemeval-final-architecture.md)。
3. [最终实施计划](docs/architecture/longmemeval-implementation-plan.md)。
4. [工程结构与 Agent 开发约定](docs/architecture/engineering-structure.md)。
5. 修改目录下的最近一级 `AGENTS.md`。

文档冲突时以最终目标架构为准。`.assistant-artifacts/` 是未跟踪的临时材料，不能作为
开发依据。

## 项目地图

```text
AGENTS.md                         Agent 项目入口
docs/architecture/                canonical 架构、实施和工程约定
docs/development/                 每个 Phase 的执行指南、开发门禁和完成记录
mem2-lme + *.sh                   部署、启动、状态、报告等运维入口
template/AGENTS.md                template overlay 边界
template/evaluation/              评测控制面
template/gateway/                 LLM/BGE dual-process Gateway（Phase 3）
template/runtime_tools/           迁移期存量代理、调度和发布工具
tests/                            unittest 回归测试
infra/                            Docker 和基础设施配置
mem2-eval-launch-gate/             项目本地启动前评测规格与门禁 skill
mem2-run-health/                  项目本地运行健康检查 skill
```

最终目标利用明确模块替代当前的混合 `core` 和 `runtime_tools`：

```text
evaluation/contracts              纯 schema、identity、event、canonical serialization
evaluation/control                Run/Stage/Resume/Doctor/Scheduler
evaluation/model_access           业务 attempt、payload、timeout、backoff、错误语义
evaluation/storage                ArtifactStore、RunStore、SQLite transaction/lease
evaluation/sut                    jiuwen-memory 公共 API adapter 和 observer
evaluation/benchmark              数据集与稳定样本映射
evaluation/metrics                IR、QA、session 和性能指标
evaluation/scripts                薄 CLI 入口和组件装配
gateway                           key pool、admission、单次转发和 response cache
```

Phase 0 之前不预建空代码包；目录在第一次落真实实现时创建。任何新能力必须按上述
归属放置，不能继续堆入 `evaluation/core` 或 `runtime_tools`。

## 架构不变量

- 一个 business attempt 只发一次本地 proxy request。
- 一个 proxy request 最多发一次 upstream request；cache hit 不产生 upstream request。
- 业务层独占重试、timeout、backoff、错误分类和语义日志。
- Gateway 只做认证、准入、key 调度、单次转发、生命周期和 response cache。
- Gateway 不读取 prompt、不判断 stage、不修改模型参数或 payload。
- Response cache 只以完整 canonical request key 命中；prompt/input/request 派生 hash 仅用于索引和审计。
- 所有 worker 共享 Gateway token pool；worker、lane 不绑定 API key。
- 并行 comparison run 由 Campaign Controller 限制 worker，共享同一 Gateway/cache，但 RunStore、artifact 和报告隔离。
- `method_fingerprint` 只包含影响方法论和模型输入/输出语义的变量。
- deployment、runtime policy 和 runtime state 必须与 method fingerprint 分离。
- RunStore state projection 是正常读路径；event replay 只用于 doctor 修复。
- artifact file + hash 是 Stage 内容的唯一权威。
- 一个 SUT memory store 包含 Redis scope、ES indexes 和 Milvus collections；成功 attempt 的 store 保留，failed/blocked attempt 封存 manifest 后自动清理，人工删除前必须检查所有 active consumer。
- 正式 run、probe、replay 结果必须隔离。
- 不保留旧 fingerprint、旧 marker、旧 retry、旧 proxy 或旧状态的双读兼容层。
- 一个架构能力只保留一条生产实现；迁移完成时删除被替代路径和 shim。

## 开发规则

- 架构 Phase 开始前先创建 `docs/development/phase-N-<slug>.md`；指南状态为 `ready` 前不得编码。
- Phase 指南必须落实到真实文件、接口、配置、迁移删除、回滚和最小充分测试；未决事项清零后才能开工。
- 实现中若发现跨模块边界或方法语义遗漏，先更新 Phase 指南，再继续修改代码。
- 单个局部 bug 不强制创建 Phase 指南，但仍要先补最小回归测试；涉及跨模块协议、fingerprint、持久化或运行流程的改动必须走指南门禁。
- 先读代码和测试，再修改；不要根据旧文档猜测当前行为。
- 只改与需求直接相关的文件，不顺带重构无关代码。
- 新代码放在骨架定义的目标模块；迁移期允许旧代码继续工作，但不允许新逻辑继续进入旧目录。
- 入口层保持薄：shell 只包装 CLI，`scripts/` 只解析参数和装配组件。
- 结构化数据使用 schema、dataclass 或正式 parser；不使用散落正则替代协议解析。
- 不修改运行中的 sealed deployment；新代码通过固定 commit 和不可变 release 发布。
- 不把 API key、secret、runtime state、SQLite、cache、artifact、日志或报告写入 Git。
- 不手工构造 canonical result、成功 marker 或伪造测评结果。
- 不在未获用户明确要求时启动、停止、恢复、重配或发布 run。
- `mem2-run-health` 的检查是只读操作，除非用户另行要求执行变更。

## 测试

Python 开发与测试环境统一由 `uv` 管理。不得直接调用宿主机 `python3`、`pip` 或手工创建测试
venv；这些入口会受 PATH、系统 Python 版本和残留全局包影响。测试固定使用 Python 3.11，SUT 依赖
必须锁定当前 `FORMAL_BASE_COMMIT`，不得跟随 `mem2.0` 分支 HEAD。当前测试基于标准库 `unittest`，
没有配置 ruff/mypy 等强制工具。

先在当前 shell 读取实际配置；没有 `config.env` 时回退到模板：

```bash
SUT_COMMIT=$(sed -n 's/^FORMAL_BASE_COMMIT=//p' config.env 2>/dev/null)
SUT_COMMIT=${SUT_COMMIT:-$(sed -n 's/^FORMAL_BASE_COMMIT=//p' config.env.example)}
test -n "$SUT_COMMIT"

uv_test() {
  uv run --no-project --python 3.11 \
    --with 'pyyaml==6.0.3' \
    --with 'httpx==0.28.1' \
    --with 'pytest>=8,<9' \
    --with 'tiktoken==0.12.0' \
    --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@${SUT_COMMIT}" \
    "$@"
}
```

`uv_test` 只用于开发和测试，不代表生产部署环境。依赖变化时同步更新本节命令，不在命令外
预先激活 venv，也不得用 `uv pip install` 向共享或系统环境补包。

```bash
# 全量回归
uv_test python -m unittest discover -s tests -v

# 单个测试文件
uv_test python -m unittest discover -s tests/unit/gateway -v
uv_test python -m unittest discover -s tests/integration/gateway -v

# shell 语法
for f in mem2-lme doctor.sh host_storage.sh infra.sh metrics.sh report.sh \
  schedule.sh setup.sh start_nightly.sh status.sh stop.sh \
  template/runtime_tools/*.sh; do bash -n "$f" || exit 1; done

# 评测 smoke（需要可用依赖时）
uv_test python -m pytest template/evaluation/smoke_test
```

规则：

- 新测试优先镜像目标源码路径：`tests/unit/...`、`tests/integration/...`、`tests/e2e/...`。
- 现有平铺测试在对应 Phase 迁移，不保留重复副本。
- 单元测试不访问真实网络、真实模型、真实 Redis/ES/Milvus 或远程服务器。
- 进程、SQLite 和文件状态使用临时目录；外部服务使用 mock server 或显式 integration/e2e marker。
- 修 bug 先补最小回归测试；架构改动必须测试对应不变量。
- 最小测试是“覆盖必要风险的最少测试”，不是少测：每个新增不变量至少一个可失败的针对性测试。
- 纯函数用单元测试，进程/SQLite/HTTP/协议边界加最小集成测试；仅无法下探验证的完整流程才用 E2E。
- 先跑直接影响测试，Phase 收尾或跨模块合并前再跑全量回归；不重复堆叠已由下层充分证明的同一不变量。
- 文档-only 改动至少检查 Markdown 代码块、标题重复、尾随空白和失效路径。

## 配置与运行

- 真实配置是 `config.env`，模板是 `config.env.example`；不要提交真实值。
- 远端默认目录、数据位置和运维命令见 `README.md`。
- `work/`、`cache/`、`formal91p8/`、日志和 PID 文件都是运行时资产。
- 新配置字段必须同时定义 schema/default、写入脱敏模板并更新相关文档。
- 热更新只适用于显式允许的 runtime policy；永久默认值必须提交到 Git 并走新 release。
- 运行身份至少可追溯到 Git commit、release contract、method fingerprint、deployment id 和 policy revision。

## AGENTS.md 层级

```text
AGENTS.md
docs/AGENTS.md
docs/development/AGENTS.md
template/AGENTS.md
template/evaluation/AGENTS.md
template/evaluation/<module>/AGENTS.md
template/evaluation/configs/AGENTS.md
template/gateway/AGENTS.md
template/runtime_tools/AGENTS.md
tests/AGENTS.md
infra/AGENTS.md
```

- 根文件只放跨项目规则和入口地图。
- 模块文件只放稳定边界、当前文件职责、禁止项、测试和迁移状态。
- 特性设计与决策写进 canonical 文档，不复制进 `AGENTS.md`。
- 代码和文档不一致时，以代码为事实先确认现状，在同一次改动中修正文档。
- 新增模块时同时新增其 `AGENTS.md`；删除模块时同时删除对应规则。

## Mem2 Evaluation Launch Gate

This repository contains a project-local skill at `mem2-eval-launch-gate/SKILL.md`.

When the user asks to plan, configure, verify, or review a new evaluation run or
feature arm, use this skill before startup. It freezes the feature-to-effect
chain, model roles, benchmark identity, store/cache policy, and runtime evidence.
The gate itself is read-only; do not start, stop, resume, reconfigure, or publish
a run without separate user authorization.

## Mem2 Run Health

This repository contains a project-local skill at `mem2-run-health/SKILL.md`.

When the user asks to check the latest/current Mem2 evaluation run, run status,
current evaluation progress, or recent LLM proxy request/retry statistics:

1. Read `mem2-run-health/SKILL.md`.
2. Run `python3 mem2-run-health/scripts/check_mem2_run.py` from the repository root.
3. Use the skill's combined report as the source for the response.

For non-default/isolated runs, pass the remote config explicitly with
`--config <remote config.env>`. The helper resolves `BASE/nightly/state.json` from it.

The check is read-only. Do not start, stop, resume, restart, reconfigure, or publish
a run unless the user separately asks for that action.

Do not treat this project-local skill as a global skill or expose it to unrelated
repositories.

## 完成标准

- 行为符合需求且有最小回归测试。
- 模块归属和依赖方向符合工程结构文档。
- canonical 文档、`AGENTS.md`、代码和测试描述一致。
- 旧路径已在对应 Phase 删除，没有新增兼容层。
- 未修改用户运行状态或包含敏感数据。
- 最终回复说明实际改动、验证命令和未执行项。
