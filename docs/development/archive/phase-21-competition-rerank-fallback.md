# Phase 21: Competition API Rerank Fallback

状态：implemented

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 中检索链路和错误边界。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 中 Gateway 单次转发与业务层降级原则。
- 工程结构：`docs/architecture/engineering-structure.md` 中 infra overlay 与运行时边界。
- 前置 Phase：`phase-19-competition-query-rewrite-prompt.md`、`phase-20-competition-search-concurrency.md`。

## 2. 目标与不变量

- 目标：在开源和商业竞赛 API 的 `PipelineRetriever` 主 rerank 阶段增加两个降级条件：原始 query 超过 8000 字符时不调用 rerank；rerank 抛出 `BackendError` 时保留融合顺序继续后续阈值、top-k 和披露阶段。
- 必须保持的不变量：各服务公共 Add/Search schema、鉴权、模型、Embedding、Rerank Gateway、`memory.yml`、Redis/ES/Milvus/MinIO 数据、状态卷和持久化指纹不变。
- 非目标：不改变 query rewrite prompt 或超时，不在业务层重试 rerank，不修改 rerank 上游。

## 3. 发布前事实

- 开源 API：`aml-open-source-v1-api-1`，镜像 `aml-open-source-v1-api:20261106-search-concurrency-v3`。
- 商业 API：`aml-commercial-v1-api-1`，镜像 `aml-commercial-v1-api:20261102-schema-cache-redis-v1`。
- 两套生产 `APIReranker` 都将 HTTP、超时、连接和响应解析异常统一包装为 `BackendError`。
- 发布前失败行为：上游 400 被包装为 `BackendError`，主链路未捕获，适配层返回 HTTP 503 `backend_unavailable`。
- 上游边界：不改 `jiuwen_memory` 公共类型、Gateway 或存储；只覆盖镜像内已安装的 `pipeline_retriever.py`。

## 4. 设计与契约

### 4.1 接口和数据

- Add、Search 请求与响应格式不变。
- rerank query 仍为 `parsed.raw`，阈值使用 Python 字符数 `len(parsed.raw) > 8000`。
- 跳过或降级时 `reranked=False`，候选保持融合阶段顺序；阈值走未校准路径。
- 轨迹记录：长 query 为 `{"skipped":"query_too_long"}`；上游错误为 `{"degraded":"BackendError"}`。

### 4.2 身份与 fingerprint

- 不修改持久化 schema、索引、Add 抽取或状态文件，不产生数据迁移。
- 检索执行行为变化由新镜像 tag 标识；不覆盖正在运行的镜像 tag。

### 4.3 配置和热更新

- 8,000 字符和 `BackendError` 降级固定在镜像代码中，不增加运行时配置。
- 发布通过替换对应服务 `AML_API_IMAGE` 并仅重建该服务 `api` 完成。

### 4.4 错误、重试和超时

- rerank 不在业务层重试。
- 只捕获 reranker 的 `BackendError`；其他编程或契约异常继续向上抛出，避免掩盖实现错误。
- 降级后继续阈值、top-k 和披露阶段，不返回 503。

### 4.5 状态、事务和恢复

不涉及。Search 为只读请求；发布不修改 API state volume。

### 4.6 迁移和删除

无迁移。新镜像分别从发布前生产镜像派生，不修改或删除旧镜像。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `infra/competition_rerank_fallback/pipeline_retriever.py` | 覆盖主检索 rerank 阶段并增加长 query/上游错误降级 |
| 新增 | `infra/competition_rerank_fallback/Dockerfile.open-source` | 从开源生产镜像派生候选镜像 |
| 新增 | `infra/competition_rerank_fallback/Dockerfile.commercial` | 从商业生产镜像派生候选镜像 |
| 新增 | `infra/competition_rerank_fallback/README.md` | 构建、验证、发布和回滚边界 |
| 新增 | `infra/competition_rerank_fallback/AGENTS.md` | overlay 维护约束 |
| 新增 | `tests/integration/competition_memory/test_rerank_fallback_overlay.py` | 验证 8K 边界和 `BackendError` 降级 |

## 6. 实施步骤

