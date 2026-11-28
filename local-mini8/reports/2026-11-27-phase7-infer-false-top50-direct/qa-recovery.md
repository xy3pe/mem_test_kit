# BEAM 两题补试结果

两道题在首次调度时遇到读取超时。补试复用已封存的历史，每题直接检索 50 条，单次模型调用最多等待 360 秒。

| 题目 | 题目 ID | 实际证据数 | BEAM 评分（满分 1） |
|---|---|---:|---:|
| 是否已集成 Flask-Login | beam:100k:1:contradiction_resolution:1 | 50 | 0.0 |
| 预算应用的安全与数据库改进 | beam:100k:1:summarization:1 | 50 | 0.5 |

逐题回答和判分理由见[完整报告](top50-report.html)。补试时间和退出状态见[阶段摘要](run-stages.json)。
