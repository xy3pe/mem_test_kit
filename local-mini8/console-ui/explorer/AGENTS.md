# Agent Memory 记忆检视器（Memory Inspector）

页面、脚本、样式和 SUT 只读后端客户端最初移植自 agent-memory 提交 `951df80b167e994c344ef0a23860ac3513de23dc` 的 `jiuwen_memory_entry/mcp_server`。上游采用 Apache 2.0 许可，见本目录 LICENSE。

工作台版本使用中文界面和同源 `/api/explorer/*` API，以「评测任务 → 对话样本 → 关联题目 & 离线记忆快照」为主线：
- **离线检视**（永久可用）：`关联题目`（错因诊断 + 点击召回 `unit_id` 查看右侧落库记忆详情 + 一键「核查是否落库」跳转离线搜索）、`记忆快照`（支持 L0/L1/全文/标签/unit_id/溯源离线关键词搜索及按层级条数筛选）、`执行日志`；
- **底层诊断**（后端在线可用，容器回收或端口离线时保留灰态并悬停提示原因）：`ES 全文试查`、`Redis`、`Elasticsearch`、`Milvus`；
- 支持 `#/storage?task=<task_id>&history=<history_id>&query=<query_id>&unit=<unit_id>` 深链直达；本机 MCP 运行时继续兼容上游作用域与检索管线配置；严格遵守 `default-src 'self'` CSP（零内联 `style`）并使用 `textContent` 安全渲染。
