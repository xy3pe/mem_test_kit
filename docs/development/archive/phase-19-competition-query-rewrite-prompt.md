# Phase 19: Competition Query Rewrite Prompt Overlay

状态：implemented

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3 节职责边界、第 5 节身份与配置。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 1.1 节阶段开发门禁、第 14 节发布与运行操作。
- 工程结构：`docs/architecture/engineering-structure.md` 第 4 节依赖方向、第 5 节文件归属、第 8 节测试组织。
- 前置能力：Phase 11 query rewrite stage 与 strict JSON 契约；Phase 18 competition Schema cache overlay。

## 2. 目标与不变量

- 目标：为当前开源竞赛 API 增加显式 query rewrite prompt，使模型按 strict JSON 返回一条非空检索改写，而不是直接回答原始 query。
- 必须保持的不变量：
  - 最终候选从已验证的 `aml-open-source-v1-api:20261106-search-concurrency-v2` 派生，保持其 Search
    并发实现和原始运行配置；不得从通用上游镜像重新拼装。
  - 只覆盖 `jiuwen_memory.retrieval.query_parser_impl.simple_query_parser`，保留当前 Redis 索引、Schema cache 和 Schema Temporal 行为。
  - Prompt 参考 `mem2.0` 最新 query rewrite 实现，但不允许返回 `null`。
  - 合法改写驱动 tokenizer、embedding、feature extraction 和后续召回；非法输出回退 sanitized raw query。
  - Add 抽取、rerank、LLM Gateway、存储结构和商业竞赛服务不变。
- 非目标：
  - 不引入 `query_context`、`recent_context`；当前竞赛 Search 请求没有会话上下文。
  - 不移植最新 SUT 的 `retrieval_status`、`rewrite_status` 或 retriever 变更。
  - 不启用模型 response cache，不增加模型参数热加载。

## 3. 当前事实

- 当前开源 API 镜像为 `aml-open-source-v1-api:20261102-schema-cache-redis-v1`，SUT revision 为 `98ac5171dbee29c7440d53afcf794ebaf39c134d`。
- 当前容器内 parser 的 SHA-256 为 `a89dccf77a44ac72af38b540a2fefe0682ccd0b4c5a4297091d1b27485134cffb`。
- 当前代码在 `rewrite_enabled=true` 时执行 `self._llm.generate(text)`；模型只收到原始 query，没有改写 system prompt。
- 当前 LLM 为 OpenAI-compatible `gpt-4o-mini`，temperature 配置为 `0`，当前 provider 不发送 `max_tokens`。
- `mem2.0` 最新 prompt 来自 `63f11a5758f2ab0ee09d1dcc1837cb4eaa95c318`，当前 branch HEAD 未再修改该文件。
- 实现时远端 `origin/mem2.0` 为 `b458eca`；该 branch 自 `63f11a57` 后未再修改 parser prompt。

## 4. 设计与契约

### 4.1 接口和数据

在 overlay 中回移以下与当前类型兼容的能力：

- system prompt；
- `<current_query>` 数据分区；
- XML 字符转义；
- strict JSON `{"rewritten": "..."}`；
- 完整 Markdown code fence 兼容；
- 非空字符串校验；
- 动态长度上限 `max(512, len(raw_query))`；
- 任意 LLM 异常或输出契约错误回退 raw query。

不增加输入或输出字段，不改变 `ParsedQuery` schema。`rewritten` 继续驱动现有 tokenizer、embedder、feature extractor 和 recall channels。

### 4.2 身份与 fingerprint

Parser 源码变化会改变发布镜像 digest 和 SUT parser source hash；这是预期的方法语义变化。配置 `rewrite_enabled`、LLM endpoint、temperature 和模型名不新增字段。API 容器替换不进入 Add 数据的 fingerprint。

### 4.3 配置和热更新

沿用现有配置：

```text
AML_LLM_MODEL=gpt-4o-mini
AML_LLM_TEMPERATURE=0
query_parser.default.params.rewrite_enabled=true
```

Prompt 固化在镜像内，不热更新。修改 prompt 必须构建新不可变镜像。

