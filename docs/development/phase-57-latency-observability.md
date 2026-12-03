# Phase 57: 可比时延观测体系、异步写入双口径与防抖性能门禁

状态：implemented

## 1. 权威上下文

- 前置 Phase：[Phase 47](phase-47-diff-trend-and-update-resilience.md)（`daily.sh diff` 与 `daily-trend.html`）、[Phase 48](phase-48-unified-report-design-system.md)（统一视觉设计与微可视化组件 `report_theme.py`）。
- 工程原则：保持**可靠、稳定、简单、指标准确**；不加冗余开关；对 `daily_eval_report.json`（`schema_version: 1`）做**纯增量扩展**，完全兼容历史报告离线重建；不在并发异步场景下做错误减法造假数。

## 2. 核心设计：消除 4 类时延失真源

1. **缓存冷暖混算（Cache-Hit Distortion）**：
   - 所有涉及外部 LLM/Embedding 调用的阶段按 `all` / `cold (upstream)` / `warm (cached)` 分桶，同时标注冷样本占比 `cold_ratio_percent`，避免缓存命中率变化掩盖真实算法退化。
2. **评测限流排队污染（Admission Queueing）**：
   - `LocalTransport.send()` 记录 `admission_wait_ms`（RPM/429 冷却等待）与 `upstream_http_ms`（真实上游 RTT），写入 `cache-events.jsonl`。
   - 派生**去限流净耗时（Service Time）**：`net_ms = max(0, wall_ms - admission_wait_ms)`，使 `workers=5` 与 `workers=32` 之间真正可比；在单次串行查询（`retrieval`）内拆分 `local_engine_ms = max(0, retrieval_wall_ms - transport_wall_ms)`。
3. **异步抽取写入双口径（Sync vs Async Write）**：
   - 针对 `infer=true` 异步后台抽取或 HTTP SUT 异步队列（`receipt.state == "queued"`、`deferred_build_wall_ms > 0` 或 `async_drain_ms = max(0, history_wall_ms - sum(turn.wall_ms))` 占比 > 5% 且 > 1000ms）：
     - **前台接口返回时延（`add_ack_ms`）**：单次 `add()` API 返回耗时（用户发消息的同步响应体验）。
     - **端到端就绪均摊（`effective_turn_ms = history_wall_ms / turns_count`）与单条就绪耗时（`add_ready_ms`）**：包含后台抽取、收敛、排空（`async_drain_ms` / `deferred_build_wall_ms`）在内的真实全量构建成本，用于跨配置/跨竞品公平对比，杜绝“先返回、后台慢慢算”造成虚假低延迟。
   - 写入同步拆出 `first_turn_ms`（首条冷启动）与 `steady_turn_ms`（第 2..N 条稳态），并按历史长度分桶（`<50` / `50-199` / `>=200` turns）观测长历史扩展性。
   - 并发历史构建内不对整段历史做错误的 `history_wall_ms - sum(transport_wall_ms)` 减法，而是如实分列 `history_wall_ms`、`sum_upstream_http_ms` 与 `sum_admission_wait_ms`。
4. **用户侧端到端（User E2E）剔除 Judge，且补齐 P95/P99**：
   - 统一分布统计为 `count / total / mean / p50 / p90 / p95 / p99 / max`。
   - 明确新增 `user_e2e = retrieval + answer`（不含评测器 `judge`），并单独给出 `cold_answer`（未命中 answer 缓存且剔除限流排队的净 E2E）。

## 3. 文件变更清单

