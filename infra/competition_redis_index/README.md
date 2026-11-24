# Competition Redis Prefix Index

本目录把竞赛 API 的 Redis KV 范围查询从全局 keyspace `SCAN` 改为按 scope 的局部
Sorted Set 索引。业务 payload 仍是唯一真源；索引只保存逻辑 key，可从现有 Redis 重建。

## 不变量

- 业务 Redis key、value、TTL、scope 生成、ES index、Milvus collection 和 ledger schema 不变。
- `scan(scope, prefix)` 与旧实现的返回集合一致，但不再执行 Redis keyspace `SCAN`。
- insert/update/delete 通过 Lua 在同一原子操作中维护 payload 和索引。
- 索引状态不是 `complete` 时 fail closed，不回退全量 `SCAN`。
- 商业和开源分别使用自己的 Redis volume 和派生镜像，不共享索引状态。
- 竞赛 `/add`、`/search`、`/health`、鉴权、响应格式和幂等语义不变。
- 迁移和审计工具不修改业务 payload、ledger、模型配置或 Gateway。

## 文件

| 文件 | 用途 |
| --- | --- |
| `redis_kv.py` | 运行时 Redis KV 局部索引实现 |
| `prefix_index.py` | backfill、verify、payload/storage/ledger/fingerprint audit、reset-index |
| `Dockerfile.commercial` | 从当前商业 API 镜像派生 |
| `Dockerfile.open-source` | 从当前开源 API 镜像派生 |
| `tests/integration/competition_memory/mock_upstream_server.py` | 隔离 E2E 的 LLM/rerank 测试上游，禁止生产使用 |

保留 key：

```text
!aml-kv-index-state-v1
!aml-kv-scopes-v1
!aml-kv-index-v1:<scope_sha256>
```

## 构建

```bash
cd infra/competition_redis_index

docker build --pull=false -f Dockerfile.commercial \
  -t aml-commercial-v1-api:20261102-r4-redis-index-v1 .

docker build --pull=false -f Dockerfile.open-source \
  -t aml-open-source-v1-api:20261102-r5-redis-index-v1 .
```

不要用一个公共新镜像替换两套 API。构建后检查实际 import 路径和 hash：

```bash
docker run --rm --entrypoint python \
  aml-commercial-v1-api:20261102-r4-redis-index-v1 -c \
  'import hashlib,inspect; from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore; print(inspect.getfile(RedisKVStore)); print(hashlib.sha256(open(inspect.getfile(RedisKVStore),"rb").read()).hexdigest())'

docker run --rm --entrypoint python \
  aml-open-source-v1-api:20261102-r5-redis-index-v1 -c \
  'import hashlib,inspect; from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore; from jiuwen_memory.common.llm.llm_impl.openai_llm import OpenAILLM; print(hashlib.sha256(open(inspect.getfile(RedisKVStore),"rb").read()).hexdigest()); print(hashlib.sha256(open(inspect.getfile(OpenAILLM),"rb").read()).hexdigest())'
```

## 最小验证

真实 Redis 集成测试只能指向临时 Redis。测试代码会拒绝生产竞赛 Redis host。

```bash
cd "$(git rev-parse --show-toplevel)"
docker network create aml-redis-index-test-net 2>/dev/null || true
docker run -d --rm --name aml-redis-index-test \
  --network aml-redis-index-test-net redis:7-alpine

docker run --rm --network aml-redis-index-test-net \
  -e COMPETITION_TEST_REDIS_URL=redis://aml-redis-index-test:6379/0 \
  -v "$PWD:/repo:ro" -w /repo \
  aml-commercial-v1-api:20261102-r4-redis-index-v1 \
  python -m unittest tests.integration.competition_memory.test_redis_prefix_index -v
```

对开源镜像重复执行。生产规模快照验证使用 read-only `BGSAVE`：

```bash
docker run --rm --network aml-redis-index-test-net \
  -e COMPETITION_SNAPSHOT_REDIS_URL=redis://aml-redis-snapshot-commercial:6379/0 \
  -v "$PWD:/repo:ro" -w /repo \
  aml-open-source-v1-api:20261102-r5-redis-index-v1 \
  python -m unittest \
  tests.integration.competition_memory.test_real_snapshot_scan_parity -v
```

## 隔离完整链路

