# `mem_eval_workbench.reporting`

离线、零 CDN、可复现的评测报告渲染与聚合引擎（日评单对象报告、多对象横向汇总、同题配对 Diff 与回归门禁、跨天趋势看板与竞品对比报告）。

## 模块地图

- `assets.py` + `assets/*.{css,js}`：唯一静态资源加载入口（路径穿越保护 + LRU 缓存）；禁止在 `.py` 文件中内联百行以上 CSS/JS 字符串。
- `theme.py`：统一亮/暗主题拼装、Topbar/ScoreBar/DeltaBar/StackedBar 组件、`sanitize_json_value` 与 XSS 安全的 `safe_json_for_script`。
- `formatters.py`：纯格式化、敏感信息脱敏（PII/Secret）与 Markdown/HTML 转义工具。
- `migrations.py`：集中式只读历史报告 schema 规范化（`schema_version` 补齐、旧字段归一、官方主线/冒烟判定），禁止在渲染器中散落历史兼容兜底。
- `config_view.py`：基于 `mem_eval.storage.profile_yaml` 的完整配置快照与 SHA-256 完整性校验页。
- `daily_report.py`：单对象报告门面（依赖 `report_models.py` / `report_diagnostics.py` / `report_io.py` / `report_collectors.py` / `report_canonical_collector.py` / `competitor_collector.py` / `aggregator*.py` / `markdown*.py` / `html*.py`）。
- `summary.py`：多对象/多任务横向汇总门面（依赖 `summary_builder.py` / `summary_comparison.py` / `summary_md.py` / `summary_html.py`）。
- `diff.py`：同题配对 Diff 与回归门禁门面（依赖 `diff_builder.py` / `diff_render.py`）。
- `trend.py`：日评与周评趋势聚合与看板门面（依赖 `trend_builder.py` / `trend_html.py`）。工作台按计划筛选报告摘要，聚合器按样本集、对象和配置取每天或 ISO 周最新完整结果。
- `competitor_report.py`：参数化的多系统竞品横向对比收集与渲染器。

## 工程不变量

- 仅依赖 `mem_eval.common.*`、`mem_eval.metrics.*`、`mem_eval.storage.profile_yaml` 与本包内部模块，禁止任何 `sys.path` 注入。
- Diff、趋势和竞品报告的输出目录通过 `mem_eval.common.atomic_io.ensure_readable_dir` 确保可遍历（`0755`）。
- 所有写盘统一经 `mem_eval.common.atomic_io.atomic_write_text(..., mode=0o644)` 原子落盘且禁用 `NaN`/`Infinity`（`allow_nan=False`）。
- 所有外部输入、题干、模型作答、配置值与内嵌 JSON 均须经过 HTML 转义或 `safe_json_for_script`（防止 `</script>` 与 XSS 注入）。
- 规模红线：每个生产 `.py <= 550` 行，每个 `.css <= 380` 行，每个 `.js <= 420` 行。
- 单目标、汇总和 Diff 报告首屏最多渲染 25 道题。其余行用 `theme.encode_table_rows` 编码，由内嵌的 `assets/table_rows.js` 按页还原。筛选、定位、排序和导出须覆盖全部匹配行，离线打开无需请求额外文件。
- 日评和周评共用结果卡片与趋势图。工作台嵌入模式只渲染卡片和图表，独立报告保留完整的趋势明细与归档表。
