# Phase 74: 工程整改 Stage 0 —— 规范落盘与自动化质量门禁

状态：implemented

## 1. 权威上下文

- 全景工程整改设计：`docs/architecture/engineering-overhaul-design.md` 第 1–4 节。
- 编码与工程规范：`docs/architecture/coding-standards.md` 全文。
- 工程结构：`docs/architecture/engineering-structure.md` 第 4、6、8 节。
- 前置 Phase 及已完成能力：Phase 73（历史存储快照复用与直连网络）及 PR #62–#65 已合入主干 `master`。

## 2. 目标与不变量

- 目标：在不改动任何线上运行业务逻辑与部署路径的前提下，落地全仓工程整改蓝图、编码规范、`pyproject.toml`、`.codecheck.cfg`、`.editorconfig`、`tests/conftest.py`、自动化架构护栏测试（依赖方向 + 单文件规模棘轮 + 禁新增 `sys.path.insert` + 密钥与语法卫生）、本地一键检查脚本 `scripts/check.sh`、`.githooks/pre-commit`（含文档双向同步提醒）与 GitHub Actions CI workflow（含离线核心单测）。
- 必须保持的不变量：
  - 现有全部 `unittest` / `pytest` 用例 100% 保持通过，不破坏任何线上 CLI、HTTP 路由或日评脚本入口；
  - 新增/后续修改的文件立即受 600 行（生产 `.py`）/ 800 行（测试 `.py`）/ 450 行（`.js`）/ 400 行（`.css`）/ 200 行（`.sh`）上限与单向依赖边界约束；存量超标文件按基线棘轮锁死，只许缩小不许增长；
  - 根 `AGENTS.md` 控制在 `<= 180` 行。
- 非目标：本 Phase 不删除旧代码（归 Stage 1 / Phase 75），不拆解巨型文件（归 Stage 3 / Phase 77），不移动顶层目录（归 Stage 4 / Phase 78）。

## 3. 当前事实

- Stage 0 前仓库根目录无 `pyproject.toml`、无 `.codecheck.cfg`、无 `.editorconfig`、无 `.github/workflows/ci.yml`、无 `tests/architecture/` 与 `tests/conftest.py`。
- 全仓静态基线实测（基于 `origin/master` `1e8124c`，含 PR #64/#65）：超标文件 76 个（登记于 `size_baseline.json`）、`sys.path`/`spec_from_file_location` 绕道 77 个文件共 94 处（登记于 `sys_path_baseline.json`）、跨层违规导入存量 3 条（登记于 `import_boundary_baseline.json`，含相对导入扫描新发现的 `metrics/run_summary.py -> evaluation.storage.run_store`）。
- 与上游 `jiuwen_memory` 的边界：本 Phase 不改动任何 SUT 调用逻辑。

## 4. 设计与契约

### 4.1 接口和数据

- `pyproject.toml`：定义 Python `>= 3.11`、PEP 621 兼容版本区间（精确锁定归 `uv.lock`，不硬编码区域默认镜像源避免海外 CI 抖动）、过渡期 `[tool.setuptools.packages.find]` 与 `package-data`、可选依赖分组（`dev` / `deploy` / `competitors`）、`ruff`（行宽 100、target `py311`、`E/F/W/I/B/UP/SIM/PIE/C90/G/S101/PLR0913/TD/FIX`、`mccabe=12`、`max-args=5`、`ruff format`）、`mypy` 与 `pytest` markers。
- `scripts/ruff_diff.py`：统一增量 Ruff 门禁脚本（新增 `.py` 全文件 `ruff check` + 可选 `ruff format --check`；修改存量 `.py` 按 `git diff -U0` 变更行精确过滤），供 `scripts/check.sh`、`.githooks/pre-commit` 与 CI 共用。
- `tests/architecture/size_baseline.json`：记录当前超标生产 `.py`（>600）、测试 `.py`（>800）、`.js`（>450）、`.css`（>400）、`.sh`（>200）行数基线，强制只降不升且清理过期条目。
- `tests/architecture/import_boundary_baseline.json`：锁死 3 条历史跨层违规依赖（`console_ops.py -> daily_prune`、`daily_console.py -> backend_container`、`metrics/run_summary.py -> evaluation.storage.run_store`），并在 AST 扫描中还原相对导入（`from ..x import y`），禁止任何绝对或相对跨层违规导入。
- `tests/architecture/sys_path_baseline.json`：记录存量 77 个文件的 `sys.path`/`spec_from_file_location` 出现次数，禁止新增或递增。

### 4.2 身份与 fingerprint

无（不涉及方法论、构建或部署 fingerprint 变更）。

### 4.3 配置和热更新

新增静态研发配置文件 `pyproject.toml`、`.codecheck.cfg`、`.editorconfig`、`.github/workflows/ci.yml`、`.githooks/pre-commit`；不涉及运行时配置或热更新。

### 4.4 错误、重试和超时

不适用（纯静态门禁与文档）。

### 4.5 状态、事务和恢复

不适用（无运行态存储变更）。

### 4.6 迁移和删除

