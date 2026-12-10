# Phase 14: LoCoMo Gateway 与 Response Cache 接入

状态：validated（2026-10-29；本地回归和远端真实 provider 小切片全链路仿真通过）

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.2 节（分层职责）、
  第 4.4 节（LLM 请求路径）、第 4.6 节（Embedding Gateway）、第 4.7 节（错误与重试）、
  第 5.7 节（extraction response cache）和第 8 节（可观测性）。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` Phase 2、3、4。
- 工程结构：`docs/architecture/engineering-structure.md` 第 3、4、5、8 节。
- 前置能力：
  - Phase 2：`evaluation.model_access` 的显式 stage、业务 attempt 和有界重试。
  - Phase 3：`gateway` 的 LLM/embedding 双进程、key pool、全局并发和 RPM/TPM 准入。
  - Phase 4：`extract-v1`、`dedup-single-v1`、`dedup-batch-v1` LLM response cache。
  - Phase 11：无缓存 `query_rewrite` stage。
  - Phase 13：Answer/Judge 独立模型和 thinking 控制。

本 Phase 把这些通用能力接到 LoCoMo 现有测评，不重新定义 LongMemEval 方法。

## 2. 目标与不变量

### 2.1 目标

新增一个独立的 LoCoMo Gateway runner，在不修改现有
`locomo/test_locomo_v5.py` 的前提下，将以下调用全部改为经过本地 Gateway：

```text
LoCoMo SUT extraction -> LLMStage.EXTRACT -> extract-v1 -> LLM Gateway
LoCoMo SUT dedup      -> LLMStage.DEDUP_* -> dedup-*-v1 -> LLM Gateway
LoCoMo SUT merge      -> LLMStage.MERGE -> bypass -> LLM Gateway
Query rewrite         -> LLMStage.QUERY_REWRITE -> bypass -> LLM Gateway
Answer                -> LLMStage.ANSWER -> bypass -> LLM Gateway
Judge                 -> LLMStage.JUDGE -> bypass -> LLM Gateway
Embedding             -> Embedding Gateway admission -> upstream
```

实现后先运行隔离的 LoCoMo 全链路仿真，再允许按用户明确指令启动 conversation 0/1 正式测评。
本 Phase 不启动正式测评。

### 2.2 必须保持的不变量

- 原 `locomo/test_locomo_v5.py` 文件内容不变，继续作为基线 runner 和方法参照。
- LoCoMo 的数据集、session/turn 顺序、题目、speaker 替换、`RAW_FALLBACK`、
  `RAW_ALWAYS`、`DATE_PREFIX`、cutoff、recall 深度、answer/judge prompt 和统计口径保持原样。
- 抽取、dedup、merge、query rewrite、answer、judge 的 stage 由业务装配显式指定，不从 prompt 推断。
- 一个 business attempt 只发一次本地 Gateway 请求；一个 Gateway 请求最多一次 upstream 请求。
- SDK `max_retries` 固定为 0；SUT operator 的网络 attempt 固定为 1；SDK、operator、脚本 patch
  不得再形成隐藏重试叠乘。
- Gateway 不读取 prompt、不判断 LoCoMo stage、不修改模型参数或 payload。
- 只有 `EXTRACT`、`DEDUP_SINGLE`、`DEDUP_BATCH` 发送非空 cache profile。
- `MERGE`、`QUERY_REWRITE`、`ANSWER`、`JUDGE` 和 embedding 始终 bypass response cache。
- Embedding 复用 Gateway 的认证、准入、key 生命周期、RPM/TPM 和单次转发；本 Phase 不增加
  embedding response cache。
- `CONCURRENCY` 仍是 LoCoMo conversation 外层并发；LLM/embedding Gateway global concurrency
  是独立 runtime policy。二者分别记录，不能互相冒充。
- 现有 Redis、Elasticsearch、Milvus 和 LLM/embedding cache 数据不得被本 Phase 的代码自动删除。
- API key、local token、完整 prompt、完整 response 和密钥文件内容不进入 Git、run metadata 或日志。
- Gateway 与 cache runtime 文件权限为目录 `0700`、文件 `0600`。

### 2.3 非目标

- 不修改或迁移 `test_locomo_v5.py`、`test_locomo_v5_query_rewrite.py` 或
  `test_locomo_v5_glm52_nothink.py`。
- 不把 LoCoMo 改写成 `SamplePipeline` 的一题一 sample 模型；当前 pipeline 要求每个 sample
  恰好一个 query，不能直接承载 LoCoMo 的 conversation 多题结构。
- 不把 LoCoMo 接入 `EvalHarness.no_source_extraction()`；该模式改变源消息保留语义。
- 不缓存 answer、judge、query rewrite、merge 或 embedding response。
- 不新增 `locomo-extract-v1` profile；先验证现有 `extract-v1` 与真实 LoCoMo payload 兼容。
- 不自动清理 Redis scope、ES 文档、Milvus collection/entities、Gateway cache、日志或 run artifact。
- 不实现正式 RunStore Stage DAG、断点续跑或 Campaign；该部分可作为后续 Phase。
- 不启动、停止、恢复或重配任何远端 run。

## 3. 当前事实

### 3.1 LoCoMo 调用链

当前入口：

```text
locomo/test_locomo_v5.py
-> Config.from_dict(locomo/config.yml memory_api)
-> jiuwen_memory.api.assemble
-> OpenAILLM / OpenAIEmbedder
-> provider upstream
```

当前脚本行为：

- `CONV_IDS=0,1` 精确选择 conversation 0 和 1。
- `CONCURRENCY` 通过 `ThreadPoolExecutor` 控制 conversation 并发；每个 conversation 内 QA/cutoff 串行。
- `test_locomo_v5.py::_patched_openai_chat` 对全部 `OpenAILLM.chat` 调用固定执行 1 次正常请求
  加最多 3 次瞬态重试。
- `OpenAILLM` 和 `OpenAIEmbedder` 的 SDK `max_retries` 默认读取 SUT 配置；当前 SUT 默认值为 0，
  但仍必须在 LoCoMo 配置中显式固定。
- `ExtractorImpl`、`LLMClassifier`、`LLMAbstractor`、`LLMAssociator` 默认各最多 3 次 attempt；
  `LLMLayerAnnotator`、`LLMRouter`、schema merge 等也有独立 attempt 参数。
- `SKIP_WRITE=1` 复用已有后端记忆；`SCOPE_TAG` 必须指向实际写入 scope。
- 当前 conversation 0 有 152 道可评题，conversation 1 有 81 道，共 233 道。
- 历史 conversation 0/1 基线 scope 示例为 `locomo-infer-conv01-glm53-e685df6`；代码和文档不得写死
  为默认值，运行时必须显式传入。

当前 SUT 写入链路：

```text
MemoryAPI.add(infer=true)
-> OrchestratingEvolver EXTRACT
-> ExtractorImpl extraction
-> dedup batch
-> update 时可能 merge
-> Redis / Elasticsearch / Milvus
```

普通 EXTRACT 路径通常不触发 abstractor、associator 或 classifier；但配置仍必须固定这些算子的
attempt 为 1，因为它们可能由 update、layer 或显式路径调用。

### 3.2 可复用能力

直接复用，不重写协议：

```text
template/gateway/
template/evaluation/model_access/
```

复用内容：

- LLM/embedding 单次透明转发。
- LLM global concurrency、per-key inflight、RPM 和 quota/cooling 生命周期。
- Embedding global concurrency、per-key inflight、RPM/TPM 和 cooling 生命周期。
- SQLite/WAL LLM response cache、reader pool、单 writer 和 queue drain。
- `extract-v1` 结构性 UUID 规范化和 response source-id 恢复。
- `LLMAdapter`、`EmbeddingAdapter`、`LLMCall`、`EmbeddingCall`。
- `LLMStage`、cache-profile allowlist 和 `evaluation_llm`/`evaluation_embedding` producer target。
- `orchestrating_evaluation` evolver 的 dedup single/batch/merge 分流。

不得复用：

- LongMemEval nightly launcher 的 sample list、LongMemEval Stage DAG、RunStore 状态机和
  `EvalHarness.no_source_extraction()`。
- LongMemEval cache path；LoCoMo 必须使用独立 SQLite 文件。
- `test_locomo_v5.py` 内的直接 provider 地址、key 或脚本级 4 次重试。

### 3.3 Cache profile 兼容性

当前 LoCoMo SUT extraction user prompt 结构：

```text
observation_date: YYYY-MM-DD
[ID: <uuid>]
<content>
...
```

extraction response 的 `source_id` 指回上述 UUID。该结构与 `extract-v1` 的 user-role
`[ID: <uuid>]` marker 规范化一致，但必须由真实 Locomo capture fixture 验证：

1. 实际 extraction response 可通过 `validate_and_normalize_response()`。
2. 冷请求为 miss 且写 cache。
3. 只替换 UUID 的等价请求可 warm hit。
4. 更换 `observation_date`、content、recent context、related memories、model、reasoning、
   temperature 或 max-token 语义任一输入必定 miss。
5. system prompt 中的示例 UUID 不被规范化。

在该 fixture 通过前，不得把 cache 命中率作为已实现事实。

## 4. 设计与契约

### 4.1 运行拓扑

```text
locomo/test_locomo_gateway_v1.py
-> evaluation.model_access.sut_integration
-> LoCoMo config with evaluation targets
-> jiuwen_memory.api.assemble
-> evaluation.model_access.LLMAdapter / EmbeddingAdapter
-> local LLM Gateway / Embedding Gateway
-> upstream provider
```

Answer/Judge 不由 SUT 共享 LLM 提供。新 runner 提供 `LoCoMoQAFacade`，根据显式 phase context
调用两个独立 adapter：

```text
phase=generate -> LLMAdapter(stage=ANSWER)
phase=validate -> LLMAdapter(stage=JUDGE)
其他 QA phase -> fail closed
```

该 facade 只负责 QA 阶段分派和旧 metrics 计数，不根据 prompt 内容判断 stage。

### 4.2 新 runner

新增 `locomo/test_locomo_gateway_v1.py`，职责：

1. 在任何 LoCoMo import 之前设置 `CONFIG_FILE=locomo/config.locomo_gateway.yml`。
2. import `evaluation.model_access.sut_integration` 完成 producer 注册。
3. import 原 `test_locomo_v5.py`，复用其数据读取、写路径、QA、cutoff 和报告逻辑。
4. 用 `LoCoMoQAFacade` 替换该模块在内存中的 `OpenAILLM` 构造入口；不修改源文件。
5. 保持 `test_locomo_v5.py` 的所有环境变量语义。
6. 在 `main()` 前后采集 Gateway `/metrics`、audit 摘要和 run metadata。
7. 将 cache、attempt、admission、upstream 和 stage 汇总写入
   `gateway_run_summary.json` 与 `run_meta.json` 的独立 `gateway` 段。

禁止在 wrapper 中修改 base 模块的业务函数、prompt、数据集或结果口径。允许替换的唯一对象是
Answer/Judge 的模型构造入口。

### 4.3 Gateway 数据路径

运行时目录固定以 LoCoMo 为边界：

```text
/home/agent-memory/cache/memory_eval/locomo/runtime/
/home/agent-memory/cache/memory_eval/locomo/llm-response-v1/cache.sqlite3
/home/agent-memory/cache/memory_eval/locomo/logs/
```

具体 run 的 PID、Gateway config、manifest、state、audit 和 log 放在该 run 的
`locomo/runs/<timestamp>_<tag>/runtime/` 下；cache SQLite 跨 run 复用上面的固定路径。
不得复用 LongMemEval 的 `llm-response-v1/cache.sqlite3`。

### 4.4 Stage 与 cache profile

| 业务调用 | `LLMStage` | cache profile | provider |
| --- | --- | --- | --- |
| Extractor | `extract` | `extract-v1` | `evaluation_llm` |
| Dedup single | `dedup.single` | `dedup-single-v1` | `evaluation_llm` |
| Dedup batch | `dedup.batch` | `dedup-batch-v1` | `evaluation_llm` |
| Merge | `merge` | 空 | `evaluation_llm` |
| Query rewrite | `query_rewrite` | 空 | `evaluation_llm` |
| Answer | `answer` | 空 | `evaluation_llm` |
| Judge | `judge` | 空 | `evaluation_llm` |
| Embedding | `embedding` | 不适用 | `evaluation_embedding` |

Gateway cache mode：

- baseline/正式比较：`read-write-required`。
- 临时诊断：`read-only`，仅用于已存在 cache。
- 关闭：`bypass`，仍需 drain 后重启 LLM Gateway。
- 不自动切换 mode，不热修改 cache path。

### 4.5 配置

新增 `locomo/config.locomo_gateway.yml`，以当前 `locomo/config.yml` 为基线，只改变模型接入和
retry 边界。关键字段：

本次目标接线固定为：

- LLM upstream 使用 `http://azpro.xunxkj.cn`；key 只由 `0600` 运行时文件提供。
- extract、dedup、merge 使用 `glm-5.3`；extract reasoning 为 `low`，thinking 由
  `EXTRACT_THINKING_ENABLED` 显式控制。