`mock_upstream_server.py` 只用于外部模型不可用时的隔离验证。启动方式：

```bash
docker run -d --name aml-phase17-mock-llm \
  --network <isolated-project>_default \
  -v "$PWD/tests/integration/competition_memory/mock_upstream_server.py:/app/mock.py:ro" \
  <isolated-api-image> python /app/mock.py
```

隔离配置应使用新的 `AML_NAMESPACE`、`AML_STATE_SLUG` 和独立 Compose project。把
`AML_LLM_UPSTREAM_BASE_URL` 指向 mock 的 `/v1`，把 `AML_RERANK_UPSTREAM_URL` 指向
mock 的 `/v1/rerank`。保留真实 LLM/rerank Gateway、Embedding Gateway、Redis、ES、
Milvus 和竞赛 API。

验证顺序：

```text
GET /health
POST /add
POST /add 原样重放
POST /search 同用户
POST /search 不同用户
Redis verify 和运行时 commandstats
Gateway audit
```

同用户 Search 应命中 Add 写入的事实，不同用户应返回 `{"data":[]}`；运行查询后
`cmdstat_scan` 不得增长，`cmdstat_zrangebylex` 应增长。

## 迁移窗口

以下步骤只由明确的发布操作执行。不得对生产 Redis 执行 `FLUSHDB`，不得删除 volume。

1. 记录当前 API 镜像、ledger fingerprint、payload manifest、ledger manifest 和 Redis storage metrics。
2. 用新镜像在目标 API 容器同一环境执行 `fingerprint-audit`，必须与 ledger 一致。
3. 暂停官网到目标 API 的新请求，等待在飞 Add 完成。
4. 只停止目标 `api`，保持 Redis、ES、Milvus、MinIO、etcd 和三个代理运行。
5. 对 Redis 执行 `BGSAVE`，并确认 RDB 成功。
6. 执行 `backfill`，再执行 `verify` 和 `payload-audit`，确认 index 零差异且 payload manifest 不变。
7. 在 `server.env` 只修改 `AML_API_IMAGE`；对比备份，确认没有其他字段变化。
8. 执行 `docker compose --env-file server.env up -d --no-deps --force-recreate api`。
9. 新容器 healthy 后重复 fingerprint、ledger、payload 和 storage audit，再跑 health/Add/Search/Replay smoke。

CLI：

```bash
python /app/competition-tools/prefix_index.py backfill \
  --redis-url "$AML_REDIS_URL"

python /app/competition-tools/prefix_index.py verify \
  --redis-url "$AML_REDIS_URL"

python /app/competition-tools/prefix_index.py payload-audit \
  --redis-url "$AML_REDIS_URL"

python /app/competition-tools/prefix_index.py storage-audit \
  --redis-url "$AML_REDIS_URL" --volume-path /data

python /app/competition-tools/prefix_index.py ledger-audit \
  --state-dir "$AML_STATE_DIR"

python /app/competition-tools/prefix_index.py fingerprint-audit \
  --state-dir "$AML_STATE_DIR" --config "$AML_MEMORY_CONFIG"
```

`fingerprint-audit` 必须在目标 API 的完整运行环境执行，包括 Compose 注入的 ES、Milvus、
模型和代理 URL；只使用裸 `server.env` 可能缺少 Compose 运行时变量。

## 回滚

1. 停止目标新 API 的新请求，等待在飞 Add 完成。
2. 把 `server.env` 的 `AML_API_IMAGE` 恢复为切换前镜像。
3. 只重建目标 `api`：

```bash
docker compose --env-file server.env up -d --no-deps --force-recreate api
```

旧镜像会忽略保留索引 key，不需要立即删除。确认不再回滚后，才可执行：

```bash
python /app/competition-tools/prefix_index.py reset-index \
  --redis-url "$AML_REDIS_URL" \
  --confirm-reserved-index-only
```

## 运行约束

- 当前实现只支持 standalone Redis，不支持 Redis Cluster。
- API 保持单 worker；局部索引不能替代现有同用户串行和幂等控制。
- 索引会增加 Redis 内存、`DBSIZE` 和 AOF 体积，业务 payload 逻辑存储不变。
- 迁移和 verify 会执行 keyspace `SCAN`；正常 Search/List 路径不得出现 `SCAN`。
- 索引状态损坏或缺失时服务应报错，不得返回空搜索结果。
