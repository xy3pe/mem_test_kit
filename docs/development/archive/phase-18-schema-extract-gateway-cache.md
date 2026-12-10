# Phase 18: Schema Extract Gateway Cache Profile

状态：deployed

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 的 response cache、错误和恢复约束。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 的 Gateway cache 工作项。
- 工程结构：`docs/architecture/engineering-structure.md` 的 `template/gateway/` 边界。
- 前置能力：`extract-v1`、`dedup-single-v1` 和 `dedup-batch-v1` 已复用同一套
  UUID normalize/restore、SQLite/WAL store 和 cache metrics。

## 2. 目标与不变量

- 目标：让 Schema 属性抽取在 Prompt 内容不变、MemoryUnit UUID 改变时可命中同一个 Gateway 缓存项。
- 目标：竞赛 API 只在 Schema 属性抽取调用发送 profile；Schema selection 与其它阶段不发送。
- 必须保持的不变量：Gateway 不读取 Prompt 推导 profile；只有业务显式发送
  `X-Mem2-Cache-Profile: schema-extract-v1` 才启用该协议。
- 必须保持的不变量：缓存键只规范化独立成行的 `[unit_id=<uuid>]`，响应只校验并恢复
  `source_unit_ids`。
- 必须保持的不变量：cache hit 不占用 key、admission 或上游并发；响应恢复为当前请求的 UUID。
- 非目标：本 Phase 不切换运行中 Gateway 的 cache mode，也不重建生产 API 容器。

## 3. 当前事实

- 当前入口：`template/gateway/cache_profiles.py:prepare_cache_request` 和
  `validate_and_normalize_response`。
- 当前通用能力：`template/gateway/uuid_normalization.py` 已支持 profile-declared marker 和逐请求恢复。
- 当前缺口：`extract-v1` 只识别 `[ID: <uuid>]` 与 `source_id/source_ids`；Schema 使用
  `[unit_id=<uuid>]` 与 `source_unit_ids`。
- 上游边界：Schema Prompt 由竞赛 API 生成；Gateway 只接收完整请求和显式 profile。
- 竞赛 API 原先通过 `ExtractorImpl.call_llm_with_retry` 调模型，该方法不透传
  `extra_headers`；Schema property 抽取和 Schema selection 共用该入口。
- 商业和开源 API 的 `llm_extractor.py`、`entity_schema_extractor.py` 内容 hash 相同，可复用同一
  overlay，但仍必须分别从各自当前 API 镜像派生。

## 4. 设计与契约

### 4.1 接口和数据

- Profile id：`schema-extract-v1`。
- Prompt marker：独立成行的 `[unit_id=<canonical-or-uppercase-uuid>]`，仅处理 user message。
- 响应字段：递归查找 `source_unit_ids`，允许字符串数组或字符串；未知 UUID 不缓存。
- Prompt 中没有上述 marker 时 fail closed，返回 `invalid_cache_request`。

### 4.2 身份与 fingerprint

- Cache key 继续包含 profile id、upstream route、model、生成参数、system prompt 和规范化后的 user message。
- UUID、request id、correlation id 和缓存运维参数不进入方法 fingerprint。

### 4.3 配置和热更新

- 无新增配置字段。
- cache mode 和 cache path 继续要求重启 Gateway；本 Phase 不热修改运行实例。

### 4.4 错误、重试和超时

- 无效 profile、无结构 marker、未知 source UUID 和截断响应均不写缓存。
- 上游响应仍原样返回；缓存写失败不改变业务响应。
- Gateway 不增加重试。

### 4.5 状态、事务和恢复

- 复用 `ResponseCacheStore` 的 SQLite/WAL、单 writer 和多 reader。
- 缓存体保存占位符版本；命中时按当前请求 normalization 恢复 UUID。

### 4.6 迁移和删除

- 不修改 `extract-v1`，避免改变 LongMemEval 已验证协议。
- 不保留通过 Prompt 内容自动选择 profile 的路径。

### 4.7 竞赛 API overlay

- `ExtractorImpl.call_llm_with_retry` / `_call_llm_with_retry` 增加 `**options` 并传给 `LLM.chat`。
- 只有 `EntitySchemaExtractor._extract_candidates` 的属性抽取调用发送
  `extra_headers={"X-Mem2-Cache-Profile": "schema-extract-v1"}`。
- `_select_schema` 继续只传 `max_tokens=2048`，不发送 profile。
- `OpenAILLM` 已把未知 options 交给 OpenAI SDK；`extra_headers` 是 SDK 正式请求选项，因此不改
  `openai_llm.py`。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 修改 | `template/gateway/cache_profiles.py` | 新增 Schema marker、profile 和 allowlist |
