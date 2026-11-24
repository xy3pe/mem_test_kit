# Phase 22: Competition Long Query Chunk Fusion

状态：deployed（开源与商业生产 API 已切换）

实施记录（2026-11-06）：

- SUT 基线：`e685df616bbe729335da3a357568c6347b036545`。
- 本地最小回归：20/20 通过。
- 开源候选：`aml-open-source-v1-api:20261106-chunk-fusion-v2`，镜像 ID
  `sha256:84087cc3ee78e88a8e9b5a22e0bd3ad2fa9488bf9cdfaf95a2d52c33511ff4b6`，容器内最小回归 20/20 通过。
- 商业候选：`aml-commercial-v1-api:20261106-chunk-fusion-v2`，镜像 ID
  `sha256:4a0d958b5135cb579686b876ea36638a03a2c5906a46cfbe364efd6cafc99ccb`，容器内最小回归 20/20 通过。
- 两份候选镜像内的 chunker、parser、retriever SHA-256 与仓库源码一致。
- 开源生产 API 已切换到 `aml-open-source-v1-api:20261106-chunk-fusion-v2`。
- 商业生产 API 在候选构建后未立即切换；Phase 21 的短 query 和 8,399 字符验证属于
  `20261106-rerank-fallback-v1`，只证明超过 8,000 字符时跳过 Rerank，不证明 Embedding 前已经分块。
- 商业生产 API 于 2026-11-06 22:19 CST 切换；只修改 `AML_API_IMAGE` 并强制重建 `api`。
  切换前配置备份为 `server.env.bak-20261106-chunk-fusion-v2`。
- 商业切换后使用已有用户执行 9,614 字符 Search，HTTP 200，耗时 15.22 秒；没有新的
  Embedding 400、Search 503 或 API 异常日志。

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.3 节 Gateway 职责边界、
  第 4.1 节检索执行、第 12.3 节失败和重试语义。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 3 节模型访问与 Gateway、
  第 7 节单次转发、第 14 节发布与回滚。
- 工程结构：`docs/architecture/engineering-structure.md` 中 Gateway 只负责认证、准入、key
  调度和单次转发，业务检索语义留在 API/检索层。
- 前置 Phase：
  - `docs/development/phase-19-competition-query-rewrite-prompt.md`
  - `docs/development/phase-20-competition-search-concurrency.md`
  - `docs/development/phase-21-competition-rerank-fallback.md`
- 当前问题证据来自两套竞赛 API 和 LLM Gateway 的只读检查：长 query 会同时触发 Embedding
  输入限制、Elasticsearch `_analyze` token 限制和 Rerank 长输入降级；Query rewrite 的
  API 超时没有传到 LLM Gateway，导致 Gateway 转发线程继续等待到默认 `llm_timeout`。

本 Phase 同时修改开源和商业竞赛 API 的 Search query understanding、召回融合和 Rerank，
并验证 LLM Gateway 的请求级 deadline 契约。Add、存储和模型上游配置不在本 Phase 范围内。

## 2. 目标与不变量

目标：

- 长 query 不再整体送入 Embedding、Elasticsearch 或 Rerank。
- Query 被切成语义边界优先、长度有硬上限的有限块。
- 每个 query 块独立执行现有关键词和向量召回，每个块得到一份现有 fuser 排序。
- 跨 query 块按文档 ID 融合，同一文档被多个块召回时获得多次投票。
- 候选并集形成后，同一批候选分别与每个 query 块做 Rerank，再按块等权平均分数。
- Query rewrite 的超时同时作用于 API 客户端和 LLM Gateway 上游请求。
- 最多处理 32 个 query 块；超过 32 块时只截断尾部块，不拒绝请求，并保证 Search
  返回正常结果或空结果。

必须保持的不变量：

- Search 请求和响应 schema 不变：

  ```json
  {
    "query": "raw query",
    "options": ["A. option"],
    "user_id": "eval:<run_id>:conv-0",
    "top_k": 100
  }
  ```

- `options` 仍只做协议校验，不进入 query 切块、Embedding、ES 或 Rerank。
- `/add`、鉴权 token、API 路径、ledger、状态目录、generation 和 Add 幂等语义不变。
- `AML_MAX_CONCURRENCY=64`、`AML_MAX_WAITING_REQUESTS=256`、同用户 Search 并发和 Add
  独占语义不变。
- LLM、Embedding、Rerank 模型名、上游 URL、key 池、RPM、TPM、全局并发、冷却时间和
  热加载配置不变。