1. 分别从当前开源和商业生产镜像提取 `pipeline_retriever.py`，只修改主 rerank 阶段。
2. 编写隔离测试，验证 8,000/8,001 字符边界及 rerank 异常回退。
3. 构建不可变候选镜像，核对仅目标 Python 文件变化。
4. 更新对应服务 `AML_API_IMAGE` 并只重建该服务 `api`。
5. 检查健康状态、正常 Search 和容器日志。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| 8,000 字符仍进入 rerank，8,001 字符跳过 | integration | candidate image 内运行 `test_rerank_fallback_overlay` | 直接执行被覆盖的 `PipelineRetriever.retrieve` |
| rerank `BackendError` 不再导致 Search 失败 | integration | 同一测试文件 | 验证异常被捕获且结果继续生成 |
| 降级后走未校准阈值 | integration | 同一测试文件 | 防止 rerank 失败后误用语义阈值 |
| 商业服务只替换目标文件 | deployment check | 对比运行镜像和候选镜像哈希 | 证明 parser、service 和配置未变 |

Phase 收尾验证：

```bash
cd infra/competition_rerank_fallback
docker build --pull=false -f Dockerfile.commercial \
  -t aml-commercial-v1-api:20261106-rerank-fallback-v1 .

docker run --rm --network none \
  -v "$PWD:/workspace:ro" -w /workspace \
  -e PYTHONPATH=/workspace \
  aml-commercial-v1-api:20261106-rerank-fallback-v1 \
  python -m unittest tests.integration.competition_memory.test_rerank_fallback_overlay -v
```

`PYTHONPATH` 不能包含 `/app/agent-memory`，否则测试会导入基础镜像的源码树，而不是生产实际使用的
`site-packages` 覆盖文件。

## 8. 验收与回滚

- 行为验收：超过 8,000 字符的 query 不调用 rerank 并正常返回 Search；rerank `BackendError` 时 Search 正常返回且轨迹显示降级。
- 数据/状态验收：不改 state volume、Redis、Elasticsearch、Milvus、MinIO；已有记忆继续可检索。
- 开源回滚：将 `AML_API_IMAGE` 恢复为 `aml-open-source-v1-api:20261106-search-concurrency-v3`，仅重建开源 `api`。
- 商业回滚：将 `AML_API_IMAGE` 恢复为 `aml-commercial-v1-api:20261102-schema-cache-redis-v1`，仅重建商业 `api`。

## 9. 风险与未决事项

- 风险：超过 8,000 字符的 Search 不再精排，结果顺序由融合分数决定。缓解：轨迹保留降级原因。
- 风险：只捕获 `BackendError`；其他 reranker 实现错误仍会导致 Search 失败，以保留可诊断性。
- 未决事项：无。

## 10. 实施结果

实现与部署已于 2026-11-06 完成。

### 开源服务

- 镜像：`aml-open-source-v1-api:20261106-rerank-fallback-v1`。
- 镜像 ID：`sha256:c8e43099cc7817e29f0bfa42746d878a742fb0e6d70c566b2099361d8130753e`。
- 3 tests 通过；9,449 字符 query 返回 HTTP 200，4.84 秒，命中 1 条。
- 容器 `running`、健康 `healthy`、重启次数 0。

### 商业服务

- 镜像：`aml-commercial-v1-api:20261106-rerank-fallback-v1`。
- 镜像 ID：`sha256:19ed0ee71af7bae72a952e9f555a5c5bd6508831d24f3c912ca6e6e7a9fc311d`。
- 3 tests 通过；短 query 返回 HTTP 200，2.33 秒，5 条结果；8,399 字符 query 返回 HTTP 200，1.05 秒，5 条结果。
- 目标检索器哈希为 `7769d65387d9a88ec3a8b5aaa691c42a728316ad006e3611c5fdb4f2e9fb3157`；商业原 `simple_query_parser.py` 和 `service.py` 哈希保持不变。
- state volume 与只读 `memory.yml` 挂载保持；商业 API key、LLM 和 Embedding 模型配置未改变。
- 容器 `running`、健康 `healthy`、重启次数 0。
- 切换前环境文件备份：`server.env.bak-20261106-rerank-fallback-v1`。

未决事项：无。
