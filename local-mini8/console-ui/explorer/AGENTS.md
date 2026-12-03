# Agent Memory 存储浏览器

页面、脚本、样式和 SUT 只读后端客户端移植自 agent-memory 提交 `951df80b167e994c344ef0a23860ac3513de23dc` 的 `jiuwen_memory_entry/mcp_server`。上游采用 Apache 2.0 许可，见本目录 LICENSE。

工作台版本使用中文界面和同源 API，增加按任务、历史和索引层级定位数据的能力。任务来源通过服务端分配清单约束范围，MCP 来源沿用上游的作用域和检索管线配置。使用 textContent 展示记录与日志。验证覆盖分页、详情、空结果、原始后端视图与按来源隔离。