- Redis/ES/Milvus/MinIO 数据、索引名称、namespace、State Slug、持久化 fingerprint 不变。
- 开源 Query rewrite 开启，商业 Query rewrite 关闭；不得因切块新增多次 Query rewrite。
- 短 query 仍走一条 query 路径，不因本功能改变现有排序。
- Gateway 不读取 query、不按块拆分、不做融合、不增加业务 retry。

非目标：

- 不实现跨请求缓存、Embedding 向量求平均或 BM25 分数平均。
- 不修改 Add 抽取、Schema Temporal、Redis prefix index 或任何索引写入。
- 不增加新的对外异步接口、callback、SSE 或轮询接口。
- 不调整 LLM 全局 `llm_timeout=1800`；该值继续服务 Add 抽取、dedup、merge 和 Schema。
- 不在 API 中增加针对上游的 retry；Gateway 继续遵守单次转发。
- 不保留旧的“超过 8000 字符直接跳过 Rerank”作为长 query 正常路径。短 query 和单块
  路径仍保持现有 fallback；多块路径必须在块级安全长度内尝试 Rerank。

## 3. 当前事实

### 3.1 当前生产基线

发布开发分支前必须再次读取两套运行容器，以下值为本指南开始时的事实：

- 开源 API 镜像：`aml-open-source-v1-api:20261106-rerank-fallback-v1`
- 商业 API 镜像：`aml-commercial-v1-api:20261106-rerank-fallback-v1`
- 两套 API 均为单 Uvicorn worker，容器内端口 `8000`。
- 当前开源 Query rewrite 开启，商业关闭。
- 当前两个 API 的 `memory.yml` 均配置：
  - `llm_timeout: 1800`
  - `embedder_timeout: 300`
  - `reranker_timeout: 300`
  - `embedder_max_batch: 64`
- 当前 fuser 为 `weighted_rrf`，`fusion_rrf_k=20`，向量权重 `2.0`，关键词权重 `1.0`。
- 当前 preferred retrieval pipeline 为 `RECALL_GET_RANK`。
- 当前 Rerank 模型为 `BAAI/bge-reranker-v2-m3`。
- 当前开源 Embedding 模型为 `text-embedding-v4`，商业 Embedding 模型为 `BAAI/bge-m3`。

如果发布时镜像 tag 或 `server.env` 与以上事实不同，先更新本指南的基线，再开始构建；不得
用旧的 `competition_query_rewrite/` 或 `competition_rerank_fallback/` 中间镜像重新拼装生产
镜像。

### 3.2 当前调用链

```text
POST /search
-> AdmissionController.search
-> MemoryService._search
-> SimpleQueryParser.parse
-> Embedder.embed_query(rewritten)
-> FulltextStore.search(keyword)
-> VectorStore.recall(vector)
-> WeightedRRFFuser.fuse
-> DomainStore.get
-> PipelineRetriever rerank
-> threshold / top_k / disclose
```

当前关键行为：

- `SimpleQueryParser` 在 LLM 失败时回退完整 raw query。
- `KeywordRecaller` 使用 `ParsedQuery.rewritten or ParsedQuery.raw` 调用 FulltextStore。
- `VectorRecaller` 使用 `ParsedQuery.vector` 调用 VectorStore。
- `WeightedRRFFuser` 先按 RecallChannel 归并同通道多路，再执行加权 RRF。
- `PipelineRetriever` 当前只对单个 `ParsedQuery` 执行一次 DomainStore 检索。
- Rerank 当前使用 `parsed.raw`，长于 8000 字符时直接跳过。

### 3.3 LLM deadline 当前缺口

- API Query rewrite 当前只向 LLM 客户端传 `timeout=4.0`，没有传
  `X-Mem2-Request-Timeout-Ms`。
- `template/gateway/shared.py::request_timeout_seconds` 已支持
  `X-Mem2-Request-Timeout-Ms`。
- `template/gateway/runtime.py::GatewayRuntime.forward` 已使用该值计算 admission 和
  upstream 的剩余 deadline，并在 `httpx.TimeoutException` 时返回 504。
- 因此生产修复点是 API 必须发送 header；Gateway 不新增 query-aware 逻辑。当前 Gateway
  镜像只要包含上述 `runtime.py` 契约即可，无需为了切块做第二套转发实现。

### 3.4 上游边界