- Answer/Judge 使用 `glm-5.3`；未设置 reasoning 时沿用旧 LoCoMo 的 `low` 默认，thinking 保持原
  环境配置，不另造一套语义。
- Embedding provider、模型、维度和批次保持原 LoCoMo 配置，仅把传输边界改为 Embedding Gateway。
- query rewrite 在本 Phase 默认不启用；`rewrite` stage 已接好，后续只切换既有配置开关。

```yaml
globals:
  llm_model: "${LOCOMO_LLM_MODEL}"
  llm_base_url: "http://127.0.0.1:${LOCOMO_LLM_GATEWAY_PORT}/v1"
  llm_api_key: "mem2-extract"
  llm_max_retries: 0
  embedder_model: "${LOCOMO_EMBED_MODEL}"
  embedder_base_url: "http://127.0.0.1:${LOCOMO_EMBED_GATEWAY_PORT}/v1"
  embedder_api_key: "mem2-local"
  embedder_max_retries: 0
  embedder_send_dimensions: false
  construction_llm_max_attempts: 4
  construction_llm_deadline_seconds: 1800
  construction_llm_attempt_timeout_seconds: 600
  construction_llm_backoff_seconds: [1, 2, 4, 8]
  qa_llm_max_attempts: 6
  qa_llm_deadline_seconds: 1800
  qa_llm_attempt_timeout_seconds: 120
  qa_llm_backoff_seconds: [1, 2, 4, 8]
  query_rewrite_llm_max_attempts: 1
  query_rewrite_llm_deadline_seconds: 60
  query_rewrite_llm_attempt_timeout_seconds: 30
  query_rewrite_llm_backoff_seconds: [0]
  embedding_max_attempts: 4
  embedding_deadline_seconds: 900
  embedding_attempt_timeout_seconds: 300
  embedding_backoff_seconds: [1, 2, 4, 8]
```

