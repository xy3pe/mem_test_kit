# Mem Eval 架构文档

本目录保存可用于实现、评审和运维的 canonical 文档。文档描述当前架构边界与运行不变量，不保存临时 run 状态、密钥、日志或主机专属数据。

## 从哪开始

1. [项目 README](../../README.md)：三顶层包结构、快速开始、支持的数据集与 CLI 入口。
2. [全景工程设计方案](engineering-overhaul-design.md)：三顶层包物理隔离（`mem_eval` / `mem_eval_gateway` / `mem_eval_workbench`）与模块依赖方向。
3. [编码与工程规范](coding-standards.md)：Python/JS/CSS/Shell 规范、零基线规模红线、异常与 API 契约、配置安全、存储留存与发布门禁。
4. [评测系统演进](evaluation-system-architecture-evolution.md)：多数据集 canonical 架构、Source Adapter、query-first selection、Task Protocol 与报告边界。
5. [最终目标架构](longmemeval-final-architecture.md)：身份、Model Access、Gateway、缓存、RunStore、SUT、发布和恢复的运行级不变量。

## 当前系统摘要

```text
YAML sampling
  -> Source Registry
  -> LongMemEval / LoCoMo Refined / PersonaMem / BEAM / Daily-ZH adapters
  -> canonical HistoryCase / QueryCase
  -> deterministic query-first selection
  -> history_build and query_eval jobs (mem_eval)
  -> independent LLM / Embedding / Rerank Gateway (mem_eval_gateway)
  -> Daily runner, FastAPI workbench, ES Modules frontend & Reporting (mem_eval_workbench)
```

## 文档规则

- 架构目标变化先改本目录文档，再同步 `README.md` 和各级 `AGENTS.md`。
- 协议、fingerprint、持久化格式或运行流程变化必须在同一改动中更新对应文档和测试。
- 实际 API key、runtime policy、SQLite、cache、artifact、日志和报告不进入本目录或 Git。
