# 本地八题评测报告

2026 年 11 月 26–27 日的四数据集抽样评测。每套两题，共五份历史。

[最近一次 Top 50 的逐题结果](2026-11-27-phase7-infer-false-top50-direct/top50-report.html) · [三套记忆系统对比](2026-11-27-mini8-competitors/competition-report.html) · [两轮缓存对比](2026-11-27-v41-mini8-warm/warm-cache-comparison.html)

| 运行 | 报告与明细 |
|---|---|
| 2026-11-26 · BEAM 首次恢复尝试 | [运行状态](2026-11-26-deepseek-beam-recovery/run-status.md) |
| 2026-11-26 · 首次八题运行 | [运行状态](2026-11-26-deepseek-mini8/run-status.md) |
| 2026-11-26 · 输出上限 65,536 的运行 | [运行状态](2026-11-26-deepseek-mini8-64k/run-status.md) |
| 2026-11-26 · V4.1 首轮与恢复汇总 | [汇总指标](2026-11-26-v41-mini8/campaign-metrics.json) · [含恢复的汇总报告](2026-11-26-v41-mini8/campaign-report.html) · [日报指标](2026-11-26-v41-mini8/daily-metrics.json) · [日报](2026-11-26-v41-mini8/daily-report.html) · [原生指标 JSON](2026-11-26-v41-mini8/report.json) · [原生报告 Markdown](2026-11-26-v41-mini8/report.md) · [运行状态](2026-11-26-v41-mini8/run-status.md) |
| 2026-11-26 · V4.1 首轮恢复 | [日报指标](2026-11-26-v41-mini8-recovery/daily-metrics.json) · [日报](2026-11-26-v41-mini8-recovery/daily-report.html) · [原生指标 JSON](2026-11-26-v41-mini8-recovery/report.json) · [原生报告 Markdown](2026-11-26-v41-mini8-recovery/report.md) · [运行状态](2026-11-26-v41-mini8-recovery/run-status.md) |
| 2026-11-27 · Agent Memory、Resurface、mnemotree 对照 | [竞品明细](2026-11-27-mini8-competitors/competition-metrics.json) · [竞品对比](2026-11-27-mini8-competitors/competition-report.html) |
| 2026-11-27 · 仅设 infer=false 的中断尝试 | [阶段摘要](2026-11-27-phase7-infer-false-top50/run-stages.json) · [首次尝试用量](2026-11-27-phase7-infer-false-top50-direct/top50-metrics.json) |
| 2026-11-27 · 关闭写入 LLM 的 Top 50 实验 | [原生指标 JSON](2026-11-27-phase7-infer-false-top50-direct/report.json) · [原生报告 Markdown](2026-11-27-phase7-infer-false-top50-direct/report.md) · [Top 50 明细](2026-11-27-phase7-infer-false-top50-direct/top50-metrics.json) · [Top 50 逐题报告](2026-11-27-phase7-infer-false-top50-direct/top50-report.html) |
| 2026-11-27 · 同题暖缓存对比与恢复汇总 | [汇总指标](2026-11-27-v41-mini8-warm/campaign-metrics.json) · [含恢复的汇总报告](2026-11-27-v41-mini8-warm/campaign-report.html) · [日报指标](2026-11-27-v41-mini8-warm/daily-metrics.json) · [日报](2026-11-27-v41-mini8-warm/daily-report.html) · [原生指标 JSON](2026-11-27-v41-mini8-warm/report.json) · [原生报告 Markdown](2026-11-27-v41-mini8-warm/report.md) · [运行状态](2026-11-27-v41-mini8-warm/run-status.md) · [两轮缓存对比](2026-11-27-v41-mini8-warm/warm-cache-comparison.html) · [缓存对比明细](2026-11-27-v41-mini8-warm/warm-cache-comparison.json) |
| 2026-11-27 · 暖缓存完整运行 | [日报指标](2026-11-27-v41-mini8-warm-transport/daily-metrics.json) · [日报](2026-11-27-v41-mini8-warm-transport/daily-report.html) · [原生指标 JSON](2026-11-27-v41-mini8-warm-transport/report.json) · [原生报告 Markdown](2026-11-27-v41-mini8-warm-transport/report.md) · [运行状态](2026-11-27-v41-mini8-warm-transport/run-status.md) |

## 分析与交接

[灌历史成本分析](2026-11-26-ingest-cost.html) · [实验交接](2026-11-26-mini8-handoff.html) · [部署与步骤图](../daily-system.html)

HTML 报告可以下载后在浏览器中打开。报告内的本地代码链接已调整为仓库路径，阶段记录链接指向随附的摘要。原始评测证据保存在 data1。