| 修改 | `template/gateway/AGENTS.md` | 声明新 profile 边界 |
| 修改 | `tests/unit/gateway/test_cache_profile.py` | 验证新 UUID 同 key、正文 marker 不归一化和响应恢复 |
| 修改 | `tests/integration/gateway/test_llm_response_cache.py` | 验证真实 Gateway HTTP 的 miss/hit 和上游跳过 |
| 修改 | `README.md` | 记录可用 profile |
| 新增 | `infra/competition_schema_cache/llm_extractor.py` | 透传 property extraction 的请求选项 |
| 新增 | `infra/competition_schema_cache/entity_schema_extractor.py` | 仅属性抽取发送 Schema cache profile |
| 新增 | `infra/competition_schema_cache/Dockerfile.commercial` | 从当前商业 API 镜像派生 |
| 新增 | `infra/competition_schema_cache/Dockerfile.open-source` | 从当前开源 API 镜像派生 |
| 新增 | `infra/competition_schema_cache/README.md` | 构建、释放边界和回滚 |
| 新增 | `infra/competition_schema_cache/AGENTS.md` | overlay 边界和测试约束 |
| 新增 | `tests/integration/competition_memory/test_schema_extract_cache.py` | 实际抽取器、Gateway、SQLite 和 mock upstream 仿真 |
| 修改 | `infra/AGENTS.md` | 声明 Schema cache overlay 规则 |

## 6. 实施步骤

1. 增加 unit 测试，证明相同 Schema Prompt 换 UUID 后 cache key 相同，响应恢复为当前 UUID。
2. 增加 integration 测试，证明 Gateway 首次 miss、第二次新 UUID hit 且 upstream 只调用一次。
3. 增加 `schema-extract-v1` profile 并加入 allowlist。
4. 运行 Gateway unit/integration 测试和格式检查。
5. 增加竞赛 API overlay 和端到端测试，证明属性抽取 hit、Schema selection bypass。
6. 运行 Gateway unit/integration 和基于竞赛 SUT commit 的抽取仿真。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| marker、响应字段和恢复协议 | unit | `uv_test python -m unittest tests.unit.gateway.test_cache_profile -v` | 精确验证 canonical key 和 response contract |
| cache hit 跳过上游并恢复新 UUID | integration | `uv_test python -m unittest tests.integration.gateway.test_llm_response_cache -v` | 经过真实 Gateway HTTP、SQLite 和 mock upstream |
| 属性抽取发送 profile、selection bypass | integration | `tests/integration/competition_memory/test_schema_extract_cache.py` | 使用实际 `EntitySchemaExtractor`、Gateway、SQLite 与 mock upstream 验证调用边界和 UUID 恢复 |
| 正文里的同形 marker 不参与归一化 | unit | `test_schema_profile_does_not_normalize_embedded_marker_text` | 防止源正文 UUID 被误当结构标识 |

Phase 收尾验证：

```bash
uv_test python -m unittest discover -s tests/unit/gateway -v
uv_test python -m unittest discover -s tests/integration/gateway -v
```

## 8. 验收与回滚

- 行为验收：相同消息内容、不同 UUID 的第二次 Schema 属性抽取返回 cache hit，响应 UUID 等于当前请求。
- 数据验收：SQLite 中只保存占位符响应；无未知 source UUID 写入。
- 性能验收：不适用。
- 回滚：移除 allowlist 中的 `schema-extract-v1` 或恢复 Gateway cache mode 为 `bypass`。

## 9. 风险与未决事项

- 风险：业务侧若发送错误 profile，缺 marker 会 fail closed，不会污染缓存。
- 未决事项：无。

## 10. 实施结果

- 状态：deployed（代码、最小测试、隔离仿真和商业/开源生产部署已完成）
- 实际偏离：新增最小 API overlay；未修改 `openai_llm.py`，因为两套竞赛镜像都已透传未知
  request options，且 OpenAI SDK 原生接收 `extra_headers`。
- 组合镜像内已核对两套 `OpenAILLM._merge_request_options` 均透传 `extra_headers`，且实际 OpenAI SDK 的
  `chat.completions.create` 显式接受该参数。
- Gateway 单测：56/56 通过。
- Gateway 集成测试：34/34 通过。
- 远端派生镜像构建通过：
  `aml-commercial-v1-api:20261102-schema-cache-v1`
  `sha256:95fc5917c1f3d897d9229442ccc168266b864a2671e2c04840a0a1bdc0ce0359`；
  `aml-open-source-v1-api:20261102-schema-cache-v1`
  `sha256:bfc57c7a40896983ee4149f8b7ca91b8dd1b806f1b61f594fff532acf83730f2`。
  这两个镜像只验证了 Schema overlay，基线不含 Phase 17 Redis 索引，已被下文的组合镜像替代，禁止发布。