默认 attempt 数值先保持 LongMemEval 的现有 policy；LoCoMo 正式 A/B 若要改 attempt 数，必须作为
独立方法/runtime 决策记录，不能在本 Phase 静默改变。

`llm` 实例：

```yaml
llm:
  default: {target: evaluation_llm, params: {stage: extract}}
  extract: {target: evaluation_llm, params: {stage: extract}}
  abstract: {target: evaluation_llm, params: {stage: extract}}
  associate: {target: evaluation_llm, params: {stage: extract}}
  classify: {target: evaluation_llm, params: {stage: extract}}
  dedup: {target: evaluation_llm, params: {stage: dedup.single}}
  dedup_batch: {target: evaluation_llm, params: {stage: dedup.batch}}
  merge: {target: evaluation_llm, params: {stage: merge}}
  rewrite: {target: evaluation_llm, params: {stage: query_rewrite}}
embedder:
  default: {target: evaluation_embedding}
```

算子 attempt 固定：

```yaml
extractor.params.extractor_max_attempts: 1
abstractor.params.abstractor_max_attempts: 1
associator.params.associator_max_attempts: 1
classifier.params.classifier_max_attempts: 1
evolver.params.target: orchestrating_evaluation
layer_annotator.params.layer_annotator_max_attempts: 1   # 如启用
router.params.router_max_attempts: 1                     # 如启用
```

