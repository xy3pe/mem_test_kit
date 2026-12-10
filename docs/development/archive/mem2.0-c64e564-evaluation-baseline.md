# Mem2.0 c64e564 首轮评测基线

**状态：** aligned
**日期：** 2026-11-17
**用途：** 冻结首轮 JiuwenMemory 事实抽取与双路检索基线，并对齐运行所需的指标和埋点缺口。

## 1. 冻结的评测对象

| 字段 | 值 |
| --- | --- |
| 官方仓库 | `https://gitcode.com/openJiuwen/agent-memory.git` |
| 分支 | `mem2.0` |
| commit | `c64e5644d582cde3381e38c44f1268151c6d9146` |
| commit 时间 | `2026-11-17T17:51:10+08:00` |
| 远端 worktree | `/home/agent-memory/benchmark/locomo/agent-memory-eval-target-c64e564` |
| worktree 状态 | detached HEAD，clean |

该 worktree 是首轮评测的只读代码对象。正式 run 必须记录同一 commit；不能在 campaign 中途跟随
`mem2.0` 新提交。

## 2. 首轮方法配置

### 2.1 构建与检索

| 类别 | 固定配置 |
| --- | --- |
| 抽取方式 | `infer=true`，官方 LLM fact extractor |
| query rewrite | 关闭 |
| 向量索引/召回 | 开启，Milvus |
| 关键词索引/召回 | 开启，Elasticsearch BM25 |
| graph | 关闭 |
| rerank | 关闭 |
| L0/L1 layers | 关闭 |
| fusion | `weighted_rrf`，`k=20`，vector 权重 2，keyword 权重 1 |
| 每路召回预算 | `over_fetch_factor=4`、`over_fetch_floor=60`、`recall_max=200` |
| 最终 recall | `top_k=200`，报告 cutoff 为 10/20/50 |
| embedding | `BAAI/bge-m3`，1024 维 |

首轮只测：

```text
默认事实抽取
  -> Redis 真源
  -> Elasticsearch BM25 关键词索引
  -> Milvus 向量索引
  -> weighted RRF 双路融合
  -> Answer
  -> Judge
```

`layers_index_enabled` 必须显式为 `false`，不能依赖最新 SUT 的默认值。

### 2.2 模型角色

| 业务 stage | 模型 | thinking | reasoning effort | temperature |
| --- | --- | --- | --- | --- |
| extract / dedup / merge 及构建侧 LLM | `Qwen3.8-Flash` | disabled | 空 | SUT 方法配置 |
| query rewrite | `Qwen3.8-Flash` | disabled | 空 | 0；首轮 rewrite 关闭 |
| answer | `GLM-5.2` | disabled | 空 | 0 |
| judge | `GLM-5.2` | disabled | 空 | 0 |

约束：

- `Qwen3.8-Flash` 必须发送 `enable_thinking=false`。
- `GLM-5.2` 必须发送 `extra_body={"thinking":{"type":"disabled"}}`，模型名大小写敏感。
- thinking 关闭时 reasoning effort 必须为空，否则启动预检失败。
- 模型名、thinking 开关和 reasoning effort 都必须进入 method fingerprint。

## 3. 首轮数据与容量

- 默认使用 `daily-v1`：13 个 canonical family 各 30 题，共 390 题。
- 采样配置：`template/evaluation/configs/multi_dataset_sampling.daily.yml`。
- 首轮固定样本 manifest：
  `/Users/flyman/memory_eval/work/daily-sampling/daily-v1/manifest.json`。
- query manifest SHA256：`d9f99b83e642d0e57358d5864cd5650860c7b86332172e8c8e3a3117ba908745`。
- 样本 manifest 的 `selection_digest`：
  `1db7cde0fe5111f1c80b8024770bf0fc5f73a242fa1271ce6265431137b7f23b`。

## 4. 指标口径

### 4.1 覆盖与有效样本

- requested / actual query count，按 source、canonical family、protocol。
- history 数、query 数、answer/judge cutoff 数。
- succeeded / failed / blocked / excluded / quarantined 数。
- 空抽取题数、空 answer 数、parse failure 数、内容安全拒绝数。

### 4.2 检索质量

主指标：

- event `Recall@1/5/10/20/50`。
- event `Hit@1/5/10/20/50`。
- event `nDCG@1/5/10/20/50`。
- event `MRR`。
- session `Recall@1/5/10/20/50`。
- session `enrichment@1/5/10/20/50`。
- evidence-source recall，衡量逻辑答案 source 是否被任一派生 unit 覆盖。
- first relevant event/session rank distribution。
- missing relevant event/session count。

