# Phase 55 工作台存储浏览器

状态：implemented

## 范围

依据[目标架构](../architecture/longmemeval-final-architecture.md)的 SUT store 归属、[实施计划](../architecture/longmemeval-implementation-plan.md)第 10 节和[工程结构](../architecture/engineering-structure.md)第 4 节。移植 agent-memory 的 951df80b167e994c344ef0a23860ac3513de23dc。原实现的六个视图使用同源读取接口，三个物理后端只允许列表、过滤和详情。

## 设计与接口

- 在 local-mini8/console-ui 下保留上游浏览器的分页、详情、轨迹和日志交互，新增一级导航。选择任务与历史后嵌入对应视图。任务与输入范围在工作台端决定。
- evaluation/control/console_explorer.py 解析 task.json、canonical/history-builds 及 memory store allocation。记忆页展示写入阶段保留的快照，支持分层过滤。任务检索通过该范围的 Elasticsearch 全文索引执行即时查询，标出实际读取、阶段与用时。日志只读取该任务 execution.log，支持有界分页。另可通过服务端 --explorer-mcp-url 连接回环 MCP Explorer，以原协议使用其活动 MemoryAPI.list/get/search、具名管线和服务日志。
- evaluation/sut/explorer_backends.py 适配上游只读客户端。每次查询固定服务端记录的五维 scope、Redis 命名空间和已分配的索引或集合。L0、L1、L2 由 allocation 给定。连接只接受回环地址，页面只提交登记的任务和历史标识，故障与空列表分别显示。隔离客户端、请求取消、分页上限与原页面一致。
- local-mini8/console.py 在原回环端口装配固定静态资源、目录和同源 API。上述交互不改变任务配置、运行方法、指纹或存储生命周期。只允许在该工作台内嵌 Explorer；历史报告沿用独立 CSP。

## 验收与回滚

专项测试覆盖作用域、地址和操作边界、列表详情、分页与 UTF-8 日志；浏览器验证一级导航、真实任务、三个后端与空/异常状态。执行 JS 校验、相关 unittest 和全量回归。回滚时撤下导航和这些只读路由，无状态迁移。未决事项为零。

## 验证记录

- 在默认端口的一级页面验证已完成的 TimlMemBench 单题任务。39 条记忆可分页，检索“授权”命中 1 条并能打开对应快照。三个后端均成功读取原始详情，Milvus 返回 1024 维向量。另验证 L0 切换、空查询结果及 577 字节执行日志。
- 六项存储浏览器测试、十六项控制台测试与两份 JavaScript 语法检查通过。原生 MCP 代理的操作白名单、认证头和重定向行为用模拟上游验证。
- 全量 unittest 共 739 项，717 项通过，16 项跳过。其余 6 项与变更前失败清单逐项一致，涉及竞品并发检索、rerank 回退和 scheduler enqueue。