未启用的算子不创建空实例；若后续开启新的 LLM 算子，必须在同一变更中将其内部 attempt 固定为 1，
否则阻止启动。

环境变量：

```text
LOCOMO_LLM_MODEL
LOCOMO_LLM_GATEWAY_PORT
LOCOMO_LLM_UPSTREAM_URL
LOCOMO_LLM_KEY_FILE
LOCOMO_LLM_GLOBAL_CONCURRENCY
LOCOMO_LLM_MAX_INFLIGHT_PER_KEY
LOCOMO_LLM_RPM_LIMIT
LOCOMO_LLM_RATE_LIMIT_COOLDOWN_SECONDS
LOCOMO_LLM_QUOTA_RESET_TIME
LOCOMO_LLM_QUOTA_RESET_TIMEZONE
LOCOMO_LLM_QUOTA_FALLBACK_PROBE_INTERVAL_SECONDS
LOCOMO_EMBED_MODEL
LOCOMO_EMBED_GATEWAY_PORT
LOCOMO_EMBED_UPSTREAM_URL
LOCOMO_EMBED_KEY_FILE
LOCOMO_EMBED_GLOBAL_CONCURRENCY
LOCOMO_EMBED_MAX_INFLIGHT_PER_KEY
LOCOMO_EMBED_RPM_LIMIT
LOCOMO_EMBED_TPM_LIMIT
LOCOMO_EMBED_RATE_LIMIT_SCOPE
LOCOMO_EMBED_RATE_LIMIT_COOLDOWN_SECONDS
LOCOMO_CACHE_MODE
LOCOMO_CACHE_PATH
LOCOMO_CACHE_READER_CONNECTIONS
LOCOMO_CACHE_WRITER_QUEUE_SIZE
LOCOMO_CACHE_ZLIB_LEVEL
LOCOMO_CACHE_BUSY_TIMEOUT_MS
LOCOMO_CACHE_WRITE_WAIT_SECONDS
CONCURRENCY
EXTRACT_REASONING_EFFORT
EXTRACT_THINKING_ENABLED
ANSWER_JUDGE_REASONING_EFFORT
ANSWER_JUDGE_THINKING_ENABLED
LLM_TIMEOUT
CONV_IDS
SCOPE_TAG
SKIP_WRITE
```

key file、local token 和 upstream URL 只由运行时 launcher 读取并写入 `0600` 配置；YAML 只出现
local bearer 占位值，不出现上游 key。

### 4.6 重试和超时

最终边界：

```text
SUT operator attempt = 1
-> LLMAdapter business attempt (bounded)
-> one local Gateway request
-> zero upstream on cache hit; otherwise at most one upstream
```

- `OpenAILLM`/`OpenAIEmbedder` 不再出现在新 runner 的正式模型路径。
- 旧脚本 patch 的固定 4 次重试不得作用于 `LLMAdapter`。
- Gateway 不重试。
- SDK 和 SUT operator 重试为 0/1。
- Answer/Judge business attempt 使用 `qa_llm_*` policy；extract/dedup/merge 使用
  `construction_llm_*`；query rewrite 使用 `query_rewrite_llm_*`。
- `LLM_TIMEOUT` 继续控制 LoCoMo 的 answer/judge attempt timeout；默认保持 120 秒。
- embedding attempt 只由 `EmbeddingCall` 执行，Gateway 不补重试。

### 4.7 并发和配额

两套并发必须独立记录：

```text
LoCoMo CONCURRENCY = conversation worker 数
LLM Gateway max_upstream_concurrency = 所有 LoCoMo worker 共享的 LLM 上游并发
Embedding Gateway max_upstream_concurrency = 所有 worker 共享的 embedding 上游并发
```

- conversation worker 不绑定 key。
- LLM 和 embedding key pool、inflight、RPM/TPM、cooling、state 完全独立。
- cache hit 不获取 key、不等待 admission、不占 RPM/TPM。
- `run_meta.json` 同时记录 conversation 并发和两个 Gateway 的 policy revision。
- 只改变并发、key 或 cache reader 不改变 dataset/method 语义。

### 4.8 Prompt 和 stage 审计

`LME_CLIENT_API_AUDIT_PATH` 指向当前 run：

```text
locomo/runs/<run>/model_access_api_audit.jsonl
```

每行至少记录：

