# Phase 68: Memory Inspector（记忆检视器）与报告错题一键闭环

- 状态：`implemented`
- 模块边界：`template/evaluation/control/console_explorer.py`、`local-mini8/console.py`、`local-mini8/console-ui/{index.html,console.js,console.css,memory-inspector.js}`、`local-mini8/console-ui/explorer/{index.html,app.js,style.css}`、`local-mini8/daily_report.py`、`local-mini8/daily_diff.py`

## 1. 目标与心智升级

将原有面向底层存储的「存储浏览器」升级为原生三栏全高工作台 **「记忆检视（Memory Inspector）」**，去掉 `<iframe>` 双滚动条嵌套，以 `评测任务 → 全部题目 (#1..#N) / 对话样本 → 记忆快照 & 题目诊断` 为主线，将 Redis / ES / Milvus 明确收敛至次级的「底层诊断 ▾」菜单，并 100% 复用既有磁盘产物（`history-builds/*.json` 与 `daily_eval_report.json`），零重跑成本，完全兼容历史任务与本机 MCP 运行时。

## 2. 接口与协议契约

1. **任务列表、全量题目索引与样本目录**
   - `GET /api/explorer`：`tasks[]` 保留 `id / name / created`，补充 `status / backend_mode / ephemeral_backend_destroyed / has_report / score`。
   - `GET /api/explorer/<task_id>/stores`：每条样本保留 `id / name / sample`，补充 `dataset / dataset_label / unit_count / question_count / passed_count / failed_count / report_indices / report_index_range / failed_indices`（大快照采用流式 `mmap` 扫描并按 `(path, mtime_ns, size)` 缓存）；支持可选查询参数 `?history=<history_id>` 精确匹配。
   - `GET /api/explorer/<task_id>/questions`：按 `daily_eval_report.json` 报告第 1 列精确题号 `index`（`1..N`）升序返回全部主 cutoff 题目（包含建库失败无快照的题目，`has_snapshot: false`），并附带去重后的 `stores`、`datasets` 与 `has_report_html`。
   - `GET /api/explorer/resolve-report?date=<date>&run=<run_name>`：供控制台托管的 `/daily-reports/<date>/<run>/daily_eval_report.html` 解析对应 `agent_memory` 控制台 `task_id`（离线或竞品返回 `{"task_id": null}`）。
2. **离线记忆搜索与关联题目只读接口**
   - `POST /api/explorer/<task_id>/<store_hash>/list`：新增可选 `query` 关键词过滤（离线匹配 `id / tier / layers.l0 / layers.l1 / segments[].content / tags / temporal / provenance / source_ref / user_metadata / system_metadata`），并返回 `tier_counts`（各层级记忆条数）与 `total_count`。
   - `POST /api/explorer/<task_id>/<store_hash>/questions`：只读聚合挂在当前 `history_id` 下的评测题目，透传报告序号 `index` 及 `query_id / dataset_name / score / passed / result_label / question / reference_answers / model_answer / model_thinking / judge_rationale / diagnosis / evidence_check / retrieved_contexts`（每条召回项补充 `exists_in_snapshot` 标记）。
   - `POST /api/explorer/<task_id>/<store_hash>/backends`：保留既有探测语义，补充 `mode`（`live` / `snapshot`）与 `backend_mode`。
3. **统一深链协议**
   - `#/storage?task=<task_id>&history=<history_id>&query=<query_id>&unit=<unit_id>`（兼容旧 `store=<64-hex>` 参数）。
   - `daily_report.py`（控制台打开 `/reports/<task_id>/...` 或 `/daily-reports/<date>/<run>/...` 时，并在旁补充共用题数/1对1提示）与 `daily_diff.py`（`console_tasks` 携带 `task_id` 时，所有参数经 `urllib.parse.quote` 编码）在单题展开详情里展示「查看该样本记忆 ↗」入口；离线静态 HTML 自动隐藏/不生成，无死链。

## 3. 前端信息架构与约束

- 顶部导航名称改为 `记忆检视`（保留 `#/storage` 路由），原生挂载 `local-mini8/console-ui/memory-inspector.js` 三栏工作台（零 `<iframe>`、三栏独立滚动）；顶栏右侧提供 `打开完整报告 ↗` 与实时/离线模式指示。
- 左栏支持 `全部题目`（默认，按报告 `#1..#N` 升序）与 `对话样本`（标注 `样本 N` 与 `报告 #a–#b` 区间，绝不与 `#题号` 混用）双向切换，支持 `#37` / `37` 精准搜题号、数据集下拉按当前视图动态统计、仅错题过滤与分页。
- 主区顶部常驻「当前记忆库 ↔ 报告题号」上下文条（错题 `#N` 徽章可点击直跳）；在「全部题目」模式或 1 对 1 样本下，中栏直接展示「记忆快照」并支持 `全部记忆` / `仅 #N 召回` 切换及 `#N 召回 #R ★` 高亮，右栏展示当前题目诊断（含标准证据核查 `gold_items` 与 Top-K 召回）或正文优先的记忆详情（带 `← 返回 报告 #N 诊断`）。
- 底层诊断（`ES 全文试查` / `Redis` / `Elasticsearch` / `Milvus`）收敛于右侧下拉菜单（容器回收或离线时置灰提示，点击外部自动收起），`ES 全文试查` 详情复用结构化记忆渲染器；独立子页 `explorer/` 同步保留以兼容本机 MCP 模式。
- 严格遵守 `default-src 'self'` CSP（零内联 `style="..."`），统一暖白 + 暖陶橘（`#c2410c`）视觉规范。

## 4. 最小充分测试与回滚

- 单元测试与 HTTP 集成测试（`tests/integration/local_mini8/test_memory_inspector.py`）：
  1. `store_catalog()` 正确聚合 `unit_count`、`dataset`、`question_count`、`passed_count`、`failed_count`、`report_indices`、`report_index_range`、`failed_indices` 与 `?history` 定位；
  2. `task_questions_catalog()` 按精确 `index` 升序返回全部主 cutoff 题目并保留建库失败无快照题目；
  3. `list` 离线关键词搜索（覆盖 L0/L1/全文/tags/temporal/unit_id）及 `tier_counts` 统计；
  4. `questions` 返回当前 `history_id` 关联题目、精确 `index`、错因与 `exists_in_snapshot`，且不泄露其他样本题目；
  5. 大快照流式 `mmap` 计数与 `<mem_thinking>` 拆分回归验证；
  6. `backends` 返回 `mode=snapshot` 与 `ephemeral_recycled=True`；
  7. `/api/explorer/resolve-report` 解析 `agent_memory` 日评任务（含相对路径）并忽略竞品；
  8. `daily_report.py` / `daily_diff.py` 控制台深链渲染（含 `#/+&` URL 编码）与离线报告无死链隔离；
  9. 保持原有 `test_daily_console.py`、`test_daily_report.py` 全部用例回归通过。
- 回滚：本 Phase 均为增量兼容字段与 UI 升级，可直接回退对应提交，不影响已有任务数据与 MCP 模式。