本 Phase 仅新增规范与门禁，不删除旧业务路径。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `docs/architecture/engineering-overhaul-design.md` | 全景工程整改设计方案、全仓盲区处置清单与六阶段路线 |
| 新增 | `docs/architecture/coding-standards.md` | 永久编码与工程规范（含 CodeCheck/Ruff 规则映射） |
| 新增 | `docs/development/phase-74-engineering-overhaul-stage0.md` | 本 Phase 实施指南与验收记录 |
| 修改 | `AGENTS.md`、`docs/architecture/README.md`、`docs/AGENTS.md` | 更新总入口并注册新增 canonical 规范文档 |
| 新增 | `pyproject.toml`、`.codecheck.cfg`、`.editorconfig` | 统一打包、依赖、ruff/mypy/pytest、CodeCheck 与格式配置 |
| 新增 | `local-mini8/AGENTS.md` | 补齐现行日评与工作台目录约束（过渡期直到 Stage 4 归位） |
| 新增 | `tests/conftest.py` | 会话级 `ast.parse` 线程安全锁（CPython gh-106905） |
| 新增 | `tests/architecture/_repo_scan.py` | 架构测试公共仓库扫描辅助模块 |
| 新增 | `tests/architecture/test_import_boundaries.py` + `import_boundary_baseline.json` | AST 依赖方向与禁止反向导入校验（含反例自测） |
| 新增 | `tests/architecture/test_file_size_ratchet.py` + `size_baseline.json` | 单文件行数上限与存量文件棘轮门禁（含反例自测） |
| 新增 | `tests/architecture/test_hygiene_and_secrets.py` + `sys_path_baseline.json` | 禁新增 `sys.path.insert` / 禁硬编码密钥 / TOML & Shell & JS 语法校验 |
| 新增 | `scripts/check.sh`、`scripts/ruff_diff.py` | 本地一键质量检查脚本（含 `.js`/`.cjs` 语法与 Node 单测）及新增全量/存量按行过滤的增量 Ruff 门禁 |
| 新增 | `.githooks/pre-commit` | 可选本地提交前快检（复用 `ruff_diff.py`）与 `agent-memory` 对齐的文档同步提醒 |
| 新增 | `.github/workflows/ci.yml` | GitHub Actions PR 质量门禁（shellcheck + node `.js`/`.cjs` + Node 单测 + `ruff_diff.py` + 架构护栏 + 离线单测） |

## 6. 实施步骤

1. 落盘 `engineering-overhaul-design.md`、`coding-standards.md`、本 Phase 指南并更新 `AGENTS.md` 与文档索引。
2. 创建 `pyproject.toml`、`.codecheck.cfg`、`.editorconfig`、`local-mini8/AGENTS.md` 与 `tests/conftest.py`。
3. 扫描当前仓库生成 `size_baseline.json`、`import_boundary_baseline.json` 与 `sys_path_baseline.json`，实现 `tests/architecture/` 三个护栏测试（内置反例校验）并验证通过。
4. 完善 `scripts/check.sh`、`.githooks/pre-commit`（授予可执行权限）与 `.github/workflows/ci.yml`。
5. 运行 `bash scripts/check.sh --fast` 与离线 `pytest`（`tests/architecture` + `tests/unit/evaluation/contracts` + `tests/unit/gateway`），确认零回归。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| 依赖方向不被破坏 | architecture | `tests/architecture/test_import_boundaries.py` | AST 遍历目标包 import + 反例测试直接证明边界不变量 |
| 新增文件不超上限、存量文件不回涨 | architecture | `tests/architecture/test_file_size_ratchet.py` | 精确行数校验 + 反例测试拦截巨型文件膨胀 |
| 不新增 `sys.path`、无硬编码密钥、TOML/Shell/JS 合法 | architecture | `tests/architecture/test_hygiene_and_secrets.py` | 全仓静态扫描 + 语法校验直接覆盖 |
| 离线核心单测可在 CI 无外网运行 | unit | `pytest tests/unit/evaluation/contracts tests/unit/gateway --ignore=tests/unit/gateway/test_locomo_simulation.py` | 证明核心契约与网关不依赖外部 SUT 包 |

## 8. 验收与回滚

- 行为验收：`bash scripts/check.sh --fast` 退出码 `0`；反例测试证明超标文件、违规导入、新增 `sys.path` 与泄露密钥模式均被准确拦截。
- 数据/状态验收：不适用（不涉及运行态数据）。
- 回滚：纯静态规范、护栏测试与 CI 文件，直接 `git revert` 即可完整回滚，零线上副作用。

## 9. 风险与未决事项

- 风险：部分存量文件当前包含 `ruff` 历史告警，因此 CI 首期仅对 PR 变更 `.py` 文件执行 `ruff check` 强拦截，在 Stage 1–3 清零历史告警后再开启全仓硬拦截。
- 未决事项：无。

## 10. 实施结果

- **交付完成**：全部规范文档、配置文件、3 份基线文件（`size_baseline.json` 76 项、`import_boundary_baseline.json` 3 项、`sys_path_baseline.json` 77 项）、3 个架构护栏测试、`scripts/ruff_diff.py` 及自动化脚本/CI 已就位。
- **验证证据**：
  - `bash scripts/check.sh --fast`（含 `bash -n`、`node --check` 覆盖 `.js`/`.cjs`、`node --test` 9/9 通过、`scripts/ruff_diff.py` 零告警、13/13 架构护栏测试全部通过）。
  - `ruff format --check` 覆盖全部 6 个新增 Python 文件通过。
  - openLiBing 本地 CodeCheck 预检对全部 6 个新增 Python 文件：0 问题通过。
  - 离线核心测试（`tests/architecture` + `tests/unit/evaluation/contracts` + `tests/unit/gateway`）：全部通过。
- **未执行项**：未在无外网环境下执行含 `JiuwenMemory` 的 `--full` 全量单测（已确认 `fix/https-default-model-endpoint` 相关 58 项单测与集成测试通过）。
