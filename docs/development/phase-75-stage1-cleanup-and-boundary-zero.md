# Phase 75: 工程整改 Stage 1 —— 清理退役代码、归档历史资产与跨层违规边清零

状态：implemented

## 1. 权威上下文

- 全景工程整改设计：`docs/architecture/engineering-overhaul-design.md` 第 2.1、2.2、3、4 节。
- 编码与工程规范：`docs/architecture/coding-standards.md` 第 1、2、8、9 节。
- 前置 Phase：`docs/development/phase-74-engineering-overhaul-stage0.md`（Stage 0 规范、门禁与 CI 已合入 `master`）。

## 2. 目标与不变量

- 目标：
  1. 在核实远端 `113.47.11.30` 零线上引用后，彻底退役并删除第一代根级夜跑套件（`mem2-lme` + 11 个 `*.sh`、`VERSION`）、`template/runtime_tools/`、`template/bootstrap_bootstrap/` 及一次性专题脚本（`infer_off*.py`、`compare_warm.py`、`finish_campaign.py`）；
  2. 清理违反留存红线的入库报告 `local-mini8/reports/`（加入 `.gitignore`），迁出散落单测 `local-mini8/test_response_transport.py`、根级报告 `jiuwenmemory-locomo-1013-evaluation.md` 与 `tests/` 顶层平铺测试，并将 `docs/development/` 历史 `phase-0`～`phase-73` 归档至 `docs/development/archive/`；
  3. 通过依赖注入彻底消除 `tests/architecture/import_boundary_baseline.json` 中全部 3 条存量跨层违规边（基线归零：`[]`），同步收缩 `size_baseline.json` 与 `sys_path_baseline.json`。
- 必须保持的不变量：
  - 现行日评引擎（`local-mini8/daily.sh`、`daily_runner.py`、`run.py`、`launch.py`、`deepseek_worker.py`）、Web 工作台（`console.py`、`console-ui/`）、Canonical 控制面（`template/evaluation/`）与 Gateway（`template/gateway/`，含线上 `mem2-public-llm-relay.service` 依赖的 `public_relay.py`）行为零回归；
  - 绝不留任何重导出 shim 或兼容假壳；
  - 保留仍被 `canonical_job_worker.py` / `run_e2e_eval.py` 活跃引用的 `template/evaluation/core/`（留待 Stage 3–4 归位）。
- 非目标：本 Phase 不改动 `template/locomo/`、`infra/` 或远端部署目录，不拆解存量巨型单体文件（归 Stage 3），不迁移顶层包目录名（归 Stage 2/4）。

## 3. 当前事实（本地 + 远端核实）

- **远端 `113.47.11.30` 只读核实**：当前活跃服务仅为 `mem2-eval-console.service`、`mem2-public-llm-relay.service`、`agent-memory-model-server.service` 与 `nginx.service`；定时日评运行于 `/home/agent-memory/daily-bench/mem_test_kit/local-mini8/`。第一代套件（`mem2-lme`、根 `*.sh`、`runtime_tools/`、`bootstrap_bootstrap/`）线上引用为 **0**。
- **本地静态引用核实**：
  - `template/evaluation/core/` 仍被 `canonical_job_worker.py`、`run_ir_eval.py`、`run_e2e_eval.py` 及集成测试活跃使用，因此不纳入本 Phase 删除范围；
  - `local-mini8/setup.sh:49` 列出 `finish_campaign.py`，删除时同步移除该文件名；
  - 3 条存量跨层违规边调用面清晰：
    1. `template/evaluation/control/console_ops.py` → `daily_prune`（仅 `local-mini8/console.py` 调用）；
    2. `template/evaluation/control/daily_console.py` → `backend_container`（仅 `local-mini8/console.py` 与 1 项集成测试调用）；
    3. `template/evaluation/metrics/run_summary.py` → `evaluation.storage.run_store`（仅 `template/evaluation/control/finalize.py` 与 1 项 e2e 测试调用）。

## 4. 设计与契约

### 4.1 跨层依赖解耦契约（依赖注入，零 shim）