- run/tag/scope/conversation/QA/seed/write id。
- stage、logical request id、business attempt id。
- model、reasoning effort、temperature、max-token 语义。
- input/component hashes、response hash、finish reason、usage。
- cache status、key opaque id/state、scheduler reason、admission wait、upstream elapsed。

不记录完整 prompt/response，除非显式启用 `MODEL_IO_CAPTURE_*` 且限定到 diagnostics 文件。
`model_io_capture` 只用于仿真 fixture 和故障诊断，有数量和字节上限，不改变响应或 retry。

### 4.9 身份与 fingerprint

本 Phase 在现有 `test_locomo_v5.py` 方法之外只改变模型接入。LoCoMo run metadata 至少记录：

```text
dataset_sha256
git_commit
config_snapshot_sha256
conversation_ids
question_counts
scope_tag
skip_write
raw_fallback
raw_always
date_prefix
extract_reasoning_effort
answer_judge_reasoning_effort
answer_judge_thinking_enabled
models and generation parameters
cache_mode/profile_schema
gateway deployment/policy revisions
```

方法语义变化必须能区分：

- model、prompt、reasoning、thinking、sampling、cutoff、dataset。
- query rewrite enabled。
- RAW_FALLBACK/RAW_ALWAYS/DATE_PREFIX。
- conversation/session/turn/QA selection。

以下只进入 deployment/runtime policy：

- upstream URL、key、key pool。
- Gateway port、concurrency、RPM/TPM、cooldown。
- cache path、reader count、writer queue。
- PID、state、logs、admission waits。

### 4.10 数据保留

- 正式测评默认复用 `/home/agent-memory/cache/memory_eval/locomo/llm-response-v1/cache.sqlite3`；
  可通过 `LOCOMO_CACHE_PATH` 指定其他 LoCoMo 独立路径，但不得指向 LongMemEval cache。
- 仿真 cache 固定在本次仿真目录的
  `<simulation-run>/cache/llm-response-v1/cache.sqlite3`。仿真启动器忽略外部
  `LOCOMO_CACHE_PATH`，防止诊断写入正式 cache。
- 仿真使用唯一 `RUN_TAG`/`SCOPE_TAG`，例如 `gateway-sim-<timestamp>`。
- 仿真完成后保留 Redis scope、ES 文档和 Milvus entities，供复盘。
- 不删除现有 conversation 0/1 scope，不重建 collection/index。
- 人工清理必须另走 memory-store inventory/active-consumer 检查，不属于本 Phase。
- 正式 cache SQLite 首次创建后跨 run 保留；仿真 cache 按 simulation run 保留。两者都不得因为
  simulation 或 benchmark 结束而自动清空。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `docs/development/phase-14-locomo-gateway-cache.md` | 本 Phase 契约、验证和完成记录 |
| 复用 | `template/gateway/` | 原样作为 LoCoMo LLM/embedding Gateway |
| 复用 | `template/evaluation/model_access/` | stage、attempt、adapter、capture 和 SUT target |
| 新增 | `template/evaluation/model_access/locomo_qa.py` | Answer/Judge 显式 stage facade 和配置装配 |
| 新增 | `template/locomo/test_locomo_gateway_v1.py` | 部署后对应 `locomo/test_locomo_gateway_v1.py`，复用原 runner |
| 新增 | `template/locomo/config.locomo_gateway.yml` | 部署后对应 `locomo/config.locomo_gateway.yml` |
| 新增 | `template/locomo/runner.py` | stage 预检、Answer/Judge factory、Gateway 生命周期组合和审计汇总 |
| 新增 | `template/locomo/gateway_runtime.py` | 本 run 的 Gateway 启停、health、metrics 和 manifest |
| 新增 | `template/locomo/cache_probe.py` | 回放 capture 并验证 warm cache hit |
| 新增 | `template/locomo/gateway_simulation.py` | 强制隔离小切片 scope、preflight、evidence 验收 |
| 新增 | `template/locomo/AGENTS.md` | LoCoMo overlay 边界和禁止项 |
| 新增 | `tests/unit/evaluation/control/test_locomo_gateway_runner.py` | stage 装配、QA facade、配置和 retry 契约 |
| 新增 | `tests/unit/evaluation/model_access/test_locomo_qa_facade.py` | generate/validate 到 Answer/Judge 的分派契约 |
| 新增 | `tests/unit/gateway/test_locomo_runtime.py` | LoCoMo cache 隔离、key 权限和 endpoint 规则 |
| 新增 | `tests/unit/gateway/test_locomo_simulation.py` | 仿真环境、preflight 和 artifact 验收 |
| 新增 | `tests/integration/gateway/test_locomo_cache_fixture.py` | 真实 LoCoMo extract payload 的 profile fixture、UUID 恢复和 context miss |
| 新增 | `tests/e2e/locomo/test_locomo_gateway_chain.py` | adapter + 双 Gateway + fake upstream 的真实 HTTP 边界 |
| 修改 | `README.md` | LoCoMo Gateway 的运行、仿真、cache 和数据保留入口 |

不修改：

```text
locomo/test_locomo_v5.py
locomo/test_locomo_v5_query_rewrite.py
locomo/test_locomo_v5_glm52_nothink.py
locomo/config.yml
locomo/config.query_rewrite.yml
```

### 5.1 部署映射