诊断指标：

- `Precision@k`、`MAP`、channel 候选数、channel 错误数。
- keyword-only、vector-only、双路共同命中的占比。
- fusion 后进入 top-k 的 channel 贡献。

### 4.3 Answer / Judge / QA

- Answer 非空率和 answer attempt 成功率。
- Judge score、judge pass rate、QA accuracy。
- 总体、source、canonical family、raw family、protocol、cutoff 分组。
- abstention、contradiction、sensitive、forget、instruction 等风险题型必须单独报告。
- 不得把不同 source 合成一个单一总准确率作为主结论。

### 4.4 构建质量

- source turn、extracted candidate、dedup candidate、persisted MemoryUnit 数。
- created / updated / superseded / noop 决策数。
- empty extraction rate、dedup merge rate、MemoryUnit/event 比率。
- embedding chunk、vector、fulltext document、KV record 数。
- 每个 history 的 build 成功、失败和阻塞状态。

### 4.5 时延

构建侧：

- `sample.ingest` 端到端时延。
- `extract`、`dedup`、`embedding`、`kv_write`、`fulltext_write`、`vector_write` 分阶段时延。
- 每 turn 平均/分位数时延与每 history 总时延。

检索侧：

- `memory_retrieval_e2e_wall_ms`。
- latest SUT trajectory 的 `parse`、keyword `recall`、vector `recall`、`fuse`、`recheck`、
  `rerank`、`threshold`、`disclose`、`rollup`、`secondary_rank`、`expand`。
- 每个 stage 的 count、p50、p95、p99，并按 keyword/vector channel 分开。

模型侧：

- answer、judge、query rewrite 分 stage 时延。
- Gateway admission wait、upstream request time 和业务 attempt total time。

### 4.6 调用、缓存与可靠性

- logical business attempts 和实际 upstream requests。
- extraction/dedup/answer/judge cache hit、miss、bypass。
- 429、quota exceeded、401/403、5xx、timeout、network、empty output、parse failure。
- retry 次数、最终失败类型，以及被业务层吸收的失败。
- token usage 按 stage、模型、source、feature arm 统计。
- Gateway inflight、queue depth、key pool active/cooling/quota state。

## 5. 当前埋点状态

### 5.1 已可复用

- `mem2.0@c64e5644` 的 `MemoryAPI.search(..., with_trajectory=True)` 已返回结构化
  `TrajectoryStep`，包含 stage、channel、候选数和耗时。
- 当前 `SUTAdapter` 已请求 trajectory，并将其写入 retrieval observation 和 stage artifact。
- 当前 observer 已覆盖 `extract`、`dedup`、`index_write` 粗粒度和检索 trajectory。
- business model audit 已覆盖 model、prompt hash、usage、failure、cache 和 session provenance。
- Gateway audit 已覆盖 upstream、429、quota、admission 和 cache。

### 5.2 首轮前需要补齐

1. 构建侧 embedding、keyword index 和 vector index 目前只汇总在 `index_write`，需要拆出独立时延
   和对象计数。
2. `perf_metrics` 目前按 `step.stage` 聚合；keyword 和 vector 都叫 `recall`，会丢 channel 维度。
   需要按 `(stage, channel)` 聚合。
3. 构建侧还缺 empty extraction、dedup decision rate 和每 history build 分阶段汇总。
4. canonical reporter 需要接收上述构建和 retrieval 分阶段观测，输出 count/mean/p50/p95/p99。
5. 首轮 smoke 必须断言 keyword 与 vector 两路都实际产生请求和候选，不能只看融合后非空。
6. 首轮 smoke 必须断言 `Qwen3.8-Flash` thinking disabled、`GLM-5.2` thinking disabled，并且
   answer/judge 返回非空正文。

## 6. 首轮启动门禁

- 正式 host 的 `FORMAL_BASE_COMMIT` 等于 `c64e5644d582cde3381e38c44f1268151c6d9146`。
- `infer=true`、`layers_index_enabled=false`、`graph_enabled=false`、`rerank_enabled=false`、
  `QUERY_REWRITE_ENABLED=false`。
- `vector_enabled=true`，且 keyword/vector 两路 smoke 都有实际请求。
- 两类模型 no-thinking 探测通过，reasoning effort 为空。
- 构建和检索指标 artifact 可生成，缺指标时 fail closed。
- method fingerprint 与 daily selection digest 均可复算。

当前仅完成 SUT 冻结和指标对齐，尚未启动首轮 run。
