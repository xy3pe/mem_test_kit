# Agent Memory 记忆检视器（Memory Inspector）

页面、脚本、样式和 SUT 只读后端客户端最初移植自 agent-memory 提交 `951df80b167e994c344ef0a23860ac3513de23dc` 的 `jiuwen_memory_entry/mcp_server`。上游采用 Apache 2.0 许可，见本目录 [LICENSE](LICENSE)。

## 目录结构（原生 ES Modules，无构建链）

- `index.html`：独立/嵌入式检视页面壳（零内联脚本，CSP 友好）
- `styles/`：`tokens.css`（主题变量与基础控件）、`layout.css`（工作区布局与响应式断点）、`components.css`（核查条、表格、分页与详情卡片）、`questions.css`（关联题目卡片与召回项）
- `js/`：`api.js`（常量、共享状态与 `/api/explorer/*` 通信）、`render.js`（核查条、来源条与记录按钮）、`questions.js`（关联题目卡片与召回项渲染）、`inspect.js`（快照分页、记录详情、ES 试查、底层存储与日志流）、`main.js`（视图切换、后端探测、深链与事件入口）

工作台版本使用中文界面和同源 `/api/explorer/*` API，以「评测任务 → 对话样本 → 关联题目 & 离线记忆快照」为主线，严格遵守 `default-src 'self'` CSP（零内联 `style`）并使用 `textContent` 安全渲染。
