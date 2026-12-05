# Phase 68: Memory Inspector（记忆检视器）与报告错题一键闭环

- 状态：`implemented`
- 模块边界：`template/evaluation/control/console_explorer.py`、`local-mini8/console.py`、`local-mini8/console-ui/{index.html,console.js,console.css}`、`local-mini8/console-ui/explorer/{index.html,app.js,style.css}`、`local-mini8/daily_report.py`、`local-mini8/daily_diff.py`

## 1. 目标与心智升级

将原有面向底层存储的「存储浏览器」升级为面向算法排障与实验归因的 **「记忆检视（Memory Inspector）」**，以 `评测任务 → 对话样本 → 关联题目 & 落库记忆` 为主线，将 Redis / ES / Milvus 明确退至次级的「底层诊断」分组，并 100% 复用既有磁盘产物（`history-builds/*.json` 与 `daily_eval_report.json`），零重跑成本，完全兼容历史任务与本机 MCP 运行时。

## 2. 接口与协议契约

1. **任务列表与样本目录增强**
   - `GET /api/explorer`：`tasks[]` 保留 `id / name / created`，补充 `status / backend_mode / ephemeral_backend_destroyed / has_report / score`。
   - `GET /api/explorer/<task_id>/stores`：每条样本保留 `id / name / sample`，补充 `dataset / dataset_label / unit_count / question_count / passed_count / failed_count`（按 `(path, mtime_ns, size)` 缓存聚合，毫秒级响应）；支持可选查询参数 `?history=<history_id>` 精确匹配。
   - `GET /api/explorer/resolve-report?date=<date>&run=<run_name>`：供控制台托管的 `/daily-reports/<date>/<run>/daily_eval_report.html` 解析对应 `agent_memory` 控制台 `task_id`（离线或竞品返回 `{"task_id": null}`）。
2. **离线记忆搜索与关联题目只读接口**
   - `POST /api/explorer/<task_id>/<store_hash>/list`：新增可选 `query` 关键词过滤（离线匹配 `id / tier / layers.l0 / layers.l1 / segments[].content / tags / provenance / source_ref / user_metadata / system_metadata`），并返回 `tier_counts`（各层级记忆条数）与 `total_count`。
   - `POST /api/explorer/<task_id>/<store_hash>/questions`：新增只读操作，从 `daily_eval_report.json` 聚合挂在当前 `history_id` 下的评测题目，返回 `query_id / dataset_name / score / passed / result_label / question / reference_answers / model_answer / judge_rationale / diagnosis / evidence_check / retrieved_contexts`（每条召回项补充 `exists_in_snapshot` 标记）。
   - `POST /api/explorer/<task_id>/<store_hash>/backends`：保留既有探测语义，补充 `mode`（`live` / `snapshot`）与 `backend_mode`。
3. **统一深链协议**
   - `#/storage?task=<task_id>&history=<history_id>&query=<query_id>&unit=<unit_id>`（兼容旧 `store=<64-hex>` 参数）。
   - `daily_report.py`（控制台打开 `/reports/<task_id>/...` 或 `/daily-reports/<date>/<run>/...` 时）与 `daily_diff.py`（`console_tasks` 携带 `task_id` 时）在单题展开详情里展示「查看该样本记忆 ↗」入口；离线静态 HTML 自动隐藏/不生成，无死链。

## 3. 前端信息架构与约束

- 顶部导航名称改为 `记忆检视`（保留 `#/storage` 路由）。
- 外壳控件：任务下拉显示状态与模式；样本下拉展示 `[数据集] history_id · 样本 #N · M 条记忆 · P/Q 通过（F 错）`；新增「仅看有错题的样本」开关（`.memory-switch`）与关键字过滤。
- 内页顶部固定模式状态条（`● 实时模式` / `○ 快照模式`），Tab 拆为两组并视觉分隔：
  - `离线检视`：`关联题目`（默认有错题或带 `query` 深链时优先）、`记忆快照`（支持离线搜索与带条数层级筛选）、`执行日志`；
  - `底层诊断`：`ES 全文试查`（MCP 模式保持 `检索轨迹`）、`Redis`、`Elasticsearch`、`Milvus`——离线/容器回收时保持可见但置灰不可点，悬停提示不可用原因。
- 严格遵守 `default-src 'self'` CSP（零内联 `style="..."`），统一暖白 + 暖陶橘（`#c2410c`）视觉规范。

## 4. 最小充分测试与回滚

- 单元测试与 HTTP 集成测试（`tests/integration/local_mini8/test_memory_inspector.py`）：
  1. `store_catalog()` 正确聚合 `unit_count`、`dataset`、`question_count`、`passed_count`、`failed_count` 与 `history` 定位；
  2. `list` 离线关键词搜索（覆盖 L0/L1/全文/tags/unit_id）及 `tier_counts` 统计；
  3. `questions` 返回当前 `history_id` 关联题目、错因与 `exists_in_snapshot`，且不泄露其他样本题目；
  4. `backends` 返回 `mode=snapshot` 与 `ephemeral_recycled=True`；
  5. `/api/explorer/resolve-report` 解析 `agent_memory` 日评任务并忽略竞品；
  6. `daily_report.py` / `daily_diff.py` 控制台深链渲染与离线报告无死链隔离；
  7. 保持原有 `test_daily_console.py` 全部用例回归通过。
- 回滚：本 Phase 均为增量兼容字段与 UI 升级，可直接回退对应提交，不影响已有任务数据与 MCP 模式。