- 只覆盖当前镜像内已安装的：
  - `jiuwen_memory.retrieval.query_parser_impl.simple_query_parser`
  - `jiuwen_memory.retrieval.retriever_impl.pipeline_retriever`
- 不修改 `ParsedQuery`、`RecallBatch`、`RecallResult`、`ScoredCandidate` 或 `Reranker`
  公共类型。
- 不修改 `jiuwen_memory` 的存储 recaller；每个块仍通过官方 `DomainStore.recall()` /
  `retrieve()` 接口进入现有 ES、Milvus 和 Redis 索引。

## 4. 设计与契约

### 4.1 Query 切块

新增纯函数模块 `infra/competition_query_chunk_fusion/query_chunker.py`。切块只处理
“真正用于召回的文本”，即 Query rewrite 成功后的 `rewritten`，或 rewrite 失败/关闭时的
sanitized raw query。原始 query 只用于时间解析、过滤条件和日志。

固定常量：

```text
QUERY_CHUNK_TARGET_CHARS=3072
QUERY_CHUNK_MAX_CHARS=4096
QUERY_CHUNK_MAX_CHUNKS=32
QUERY_CHUNK_HARD_SPLIT_OVERLAP_CHARS=128
QUERY_REWRITE_INPUT_MAX_CHARS=12000
EMBEDDING_CHUNKS_PER_REQUEST=8
QUERY_REWRITE_TIMEOUT_SECONDS=4.0
MAX_CONCURRENT_QUERY_BRANCHES=16
```

切块顺序：

1. 将 CRLF/CR 统一为 LF，保留正文，只折叠纯分隔用的重复空白。
2. 优先按空行和段落边界切分。
3. 段落仍过长时，按句末标点切分：
   - 中文：`。！？；`
   - 英文：`.!?;`
   - 换行作为显式边界。
4. 将相邻句子贪心累加到 `QUERY_CHUNK_TARGET_CHARS`；单块绝不超过
   `QUERY_CHUNK_MAX_CHARS`。
5. 单个句子超过上限时，再按逗号、顿号、冒号等子句边界切分。
6. 仍超限时按 Unicode 字符边界硬切；硬切相邻块保留最多
   `QUERY_CHUNK_HARD_SPLIT_OVERLAP_CHARS` 字符重叠，只用于避免句子中间断义。
7. 去除纯空白块；块顺序必须稳定。
8. 按正文顺序最多处理前 32 块。超过 32 块时截断尾部块，通过
   `truncated=true`、`dropped_chunks` 和 `original_chunk_count` 写入 Search trajectory
   内部 detail；不得返回 `query_too_large`，不得因块数超限让 Search 失败。

10 万字符 query 按 3072 字符目标约产生 25 至 33 块。前 32 块全部参加召回；若产生
第 33 块，只截断尾部内容。该上限是资源保护，不得实现为只保留首尾块或报错。

不按模型 tokenizer 切块，因为 Embedding、Elasticsearch analyzer 和 Reranker tokenizer 不同。
4096 字符上限是跨三个下游的安全字符预算，必须配合以下最小测试证明。

### 4.2 Query Parser

新增 `parse_chunks(query: RetrievalQuery) -> list[ParsedQuery]`：

1. 对原始 query 执行一次 sanitize。
2. 开源 rewrite 开启时只执行一次现有 Query rewrite LLM 调用，不按块调用 LLM。
3. LLM 成功时对 rewritten 文本切块；LLM 失败时对 sanitized raw 文本切块。
4. 商业 rewrite 关闭时不调用 LLM，直接对 sanitized raw 文本切块。
   原始 query 超过 `QUERY_REWRITE_INPUT_MAX_CHARS=12000` 时跳过 rewrite，直接对
   sanitized raw 切块，避免把超长正文送入 LLM。
6. 每个块分别执行现有 tokenizer 和 feature extractor，构造一个 `ParsedQuery`：
5. 使用 `Embedder.embed(chunks)` 按每批最多 `EMBEDDING_CHUNKS_PER_REQUEST=8` 个块
   生成向量，避免单次请求放入全部 32 块。任一批 Embedding 失败时仅让对应块失去
   VECTOR 通道，继续使用其他成功向量和关键词/图通道，Search 不因此失败。
   - `raw`：原始 sanitized query，供轨迹和兼容字段使用。
   - `rewritten`：当前 query 块，驱动 ES 关键词查询。
   - `vector`：当前块向量，驱动 Milvus 查询。
   - `tokens`、`keywords`、`entities`：当前块结果。
   - `scalar_filters`、`as_of`、`time_from/time_to`、`include_archived`、`extensions`：
     全部继承原始 query 的同一次解析结果。
