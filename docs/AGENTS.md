# Mem Eval Docs

本目录保存可追踪的架构、工程规范与调研文档。`docs/architecture/` 下的文档描述当前目标架构与工程约束；`.assistant-artifacts/` 不纳入 Git，不可作为开发依据。

## 文档地图

| 路径 | 职责 |
| --- | --- |
| `architecture/engineering-overhaul-design.md` | 三顶层包物理隔离（`mem_eval` / `mem_eval_gateway` / `mem_eval_workbench`）与模块职责边界 |
| `architecture/coding-standards.md` | 编码规范、文件规模红线、异常/API 契约、安全、留存与测试发布门禁 |
| `architecture/longmemeval-final-architecture.md` | 方法论、身份、Gateway、缓存、状态和发布的运行级不变量 |
| `architecture/evaluation-system-architecture-evolution.md` | 多数据集 canonical 架构、数据契约、YAML sampling、执行链和状态边界 |
| `architecture/README.md` | 架构文档入口与文档职责边界 |
| `development/` | 新特性 Phase 实施模板（`phase-template.md`）与完备性门禁 |
| `research/agent-memory-datasets-survey.md` | 外部记忆与上下文学习测评数据集的选型、构成、案例和运行成本调研 |
| `research/agent-memory-datasets-context-survey.md` | 按历史上下文分类的数据集认知报告：样本、字段、长度、特殊题型与记忆能力边界 |
| `research/jiuwen-memory-learning-index.md` | 官方 JiuwenMemory 固定源码快照的学习入口、共同概念、能力地图和配置约定 |
| `research/jiuwen-memory-construction-learning.md` | 记忆构建特性的原理、案例、数据/代码流与启用条件 |
| `research/jiuwen-memory-retrieval-learning.md` | 记忆检索特性的原理、案例、数据/代码流与启用条件 |
| `research/jiuwen-memory-feature-evaluation-upgrade-plan.md` | 面向 JiuwenMemory 新特性的公开数据集扩展、日更子集和配对测评方案 |
| `research/agent-memory-canvas-feature-audit.md` | Agent Memory 特性与插件注册清单、保存校验与原生 YAML 往返验收 |
| `research/memory-task-family-taxonomy.md` | LoCoMo Refined、LongMemEval、PersonaMem-v2、BEAM 的原始题型分析与 canonical family 映射契约 |
| `research/multi-dataset-memory-evaluation-architecture.md` | 多数据集实现的详细设计参考；当前事实以代码和 architecture 文档为准 |

## 编辑规则

- 先判断改动是否改变架构不变量、跨模块边界或方法论语义，再决定更新哪一份文档。
- 文件路径、模块名、命令或配置字段变化时，全局检索全部引用并同次修正。
- 文档只描述当前应遵循的事实；不要把临时 run 状态、密钥、主机路径或未决定方案写入文档。
- Markdown 链接使用仓库相对路径；新增、移动或删除文档时同步修正入口。
- 校验所有相对链接可解析、代码块闭合、无失效路径。
