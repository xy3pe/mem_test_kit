# Daily Multi-Subject Evaluation Suite (`local-mini8`)

可每日自动运行的四数据集记忆评测工程，统一支持 **Agent Memory（自研）** 与 **竞品（Resurface、mnemotree 等）**，共享 SQLite LLM 响应缓存与 Embedding 向量缓存，并为**每个测试对象的每次测试**输出一份**固定 6 段式结构化报告**。

## 固定每日报告格式

每个 `(测试对象, 配置组)` 每次运行在其独立目录 `<MINI8_REPORTS_ROOT>/<YYYY-MM-DD>/<subject_id>__<config_group>/` 下原子生成 3 份同步文件：

- `daily_eval_report.json`（机器可读真源，`schema_version: 1`，含 `report_content_sha256`）
- `daily_eval_report.md`（固定 6 段 Markdown 报告）
- `daily_eval_report.html`（自包含可离线浏览 HTML 报告）

报告固定包含以下 6 个一级章节：

1. **测试对象（`1_test_subject`）**：对象名称、`subject_id`、类型（`agent_memory` / `competitor`）、代码仓库与 commit、评测工具 commit、`run_id`、测试日期、起止与墙钟耗时、固定样本集信息。
2. **配置组（`2_config_group`）**：配置组名称与说明、检索深度档位（`cutoffs` 与 `primary_cutoff`）、LLM 与 Embedding 模型参数、系统参数（`infer` / `classifier` / `query_rewrite` / 竞品原生参数）、缓存策略、方法指纹。
3. **每道题的结果与总正确率（`3_question_results_and_accuracy`）**：主档与全档位总正确率（综合均分、二元题正确率、连续分题均分、按数据集原生指标汇总）以及逐题结果明细。
4. **每道题的 Token 消耗（分阶段）（`4_question_token_usage_by_stage`）**：按 `history_build`（原始值与多题共享历史均摊值）、`retrieval`、`answer`、`judge` 统计每道题的 LLM 输入/输出/总 Token 及 Embedding Token，同时汇总全轮分阶段总消耗（均摊之和与全轮真实消耗严格对账，零重复计数）。
5. **每道题的执行时间（分阶段）（`5_question_duration_by_stage`）**：按 `history_build`（原始与均摊）、`retrieval`、`answer`、`judge` 统计每道题各阶段执行耗时与总耗时，以及各阶段均值/P50/P90/最大值。
6. **LLM 缓存与 Embedding 缓存命中率统计（`6_cache_hit_rate_stats`）**：
   - LLM 响应缓存：查库数、命中数、未命中数、绕过数、命中率、上游实发请求、节省请求与节省 Token（总体 + 分 stage + 分 phase + 分数据集）。
   - Embedding 向量缓存：按文本条数命中率（`item_hits / item_lookups`）与按批次整批命中率（`fully_cached_batches / batch_lookups`）、部分命中批数、上游提交文本数（总体 + 分 phase + 分数据集）。

同一天运行多个测试对象/配置组时，额外在 `<MINI8_REPORTS_ROOT>/<YYYY-MM-DD>/` 下生成汇总索引 `daily-suite-index.{json,md}`，直接链接至每个对象的独立报告。

## 目录与核心模块

| 文件 | 职责 |
| --- | --- |
| `daily_suite.yml` | 声明式每日测试矩阵（所有测试对象与配置组、模型/深度/缓存策略） |
| `suite_config.py` | 配置解析与强校验（fail-closed） |
| `daily_runner.py` | 每日编排 CLI（`plan` / `preflight` / `run` / `report`），按日期加锁、共享冻结样本、隔离单对象失败 |
| `daily_report.py` | 固定 6 段单对象报告引擎（兼容 Agent Memory 与竞品，支持离线重建） |
| `response_transport.py` | 共享 SQLite LLM 响应缓存 + Embedding 逐条向量缓存 + `telemetry_scope` + 竞品 `CachedEmbeddingProxy` |
| `run.py` / `launch.py` / `deepseek_worker.py` / `daily_query.py` | 统一配置驱动的 Agent Memory 执行器与 worker（同时覆盖 `baseline` 与 `infer=false` 等配置组） |
| `competitors/memory_run.py` / `competitors/score.py` | 配置驱动的竞品执行与评分（接入共享 Embedding 缓存与分阶段耗时记录，非交互式密钥读取） |
| `daily.sh` | 每日执行薄封装脚本 |
| `schedule_daily.sh` | 每日定时任务配置助手（`cron` / macOS `launchd`） |

## 快速使用

1. 准备本地环境配置（勿提交真实密钥）：

```bash
cp local-mini8/local.env.example local-mini8/local.env
# 在 local-mini8/local.env 中填入 MINI8_PROVIDER_KEY 及本地路径
```

2. 查看当日执行计划（不访问外部服务）：

```bash
bash local-mini8/daily.sh plan
```

3. 运行前只读健康检查：

```bash
bash local-mini8/daily.sh preflight
```

4. 执行当日全套已启用配置组（或按对象/配置组筛选）：

```bash
# 运行 daily_suite.yml 中所有 enabled=true 的测试对象与配置组
bash local-mini8/daily.sh run

# 仅运行指定测试对象或配置组
bash local-mini8/daily.sh run --subject agent_memory --config-group infer_false_keyword_top50
bash local-mini8/daily.sh run --target resurface__default_top50
```

5. 离线重建固定格式报告（无需 API Key 或网络）：

```bash
# 重建单个测试对象的报告
bash local-mini8/daily.sh report --run-dir /path/to/reports/2026-11-30/agent_memory__baseline_top50

# 批量重建某一天所有测试对象的报告及当日索引
bash local-mini8/daily.sh report --date-dir /path/to/reports/2026-11-30
```

6. 配置每日定时运行：

```bash
# 仅预览 cron / launchd 配置（只读）
bash local-mini8/schedule_daily.sh show-cron
bash local-mini8/schedule_daily.sh show-launchd

# macOS 安装 / 查看 / 卸载定时任务（默认每日 02:00，可用 DAILY_SCHEDULE_HOUR/MINUTE 覆盖）
bash local-mini8/schedule_daily.sh install-launchd
bash local-mini8/schedule_daily.sh status
bash local-mini8/schedule_daily.sh uninstall-launchd
```