目标机 LoCoMo 仓库根目录：

```text
gateway/                         <- template/gateway/
evaluation/model_access/         <- template/evaluation/model_access/
locomo/test_locomo_gateway_v1.py
locomo/config.locomo_gateway.yml
locomo/gateway_runtime.py
locomo/cache_probe.py
locomo/gateway_simulation.py
locomo/AGENTS.md                <- template/locomo/AGENTS.md
```

不得把 Gateway 或 model_access 写回 `jiuwen_memory/` 内核源码目录。

## 6. 实施步骤

1. **先补失败测试**
   - Runner 构造 QA facade 时，answer 和 judge 必须是不同 `LLMStage`。
   - extract/dedup/merge/query rewrite 的 stage/profile 映射必须精确。
   - `OpenAILLM`/`OpenAIEmbedder` 不得出现在正式模型路径。
   - SDK `max_retries=0`，所有已装配 operator max attempt 为 1。
   - 相同 LoCoMo extraction payload 只替换 UUID 时 cache key 相同；context/date/model 改变时不同。

2. **构造当前 SUT fixture**
   - 用 fake upstream 回放一个结构化 extraction response。
   - fixture 必须包含 `[ID: ...]`、`source_id`、`observation_date` 和 actual system/user role 布局。
   - 扩展为带 recent context 和 related memories 的 miss fixture。
   - 验证 `validate_and_normalize_response()` 接受真实 response；若拒绝，停止实现并先修订 profile 契约。

3. **接入 model_access**
   - 将通用 `template/gateway/` 和 `template/evaluation/model_access/` 部署到 LoCoMo 根目录。
   - 使用 `evaluation_llm` 和 `evaluation_embedding` producer。
   - 使用 `orchestrating_evaluation` evolver。
   - 固化所有 SUT operator attempt 为 1。

4. **实现 LoCoMo QA facade**
   - Answer/Judge 分别构造 adapter。
   - 按 base runner 的 `generate`/`validate` phase 分派。
   - 保持 temperature、max tokens、reasoning/thinking 和旧 token metrics 口径。
   - 未知 phase 必须抛错，不允许默认落到 answer 或 judge。

5. **实现 Gateway runtime**
   - 生成独立 LLM/embedding config 和 manifest。
   - 启动两个 listener，等待 health。
   - 校验 config revision、upstream URL、cache mode/path、global concurrency 和 key permissions。
   - 采集 `/metrics` 和 audit 摘要。
   - 结束时只 drain/stop 本 run 启动的进程，不删除 cache 或 memory store。

6. **实现隔离全链路仿真**
   - 使用 fake upstream 跑本地自动测试。
   - 使用真实 provider 时，选择一个唯一的 `RUN_TAG`/`SCOPE_TAG`。
   - 先 cold write，确认 extraction miss、Embedding Gateway 请求、Redis/ES/Milvus 可查。
   - 再对同一 extraction payload 做 warm probe，确认 cache hit、`upstream_requests=0` 且不占 key。
   - 对相同隔离 scope 做 recall -> answer -> judge，确认两个 Gateway 和 audit 正常。
   - 不删除仿真数据。

7. **更新文档和入口**
   - README 写明 conv 0/1、SKIP_WRITE、SCOPE_TAG、cache path 和数据保留。
   - 明确 `CONCURRENCY` 与 Gateway global concurrency 的区别。
   - 写明 baseline 原脚本与 Gateway runner 的选择方式。

8. **回归**
   - 先跑新增 unit/integration。
   - 再跑 Gateway、model_access 和 evaluation 定向测试。
   - 最后跑全量 `unittest`、`compileall`、shell syntax（若新增脚本）和 Markdown 检查。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| stage/profile 错配或 QA 共用 stage | unit | `tests/unit/evaluation/control/test_locomo_gateway_runner.py` | stage 是纯装配数据，可精确断言 |
| SDK/operator 隐藏重试仍存在 | unit | 同文件检查 SUT config 和 producer 参数 | 重试策略在构造期固定，无需真实网络 |
| LoCoMo extraction payload 可被 `extract-v1` 缓存 | integration | `tests/integration/gateway/test_locomo_cache_fixture.py` | 需要真实 cache profile、UUID normalization 和 response validator |
| context/date/model 变化错误命中 | integration | 同文件 canonical key 与 SQLite lookup | 可控制完整 payload 并观察 hit/miss |
| warm hit 跳过 key/limiter/upstream | integration | fake upstream + Gateway metrics | HTTP 边界可直接证明副作用 |
| embedding 只做准入且无 cache | integration | Gateway embedding test + LoCoMo fixture | 响应 header 和 upstream 计数足以证明 |
| QAFacade 不落到错误 stage | unit | runner test | phase dispatch 是纯逻辑 |
| adapter -> 双 Gateway -> fake upstream HTTP 边界 | e2e | `tests/e2e/locomo/test_locomo_gateway_chain.py` | 可直接验证 cold miss、warm hit、stage 和 embedding upstream |
| SUT 写入、召回、回答、judge 全链路 | remote simulation | `locomo/gateway_simulation.py` | 必须使用部署后的 base runner、双 Gateway 和真实三后端 |
| 真实 provider 连通和 reasoning | e2e probe | `locomo/gateway_simulation.py` | 只有真实 provider 能验证 URL/key/model 支持 |
| cache 跨重启保留 | integration | LoCoMo cache fixture 的 SQLite restart 用例 | 证明启动/停止只关闭 cache，不清空文件 |
| 现有后端不被代码删除 | contract/remote state | runner 无删除路径；远端仿真前后只读 inventory | 自动测试禁止隐式 cleanup，真实保留需远端证据 |