4 秒超时固化在 parser source 中，不新增配置文件或热加载字段。变更该超时必须构建新镜像。

### 4.4 错误、重试和超时

Query rewrite 只调用一次当前注入的 LLM。模型异常、429、超时、非法 JSON、空输出、`null` 或超长输出均记录不含 query 正文的 fallback 原因，并使用 raw query 继续检索。overlay 不新增业务重试或 Gateway 重试。

Query rewrite 的 LLM 请求使用 `4.0s` 单次 request timeout，并传给 OpenAI-compatible SDK 的
`chat.completions.create(timeout=...)`。全局 `llm_timeout: 1800` 不变，因此该上限只约束
Query rewrite，不影响 Add 抽取、dedup、merge 或 Schema 调用。超时异常与其它 LLM 异常走同一
raw-query 回退。

### 4.5 状态、事务和恢复

无状态变化。已有 memory store、Redis prefix index、Elasticsearch、Milvus 和 Schema cache 不迁移。新镜像只影响后续 Search 的 query rewrite。

### 4.6 迁移和删除

新 overlay 独立于 `competition_schema_cache/`。发布时只替换开源服务的 `AML_API_IMAGE` 并重建 `api`。回滚时恢复 `aml-open-source-v1-api:20261102-schema-cache-redis-v1`。商业服务的 parser 不改。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `docs/development/phase-19-competition-query-rewrite-prompt.md` | 本阶段契约和验收 |
| 新增 | `infra/competition_query_rewrite/simple_query_parser.py` | prompt、strict JSON、4 秒 request timeout 与 raw-query 回退 |
| 新增 | `infra/competition_query_rewrite/Dockerfile.open-source` | 从当前开源 API 镜像派生 |
| 新增 | `infra/competition_query_rewrite/README.md` | 构建、验证、发布与回滚 |
| 新增 | `infra/competition_query_rewrite/AGENTS.md` | overlay 稳定边界 |
| 新增 | `tests/unit/competition_memory/test_query_rewrite_overlay.py` | fake LLM prompt、解析和 fallback 回归 |
| 新增 | `tests/integration/competition_memory/test_query_rewrite_simulation.py` | 成功与回退路径的解析、时间窗和下游契约仿真 |

## 6. 实施步骤

1. 以当前容器内 `simple_query_parser.py` 为骨架新增 overlay。
2. 回移最新 `mem2.0` prompt，删除 `null` 允许语义并禁止 `null` 输出。
3. 增加 strict JSON 解析、长度限制、异常 fallback 和不含正文的日志。
4. 增加 fake LLM 单元测试，证明 system prompt、user block 和下游 rewritten 输入。
5. 运行直接测试、compileall 和 diff 检查。
6. 增加进程内仿真，对照成功改写和回退路径，确认过滤、as_of、事件时间窗、召回通道及 extensions 不被模型输出篡改。
7. 从当前运行镜像构建独立验证 tag，并在无网络临时容器内重跑改写测试；不替换生产容器。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| Prompt 未发送或 query 未进入数据分区 | unit | `tests/unit/competition_memory/test_query_rewrite_overlay.py` | 直接断言 `LLM.chat` 的 system/user 消息 |
| 合法 JSON、code fence 和下游输入 | unit | 同上 | fake LLM + fake embedder 覆盖纯协议边界 |
| 非法 JSON、`null`、空、超长、异常回退 | unit | 同上 | 不依赖网络即可覆盖全部 fallback 分支 |
| rewrite off 不调用 LLM | unit | 同上 | 直接验证开关边界 |
| 成功改写只改变检索文本 | integration | `tests/integration/competition_memory/test_query_rewrite_simulation.py` | 对照未改写基线，逐项验证下游控制字段和通道顺序不变 |
| 时间窗由 raw query 决定 | integration | 同上 | 改写删除时间词后仍与未改写路径得到同一 event-time 窗口 |
| 429、非法 JSON、null 回退可继续检索 | integration | 同上 | fake LLM 覆盖故障分支，回退后的 ParsedQuery 与基线完全一致 |
| 派生镜像保留当前运行时依赖 | container | 无网络临时容器内跑 query rewrite 单测和仿真 | 同时验证镜像内 parser 哈希、time parser、Redis index 和 Schema cache 文件可导入 |
| 源码可编译 | compile | `uv_test python -m compileall -q infra/competition_query_rewrite` | 捕捉 syntax/import-time 基础错误 |

