# `mem_eval_workbench/frontend` — Web 工作台前端（原生 ES Modules）

零 Node 构建链、零打包器、零外部 CDN 的原生 ES Modules 前端，服务任务管理（`#/tasks`、`#/launch`、`#/suite/:batchId`、`#/task/:id`）、统一配置管理（`#/configs` / `#/profiles`、`#/profile-new`、`#/profile-copy/:id`、`#/profile-edit/:id`、`#/profile-diff`）、环境与运维（`#/environments`）、记忆检视（`#/storage`）与评测趋势（日评 `#/daily`、周评 `#/daily?period=weekly`）。

> 统一 `SystemProfile + ModelProfile` 工作台为唯一权威配置入口（`#/configs` 与 `#/launch`）。

## 目录结构

| 路径 | 职责 |
| --- | --- |
| `index.html` | 主工作台入口（分层 CSS + `<script type="module" src="/static/js/main.js">`，零内联脚本） |
| `styles/` | 分层样式：`tokens`、`base`、`layout`、`components*`、`pages-*`、`canvas`、`responsive`（每文件 `<= 380` 行） |
| `js/main.js` | 应用启动、主题切换初始化与 Hash 路由装配 |
| `js/core/` | 无副作用基础设施：`format`、`dom`、`refresh`、`cache`、`state`、`api`、`router` |
| `js/components/` | 可复用组件：定时配置与单次补跑表单、画布布局/渲染/交互、原生配置图、样本选择器、记忆方案编辑器、1D 扫描控件 |
| `js/pages/` | 顶层视图：任务列表/定时评测与单次补跑（`#/launch?plan=daily` 或 `#/launch?plan=weekly_locomo`）/详情/批次详情/发起评测、配置工作台、评测趋势、环境与运维、三栏记忆检视器 |
| `explorer/` | 独立同源记忆检视子视图（MCP 实时模式与只读快照兼容），遵守 Apache 2.0 许可 |

## 工程红线

- 规模上限：生产 `.js` `<= 420` 行（硬上限 `450`）、`.css` `<= 380` 行（硬上限 `400`）。
- 严格单向静态 ESM 依赖：`main.js -> pages/ -> components/ -> core/`，禁止断链与循环依赖。
- 严格遵守 `default-src 'self'` CSP（零内联 `<script>` 与内联事件属性）；所有动态文本必须通过 `escapeHTML` 或 `textContent` 安全渲染。
- 禁止硬编码真实生产主机 IP 或明文 API Key；默认模型端点从 `/api/defaults` 或 `/api/model-profiles` 读取。
- `main.js` 中新增懒加载页面（`import("./pages/...")`）必须同步加入 `PREFETCH_MODULES`，空闲时以 `modulepreload` 预取。
- 运行中任务的轮询必须在 `document.hidden` 时暂停，并在路由 cleanup（`state.activeInspectorCleanup` 等）中清除定时器。
- 改动后必须执行 `node --check`（覆盖全部 `.js`/`.mjs`）与 `node --test tests/unit/mem_eval_workbench/frontend/test_*.mjs`。
- 进度刷新保留焦点、展开状态和已选报告。仅对可信渲染器生成的内容调用 `refreshMarkup`。内存视图缓存最多保留最近使用的 32 项。
- 根元素的 `color-scheme` 随工作台主题切换。趋势图和记忆检视子页通过 `prefers-color-scheme` 跟随外层主题，切换时保留筛选和输入状态。报告沙箱禁止直接读取父页面 DOM。
- 日评和周评的趋势图与归档目录可以并行加载。目录返回时保留图表及其交互状态，从归档进入时延迟到点击趋势图再加载图表。
