# Phase 开发流程

本目录仅保留**当前活跃**的 Phase 实施指南与模板（`phase-template.md`）；已完成的历史 Phase（Phase 0–73）及早期专题开发文档已统一归档至 `docs/development/archive/`。

## 工程整改 Phases

- [Phase 74: 工程整改 Stage 0 — 规范与自动化门禁](phase-74-engineering-overhaul-stage0.md)（`implemented`）
- [Phase 75: 工程整改 Stage 1 — 清理退役代码、归档历史资产与跨层违规边清零](phase-75-stage1-cleanup-and-boundary-zero.md)（`implemented`）
- [Phase 76: v2 全仓彻底重构 — 三顶层包物理隔离、FastAPI 工作台、原生 ES Modules 前端与零基线门禁](phase-76-v2-clean-architecture.md)（`implemented`）

历史功能演进记录请直接查阅 [docs/development/archive/](archive/)。

## 流程

1. 开始架构 Phase 前，复制 [phase-template.md](phase-template.md) 为 `phase-N-<slug>.md`。
2. 补齐目标、非目标、真实文件变更、接口和数据语义、迁移删除项、最小测试矩阵及验收方式。
3. 执行“完备性门禁”。任何关键项不清楚时保持 `draft`，不写代码；自检无未决项后推进至 `ready`。
4. 状态改为 `ready` 后按指南实现，所有验证均在 `uv sync --frozen --python 3.11` 锁定环境下运行。
5. 完成后更新为 `implemented`，记录实际偏离、测试结果和剩余风险。