7. `parse_time` 只对原始 sanitized query 执行一次，禁止在不同块之间产生不同时间窗。
8. 短 query 或切分后只有一个块时，返回一个 `ParsedQuery`，行为与当前单 query 路径一致。
9. `parse(query)` 继续存在并返回第一块；Retriever 主路径只调用 `parse_chunks()`，避免
   其他调用路径因长 query 抛错。

开源 parser 的 Query rewrite 请求必须同时发送：

```python
timeout=4.0
extra_headers={"X-Mem2-Request-Timeout-Ms": "4000"}
```

两者必须一致。API 的 SDK 超时负责及时返回 fallback query，Gateway header 负责终止对应上游
请求。任何 LLM 失败仍只记录不含 query 正文的 fallback reason。

### 4.3 Search 召回和跨块融合

`PipelineRetriever.retrieve` 改为调用 `parse_chunks()`，按顺序处理每个块：

```text
parsed_chunks
-> 每个块按当前 channels/filter/recall_k 执行 DomainStore 检索
-> 每个块使用现有 WeightedRRFFuser 得到 chunk-local ranking
-> 跨块按 unit_id 累加 chunk-local fused score
-> 截断到 rerank budget
-> 多块 Rerank 聚合
-> threshold / top_k / disclose
```

规则：

- 每个块的 channel、filter、`recall_k` 与当前单 query 路径相同。
- 每个块先使用现有 fuser，保留当前 vector/keyword 权重，不自行重写 ES 或 Milvus 打分。
- 跨块不平均 ES BM25 或向量原始分；只累加每个块已经由现有 fuser 产生的加权 RRF 分数。
- 同一个 unit 被多个块召回时，块级贡献相加；只在单块出现的 unit 不获得其他块补偿。
- 跨块合并后按累加分数降序截断到 `budget_n = max(rerank_max, top_k)`。
- `RECALL_GET_RANK` 路径必须把所有块的 unit ID 合并后只执行一次 `DomainStore.get`，避免
  每块重复点读。
- 当前生产 `preferred_retrieval_pipeline=RECALL_GET_RANK`。测试必须断言该 pipeline；
  `RETRIEVE` 和 `RECALL_AND_GET_RANK` 最多只做既有契约回归，不作为本 Phase 的生产主路径。
- 每个 `DomainStore.recall` 或 `DomainStore.retrieve` 块执行前后通过进程级
  `MAX_CONCURRENT_QUERY_BRANCHES=16` semaphore 限流。一个 Search 内各块顺序执行，不新增
  请求内线程池；不同 Search 可以并发占用这 16 个分支槽。
- 任一块发生 `ChannelError` 时继续使用其他成功块，并把 errors 合并到最终结果；全部块均
  无候选时才返回现有空结果/错误语义。

### 4.4 Rerank 聚合

Rerank 只对跨块融合后的候选并集执行，不对每个块独立做最终 top-k：

1. 取融合后前 `budget_n` 个候选，物化一次候选文本。
2. 对每个 query 块调用一次 `Reranker.rerank(chunk_text, candidate_texts)`。
3. 每篇候选的最终分数为所有块分数的算术平均：

   ```text
   final_score[candidate] = sum(score[chunk][candidate]) / chunk_count
   ```

4. 不是按块取 top-k 后拼接，也不是平均不同模型或不同候选集合的原始召回分。
5. Query 块数大于 1 时，聚合分数不再视为原模型的单输入校准分，threshold 使用
   `calibrated=False`。只有一个块时保持现有 `calibrated=True`。

单块路径在原始 query 不超过 4096 字符时继续使用 `raw`，与生产短 query 行为一致；原始
query 超长但 rewrite 将其压缩为单块时，只把该安全块送入 Rerank。
6. 任一 Rerank 调用抛出 `BackendError` 时，整个多块 Rerank 降级为跨块融合顺序；不保留
   部分块的分数，不写部分成功。
7. Rerank 不在 API 层 retry。每个块调用共享现有 `reranker_timeout`；调用顺序执行，避免一个
   Search 同时放大多次 Rerank 请求。
8. 旧的 `>8000` 字符跳过逻辑由切块上限取代。切块后的单块不超过 4096 字符；如果实现仍
   保留“防御性长度检查”，触发时记录 `rerank_skipped_unsafe_chunk` 并走未校准融合，不能
   把整个 Search 返回 503。

