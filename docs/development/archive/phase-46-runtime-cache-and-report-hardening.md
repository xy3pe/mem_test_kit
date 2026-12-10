# Phase 46: 缓存并发可靠性、临时容器回收与 8h 超时/时间戳报告链路加固

状态：implemented

## 1. 权威上下文

- 最终架构：[docs/architecture/longmemeval-final-architecture.md](../architecture/longmemeval-final-architecture.md)（写缓存失败隔离、SUT 存储回收与结果可信不变量）。
- 前置 Phase：[Phase 44](phase-44-ephemeral-backend-timebox-and-speedup.md)（每任务 3-in-1 临时后端、8h Timebox、时间戳报告目录）与 [Phase 45](phase-45-exact-chat-cache-only.md)（统一 `exact-chat-v1` 缓存）。

## 2. 目标与不变量

- **目标**：
  1. **缓存层可靠性与并发加固**：
     - 修复 `ResponseCacheStore._writer_loop` 批量拉队未过滤 `_STOP` sentinel 导致的写线程崩溃与 `close()` 死锁；提高默认 `busy_timeout_ms=30000`；为 `_initialize_database()` 与 `_write_batch()` 增加 `SQLITE_BUSY`/`LOCKED` 退避重试；损坏行 `lookup()` 读错时尝试自愈删除；新增短事务同步落盘方法 `put_sync()` 供 `local-mini8` 多进程 worker 使用，消除 `SIGTERM`/`SIGKILL` 强杀丢缓存与写后读 miss；
     - `LocalTransport.llm()` 命中路径增加 `has_reasoning` 防护并支持可选 `MINI8_CACHE_MODEL_ID` 逻辑模型标识（默认仍兼容 `url|model` 保持现有 10.7 万条缓存 100% 命中）；
     - Embedding 缓存改为进程内单次初始化、分块批量 `IN (...)` 查库并在发起上游 HTTP 前关闭连接、短事务 `BEGIN IMMEDIATE` 批量写回；`CachedEmbeddingProxy` 补齐 `Content-Length` 与 JSON 400 兜底；
     - `provider-admission.sqlite3` 按文件 mtime 缓存 key 列表、先只读判断再 `BEGIN IMMEDIATE` 双检占位并加随机 jitter 防 32 进程惊群。
  2. **运行层临时后端回收、清理联动与竞品 Timebox**：
     - `ephemeral_backend(..., keep_data=False)` 改用 Docker 命名 volume（`docker rm -fv` + `docker volume rm -f` 彻底回收，无宿主机 UID 权限残留）；结束后在 `run-spec.json` 标记 `ephemeral_backend_destroyed: true`，`daily_prune.py` 识别后跳过对已销毁随机端口的远端删库并放行清理 `runtime/`；`pruned-manifest.json` 权限统一 `0644`；
     - `daily_runner.py` 顶层与竞品脚本安装 `SIGTERM` 转 `KeyboardInterrupt` 处理器，确保临时容器回收与 `finally` 报告必然执行；后置自动 `prune` 移入持有全局锁区间内并捕获 `(Exception, SystemExit)`；
     - 为 `competitors/memory_run.py` 与 `competitors/score.py` 增加 `--deadline-epoch` / `--time-limit-seconds` 软截止支持（退出码 `3` + 写 `run-status.json` + 必然产出报告），`score.py --retry-failed` 改为累加 `scoring_phase_seconds`；
     - 新增单目标预算 `DAILY_TARGET_MAX_WALL_HOURS`（及 `--target-max-hours`）；`run.py` 在 `MINI8_EMBED_CACHE_MODE=read-only` 或 `MINI8_SKIP_EMBED_PROBE=true` 时跳过在线 `/embeddings` 探活。
  3. **报告、汇总与趋势层语义一致性与容错**：
     - 严格区分逻辑评测日期 `run_date`（`YYYY-MM-DD`）与批次目录 `batch_id`（`YYYY-MM-DD_HH-MM-SS`）：`build_daily_trend()` 按 `run_date[:10]` 去重与计日；`_load_previous_complete_scores()` 按日期前缀 `[:10]` 严格排除当日早先批次；`daily.sh summary` 未传 `--date-dir` 且 `YYYY-MM-DD` 不存在时自动匹配当日最新 `YYYY-MM-DD_*` 目录；
     - `daily_summary.py` 的 `delta_vs_baseline_percent` 仅在当前运行与基线均 `is_complete` 时计算，避免未完成 `time_boxed` 跑产生误导涨跌；
     - `daily_report.py` 对 `query-results/*.json`、`scores/*/*/result.json` 与 `runtime/jobs/*.json` 逐文件容错（单文件损坏记为 `corrupt_artifact` 不炸整份报告），`run_store.sqlite3` 设置 `timeout=15` 并在 `sqlite3.Error` 时自动降级回退；HTML 内联检索片段对非金标上下文施加可配置截断上限（完整内容保留在 JSON 中）；
     - 同步修复 HTML 报告排版与可读性问题：`daily_report.py` 与 `daily_summary.py` 移除 `table.wide-table th { white-space: normal }` 避免表头中文断字、`th.col-subj`/`.th-sub` 取消强行截断换行、`daily_report.py` 的 `错误` 列改为单行省略号 `.col-err`/`.err-clip` + `title` 悬停保持所有行高一致、连续评分（`1.000` / `0.250` / `0.000` / 负分）与 `未完成(...)` 状态徽章在单对象报告与汇总差异表中统一采用三档语义色（绿 `满分` / 琥珀 `部分` / 红 `零分`·`负分`）。
