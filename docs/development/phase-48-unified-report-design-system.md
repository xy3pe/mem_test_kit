# Phase 48: 统一评测报告视觉体系（`report_theme.py` + 四类 HTML 页面全面升级）

状态：implemented

## 1. 权威上下文

- 前置 Phase：[Phase 46](phase-46-runtime-cache-and-report-hardening.md)（HTML 排版与连续分语义色徽章）、[Phase 47](phase-47-diff-trend-and-update-resilience.md)（`daily-diff.html`、`daily-trend.html` 与拉新容错）。
- 原则：保持**零外部 CDN**、**离线自包含 HTML**、**不改变任何 JSON/MD schema**、一个样式真源复用于全部 4 类 HTML 页面，不增加冗余配置开关。

## 2. 目标与不变量

- **目标**：
  1. 新增共享主题与微可视化组件模块 `local-mini8/report_theme.py`，对标 Braintrust / Promptfoo / Linear 风格：
     - 中性通透画布（Slate 灰白底 + 纯白圆角卡片 + 轻阴影）+ 克制语义色（绿/红/琥珀/蓝/灰）；
     - 完整浅色 / 深色模式一键切换（`localStorage` 记忆 + 无闪烁 `<head>` 初始化脚本）；
     - 顶部吸顶磨砂导航栏（统一面包屑串联 `报告总目录 / 跨天趋势 / 当日汇总 / 当前页面` + 状态胶囊 + 主题切换）；
     - 零 CDN 微可视化辅助组件：单元格内嵌得分进度条（`render_score_bar_html`）、双向 Delta 柱状条（`render_delta_bar_html`）、100% 堆叠占比条（`render_stacked_bar_html`）。
  2. 一次性统一升级全部 4 类 HTML 报告：
     - `local-mini8/daily_diff.py`（Hero 净涨跌 + 胜/平/负堆叠条 + 数据集/题型内嵌进度条与双向 Delta 条 + Split Diff 左右分栏语义边条）；
     - `local-mini8/daily_trend_html.py`（SVG 面积渐变填充 + 跟随鼠标的悬浮浮层卡片 + Commit SHA 标签 + 深浅色自适应）；
     - `local-mini8/daily_summary.py`（统一 Topbar 面包屑 + 共享主题变量 + 深浅色适配 + 保留全部既有测试契约）；
     - `local-mini8/daily_report.py`（统一 Topbar 面包屑 + 错因分布堆叠占比条 + 共享主题变量 + 深浅色适配）。
  3. 同步更新 `local-mini8/setup.sh` 复制 `report_theme.py`，确保 `test_setup_sh_copies_all_local_imported_modules` 通过。
- **必须保持的不变量**：
  - 零外部 CDN（禁止 `<script src=` / 外部 `<link rel="stylesheet"`）；
  - 零字面量 NUL 或非法 ASCII 控制字符；所有内联 `<script>` 通过 `node --check` 语法检查；
  - 所有既有 JSON / Markdown 输出格式、字段与回归测试 100% 保持通过。

## 3. 文件变更清单

| 文件 | 变更 |
| --- | --- |
| `local-mini8/report_theme.py` | 新增：统一深浅色 CSS 设计系统、Topbar 导航、微可视化组件（进度条 / 双向 Delta 条 / 堆叠条）与主题切换脚本 |
| `local-mini8/daily_diff.py` | 接入 `report_theme.py`、新增 Hero 胜/平/负堆叠条、内嵌进度条与双向 Delta 条、Split Diff 语义边条 |
| `local-mini8/daily_trend_html.py` | 接入 `report_theme.py`、升级 SVG 面积渐变、悬浮提示浮层卡片与 Commit SHA 标签 |
| `local-mini8/daily_summary.py` | 接入 `report_theme.py` 与统一 Topbar，移除重复内联 CSS |
| `local-mini8/daily_report.py` | 接入 `report_theme.py`、统一 Topbar 与错因堆叠占比条，移除重复内联 CSS |
| `local-mini8/setup.sh` | 复制列表新增 `report_theme.py` |
| `tests/unit/local_mini8/test_daily_diff_and_trend_html.py` | 补充共享主题、深浅色切换、微可视化组件、打印/冻结列 CSS 契约、旧 summary 兼容与 4 页无非法控制字符测试 |
| `docs/development/README.md` | 索引 Phase 48 |

## 4. 实现与验证记录

- 单元测试：`uv run --offline ... python -m unittest discover -s tests/unit/local_mini8 -v` → **41/41 OK**（含 `report_theme.py` 边界与防注入单测、4 类 HTML 共享主题/零 CDN/零非法控制字符端到端契约测试、`test_setup_sh_copies_all_local_imported_modules`、`test_daily_report` 与 `test_daily_summary` 全部回归）。
- 集成测试：`uv run --offline ... python -m unittest discover -s tests/integration/local_mini8 -v` → **34/34 OK**。
- 内联 JS 语法校验：从 `daily_report`、`daily_summary`、`daily_diff`、`daily_trend_html` 渲染出的完整 HTML 提取全部 `<script>` 块经 `node --check` 校验 → **4 页 12 个脚本块 100% 通过**。
- Shell 语法校验：`bash -n` 检查 `local-mini8/*.sh` 及根仓库全部脚本 → **OK**。