### 4.5 LLM Gateway deadline

Gateway 工作量分两部分：

1. API 侧：Query rewrite 必须发送 `X-Mem2-Request-Timeout-Ms: 4000`。
2. Gateway 侧：确认当前 LLM Gateway 镜像的 `request_timeout_seconds()` 和 `forward()` 使用
   该 header，并把剩余时间同时用于 admission 和 upstream `httpx` 请求。

本 Phase 不增加 Gateway 读取 prompt、识别 query rewrite stage、按块转发或 retry 的能力。
Gateway 的 deadline 行为已经是单次透明转发的正确实现；若运行镜像与
`template/gateway/runtime.py` 不一致，必须用该已提交实现重建同版本 Gateway 镜像，不得在
API 镜像内再包一层转发代理。

超时后必须满足：

- API 在约 4 秒结束 Query rewrite 并回退 query。
- Gateway upstream 在约 4 秒内结束并释放 key lease、inflight 和 admission slot。
- Gateway 对超时返回 504；API 不把该错误暴露成 Search 失败，而是执行已定义的原始 query
  fallback 和切块。
- Gateway audit 不记录 query 正文、prompt 或响应正文。

### 4.6 身份与 fingerprint

- 不修改 Add 数据 schema、MemoryUnit、索引版本、scope、State Slug、Redis/ES/Milvus 数据。
- Search 行为变化由新 API 镜像 digest 和 release 记录标识。
- 现有持久化 memory fingerprint 不变；不得因为解析、召回或 Rerank overlay 改变已有索引
  路径或集合名称。
- 并发、RPM、timeout、key 状态、chunk 常量不进入 Add 记忆 fingerprint。
- API 镜像必须分别从开源、商业当前生产镜像派生，不能生成一个共用的生产镜像。

### 4.7 配置和热更新

- 不新增 `memory.yml` 字段，不修改模型、URL、key、temperature、max-token、RPM 或并发。
- 切块上限、目标长度、最大块数、Rerank 聚合规则和分支 semaphore 固定在不可变镜像代码中。
  修改这些值必须构建新 tag 并重新发布。
- Query rewrite deadline 固定为 4 秒；API SDK timeout 与 Gateway header 必须一致。
- LLM、Embedding、Rerank 上游 key 热加载行为不变。
- 发布只替换目标服务的 `AML_API_IMAGE` 并重建该服务的 `api` 容器。

### 4.8 错误、重试和超时

- Query rewrite：API 只调用一次，不重试；4 秒超时或任何 LLM 异常均回退。
- Embedding：按 8 块一批调用 `embed()`；单个批次失败时该批块走无向量降级，继续执行
  关键词/图召回，不新增逐块 retry，也不让长 query Search 因 Embedding 失败而无返回。
- ES：每块使用现有 `FulltextStore.search`；块级错误通过 `ChannelError` 记录，不重试。
- Rerank：每块一次调用；任一 `BackendError` 使整个多块 Rerank 降级，不重试。
- threshold/top-k/disclose：继续使用现有函数，只有多块 Rerank 走未校准 threshold。
- API 外层超时和 Gateway deadline 都不得通过增加 sleep、轮询或线程取消来模拟。

### 4.9 状态、事务和恢复

Search 为只读操作，无新事务和 checkpoint。API 重启只影响后续 Search；已有 Redis/ES/Milvus
数据不迁移。Rerank/Embedding/LLM Gateway 的 runtime state 继续由各自状态文件维护，本 Phase
不重建或清空。

### 4.10 迁移和删除

- 不保留旧单 query `PipelineRetriever` 分支作为可配置模式。
- 新 overlay 直接覆盖当前运行镜像中的 parser 和 retriever；短 query 使用单块路径，长 query
  使用多块路径。