Phase 收尾验证：

```bash
uv_test python -m unittest discover -s tests/unit/evaluation/control -p 'test_locomo_gateway_runner.py' -v
uv_test python -m unittest discover -s tests/integration/gateway -p 'test_locomo_cache_fixture.py' -v
uv_test python -m unittest discover -s tests/unit/gateway -v
uv_test python -m unittest discover -s tests/integration/gateway -v
uv_test python -m unittest discover -s tests/unit/evaluation/model_access -v
uv_test python -m unittest discover -s tests/integration/evaluation/model_access -v
uv_test python -m unittest discover -s tests/e2e/locomo -p 'test_locomo_gateway_chain.py' -v
uv_test python -m unittest discover -s tests -v
```

真实远端仿真命令形态（已按隔离 run 执行）：

```bash
cd /home/agent-memory/benchmark/locomo/agent-memory
SIMULATION_RUNS_ROOT=$PWD/locomo/runs \
  python locomo/gateway_simulation.py --preflight
SIMULATION_RUNS_ROOT=$PWD/locomo/runs \
  python locomo/gateway_simulation.py
```

执行前必须由 runtime launcher 提供真实 provider URL、key file、cache path 和 Gateway ports；
key 不得出现在命令行、shell history 或 run metadata。

## 8. 全链路仿真验收

仿真分为三层，任何一层失败都不得启动 conversation 0/1 正式测评。

### 8.1 Gateway 层

- LLM `/health`、Embedding `/health` 返回 ready。
- LLM 一次真实请求返回非空 content，model/reasoning/thinking 语义与配置一致。
- Embedding 一次真实请求返回 1024 维、数量与输入一致、顺序正确。
- local token 错误返回 401；未知 cache profile 返回 400。
- LLM 和 embedding key pool、metrics、state 独立。

### 8.2 Cache 层

- cold extraction：`cache_status=miss`，upstream request +1，合法 response 写入 SQLite。
- warm extraction：`cache_status=hit`，upstream request +0，不占 key/limiter。
- `source_id` 恢复为当前请求 UUID，SUT 能构建正确 derived MemoryUnit。
- recent context、related memories、observation date 或任一模型参数变化时必须 miss。
- answer/judge/query rewrite/merge 请求均为 bypass。
- cache restart 后仍能 hit，SQLite hash/size/codec 校验通过。

### 8.3 LoCoMo 链路

- 唯一 scope 写入 Redis、Elasticsearch、Milvus。
- recall 只能看到该 scope，不混入现有 conversation 数据。
- answer 和 judge 通过 LLM Gateway，业务 audit 有正确 stage。
- Gateway metrics 可对账：本地请求、cache hit/miss/bypass、upstream、admission wait、
  upstream elapsed、business attempts。
- `run_meta.json` 区分 conversation 并发、LLM global concurrency、embedding global concurrency。
- 仿真前后现有 scope 和对象数量不减少；不自动删除 cache 或 backends。

### 8.4 行为等价

- Gateway 接入前后，给定相同配置、模型响应和 seed 时，写入内容、召回候选和 prompt 应等价。
- Cache cold/warm 的 upstream bytes 与恢复后的 response 语义应等价。
- Answer/Judge 不是确定性 oracle；不能用一次真实模型 A/B 的准确率差单独证明接入无回归。
- 至少使用 fake upstream deterministic fixture 验证：
  - 相同 extracted candidates。
  - 相同 persisted MemoryUnit 内容。
  - 相同 recall result。
  - 相同 answer prompt 和 judge prompt。
- 真实 provider smoke 只证明连通、stage、cache 和全链路可运行，不承诺相同随机采样输出。

## 9. 验收与回滚

- 行为验收：原 LoCoMo runner 不变；新 runner 能完成隔离小切片全链路，并产生可召回派生记忆。
- 协议验收：每个 business attempt 对应一个 local Gateway request；cache miss 最多一个 upstream；
  cache hit 零 upstream。
- 状态验收：cache/backends 数据保留；runtime PID/state/log 与 cache 分离。
- 性能验收：本 Phase 只记录 cache hit 和 admission/latency，不承诺准确率或固定加速比例。
- 回滚：停止新 runner 启动的 Gateway，恢复原 `test_locomo_v5.py` 直接调用路径；不迁移、不删除
  cache 和 memory store。下一次新 run 使用新的 sealed code/config。

## 10. 风险与未决事项

- 风险：Locomo extraction response 与 `extract-v1` validator 存在未发现的 protocol 差异。
  缓解：本地真实结构 fixture 已通过；远端真实 capture 不通过时阻止全链路仿真并修订契约。
- 风险：wrapper 替换 QA 构造入口依赖 base 模块的 phase context。缓解：只允许 `generate|validate`
  两个值，其他 phase fail closed，并对 base 接口变更加测试。
