# Phase 开发流程

本目录保留当前活跃的新特性 Phase 实施指南与模板（[phase-template.md](phase-template.md)）。

## 流程

1. 开始架构或大型特性 Phase 前，复制 [phase-template.md](phase-template.md) 为 `phase-N-<slug>.md`。
2. 补齐目标、非目标、真实文件变更、接口和数据语义、删除项、最小测试矩阵及验收方式。
3. 执行“完备性门禁”：任何关键项不清楚时保持 `draft`，不写代码；自检无未决项后推进至 `ready`。
4. 状态改为 `ready` 后按指南实现，所有验证均在 `uv sync --frozen --python 3.11` 锁定环境下运行。
5. 完成后通过 `bash scripts/check.sh --full` 与 openLiBing CodeCheck 零问题门禁。