- 不删除历史 Phase 文档和旧镜像；回滚通过恢复 `AML_API_IMAGE` 完成。
- 不把 Query 切块做成 Gateway 或存储层兼容层。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `docs/development/phase-22-competition-query-chunk-fusion.md` | 本 Phase 契约、开发、发布和回滚门禁 |
| 新增 | `infra/competition_query_chunk_fusion/query_chunker.py` | 纯函数切块、长度上限和截断元数据 |
| 新增 | `infra/competition_query_chunk_fusion/simple_query_parser.py` | 单次 Query rewrite、4 秒 deadline header、`parse_chunks()` 和块级向量 |
| 新增 | `infra/competition_query_chunk_fusion/pipeline_retriever.py` | 多块召回、跨块融合、聚合 Rerank、threshold 和 disclose |
| 新增 | `infra/competition_query_chunk_fusion/Dockerfile.open-source` | 从开源生产镜像派生候选 API |
| 新增 | `infra/competition_query_chunk_fusion/Dockerfile.commercial` | 从商业生产镜像派生候选 API |
| 新增 | `infra/competition_query_chunk_fusion/README.md` | 构建、验证、发布和回滚命令 |
| 新增 | `infra/competition_query_chunk_fusion/AGENTS.md` | overlay 边界和禁止项 |
| 新增 | `tests/unit/competition_memory/test_query_chunker.py` | 语义切块、硬切、上限和顺序测试 |
| 新增 | `tests/unit/competition_memory/test_query_chunk_parser.py` | 开源/商业 rewrite、批量 embedding、header 和 ParsedQuery 继承测试 |
| 新增 | `tests/integration/competition_memory/test_query_chunk_retriever.py` | 单块 raw 行为、32 块截断、跨块融合、Rerank 均值、降级和阈值测试 |
| 修改 | `tests/integration/gateway/test_llm_gateway.py` | 增加短 deadline 上游超时和 lease 释放回归 |
| 修改 | `infra/AGENTS.md` | 增加竞赛长 query chunk overlay 的边界 |

不修改 `template/gateway/runtime.py`，因为当前实现已经支持请求级 deadline。若目标 Gateway
镜像不包含该实现，构建前必须先把本镜像的 Gateway 升级到当前 `template/gateway` 版本；该
升级不改变 Gateway 协议或业务语义。

## 6. 实施步骤

1. 从两套当前运行 API 容器提取 parser、retriever 和文件 SHA-256，确认生产基线与第 3 节
   一致；记录改动前镜像 ID 和 `server.env`。
2. 先新增 `query_chunker.py` 和单元测试，验证短 query 单块、句子/段落边界、4096 字符硬限、
   32 块上限、尾部截断、稳定顺序和 `truncated` 标记。
3. 以当前开源 Query rewrite parser 为基础生成新 parser，增加 `parse_chunks()`；商业 parser
   保留 rewrite 关闭语义。
4. 给 Query rewrite LLM 调用增加 `extra_headers={"X-Mem2-Request-Timeout-Ms":"4000"}`，
   并在单元测试中断言 SDK timeout 和 header 同时存在。
5. 以当前 `pipeline_retriever.py` 为基础实现多块 `RECALL_GET_RANK` 主路径，保留现有
   Redis prefix index、Schema Temporal、过滤、recheck、threshold、top-k 和 disclose。
6. 实现跨块 RRF 分数累加、一次统一点读、Rerank 每块调用与块等权平均；多块 Rerank 使用
   未校准 threshold。
7. 增加 fake domain/fuser/reranker 集成测试，精确计数 recall、fuser、get 和 rerank 调用，
   并证明长 query 没有把原始文本送入 Embedding、ES 或 Rerank。
8. 增加 Gateway 短 deadline 测试：上游延迟超过 header budget 时返回 504，且
   `snapshot()["inflight"] == 0`。
9. 构建两套不可变候选镜像，比较候选镜像和当前生产镜像，确认只变化预期 parser、
   retriever、chunker 文件；模型配置、状态卷、Gateway 配置和 `memory.yml` 不变。
10. 在隔离 mock upstream 环境中分别跑开源、商业长 query 和短 query；不访问生产存储、真实
    provider 或共享 state volume。
11. 通过全部门禁后，先切换一个服务并观察 5 分钟，再切换另一个服务；每次只替换该服务
    `AML_API_IMAGE` 并重建 `api`。
12. 观察 Search 5xx、Embedding 400、ES `_analyze > 10000`、Rerank 调用数、Gateway
    inflight/FD、API p95、chunks per request 和 `truncated` 计数。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| 短 query 不改变块数 | unit | `test_query_chunker` | 纯函数可直接证明单块路径 |