- **必须保持的不变量**：
  - `exact-chat-v1` 既有 SQLite 表结构与缓存 key 计算不变（默认 `url|model`），不破坏线上已有缓存。
  - 不伪造未完成或损坏题目的分数；损坏产物必须显式暴露为失败。
  - `daily_prune.py` 对非临时后端（`external`/`colima`）继续严格检查所有 active consumer 并 fail-closed。
- **非目标**：
  - 不更改 Gateway 进程拓扑、模型参数或 `method_fingerprint`。
  - 不主动触发线上评测或修改远端运行状态。

## 3. 文件变更清单

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 修改 | `template/gateway/response_cache.py` | 修复 `_STOP` 批量消费与 `close()` 死锁；默认 `busy_timeout_ms=30000`；DDL/批量写重试；损坏行自愈；新增 `put_sync()` |
| 修改 | `local-mini8/response_transport.py` | LLM 缓存改用 `put_sync()`、命中复检 `has_reasoning`、支持 `MINI8_CACHE_MODEL_ID`；Embedding 一次性建表 + 批量查库关连接再请求 + 短事务写回 + Proxy 400 兜底；Admission key 缓存 + 只读预检 + jitter |
| 修改 | `local-mini8/backend_container.py` | `keep_data=False` 改用命名 Docker volume 并随容器/孤儿清理一并删除 |
| 修改 | `local-mini8/daily_prune.py` | 识别 `ephemeral_backend_destroyed` 跳过死端口远端删库；支持 `acquire_lock=False` 供 `daily_runner` 锁内调用；`pruned-manifest.json` 设 `0644` |
| 修改 | `local-mini8/daily_runner.py` | 全局 `SIGTERM` 捕获；标记 `ephemeral_backend_destroyed`；锁内后置 `prune`；单目标预算 `DAILY_TARGET_MAX_WALL_HOURS`；向竞品透传 `--deadline-epoch`；拆分逻辑 `run_date[:10]` 与批次目录；`summary` 自动匹配当日最新批次 |
| 修改 | `local-mini8/competitors/memory_run.py`、`local-mini8/competitors/score.py` | 支持 `--deadline-epoch`、`SIGTERM` 优雅收尾退出码 `3` 与必出报告；`score.py --retry-failed` 累加耗时 |
| 修改 | `local-mini8/run.py` | `read-only` 缓存或 `MINI8_SKIP_EMBED_PROBE=true` 时跳过在线 `/embeddings` 强探测 |
| 修改 | `local-mini8/daily_summary.py` | `_load_previous_complete_scores` 按日期前缀 `[:10]` 比较；`delta_vs_baseline_percent` 校验双方 `is_complete` |
| 修改 | `local-mini8/daily_report.py` | 单题/单作业 JSON 读取容错；`run_store.sqlite3` `timeout=15` 与降级回退；HTML 非金标上下文长度截断保护 |
| 修改 | `local-mini8/local.env.example` | 补充 `DAILY_TARGET_MAX_WALL_HOURS` 等可选配置注释 |
| 新增/修改 | `tests/unit/gateway/test_response_cache_resilience.py`、`tests/unit/local_mini8/test_backend_container.py`、`tests/unit/local_mini8/test_extract_cache_fallback.py`、`tests/integration/local_mini8/test_timebox_graceful_report.py`、`tests/integration/local_mini8/test_daily_pipeline.py`、`tests/unit/local_mini8/test_daily_summary.py`、`tests/unit/local_mini8/test_daily_report.py` | 覆盖全部新增 P0/P1 不变量 |