1. `console_ops.run_maintenance_prune(..., prune_fn)`：移除函数内 `sys.path.insert` 与 `import daily_prune`，改由工作台调用方（`local-mini8/console.py`）显式传入 `prune_fn=daily_prune.prune_reports_root`；未传时抛出 `RuntimeError`。
2. `daily_console.execute(folder, kit, bench, sut, *, backend_factory=None)`：删除 `_load_ephemeral_backend` 及其 `sys.path.insert` / `from backend_container import ephemeral_backend`，改由 `local-mini8/console.py` 传入 `backend_factory=ephemeral_backend`；当 `use_ephemeral` 为真且未注入时抛出 `RuntimeError`。
3. `metrics/run_summary.summarize_run(experiment_root, data_path, sample_ids, run_id, *, tasks)`：移除 `from ..storage.run_store import RunStore`，由控制层调用方（`finalize.py`）先从 `store.list_tasks(run_id)` 读取任务序列后传入，保证 `metrics` 层对 `storage` 零依赖。

### 4.2 迁移与删除清单

- 删除：根目录 `mem2-lme` + 11 个 `*.sh` + `VERSION`；`template/runtime_tools/`；`template/bootstrap_bootstrap/`；`local-mini8/{infer_off.py,infer_off_report.py,infer_off_retry.py,compare_warm.py,finish_campaign.py}`；`local-mini8/reports/`（加入 `.gitignore`）；6 个仅测试退役套件的旧测试文件。
- 迁移：`local-mini8/test_response_transport.py` → `tests/unit/local_mini8/test_response_transport.py`；`jiuwenmemory-locomo-1013-evaluation.md` → `docs/research/`；3 个 `tests/` 顶层有效测试归位至 `tests/unit/` 镜像目录；`docs/development/` 历史 `phase-0`～`phase-73` 与旧专题文档归档至 `docs/development/archive/`。

## 5. 最小充分测试与验收

- `bash scripts/check.sh --fast` 全绿（含 `node --test` 9/9、`scripts/ruff_diff.py` 0 告警、架构护栏 13/13 全过，且 `import_boundary_baseline.json` 为空数组 `[]`）；
- `pytest tests/architecture tests/unit/evaluation/contracts tests/unit/gateway --ignore=tests/unit/gateway/test_locomo_simulation.py` 全绿；
- 受改动模块定向回归：`tests/unit/local_mini8/test_response_transport.py`、`tests/unit/evaluation/control/test_sut_schema_and_ops.py`、`tests/unit/evaluation/control/test_attempt_health.py`、`tests/unit/evaluation/test_latest_package_layout.py`、`tests/unit/skills/test_mem2_run_health.py`、`tests/integration/local_mini8/test_daily_console.py`、`tests/integration/evaluation/control/test_scheduler_finalize.py`；
- openLiBing CodeCheck 增量预检 0 问题。

## 6. 回滚

纯单 PR 清理与 3 处局部依赖注入重构，不涉及持久化格式、fingerprint 或远端部署变动；如需回滚直接 `git revert` 本 PR 即可完整恢复。

## 7. 实施结果

- **跨层依赖违规清零**：`tests/architecture/import_boundary_baseline.json` 由 `3` 条降至 **`0` 条（`[]`）**。
- **基线持续收缩**：
  - `tests/architecture/size_baseline.json`：`76` → **`71`** 项；
  - `tests/architecture/sys_path_baseline.json`：`77` 文件（`94` 处）→ **`69` 文件（`86` 处）**。
- **资产清理与归位**：退役并删除第一代根套件（`mem2-lme` + 11 个 `*.sh` + `VERSION`）、`template/runtime_tools/`、`template/bootstrap_bootstrap/`、6 个退役测试、5 个一次性专题脚本与 `local-mini8/reports/`（加入 `.gitignore`）；迁移 `test_response_transport.py`、3 个顶层有效测试与 `jiuwenmemory-locomo-1013-evaluation.md`；将历史 Phase 0–73 与旧专题文档归档至 `docs/development/archive/`。
- **验证证据**：
  - `bash scripts/check.sh --fast`：全部通过（`bash -n`、`node --check` `.js`/`.cjs`、`node --test` 9/9、`scripts/ruff_diff.py` 0 告警、架构护栏 13/13 全过）；
  - 离线 CI `pytest`（`tests/architecture` + `tests/unit/evaluation/contracts` + `tests/unit/gateway`）：**78/78 通过**；
  - 受改动/迁移模块定向回归（7 个测试文件）：**66/66 通过**。