Phase 收尾验证：

```bash
uv run --no-project --python 3.11 \
  --with 'pyyaml==6.0.3' \
  --with 'httpx==0.28.1' \
  --with 'pytest>=8,<9' \
  --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@e685df616bbe729335da3a357568c6347b036545" \
  python -m unittest tests.unit.competition_memory.test_query_rewrite_overlay -v
```

隔离仿真与前置回归：

```bash
uv run --no-project --python 3.11 \
  --with 'pyyaml==6.0.3' \
  --with 'httpx==0.28.1' \
  --with 'pytest>=8,<9' \
  --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@e685df616bbe729335da3a357568c6347b036545" \
  python -m unittest \
    tests.unit.competition_memory.test_query_rewrite_overlay \
    tests.integration.competition_memory.test_query_rewrite_simulation \
    tests.integration.competition_memory.test_schema_extract_cache -v
```

## 8. 验收与回滚

- 行为验收：fake LLM 收到最新 prompt 派生的 system message；Search parser 使用合法 JSON 的 `rewritten`；所有非法输出回退 raw query。
- 链路验收：成功改写只驱动 tokenizer、embedding、feature extraction 和召回文本；过滤条件、`as_of`、event-time 窗口、召回通道顺序和 extensions 与未改写基线一致。回退路径继续使用 raw query，不中断下游解析。
- 数据/状态验收：overlay 不修改 Add、索引或存储；新镜像保留原镜像全部下层文件。
- 性能验收：不适用；只新增一次既有 query rewrite LLM 调用。
- 回滚：恢复开源服务原 `AML_API_IMAGE`，只重建 `api`。

## 9. 风险与未决事项

- 风险：`gpt-4o-mini` 偶发不返回严格 JSON。缓解：code fence 兼容、长度校验和 raw query fallback。
- 风险：Prompt 在镜像内变更会改变 Search 行为。缓解：Prompt 固化在不可变 tag 中，生产切换必须单独授权。
- 未决事项：无。

## 10. 实施结果

- 状态：implemented；生产未发布。
- 实际偏离：当前竞赛 Search 没有会话上下文，因此 overlay 只发送 `<current_query>`；没有移植最新
  SUT 的 context/status 字段。Query rewrite 的 LLM 调用增加 4 秒 request timeout。
- 最终候选镜像基于 Search concurrency v2，构建为
  `aml-open-source-v1-api:20261106-search-concurrency-v3`，同时保留 Redis prefix index、Schema cache
  和同用户 Search 并发。
- 镜像 ID：`sha256:8d7134b434db11bc22bd53927575970f7350536688a18c86a6d8d7a3839b4e48`；parser
  SHA-256 为 `fda4ca295a53204ad6bafa9078d311ce5780ad6dd00c0a40fd93c96885291090`。
- 本地最小回归：query rewrite 9/9 通过，断言真实 system prompt、`<current_query>` 数据块、
  `temperature=0`、`timeout=4.0`、strict JSON 和异常回退。
- 容器内最小回归：同一 9/9 通过。另用真实 OpenAI-compatible SDK 对延迟上游做一次性验证，
  改写调用在 `4.103s` 超时并返回原 query。
- 完整开源 E2E：1/1 通过（67.247s），确认改写由真实 prompt 触发、改写文本进入 Embedding，
  上游失败时回退原 query，且 Search 并发和 Add/Search 顺序不回归。
- 生产状态未变：`aml-open-source-v1-api-1` 仍使用原镜像；v3 尚未替换生产。
- 遗留项：v3 发布需单独授权；发布时只替换开源服务 `AML_API_IMAGE` 并重建 `api`。
