# Phase 31: 多数据集 Cache、Metrics、Reporter 与 Campaign

状态：implemented（2026-11-12）

## 1. 权威上下文

- 路线图：`docs/development/new-evaluation-system-implementation-roadmap.md` Phase 31。
- 架构：`docs/architecture/longmemeval-final-architecture.md` 5.7、5.8、8.2、11.3。
- 前置：Phase 25-30 canonical bundle、protocol、scheduler、observer 和 data governance。

## 2. 目标与不变量

目标：

- 提供可复算的多数据集 query 结果报告。
- 统一输出 retrieval、session、QA、cache/usage、latency、failure 和 selection diagnostics。
- 报告按 `source_id + canonical_family + protocol + raw_family + top_k + feature_arm` 隔离。
- 复用现有 Gateway cache metrics 和 Campaign admission，不新增服务。

不变量：

- cache 身份仍由 Gateway 完整 canonical request key 决定；reporter 不计算 cache key。
- 不同 source/run/arm 不合并成一个总准确率。
- formal、probe、replay 和 excluded/quarantine 结果不可混为成功样本。
- report 是 artifact 派生视图，不是新的状态真源。
- cache hit 只来自 business `cache_status=hit` 或 gateway counter，不通过 upstream request 推断。

非目标：

- 不实现新 cache。
- 不修改 Gateway 缓存协议。
- 不启动 daily/shard/release，也不自动删除 memory store。

## 3. 当前事实

- `metrics/ir_metrics.py` 已有 event/unit 级 Recall、MRR、nDCG、MAP。
- `control/audit_observability.py` 已有 business cache/status 与 Gateway request counter 聚合。
- `control/campaign.py` 已有限制 active run/worker 的确定性计划。
- `SelectedBenchmarkBundle.diagnostics` 已包含 quota/history reuse 诊断。
- 缺少面向 canonical query 的统一 report schema、分组、session enrichment 和 artifact writer。

## 4. 设计与契约

### 4.1 Query result schema

新增 `metrics/evaluation_report.py`：

```text
QueryEvaluation
  query_id
  source_id
  history_id
  canonical_family
  raw_family
  protocol_id
  context_profile_id
  feature_arm
  top_k
  status: succeeded|failed|blocked|excluded|quarantined
  ranked_event_ids
  relevant_event_ids
  returned_session_ids
  gold_session_ids
  answer_score
  judge_score
  judge_passed
  cache_status
  prompt_tokens
  completion_tokens
  upstream_requests
  latency_ms
  metrics
```

`returned_session_ids` 与 `ranked_event_ids` 对齐；一个 event 可映射多个 session。

### 4.2 Metrics

- event relevance：Recall@1/5/10/20/50、Hit@k、MRR、nDCG@k。
- session relevance：Recall@k、first relevant session rank、rank distribution。
- session enrichment：top-k 返回 item 中来自 gold session 的比例。
- answer/judge：mean score 和 pass rate。
- cache/usage：hit/miss/bypass rate、prompt/completion tokens。
- latency：count/avg/p50/p95/p99。
- status：succeeded/failed/blocked/excluded/quarantined。

空标注不伪造成零分：对应指标为 `null`，同时记录 graded count。

### 4.3 分组与 diagnostics

`build_evaluation_report(evaluations, selections=(), campaign=None, extra=None)` 输出：

```text
schema_version
report_kind
source_id
source_version
mapping_version
context_profile
selections[source_id].diagnostics
campaign
overall_status_counts
groups[
  grouping dimensions
  metrics
  status_counts
]
```

分组固定包含 source、family、protocol、raw family、top_k、feature arm。`campaign` 只携带 run/cache/gateway
身份，不改变 group 维度。excluded/quarantine 不进入 QA 均值，但必须出现在 status counts。

### 4.4 Artifact writer

`write_evaluation_report(report, output_dir)` 原子写入：

```text
report.json
report.md
```

Markdown 是派生视图；JSON 是机器读取真源。

### 4.5 身份与 fingerprint