## 4. 最小充分测试矩阵

| 不变量 / 风险 | 层级 | 测试位置 |
| --- | --- | --- |
| `_writer_loop` 批量含 `_STOP` 不崩不死锁、`put_sync()` 立即可读、损坏行 `lookup()` 自愈删除 | unit | `tests/unit/gateway/test_response_cache_resilience.py` |
| Embedding 批量查库不持锁跨 HTTP、Proxy 坏请求返回 400、LLM 命中复检 `has_reasoning` | unit | `tests/unit/local_mini8/test_extract_cache_fallback.py` |
| `ephemeral_backend(keep_data=False)` 使用命名 volume 并回收；`daily_prune` 识别 `ephemeral_backend_destroyed` 放行清理 `runtime/` 且 `pruned-manifest.json` 权限 `0644` | unit + integration | `tests/unit/local_mini8/test_backend_container.py`、`tests/integration/local_mini8/test_timebox_graceful_report.py` |
| 竞品 `memory_run`/`score` 超时优雅退出码 `3` 且产出报告、`--retry-failed` 累加耗时 | integration | `tests/integration/local_mini8/test_timebox_graceful_report.py` |
| 同日多批次 `YYYY-MM-DD_HH-MM-SS` 在 trend 中按 `YYYY-MM-DD` 去重、`summary` 自动匹配当日最新批次、`_load_previous_complete_scores` 不误把同日目录当昨天、`time_boxed` 不算误导 `delta_vs_baseline_percent` | unit + integration | `tests/integration/local_mini8/test_timebox_graceful_report.py`、`tests/unit/local_mini8/test_daily_summary.py` |
| 单个损坏 `query-results/*.json` 或锁/坏 `run_store.sqlite3` 不导致 `daily_report` 崩溃 | unit | `tests/unit/local_mini8/test_daily_report.py` |

## 5. 完成记录

- 已完成全部缓存并发加固、临时容器命名 volume 回收与 `daily_prune` 联动、竞品 Timebox 优雅出报告、`run_date` / `batch_id` 分离、单题损坏容错、HTML 报告排版/连续分语义色徽章以及双轮代码检视全部 Critical/Required/Nit 修复（只读模式零删除/区分损坏与协议不匹配/`start_writer=False`/`close()` 队列满不死锁、`put_sync()` 单次计数、`SIGTERM` 必写 `ephemeral_backend_destroyed` 与汇总趋势、竞品 `score.py` 独立收口 deadline + `finally` 屏蔽 `SIGTERM` + `--retry-failed` 清除历史 `time_boxed`、全量 JSON 读点容错与损坏产物显式暴露为 `failed`、`by_dataset` 完整性门禁与文档同步）。
- 回归验证结果（`uv run --offline --no-project --python 3.11 ...`，SUT 锁定 `c64e5644d582cde3381e38c44f1268151c6d9146`）：
  - `tests/unit/gateway`：50/50 OK（含 `test_response_cache_resilience.py` 5 项）
  - `tests/unit/local_mini8`：35/35 OK
  - `tests/unit/evaluation/model_access`：91/91 OK
  - `tests/unit/evaluation/control`：81/81 OK
  - `local-mini8/test_*.py`：3/3 OK
  - `tests/integration/local_mini8`：31/31 OK
  - `tests/integration/gateway`：39/39 OK
  - `tests/integration/evaluation/model_access`：11/11 OK
  - `tests/e2e/locomo`：1/1 OK
  - `tests/e2e/evaluation`：4/4 OK
  - `template/evaluation/smoke_test`：10/10 OK
  - Shell 语法检查（`bash -n`）：通过
