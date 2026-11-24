# LongMemEval 架构与实施文档

本目录只保存已经冻结、可作为后续开发依据的 canonical 文档。

## 权威文档

- [最终目标架构](longmemeval-final-architecture.md)：方法论、运行、网关、缓存、状态和发布边界的唯一目标架构。
- [评测系统三阶段演进与架构介绍](evaluation-system-architecture-evolution.md)：LongMemEval 专用链路、工程优化和多数据集横向扩展架构的演进说明。
- [最终实施计划](longmemeval-implementation-plan.md)：Phase 0-7 的文件级改动、测试、阻断验收、上线和回滚计划。
- [工程结构与 Agent 开发约定](engineering-structure.md)：目录归属、依赖方向、测试布局和 `AGENTS.md` 层级。

文档冲突时，先以最终目标架构为准，再修正实施计划。两份文档必须随对应代码改动在同一个 PR 中更新。

## 开发执行

- [Phase 开发流程](../development/README.md)：每个 Phase 开发前必须完成指南和完备性门禁，编码与测试按最小充分原则执行。
- [Phase 开发指南模板](../development/phase-template.md)：目标、边界、文件清单、迁移删除、测试矩阵、验收和回滚的统一骨架。

## 历史材料

架构冻结前的比较方案、open-question 回复、整合蓝图和早期开发计划，暂存在开发机的 `.assistant-artifacts/` 目录，仅用于决策追溯。

这些材料不从属于主仓库，也不是开发依据：

- 不以其中的旧目标架构、旧 Phase 编号、旧代理重试或旧缓存设计覆盖本目录文档。
- 后续开发只引用 `docs/architecture/` 下的 canonical 文档。
- Phase 0-7 完成并通过最终发布验收后，删除 `.assistant-artifacts/` 中列出的架构与开发计划材料，避免遗留第二套目标口径。

## 发布边界

本目录中的文档属于 Git 管理的部署契约来源。实际 API key、runtime policy、SQLite、cache、artifact、日志和报告不进入本目录，也不进入 Git。
