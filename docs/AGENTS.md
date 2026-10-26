# Mem2 LongMemEval Docs

本目录保存可追踪的架构、实施、工程约定和 Phase 开发指南。`docs/architecture/` 下的冻结文档
是后续开发依据；`.assistant-artifacts/` 只作历史参考，不改写、不引用为目标状态。

## 文档地图

| 路径 | 职责 |
| --- | --- |
| `architecture/longmemeval-final-architecture.md` | 方法论、身份、Gateway、缓存、状态和发布的唯一目标架构 |
| `architecture/longmemeval-implementation-plan.md` | Phase 0-7 的文件级实施、验收和回滚计划 |
| `architecture/engineering-structure.md` | 目录归属、依赖方向和各级 `AGENTS.md` 约定 |
| `architecture/README.md` | canonical 文档入口和历史材料边界 |
| `development/` | 每个 Phase 的执行指南、完备性门禁、最小充分测试和完成记录 |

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