| 段落、句子、子句和硬切不丢边界 | unit | 同上 | 可构造中文、英文、无标点和超长单句 |
| 单块不超过 4096 字符、最多处理前 32 块 | unit | 同上 | 这是下游输入安全和尾部截断的核心不变量 |
| 100k 字符 query 不报错且保留前 32 块 | unit/integration | 同上 | 证明尾部截断不会破坏 Search 返回 |
| 开源 rewrite 只调用一次，商业不调用 LLM | unit | `test_query_chunk_parser` | fake LLM 可精确计数 |
| 4 秒 API timeout 和 Gateway header 同时发送 | unit | 同上 | 直接断言 LLM 调用 options |
| 超过 12000 字符时跳过 rewrite | unit | 同上 | 防止超长正文进入 LLM |
| 块向量按输入顺序拼回 | unit | 同上 | fake Embedder 可确认分批后不会错位 |
| Embedding 每批不超过 8 块 | unit | 同上 | 防止单次超长批量请求 |
| Embedding/Rerank 上游失败后仍返回结果 | unit/integration | parser/retriever 测试 | 证明故障走降级而非 503 |
| filters、as_of、event-time、channels、extensions 不被块改变 | unit | 同上 | 每个 ParsedQuery 逐字段比较 |
| 每块独立 recall，跨块按 unit 累计投票 | integration | `test_query_chunk_retriever` | fake DomainStore/Fuser 可精确控制每块排序 |
| 多块只点读一次 | integration | 同上 | fake domain 记录 `get` 次数 |
| Rerank 每块调用一次并取均值 | integration | 同上 | fake reranker 输入和分数完全可控 |
| 多块 Rerank 使用未校准 threshold | integration | 同上 | 检查 trajectory `calibrated=False` |
| 单块 Query 与当前行为一致 | integration | 同上 | 单块基线证明未改变短 query |
| Rerank BackendError 只降级不返回 503 | integration | 同上 | 复用 Phase 21 降级边界 |
| Gateway 收到 4 秒 deadline 后终止上游 | integration | `test_llm_gateway` | loopback mock upstream 精确验证超时和 lease |
| 两个 API 容器内只替换预期文件 | deployment check | 镜像文件哈希比较 | 防止商业 parser/config/存储文件被误改 |
| 长 query 在检索链路中不再触发 Embedding/ES 限制 | integration/container | 两组容器内最小回归 | 在候选镜像内证明 parser、fuser、Rerank 接线和降级返回 |

Phase 收尾验证：

```bash
uv run --no-project --python 3.11 \
  --with 'pyyaml==6.0.3' \
  --with 'httpx==0.28.1' \
  --with 'pytest>=8,<9' \
  --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@e685df616bbe729335da3a357568c6347b036545" \
  python -m unittest \
    tests.unit.competition_memory.test_query_chunker \
    tests.unit.competition_memory.test_query_chunk_parser \
    tests.integration.competition_memory.test_query_chunk_retriever -v

uv run --no-project --python 3.11 \
  --with 'pyyaml==6.0.3' \
  --with 'httpx==0.28.1' \
  --with 'pytest>=8,<9' \
  --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@e685df616bbe729335da3a357568c6347b036545" \
  python -m unittest tests.integration.gateway.test_llm_gateway -v
```

隔离镜像验证：

```bash
cd infra/competition_query_chunk_fusion

docker build --pull=false -f Dockerfile.open-source \
  -t aml-open-source-v1-api:20261106-chunk-fusion-v2 .

docker build --pull=false -f Dockerfile.commercial \
  -t aml-commercial-v1-api:20261106-chunk-fusion-v2 .

docker run --rm --network none \
  -v "$PWD:/workspace:ro" -w /workspace \
  -e PYTHONPATH=/workspace \
  aml-open-source-v1-api:20261106-chunk-fusion-v2 \
  python -m unittest \
    tests.unit.competition_memory.test_query_chunker \
    tests.unit.competition_memory.test_query_chunk_parser \
    tests.integration.competition_memory.test_query_chunk_retriever -v
```

商业镜像使用同一测试命令，只替换镜像名和预期的 Query rewrite 配置断言。

不运行无关全量测试。只有改动触及共享 Gateway 代码或候选镜像比较发现额外变化时，才追加
对应的 Gateway 或 SUT 回归。

## 8. 验收与回滚

### 8.1 行为验收

- 短 query：仍只产生一个 ParsedQuery，Search 结果与当前基线一致。
- 长 query：产生多个 ParsedQuery，每块不超过 4096 字符，原始超长文本不直接进入
  Embedding、ES 或 Rerank。