report 不改变 method fingerprint。report schema version 和 report artifact hash 进入发布清单；cache/key/worker
仍属于 runtime，不进入 fingerprint。

### 4.6 配置和热更新

不新增热更新字段。top_k、feature arm 和 protocol 从评估输入显式传入。

### 4.7 错误、重试和超时

reporter 是纯离线聚合，不重试模型或网络。输入 schema 错误 fail closed。缺失可选 metrics 保持 null 并
记录 graded count。

### 4.8 状态、事务和恢复

report 从不可变 query/artifact 输入重算；不读写 scheduler 状态。输出文件使用临时文件 + fsync +
原子 rename。重算可覆盖派生报告，不修改源 artifact。

### 4.9 迁移和删除

不新增第二条报告状态路径。旧 LongMemEval `stage_summary.json` 保持兼容读取，但新 canonical report
只使用本 Phase schema。旧 `locomo_adapter` 的删除依赖 launcher migration，不能在 canonical launcher 尚未切换时
删除；由 Phase 33 正式切换后删除。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/metrics/evaluation_report.py` | schema、指标、分组、JSON/Markdown writer |
| 新增 | `template/evaluation/configs/multi_dataset_sampling.daily.yml` | 冻结 13 family daily 采样配额和最小 profile |
| 新增 | `docs/development/daily-multi-dataset-sampling.md` | daily 分配规则、Source 总量和固定 selection key |
| 修改 | `template/evaluation/metrics/__init__.py` | 导出 reporter |
| 修改 | `template/evaluation/metrics/AGENTS.md` | 报告隔离和派生视图边界 |
| 新增 | `tests/unit/evaluation/metrics/test_evaluation_report.py` | 多 source 隔离、IR/session/QA/cache 统计 |
| 修改 | `docs/development/new-evaluation-system-implementation-roadmap.md` | Phase 30/31 状态和下一步 |

## 6. 实施步骤

1. 先写多 source/arm 不混合、空标注、status 隔离和原子 writer 测试。
2. 实现纯 reporter。
3. 复用现有 `campaign` 和 `SelectedBenchmarkBundle` diagnostics，不新增 service。
4. 运行 Phase 31 定向测试和 Phase 25-30 相关最小回归。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| 多 source/family/arm 不混合 | unit | `uv_test python -m unittest tests.unit.evaluation.metrics.test_evaluation_report -v` | 纯分组函数可精确验证 |
| excluded/quarantine 不进正式均值 | unit | 同上 | status 语义是纯聚合逻辑 |
| cache/usage 与 IR/session 指标 | unit | 同上 | 输入为审计记录投影 |
| JSON/Markdown 原子输出 | unit | 同上 | 临时目录验证文件/hash |

Phase 收尾验证：

```bash
uv_test python -m unittest tests.unit.evaluation.metrics.test_evaluation_report -v
```

## 8. 验收与回滚

- 行为验收：一份 report 可按 source/family/protocol/topK/arm 独立读取分数和 counts。
- 数据验收：report 包含 selection diagnostics、cache/usage、latency、excluded/quarantine。
- 性能验收：不适用。
- 回滚：停止使用 reporter 输出，保留原始 query/audit artifact；不影响 Gateway 或 run。

## 9. 风险与未决事项

- 风险：现有运行结果 schema 与 canonical `QueryEvaluation` 尚需装配层转换；本 Phase 提供纯 reporter，真实
  launcher 转换在 Phase 33 接入。
- 未决事项：无。

## 10. 实施结果

- 状态：implemented。
- 实际偏离：多数据集 diagnostics 使用 `selections` 序列按 `source_id` 隔离，避免一个 report 只能绑定单个 source。
- 测试结果：reporter 定向 3 项通过；另外 benchmark 16 项、contracts 18 项、Phase 27/protocol 8 项回归通过。
- 遗留项：真实 launcher 到 canonical `QueryEvaluation` 的转换和三类数据集远端 smoke 留给 Phase 33；本 Phase
  交付的是可复算 reporter 和 artifact writer。
