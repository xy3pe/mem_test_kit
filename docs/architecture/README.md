# Mem2 Evaluation 架构文档

本目录保存可用于实现、评审和运维的 canonical 文档。文档描述当前目标与边界，不保存临时 run
状态、密钥、日志或主机专属数据。

## 从哪开始

1. [项目 README](../../README.md)：使用路径、快速开始、支持的数据集和文档导航。
2. [评测系统演进](evaluation-system-architecture-evolution.md)：从 LongMemEval 专用链路到
   多数据集 canonical 架构，说明 Source Adapter、query-first selection、Task Protocol 和报告边界。
3. [最终目标架构](longmemeval-final-architecture.md)：身份、Model Access、Gateway、缓存、
   RunStore、SUT、发布和恢复的运行级不变量。
4. [最终实施计划](longmemeval-implementation-plan.md)：Phase 0-7 的文件级实施、测试和回滚。
5. [工程结构](engineering-structure.md)：目录归属、依赖方向和 `AGENTS.md` 层级。
6. [全景工程整改设计方案](engineering-overhaul-design.md)：三顶层包物理隔离（`mem_eval` / `mem_eval_gateway` / `mem_eval_workbench`）、无用/重复代码清理与六阶段重构路线。
7. [编码与工程规范](coding-standards.md)：Python/JS/CSS/Shell 规范、规模棘轮红线、异常与 API 契约、配置安全、存储留存与发布门禁。

## 当前系统摘要

```text
YAML sampling
  -> Source Registry
  -> LongMemEval / LoCoMo Refined / PersonaMem / BEAM adapters
  -> canonical HistoryCase / QueryCase
  -> deterministic query-first selection
  -> history_build and query_eval jobs
  -> SUT Adapter + Observer
  -> source-native Answer / Judge / Score
  -> metrics and isolated reports
```

当前已实现 Phase 25-31、34、35 的多数据集核心能力。`run_canonical_eval` coordinator 可执行
四源 selection、history/query jobs 和 report；`mem2-lme start` 的正式切换与 Phase 33 campaign
验收仍未完成。Phase 36 的 Schema/Temporal 全量测评指南状态为 `ready`。

## 文档职责

| 文档 | 职责 |
| --- | --- |
| `evaluation-system-architecture-evolution.md` | 当前多数据集架构、数据契约、YAML 和协议说明 |
| `longmemeval-final-architecture.md` | 运行、身份、Gateway、缓存、状态、发布和恢复不变量 |
| `longmemeval-implementation-plan.md` | Phase 0-7 的 canonical 实施计划 |
| `engineering-structure.md` | 目录边界、依赖方向、测试布局和 Agent 文档层级 |
| `engineering-overhaul-design.md` | 全景工程整改目标架构、清理清单与六阶段迁移计划 |
| `coding-standards.md` | Python/前端/Shell 编码规范、规模红线、安全、留存与发布门禁 |
| `README.md` | 架构文档入口和当前状态摘要 |

## 文档规则

- 架构目标变化先改 canonical 文档，再同步实施计划、工程结构、README 和模块 `AGENTS.md`。
- 协议、fingerprint、持久化格式或运行流程变化必须在同一改动中更新对应 Phase 指南和测试。
- 旧的 `.assistant-artifacts/` 只用于决策追溯，不纳入 Git，也不能作为当前实现依据。
- 实际 API key、runtime policy、SQLite、cache、artifact、日志和报告不进入本目录或 Git。
