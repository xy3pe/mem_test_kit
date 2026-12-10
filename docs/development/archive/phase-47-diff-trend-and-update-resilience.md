# Phase 47: 研发闭环（同题配对 Diff、跨天趋势看板）与例行拉新容错加固

状态：implemented

## 1. 权威上下文

- 最终架构：[docs/architecture/longmemeval-final-architecture.md](../architecture/longmemeval-final-architecture.md)（报告不可伪造、历史目录只追加不覆盖、一个能力只保留一条生产实现）。
- 前置 Phase：
  - [Phase 45](phase-45-exact-chat-cache-only.md)（统一 `exact-chat-v1` 共享缓存）
  - [Phase 46](phase-46-runtime-cache-and-report-hardening.md)（缓存并发加固、临时容器命名 volume 回收、8h Timebox 优雅出报告与 HTML 排版升级）

## 2. 目标与不变量

- **目标**：
  1. **任意两次 Run 同题配对 Diff 引擎（`local-mini8/daily_diff.py` + `daily.sh diff`）**：
     - 兼容任意两个运行目录（跨天纵向回归，或同晚默认配置 vs 新特性配置 A/B 对比，均兼容 `agent_memory` 与 `competitor`），读取各自 `daily_eval_report.json`（缺失 fail-closed）。
     - **严格同题配对交集（Paired Intersection）**：仅对两次运行均 `status == "succeeded"` 的共同题目计算配对均分/对错率净变化、分数据集与分题型涨跌、修复/退化统计及根因迁移矩阵，单边未完成题（如 8h 兜底截断）单独隔离展示；同时兼容 `top_k` 与 `cutoff` 字段。
     - 输出 `0644` 原子写入的 `daily-diff.{json,md,html}`（零 CDN 交互式 HTML，支持按变化类型、数据集与关键词筛选并展开对比两次回答与标准答案；Markdown 表格单元格转义 `|` 与换行）。
     - **回归门禁与 Webhook 告警**：支持有限非负阈值 `--max-score-drop-pct`（默认 `2.0`）、`--max-regressed-count`、`--max-root-cause-spike`；当存在题目或指定 cutoff 但 `paired_count == 0` 时触发 `no_paired_questions` 门禁防止静默放行；传 `--fail-on-regression` 触发时返回退出码 `4`，支持向 `DAILY_NOTIFY_WEBHOOK_URL` 推送结构化回归告警。
  2. **跨天趋势 HTML 看板（`local-mini8/daily_trend_html.py`）**：
     - 扩展 `build_daily_trend()` 每条行携带 `completion_reason`、`evidence_recall_at_k_percent`、`failure_diagnosis_counts`；`write_daily_trend()` 同步原子生成 `0644` 的 `daily-trend.{json,md,html}`。
     - 零 CDN 静态交互看板：按 `selection_key` 筛选、可选包含未完成/8h 兜底记录、内联 SVG 准确率折线图与 SUT commit 变更锚点、金标召回率、主要错因分布、LLM/Embedding 缓存命中率及报告跳转链接。
     - 安全加固：内联 JSON 先清洗非有限数（`NaN`/`Inf`）并设置 `allow_nan=False`，转义 `<`/`>`/`&`/`\u2028`/`\u2029`；前端严格白名单校验相对链接拒绝 `javascript:` / `//` / 绝对 scheme，`window.open` 附加 `noopener,noreferrer`。
     - `run_daily_suite()` 跑完自动与同组最近前一次运行做配对回归检查，写入 `regression-diff.{json,md,html}` 并将 `regression_alerts` 与 `trend_html` 附入结果摘要与 Webhook 通知（单行历史损坏隔离不阻断收尾）。
  3. **例行拉新网络容错加固（`local-mini8/daily_update.py` + `local-mini8/daily.sh`）**：
     - 根治 GitHub 偶发 443 连接超时导致整晚例行评测白跑的问题：`git fetch` 增加 `-c http.connectTimeout=20` 缩短单次挂起时间；新增 `--allow-stale-non-sut`（`daily.sh run` 自动更新默认启用，手工 `daily.sh update` 保持严格 fail-closed）。
     - 仅当已克隆且工作区干净的 `kit` 或 `competitor` 仓库发生远端 `git fetch` 网络超时时降级为 `status="stale_fetch_failed"` + `warnings`（可选触发 `daily_update_degraded` Webhook）并继续使用当前干净版本执行评测；**`sut` 更新失败、任何仓库存在未提交改动、缺失本地克隆、或 venv 重装失败仍严格 fail-closed**。
     - `_reinstall_sut_in_venv()` 在线 `uv pip install` 遇网络错误时，自动降级尝试一次 `uv pip install --offline --no-deps --reinstall-package JiuwenMemory <sut_dir>` 防止 PyPI 偶发抖动阻断已就绪 venv。
- **非目标**：
  - 不在 `local-mini8/` 复制主干 Phase 34 的 QA Replay 或 Phase 41 的外部 HTTP 竞品框架；
  - 不在 `daily_suite.yml` 中添加未经端到端实测的空壳特性 Arm 或提前猜测未设计好的 Web catalog schema。

## 3. 文件变更清单

| 文件 | 变更 |
| --- | --- |
| `local-mini8/daily_diff.py` | 新增：配对交集 Diff、根因迁移矩阵、回归门禁、Webhook 载荷与 JSON/MD/HTML 渲染 |
| `local-mini8/daily_trend_html.py` | 新增：零 CDN 跨天趋势交互式 HTML/SVG 看板渲染器 |
| `local-mini8/daily_runner.py` | 扩展 `build_daily_trend` / `write_daily_trend`、跑后配对回归告警、安全环境变量解析、`diff` 与 `update --allow-stale-non-sut` 子命令 |
| `local-mini8/daily_update.py` | 增加 `http.connectTimeout=20`、`_RemoteFetchError` 分类、`allow_stale_non_sut` 非 SUT 降级告警与 `uv --offline --no-deps` 重装兜底 |
| `local-mini8/daily.sh` | 自动拉新固定启用 `--allow-stale-non-sut` |
| `local-mini8/setup.sh` | 同步复制 `daily_diff.py` 与 `daily_trend_html.py` |
| `local-mini8/local.env.example` | 新增 `DAILY_REGRESSION_DROP_THRESHOLD_PCT` |
| `local-mini8/README.md` | 更新新模块、`daily.sh diff`、`daily-trend.html` 与拉新容错说明 |
| `tests/unit/local_mini8/test_daily_diff_and_trend_html.py` | 新增单元测试覆盖配对交集、门禁边界、XSS/JSON 转义与看板渲染 |
| `tests/integration/local_mini8/test_daily_diff_cli_and_update_resilience.py` | 新增集成测试覆盖 `diff` CLI 退码 4、趋势 HTML 生成及 `daily_update` 非 SUT 降级 / SUT 与脏工作区 fail-closed |

## 4. 实现与验证记录

- `tests/unit/local_mini8`：**39/39 通过**（含 `test_daily_diff_and_trend_html.py` 与 `test_setup_sh_copies_all_local_imported_modules`）；
- `tests/integration/local_mini8`：**34/34 通过**（含 `test_daily_diff_cli_and_update_resilience.py`）；
- 全仓与 `local-mini8/*.sh` `bash -n` 语法检查：**全部通过**。