- 两套派生镜像均在 `--network none` 隔离容器中再次运行同一抽取仿真，2/2 通过。
- 竞赛抽取仿真：2/2 通过；使用 SUT
  `98ac5171dbee29c7440d53afcf794ebaf39c134d`，证明第一次 UUID miss、第二次 UUID hit、上游只
  调用一次、响应恢复为当前 UUID、Schema selection 不带 profile。
- 生产切换已于 2026-11-02 完成；两套 Gateway revision 为 4，`cache_mode=read-write`。

### 10.1 与 Phase 17 的组合发布

Phase 18 的 API overlay 必须叠加在各自的 Phase 17 Redis 索引镜像之上，不能直接复用更早的 r4/r5
基线；否则发布 Schema cache 时会丢失 Phase 17 Redis 局部前缀索引。

组合镜像：

- 商业：`aml-commercial-v1-api:20261102-r4-redis-index-v1` ->
  `aml-commercial-v1-api:20261102-schema-cache-redis-v1`。
- 开源：`aml-open-source-v1-api:20261102-r5-redis-index-v1` ->
  `aml-open-source-v1-api:20261102-schema-cache-redis-v1`。

发布顺序固定为先 Gateway、后 API。Gateway 先支持新 profile 并可开启 cache；现有 API 不发送
profile，因此流量继续 bypass。随后逐个服务替换 API 镜像，Schema 属性抽取才开始产生缓存条目。
两套服务的 `AML_API_IMAGE`、Gateway runtime config、audit 和 cache SQLite 必须分别管理。

在启动组合 API 前必须先停目标 API 并完成 Phase 17 Redis `backfill`/`verify`。组合 API 在索引状态
不是 complete 时 fail closed；跳过 backfill 直接替换镜像会导致 Search 不可用。Gateway、Redis 迁移和
API 切换应在同一个维护窗口内完成，且不删除任何业务 volume。

组合镜像已构建并做无网络导入校验：

| 服务 | 镜像 | image ID | 大小 |
| --- | --- | --- | ---: |
| 商业 | `aml-commercial-v1-api:20261102-schema-cache-redis-v1` | `sha256:96c0bb827fa34500b7413c4b0c986a4190829bbd3854142a8694c9332fb7d03e` | 595,749,813 bytes |
| 开源 | `aml-open-source-v1-api:20261102-schema-cache-redis-v1` | `sha256:94a9b1339f435ad7268204faf52d706a8b951b64d2bd6d07b027e668e736cf83` | 595,773,408 bytes |

两套组合镜像内的 `redis_kv.py` 均为
`0e8d50443ce24e4f35c9b1149a357695c31ee82f0aa8d97c0515520ed822edad`；`llm_extractor.py` 为
`399e8d3a1f7d8dce3d144333c0004fb38f588159e82cd1f934fac3e05432477a`；
`entity_schema_extractor.py` 为
`7e43597ecdbac1212c85235917d12ef2264d8a0581670000a976bc01f0e7243b`。

### 10.2 生产部署结果（2026-11-02）

| 项目 | 商业 | 开源 |
| --- | --- | --- |
| API 镜像 | `aml-commercial-v1-api:20261102-schema-cache-redis-v1` | `aml-open-source-v1-api:20261102-schema-cache-redis-v1` |
| API 状态 | healthy | healthy |
| LLM Gateway | revision 4，`read-write` | revision 4，`read-write` |
| cache SQLite | `/app/gateway-runtime/cache/schema-extract-v1/cache.sqlite3` | 同左，服务本地独立文件 |
| Schema cache 实际证据 | 3 miss / 1 hit | 多 miss / 至少 1 hit |

两套缓存 metrics 均为 `balanced=true`、`complete=true`、`pending_writes=0`，没有写入丢弃或错误。
cache hit 的 audit 中 `key_id=null` 且没有 upstream elapsed，证明命中跳过了 key、admission 和上游请求。

配置差异仅包括 `AML_API_IMAGE`、Gateway revision、`cache_mode` 和 `cache_path`。模型、温度、上游 URL、key pool、并发、RPM、冷却时间和 API 鉴权均保持发布前值。

发布备份位于各自服务的 `release-backup-20261102-schema-cache-redis-v1/`。完整 Search 验收当前受既有
SiliconFlow 402 余额错误阻塞：商业 Embedding 和两套 Rerank 均返回 `account balance insufficient`；该错误在部署前已持续存在。
