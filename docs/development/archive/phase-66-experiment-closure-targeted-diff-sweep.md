# Phase 66: 实验闭环（定向题单 `query_ids` + 配对 Config Diff + 趋势变更锚点 + 1D 安全变体）

状态：`implemented`

## 目标

打通「发现退化 → 看清配置/模型/代码差异 → 一键定向复测 / 1D 变体对比」的完整研发实验闭环：

1. **定向题单（`query_ids`）**：`console_sampling.py` 与 `run.py` 支持以显式 `query_ids` 冻结最小覆盖 history 集合并标记 `selection_kind: "targeted"` / `is_smoke: true`（严格隔离于官方趋势与回归基线）；提供 `POST /api/eval-sets/preview` 预估命中题数与涉及对话历史段数，以及 `<root>/eval-sets/<id>.json` 短链接存储。
2. **报告 / 配对 Diff 一键定向复测**：在 `daily_report.py` 逐题工作台与 `daily_diff.py` 逐题配对明细中，提供控制台上下文下的「用当前筛选的 N 题发起定向复测 →」按钮（离线 `file://` 自动隐藏）。
3. **配对 Diff 顶部配置差异（Config Diff）**：`daily_diff.py` 自动对 `2_config_group` 做纯语义配置对比（含方法参数、Top K、模型及 Judge 模型差异警告），与 Commit Diff 并排展示于 JSON / MD / HTML。
4. **趋势图配置/模型/Judge 变更锚点**：`daily_runner.py` 导出 `config_fingerprint`、`sut_model`、`judge_model`；`daily_trend_html.py` 在原有 Commit 锚点外叠加绘制「配置变更」「模型变更」「Judge 变更」标记线。
5. **1D 安全变体扫描（Safe 1D Sweep）**：`preview_1d_sweep` 对每个候选值先通过完整 `validate_system_profile` 校验并物化为具体变体方案，`POST /api/launch/sweep-preview` 预览、`POST /api/launch` 以 `#/suite` 对比批次自动跑完并产出横向汇总。

## 非目标

- 不支持任意多维笛卡尔乘积扫参（防止组合爆炸与跨字段非法配置）。
- 不修改既有配额抽样（`one`/`mini`/`daily`/`extended`/`full`）的 `selection_digest`。

## 文件变更

- 修改 `template/evaluation/control/console_sampling.py`：支持 `targeted` 题单校验、抽样契约生成、本地题库 history 数量预览与 eval-set 存储。
- 修改 `local-mini8/run.py`：`freeze_selection` 支持 `targeted_query_ids` 精确过滤并裁剪最小 history 集。
- 修改 `local-mini8/daily_diff.py`：计算与渲染 `config_diff`（含 Judge 变更警告），在配对明细工具栏增加定向复测入口。
- 修改 `local-mini8/daily_report.py`：在逐题工作台工具栏增加控制台定向复测按钮（离线打开自动隐藏）。
- 修改 `local-mini8/daily_runner.py` 与 `local-mini8/daily_trend_html.py`：导出并绘制配置/模型/Judge 变更锚点。
- 修改 `template/evaluation/control/console_profiles.py`：新增 `preview_1d_sweep`。
- 修改 `local-mini8/console.py` 与 `local-mini8/console-ui/profile-workbench.js`：接入 `/api/eval-sets*`、`/api/launch/sweep-preview`、`/api/launch` 的 `sweep` 参数及 1D 变体预览控件。
- 新增测试：`tests/unit/local_mini8/test_experiment_closure.py` 与 `tests/integration/local_mini8/test_targeted_reeval_and_sweep.py`。

## 最小测试矩阵

- 发起页从 `GET /api/eval-sets/questions` 按需读取题目 ID、题干、来源和维度，使用与题单预估相同的 daily-v1 目录。浏览器验证搜索多选、混合分隔符文本、移除、去重及报告带入共用同一份提交列表。HTTP 测试覆盖含 `#` 的原始 ID 和共享 history 的预估。

- 单元测试：定向题单 `validate_sample` / `sampling_contract` / `preview_targeted_queries`、`daily_diff.py` `config_diff` 与 Judge 变更告警、`daily_trend_html.py` 配置/模型/Judge 变更锚点、`preview_1d_sweep` 合法展开与非法值 fail-closed 拦截。
- 集成测试：`/api/eval-sets` + `/api/eval-sets/preview` + `/api/launch/sweep-preview` + `/api/launch`（含 sweep 展开到套件），以及既有全套 `tests/unit/local_mini8` 与 `tests/integration/local_mini8` 零回归。