| 文件 | 变更 |
| --- | --- |
| `local-mini8/latency_stats.py` | 新增：纯函数时延统计模块（分位数、历史长度分桶、同步/异步写入双口径分类、检索冷暖与本地引擎拆解、双门槛防抖时延门禁） |
| `local-mini8/response_transport.py` | `LocalTransport.send()` 增记 `admission_wait_ms` 与 `upstream_http_ms` 到 `cache-events.jsonl` |
| `local-mini8/competitors/memory_run.py` | 竞品写入循环逐批计时，在 `history-*.json` 增记 `batch_size` 与 `batches` |
| `local-mini8/report_theme.py` | `render_delta_bar_html` 增加 `lower_is_better: bool = False` 与 `unit: str = "%"` 支持时延反向语义色（下降绿 / 上升红） |
| `local-mini8/daily_report.py` | 采集逐 turn/batch 写入时延、`completed_wall_ms`/`deferred_build_wall_ms` 与冷暖/限流/上游事件；补齐 `p95/p99`、`user_e2e` 与 `latency_profile`；升级第 5 段 MD/HTML（含堆叠占比条与异步双口径展示） |
| `local-mini8/daily_summary.py` | 汇总表新增公平可比性能列：写入 P50/P95（ms/turn）、检索 P50/P95（ms，注本地 P95）、用户 E2E P50/P95（s） |
| `local-mini8/daily_diff.py` | 严格同题配对检索/E2E 时延对比 + 写入时延对比 + 可选防抖时延回归门禁（`--max-retrieval-p95-increase-pct`、`--max-add-turn-p95-increase-pct`） |
| `local-mini8/daily_runner.py` | `daily-trend.json` / `daily-trend.md` 增量写入写入/检索/本地检索/用户 E2E 分位数；`diff` CLI 透传可选时延门禁参数 |
| `local-mini8/daily_trend_html.py` | 在现有 SVG 趋势图顶部新增轻量指标切换胶囊（综合均分 / 检索时延 / 写入时延 / 用户 E2E） |
| `local-mini8/setup.sh` | 复制列表新增 `latency_stats.py` |
| `tests/unit/local_mini8/test_latency_observability.py` | 新增：覆盖 `p95/p99`、限流去偏、冷暖拆分、异步写入 `ack` vs `ready`/`drain`、历史长度分桶、防抖时延门禁、竞品批归一化与趋势图指标切换 |
| `docs/development/README.md` & `local-mini8/README.md` | 更新 Phase 49 索引与模块说明 |

## 4. 时延回归门禁防抖规范

- 配对检索时延门禁（`--max-retrieval-p95-increase-pct`）：
  1. 在 `paired_questions` 交集上优先比对**同冷暖口径的去限流检索 P95**（双方均有足够冷样本 `n>=20` 比对冷请求，或双方均足够暖样本 `n>=20` 比对暖请求）；若两边冷暖构成不可比（例如 Base 95% 命中缓存、Head 10% 命中缓存），自动回退比对 **`retrieval_local_ms` P95** 并在报告中显式标注原因。
  2. **双门槛防抖**：需同时满足 `valid_n >= 20`、相对增幅 `> threshold_pct`、且绝对增量 `>= 50ms` 才触发门禁。
- 写入时延门禁（`--max-add-turn-p95-increase-pct`）：
  - 样本量严格与被门禁分布的统计粒度一致（绝不用 `event_count` 替代实际计时样本数），且遵守第 2 节原则不对并发历史做错误减法（限流等待量通过 `sum_admission_wait_ms` 独立透明展示）：
    - 同步模式：基于逐条 `add_ack_ms` P95，使用实际逐条计时样本数 `min(base_ack_count, head_ack_count)`，满足 `>= 20`、相对增幅 `> threshold_pct` 且绝对增量 `>= 50ms` 触发；
    - 异步/跨模式：双方均有足够逐条 `add_ready_ms`（`count >= 20`）时优先比对 `add_ready_ms` P95；否则回退比对历史粒度的 `effective_turn_ms` P95，并按其真实历史样本数 `min(base_histories, head_histories)` 校验 `>= 20`。

## 5. 实现与验证记录

- 单元测试：`uv run --offline ... python -m unittest discover -s tests/unit/local_mini8 -v` → **47/47 OK**（新增 `test_latency_observability.py` 6 项测试覆盖分位数、同步/异步 `Ack` vs `Ready/Effective`、限流排队 vs 上游 RTT 拆分含超时 `finally` 记账、多 attempt 重试与 `status="reused"` 隔离、缺失检索遥测标为 `unknown` 防误报、写入门禁严格维度样本计数、防抖底噪护栏与趋势图指标切换，`test_setup_sh_copies_all_local_imported_modules`、`test_daily_report`、`test_daily_summary` 全部通过）。
- 集成测试：`uv run --offline ... python -m unittest discover -s tests/integration/local_mini8 -v` → **34/34 OK**。
- 内联 JS 语法与零控制字符校验：4 类渲染 HTML 共 **12 个 `<script>` 块经 `node --check` 全部通过**。
- Shell 语法校验：`bash -n` 检查 `local-mini8/*.sh` 及根仓库全部脚本 → **OK**。
