# Phase 58: 单对象报告统一逐题工作台、分页排序与 Top-10 热点榜

状态：implemented

## 1. 背景与目标

- 面对 422 题以上大规模评测时，原单对象报告在第 3/4/5 节分别平铺一张全量逐题大表（累计 1,266+ 行表格、3.2 MB HTML），滚动冗长且排查某道慢题/错题需跨三章 `Ctrl+F` 拼接结果、耗时与 Token。
- **目标**：
  1. 保持 `daily_eval_report.json`（`schema_version: 1`）6 段结构与全部逐题数组 **100% 不变**，下游零破坏；
  2. 将 HTML/MD 第 3 节升级为**唯一逐题统一明细工作台**：支持「总览 / 详细耗时 / 详细 Token / 全部列」4 视图纯 CSS 切列通览全量题目的分阶段耗时与含缓存等效 Token，支持任意题（含通过慢题）行内展开看拆解条（`.q-perf-strip`），提供 `仅看慢检索 (>=P95)` 筛选、多维度前端排序（`#q-sort`）、默认每页 50 条分页（`#q-pager`）及当前筛选结果一键 CSV 导出（`#q-export-csv`）；
  3. 第 4 节（Token）与 第 5 节（耗时）去掉 422 行重复逐题大表，改为**汇总表 + Top-10 最耗 Token / 最慢检索热点榜**，点击查看全部或单题 ID 自动切换至对应「详细 Token / 详细耗时」视图并排序/精确定位。

## 2. 文件变更清单

| 文件 | 变更 |
| --- | --- |
| `local-mini8/report_theme.py` | 新增 `.q-perf-strip`、`.q-pager`、`.jump-btn`、`.hotspot-qid` 样式及打印隐藏规则 |
| `local-mini8/daily_report.py` | 第 3 节合并逐题结果/耗时/Token（含缓存等效）并支持排序/慢题筛选/分页与全行展开；第 4/5 节改为汇总 + Top-10 热点榜（HTML + Markdown） |
| `local-mini8/README.md` | 更新单对象报告工作台与 Top-10 热点榜说明 |
| `tests/unit/local_mini8/test_daily_report.py` | 补齐逐题含缓存等效 Token 严格对账断言 |
| `tests/unit/local_mini8/test_latency_observability.py` | 新增 60 题工作台回归测试（分页/排序/慢检索芯片/全行展开 `.q-perf-strip`/含缓存等效 Token 对齐/热点精确跳转/失败历史隔离） |
| `docs/development/README.md` | 索引 Phase 58 |

## 3. 验证记录

- 单元测试：`uv run --offline ... python -m unittest discover -s tests/unit/local_mini8 -v` → **48/48 OK**（含 60 题统一工作台、分页/排序/慢检索芯片、全行展开 `.q-perf-strip` 与第 4/5 节 Top-10 去重契约测试）。
- 集成测试：`uv run --offline ... python -m unittest discover -s tests/integration/local_mini8 -v` → **34/34 OK**。
- 内联 JS 语法校验：4 类 HTML 全部 **12 个 `<script>` 块经 `node --check` 100% 通过**。
