# Mem2 Evaluation Docs

本目录保存可追踪的架构、实施、工程约定和 Phase 开发指南。`docs/architecture/` 下的冻结文档
是后续开发依据；`.assistant-artifacts/` 只作历史参考，不改写、不引用为目标状态。

## 文档地图

| 路径 | 职责 |
| --- | --- |
| `architecture/longmemeval-final-architecture.md` | 方法论、身份、Gateway、缓存、状态和发布的唯一目标架构 |
| `architecture/evaluation-system-architecture-evolution.md` | 当前多数据集 canonical 架构、数据契约、YAML sampling、执行链和状态边界 |
| `architecture/longmemeval-implementation-plan.md` | Phase 0-7 的文件级实施、验收和回滚计划 |
| `architecture/engineering-structure.md` | 目录归属、依赖方向和各级 `AGENTS.md` 约定 |
| `architecture/engineering-overhaul-design.md` | 全景工程整改设计方案、三顶层包隔离与六阶段落地路线 |
| `architecture/coding-standards.md` | 编码规范、文件规模红线、异常/API 契约、安全、留存与测试发布门禁 |
| `architecture/README.md` | canonical 文档入口和历史材料边界 |
| `development/` | 每个 Phase 的执行指南、完备性门禁、最小充分测试和完成记录 |
| `development/new-evaluation-system-implementation-roadmap.md` | 新测评系统 Phase 25-36 的统一顺序、依赖、门禁和 P00-P16 映射 |
| `research/agent-memory-datasets-survey.md` | 外部记忆与上下文学习测评数据集的选型、构成、案例和运行成本调研 |
| `research/agent-memory-datasets-context-survey.md` | 按历史上下文分类的数据集认知报告：样本、字段、长度、特殊题型与记忆能力边界 |
| `research/jiuwen-memory-learning-index.md` | 官方 JiuwenMemory 固定源码快照的学习入口、共同概念、能力地图和配置约定 |
| `research/jiuwen-memory-construction-learning.md` | 记忆构建特性的原理、案例、数据/代码流与启用条件 |
| `research/jiuwen-memory-retrieval-learning.md` | 记忆检索特性的原理、案例、数据/代码流与启用条件 |
| `research/jiuwen-memory-feature-evaluation-upgrade-plan.md` | 面向 JiuwenMemory 新特性的公开数据集扩展、日更子集和配对测评方案 |
| [配置画布特性核对](research/agent-memory-canvas-feature-audit.md) | Agent Memory 固定提交的特性和插件注册清单、部分可配项、保存校验与原生 YAML 往返验收 |
| `research/memory-task-family-taxonomy.md` | LoCoMo Refined、LongMemEval、PersonaMem-v2、BEAM 的原始题型分析、互斥 canonical family 定义与映射契约 |
| `research/multi-dataset-memory-evaluation-architecture.md` | 多数据集实现的详细设计参考；当前事实以代码和 architecture 文档为准 |

## 编辑规则

- 先判断改动是否改变架构不变量、跨模块边界或方法论语义，再决定更新哪一份 canonical 文档。
- 架构目标变化先改最终架构，再同步实施计划和工程结构，避免三份文档各自演化。
- 架构 Phase 编码前先在 `development/` 落对应 Phase 指南，状态达到 `ready` 后才开始实现。
- 文件路径、模块名、命令或配置字段变化时，用 `rg` 找出全部引用并同次修正。
- 文档只描述当前应遵循的事实；不要把临时 run 状态、密钥、主机路径、日志摘录或未决定方案写入 canonical 文档。
- 实验数据只能作为结论依据简短引用，不能把运行产物复制进 Git。
- Markdown 链接使用仓库相对路径；新增、移动或删除文档时同步修正入口。
- 不在本目录创建第二套“最新架构”或按日期分叉的目标方案。

## 校验

- 所有相对链接可解析，代码块闭合，标题和章节不重复。
- 删除行尾空白；文件末尾保留一个换行。
- 文档中的源码路径必须与 `engineering-structure.md` 的目标归属一致。
- 仅文档改动也要检查失效路径和与代码明显不一致的入口描述。