- 同一文档被多个块召回时，在跨块融合中分数增加。
- Rerank 对每个块分别打分，最终候选按块均值排序。
- 任意块召回错误不会导致其他成功块丢失；全部块失败才走现有错误路径。
- Query rewrite 8 秒上游响应在约 4 秒内被 API 和 Gateway 同时终止；Gateway inflight 回到 0。
- Search 响应字段、鉴权错误、Add 幂等、同用户 Search 并发和 Add writer 独占不回归。

### 8.2 数据验收

- 两套 API 继续挂载各自原 state volume、Redis/ES/Milvus/MinIO 配置和 `memory.yml`。
- 既有记忆可直接 Search；不执行索引迁移、backfill、删除或重建。
- 候选镜像与生产镜像只允许预期 parser、retriever、chunker 文件不同。
- `AML_API_IMAGE` 以外没有 `server.env` 差异。
- 商业和开源查询不交叉读取数据。

### 8.3 性能验收

- Search 前端并发仍由 `AML_MAX_CONCURRENCY=64` 控制，不因块数扩大外层容量。
- 同一 Search 的 query 块顺序执行；进程内同时执行的下游分支不超过 16。
- 单块 Query 的 Embedding、ES、Rerank 请求数与当前一致。
- 长 query 的请求数上限为：一次 Query rewrite、最多 4 次批量 Embedding、最多 32 块召回、
  一次统一点读、最多 32 次 Rerank。第 33 块及之后不执行下游请求，Search 仍正常返回。
- 切换后 5 分钟满足：
  - 无 Embedding `InvalidParameter` 长输入错误。
  - 无 ES `_analyze` 超过 10000 token 错误。
  - Gateway 转发 inflight 和 FD 不随超时请求持续单调增长。
  - Search 503 比例不高于切换前基线，已恢复的长 query 返回 200。
- 若性能不达标，回滚镜像，不在生产容器内热改 chunk 常量。

### 8.4 发布和回滚

发布候选 tag：

```text
aml-open-source-v1-api:20261106-chunk-fusion-v2
aml-commercial-v1-api:20261106-chunk-fusion-v2
```

发布边界：

1. 备份并比对两套 `server.env`，只允许修改各自的 `AML_API_IMAGE`。
2. 不重建 Redis、Elasticsearch、Milvus、MinIO、Gateway runtime state 或数据 volume。
3. 只重建目标服务 `api`，商业和开源分开执行。
4. LLM Gateway 已包含请求级 deadline 时不重启、不替换；若运行镜像缺少该契约，先按既有
   Gateway 发布流程升级，再发布 API。
5. 记录镜像 ID、容器健康、环境文件备份名和最近请求结果。

回滚：

- 开源：将 `AML_API_IMAGE` 恢复为
  `aml-open-source-v1-api:20261106-rerank-fallback-v1`，只重建开源 `api`。
- 商业：将 `AML_API_IMAGE` 恢复为
  `aml-commercial-v1-api:20261106-rerank-fallback-v1`，只重建商业 `api`。
- 如果 Gateway 被升级，恢复到发布前已验证的 Gateway 镜像和 runtime config；不得清空
  key 状态、cache 或 state volume 作为回滚手段。
- 回滚后验证 `/health`、Search 基础请求、Add 新请求、旧数据可检索和 Gateway 健康状态。

## 9. 风险与未决事项

- 风险：切块增加单次 Search 的下游调用数。缓解：最多处理前 32 块、Embedding 每批 8 块、
  单请求顺序执行、进程级分支 semaphore=16、跨块后只点读一次、Rerank 只处理统一候选集。
- 风险：第 33 块及之后的内容被截断。缓解：按正文顺序保留前 32 块，并在 trajectory 记录
  `truncated=true` 和 `dropped_chunks`；请求仍正常返回，不返回 `query_too_large`。
- 风险：Rerank 块均值不等价于单输入校准分。缓解：多块路径使用未校准 threshold，当前
  两项 threshold 配置均为 0。
- 风险：同一文档在多个块重复命中导致分数偏高。缓解：这是有意保留的多块一致性信号；
  Rerank 最终重新评分，且跨块合并在统一候选集上完成。
- 风险：Gateway 镜像版本与仓库不一致导致 header 被忽略。缓解：发布前检查运行镜像
  `request_timeout_seconds` 行为并执行短 deadline 回归；不满足时先升级 Gateway。
- 风险：商业 API 当前 Query rewrite 关闭，长 query 直接进入确定性切块。缓解：商业仍使用
  原有 `memory.yml` 和模型配置，切块只改变 query 分段，不改变模型或索引。

未决事项：无。