- 风险：SUT operator 隐藏重试可能随新算子出现。缓解：配置审计递归检查所有已启用 LLM operator，
  启动时 fail closed。
- 风险：真实模型非确定性使 A/B 无法逐题等价。缓解：等价性由 fake upstream fixture 证明；
  真实 smoke 只验证链路。
- 风险：LoCoMo worker 并发与 Gateway 并发混淆。缓解：run metadata 和报告使用不同字段名，禁止复用。
- 风险：ES/Milvus physical index 是多 scope 共享的，仿真会增加数据。缓解：唯一 scope、保留数据、
  不做隐式清理；需要清理时另走 inventory。
- 未决事项：无。

## 11. 实施结果

- 状态：validated（本地代码、测试、远端真实 provider 和真实三后端仿真完成）

- 实际实现：
  - LongMemEval 的 LLM/Embedding Gateway 直接复用，没有在 LoCoMo overlay 重写转发、key pool、
    admission 或 cache 协议。
  - `evaluation.model_access` 的显式 stage、有界业务重试和 audit 直接复用；LoCoMo SUT 通过
    `evaluation_llm`/`evaluation_embedding` 接入。
  - Answer/Judge 通过 `LoCoMoQAFacade` 分为 `answer`/`judge`，未知 phase fail closed。
  - 原 `test_locomo_v5.py`、query-rewrite wrapper、no-thinking wrapper 和 baseline config 均未修改。
  - 仿真使用唯一 `gateway-sim-*` RUN/SCOPE，强制单 conversation、单 session、前 5 个 turn、单
    QA，并在仿真 run 内使用独立 cache；不清理 Redis、ES、Milvus、cache 或 artifact。
- 实际偏离：
  - 为彻底隔离诊断数据，仿真 cache 由启动器强制放到仿真 run 目录；正式测评仍使用 LoCoMo
    固定 cache 路径。
  - 本地 fake-upstream E2E 验证真实双 Gateway HTTP 边界；远端真实 provider 和
    Redis/ES/Milvus 由下面的隔离仿真单独验证。
  - 仿真切片固定为 conversation 0、session 1、前 5 turns、1 道 QA。首 turn 只是寒暄，
    真实 `glm-5.3` 对其稳定返回空抽取；前 5 turns 能稳定覆盖派生记忆写入和召回。
  - base runner 的 `.env` 使用 `override=True`，曾把仿真的 `RESUME=0` 覆盖为 `1`。wrapper
    现在在 base import 后恢复显式 launcher 环境，仿真验收也会对 `RESUME=true` fail closed。
- 测试结果：
  - LoCoMo Gateway unit：11 tests passed。
  - LoCoMo cache fixture integration：4 tests passed。
  - LoCoMo Gateway real-HTTP fake-upstream E2E：1 test passed。
  - runner contract：7 tests passed。
  - LoCoMo simulation contract：8 tests passed。
  - Answer/Judge facade：5 tests passed。
  - LoCoMo runtime/simulation unit：13 tests passed。
  - LoCoMo 定向回归合计：30 tests passed。
  - 本次改动文件 `compileall` 和 `git diff --check`：passed。
  - 全量 `unittest discover -s tests -v` 当前被工作区并行改动阻断：`sample_pipeline.py` 语法错误及
    相关 `evaluation` import 失败；LoCoMo 定向测试均通过，未修改这些无关文件。
- 远端部署：
  - `mem2-lme:/home/agent-memory/benchmark/locomo/agent-memory`，branch `mem2.0_locomo`，HEAD
    `b707879b850c504928767f7e86396b8772b20f92`。
  - 仅新增 `gateway/`、`evaluation/model_access/` 和 LoCoMo overlay 文件；原
    `test_locomo_v5.py`、query-rewrite/no-thinking wrapper 和 baseline config 未改动。
  - LLM/embedding key file 位于 `/home/agent-memory/.config/memory_eval/locomo/`，权限 `0600`。

- 远端真实仿真证据：
  - run：`locomo/runs/20261029-191315_gateway-sim-20261029-191315-53acf445`。
  - provider：LLM `glm-5.3`、embedding `BAAI/bge-m3`；extract 和 Answer/Judge reasoning 均为
    `low`。
  - 25 个 business attempts：extract=5、dedup.batch=2、merge=2、answer=1、judge=1、embedding=14；
    无错误。
  - LLM cache cold miss=7、warm hit=1、bypass=4；warm probe 的 upstream request delta 为 0。
  - LLM upstream=11、embedding upstream=14，HTTP 响应全部为 200。
  - 5 turns 中产生 2 条派生记忆，召回 2 条；QA top_10 判分为正确。
  - 仿真前后后端只增不减：Redis memory 7070→7072、原始消息 185→190；ES docs
    7070→7072；Milvus entities 7081→7083。新 scope 在 Redis、ES、Milvus 各可查到 2 条。
  - 仿真 cache 保留在 run 内；正式 cache
    `/home/agent-memory/cache/memory_eval/locomo/llm-response-v1/cache.sqlite3` 未被创建或修改。
  - 两个 Gateway listener 已正常停止，`18959/18960` 均无残留。

- 遗留项：
  1. 仅在用户明确要求后，使用已保存的 conversation 0/1 scope 或新写入 run 启动正式测评。
