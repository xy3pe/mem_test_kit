# Phase 17: 竞赛 Redis KV 局部前缀索引

状态：deployed（已随 Phase 18 组合镜像部署到商业和开源竞赛服务）

## 1. 权威上下文

- 项目开发约束：`AGENTS.md`。
- 文档规则：`docs/AGENTS.md`。
- Phase 开发规则：`docs/development/AGENTS.md`、`docs/development/README.md`。
- 工程归属：`docs/architecture/engineering-structure.md` 第 3、5、8、9、10 节。
- 前置竞赛能力：`docs/development/competition-memory-add-idempotency.md` 已实现的 Add 合并、
  同用户串行、ledger 恢复、API 鉴权和单实例部署约束。
- 当前运行事实通过 `ssh mem2-lme` 和 Docker 只读检查确认，不是按旧文档推断。

`.assistant-artifacts/` 只可用于追溯历史材料，不能作为本次实现源码或发布依据。本 Phase 新增的
overlay、迁移工具、测试和部署说明全部进入 Git 管理路径。

本 Phase 只优化竞赛记忆服务的 Redis KV 范围查询。它不改变 LongMemEval 的 run、method
fingerprint、模型参数、Gateway key、评测状态或竞赛对外 API。

## 2. 目标与不变量

目标：

- 把 `RedisKVStore.scan(scope, prefix)` 从“扫描整个 Redis keyspace 后过滤前缀”改为“读取当前
  scope 的局部前缀索引，再按原有完整 Redis key 读取 value”。
- 同时把 `RedisKVStore.scopes()` 从全 keyspace `SCAN` 改为读取派生 scope 注册表。
- 支持从当前已有 Redis 数据一次性建立索引，并在后续 insert/update/delete 时原子维护。
- 商业榜单和开源榜单分别从各自当前运行镜像派生新镜像，保留各自已有的 API、模型、代理、配置、
  数据卷和启动参数。

必须保持的不变量：

- 原始业务 key 的命名、数量、内容和 TTL 不变；索引是派生数据，不是第二份记忆真源。
- `scan(scope, prefix)` 返回的 `(logical_key, value)` 集合与升级前一致；跨 scope 仍然严格隔离。
- 新写入在同一次 Redis Lua 原子操作中完成业务 payload 和索引更新，不出现只写 payload 或只写索引。
- 删除业务 key 时同步移除索引；幂等删除语义不变。
- 索引不完整、版本不符或状态不是 `complete` 时，新代码 fail closed，不得静默返回空结果或部分结果。
- `scopes()` 不得把保留的索引 key 识别成用户 scope。
- 索引只服务于 KV 定位；Milvus、Elasticsearch、召回、融合、rerank、过滤、排序和 top-k 语义不变。
- 竞赛 API 的 `/add`、`/search`、`/health`、鉴权 token、响应格式和幂等 ledger 不变。
- 商业和开源继续使用各自独立 Redis volume，不能共享索引状态或记忆数据。
- 商业新镜像必须直接基于当前商业 API 镜像构建；开源新镜像必须直接基于当前开源 API 镜像构建。
- 重启只允许重建对应 API 容器；不得顺带重建 Redis、ES、Milvus、MinIO、etcd、LLM/embedding/rerank
  proxy，也不得改变其他运行参数。

非目标：

- 不迁移、移动、复制或重建任何已有 Redis 记忆。
- 不清理 Redis、Elasticsearch、Milvus 或幂等 ledger。
- 不修改 Schema Temporal 算法、检索链路、prompt、模型或温度参数。
- 不引入 Redis Cluster、RediSearch、Redis Stack 或新数据库。
- 不增加在线双读、索引失败时回退全量 `SCAN` 的兼容路径。
- 不做多个 API 实例共享内存锁或水平扩容。
- 不修改商业和开源 Gateway 镜像。
- 不在本 Phase 处理 LongMemEval 运行中和历史 run 的存储生命周期。

## 3. 当前事实

### 3.1 当前运行镜像

| 服务 | 当前 API 镜像 | 当前 image ID |
| --- | --- | --- |
| 商业 `aml-commercial-v1` | `ghcr.io/chin-alt/aml-memory-api:schema-temporal-98ac517-r4` | `sha256:7ab7fd22bd315f21413d5af584f4f85b277323672bcfa28fe66bad3e65b5c0cf` |
| 开源 `aml-open-source-v1` | `aml-open-source-v1-api:20261031-r5-temp0-nomax` | `sha256:3b84e301422cb8e920fb4117f2feabbad123e604e7c5824aa7b9ed12276e2950` |

两套服务共享相同的 `redis_kv.py` baseline：

```text
/app/agent-memory/jiuwen_memory/storage/kv_impl/redis_kv.py
/usr/local/lib/python3.11/site-packages/jiuwen_memory/storage/kv_impl/redis_kv.py
sha256=cb23f86b345bc1872b9ed28f6413792023d35c8344eb142d10fd70686d602b37
```

运行时实际 import 路径是：

```text
/usr/local/lib/python3.11/site-packages/jiuwen_memory/storage/kv_impl/redis_kv.py
```

`/app/agent-memory` 下也有一份同 hash 基线源码，但仅修改该副本不会改变实际加载模块。镜像必须把修复
文件安装到上面的 site-packages 路径。

两个 API 运行镜像不是字节相同：

- 两者都基于 `schema-temporal-98ac517-r4` 的能力线。
- 开源镜像额外覆盖了 `openai_llm.py`，当前 site-packages hash 为
  `e73638f38c0fd3e0fd6704934de9fcc7b6808ce266d896bc474357f6a2fd0aeb`。
- 商业镜像当前 `openai_llm.py` hash 为
  `a9b523de3544d49a66a7760d38af764fe3d36875202594cae164fbe49a9ff0e1`。

因此不得用一个公共新镜像同时替换两套 API，也不得把商业镜像重新作为开源基镜像。必须分别使用
`FROM` 指向 3.1 表中的两个当前运行镜像。

### 3.2 当前 Redis 和查询行为

- 商业 Redis 容器：`aml-commercial-v1-redis-1`，镜像 `redis:7-alpine`，服务端 `7.4.11`。
- 商业 Redis volume：`aml-commercial-v1_redis-data`。
- 开源 Redis volume：`aml-open-source-v1_redis-data`。
- 两套 Redis volume 独立，不能交叉执行迁移或验证。
- 商业 Redis 排查时约 `351,667` 个 key，测试样本 `expires=0`。
- 商业 Redis 生命周期内已执行约 `7.6` 亿次 `SCAN`，平均约 `4,800 SCAN/s`。
- Python `redis` client 版本为 `8.1.0`。

当前实现：

```python
keys = list(self.client.scan_iter(match=f"{ns}{prefix}*"))
values = self.client.mget(keys) if keys else []
```

`SCAN MATCH` 仍遍历整个 keyspace。Redis 单次 SCAN 很快，但一次业务范围查询会产生大量游标轮询。

当前 `scopes()` 同样执行 `scan_iter(match="*")` 并从完整 key 名称解析 scope。它也必须改为索引读取，
否则 dedup、space manager 和生命周期路径仍可能触发全量 SCAN。

### 3.3 当前服务和配置边界

当前两个 Compose 服务的 API 启动命令相同：

```text
python -m uvicorn aml_adapter.app:create_app --factory \
  --host 0.0.0.0 --port 8000 --workers 1 --no-access-log \
  --timeout-graceful-shutdown 1800
```

当前 API 只挂载：

- `api-state:/app/state`
- `./runtime/memory.yml:/app/runtime/memory.yml:ro`

`server.env` 定义 API key、并发、模型、embedding、rerank、ES index、Milvus collection、代理 URL 和
镜像 tag。开发指南只允许在发布时替换 `AML_API_IMAGE`，其他值必须保持当前运行配置。

当前 Redis 业务写入只经过 `RedisKVStore`。`RedisLockProvider` 使用独立的锁路径，不写记忆 payload。
迁移和验证脚本必须拒绝处理保留索引 key，且不能修改业务 key。

### 3.4 指纹和存储分配事实

2026-11-02 对运行中 ledger 的只读基线如下。迁移和切换时必须在同一服务目录重新读取并比较，不能只
依赖本表中的历史值：

| 服务 | state 目录 | 当前 ledger fingerprint |
| --- | --- | --- |
| 商业 | `/app/state/commercial-qwen38max-schema-temporal-rw-off-v1` | `ac39093bae67924ed14e133a29ad6e79e326bdf26df103e7202caf125e0f418f` |
| 开源 | `/app/state/open-source-gpt4omini-schema-temporal-rw-on-embedv4-v1` | `43cd04d43aaa4f0fb270e4dae1c5ef24f58f3959f11a6f1697f4d21b8251a5f9` |

竞赛 API 的持久化 fingerprint 由 `aml_adapter.backend.Mem2Backend` 在 ledger 打开前计算：

```text
sha256(canonical_json({
  namespace,
  fidelity,
  smoke,
  config: 脱敏后的 namespace target/params,
  globals: 脱敏后的 memory.yml globals,
  adapter: 1,
  repository_evaluation
}))
```

`Mem2Backend._public()` 会移除 key 名包含 `api_key`、`password`、`token` 或 `secret` 的配置项，因此
密钥值不进入 fingerprint。Redis KV 代码 hash、镜像 tag/image ID、overlay hash、索引 key 名、
`SCAN`/`ZRANGEBYLEX` 命令选择也不进入 fingerprint。

反过来，任何会改变上述 settings 的操作仍会改变 fingerprint，例如修改 `AML_NAMESPACE`、fidelity、smoke、
repository evaluation、`runtime/memory.yml` 中非密钥的 namespace target/params 或 globals。本 Phase 禁止
做这些修改；未来若需要修改，必须按既有规则使用新的 state 目录和 namespace，不能把本 Phase 当作跨
fingerprint 迁移。

存储逻辑身份同样不在本 Phase 改动：

- `Mem2Backend.scope()` 固定为
  `org = "aml_" + sha256(AML_NAMESPACE + "\0" + user_id).hexdigest()`，`user = generation`。
- 不得修改 `AML_NAMESPACE`、任何已有 `generation`、ledger 路径/表结构、Redis URL/DB、
  ES index、Milvus collection、ES/Milvus 集合参数或 `runtime/memory.yml`。
- 索引 key 是从现有五段 scope 和逻辑 key 派生的辅助数据；业务 payload 的完整 key、value、数量
  和 TTL 不变。

由此得到两个必须分开的结论：

- 逻辑存储空间不变：已有记忆仍落在原 Redis scope、ES index 和 Milvus collection，不会被重新分配、
  迁移或重建，已有记忆不会因升级不可见。
- 物理空间会增加：每个 scope 的 Sorted Set member、scope registry、状态 key 以及 AOF 中对应写入会
  增加少量 Redis 内存和磁盘占用。不得宣称物理占用完全不变；必须在上线前实测。

当前 Redis 只读基线为商业 `used_memory=371955376` bytes、`DBSIZE=353511`、
`aof_current_size=300442812` bytes；开源 `used_memory=371217024` bytes、`DBSIZE=357492`、
`aof_current_size=338182038` bytes。升级后 `DBSIZE` 必然增加，不能用总 `DBSIZE` 代替 payload 数量
校验；payload 必须通过排除三个保留命名空间后的 manifest 对比。

## 4. 设计与契约

### 4.1 Redis key 和数据布局

新增三个保留命名空间：

```text
!aml-kv-index-state-v1
!aml-kv-scopes-v1
!aml-kv-index-v1:<scope_sha256>
```

约束：

- 保留 key 均不以 `:` 开头，也不符合现有五个 scope segment 加业务 key 的格式。
- 旧版本 `scopes()` 即使看到这些 key，也会因为 key 段数不足而忽略。
- `!aml-kv-index-state-v1`：Redis String，值为 canonical JSON：
  `{"payload_key_count":<int>,"state":"complete","version":"1"}`。
- `!aml-kv-scopes-v1`：Redis Set，member 为 canonical JSON 编码的五段 scope 数组。
- `!aml-kv-index-v1:<scope_sha256>`：Redis Sorted Set，score 固定为 `0`，member 为业务逻辑 key。
- `scope_json` 使用 `json.dumps(segments, ensure_ascii=False, separators=(",", ":"))` 生成 UTF-8 bytes。
- `scope_sha256` 为 `scope_json` bytes 的小写十六进制 SHA-256，不使用字符串拼接分隔符。
- `redis_kv.py` 暴露唯一的 `scope_json_bytes()`、`scope_index_key()`、`index_state_key()` 和
  `scope_registry_key()` helper；`prefix_index.py` 必须 import 这些 helper，禁止复制命名算法。

例如业务完整 key：

```text
aml_user:_:user-1:_:_:/schema/entities/e1
```

对应索引：

```text
scope 数组：["aml_user","","user-1","",""]
scope key：!aml-kv-index-v1:<sha256>
member：/schema/entities/e1
```

业务 payload 仍保存在原完整 key 下。索引 member 只存逻辑 key，不复制 value。

### 4.2 索引状态和 fail-closed

`RedisKVStore` 在第一次执行 `scan()` 或 `scopes()` 前校验：

```json
{"payload_key_count":0,"state":"complete","version":"1"}
```

实际 `payload_key_count` 必须大于等于 `0`，并等于迁移完成时的业务 payload key 总数。
`payload_key_count` 是 backfill 完成时的迁移基线，不是随运行时增删变化的实时计数。运行时写入由
Lua 同步维护索引；`verify` 必须校验当前 payload 与索引的一致性并单独输出该基线，不得要求基线
仍等于当前 payload 数量。以下任一条件抛 `BackendError`：

- 状态 key 不存在。
- JSON 无法解析或字段不匹配。
- `version != "1"`。
- `state != "complete"`。
- `payload_key_count < 0` 或字段不是整数。
- 索引 key 或 scope registry 类型错误。

校验结果按 Redis client URL/host 指纹缓存。同一进程连接配置变化后重新校验。不得在索引未完成时退回
旧 `SCAN`，因为静默回退会掩盖迁移错误并继续制造全量扫描。

### 4.3 原子写入

`insert()` 使用一个 Lua script：

```text
SET full_key value NX [PX ttl]
if SET succeeded:
  ZADD index_key 0 logical_key
  SADD scope_registry scope_json
  return 1
return 0
```

`update()` 使用同一 script 的 `XX` 变体：

```text
SET full_key value XX [PX ttl]
if SET succeeded:
  ZADD index_key 0 logical_key
  SADD scope_registry scope_json
  return 1
return 0
```

返回值映射保持现有错误语义：

- insert 返回 `0`：`ConflictError(entity="key", key=key)`。
- update 返回 `0`：`NotFoundError(entity="key", key=key)`。
- Redis/Lua 执行失败：由 `wrap_backend()` 归一为 `BackendError`。

`delete()` 使用一个 Lua script：

```text
DEL full_key
ZREM index_key logical_key
if ZCARD index_key == 0:
  DEL index_key
  SREM scope_registry scope_json
return number_of_deleted_payload_keys
```

即使 payload 已不存在，也要清理陈旧索引 member，保持删除幂等。

### 4.4 `scan(scope, prefix)`

流程：

1. 校验索引状态。
2. 根据 scope 计算 index key 和 scope JSON。
3. `prefix == ""` 时使用 `ZRANGEBYLEX index_key - +`。
4. 非空时先计算 `prefix_bytes = prefix.encode("utf-8")`，再使用字节范围：
   `client.zrangebylex(index_key, min=b"[" + prefix_bytes, max=b"[" + prefix_bytes + b"\xff")`。
5. 把 member 还原为 `scope_namespace + logical_key` 并执行 `MGET`。
6. 与旧实现一致，跳过扫描与 MGET 之间已删除或过期的 payload。
7. 对缺失 member 执行条件清理 Lua：仅当完整 key 仍不存在时才 `ZREM`；索引为空时同时 `DEL` index
   并 `SREM` scope registry，避免删除并发重写或留下空 scope。
8. 返回 decoded logical key 和原始 bytes value。

约束：

- 前缀筛选由 Redis lex range 完成，不对整个 scope 做客户端遍历。
- `ZRANGEBYLEX` 的上下界必须向 redis-py 传 bytes，不能传 Python `str("\xff")`；后者会编码为 UTF-8
  `c3 bf`，导致中文等多字节 key 漏查。测试必须包含非 ASCII key。
- `scan` 的返回顺序改为逻辑 key 的字典序。旧 `SCAN` 顺序本来就无 API 契约；调用方不得依赖顺序。
- 如果业务代码存在“先截断后过滤”的顺序敏感点，必须先补消费者一致性测试，再决定是否把过滤移到截断前。
- 不允许把 `ZRANGEBYLEX` 改为 `ZSCAN MATCH`，后者仍会遍历整个 scope。

### 4.5 `scopes()`

读取 `!aml-kv-scopes-v1` 的 `SMEMBERS`，逐项 JSON decode 为五段字符串并构造 `Scope`。约束：

- member 非法、字段数量不是 5 或元素不是字符串时抛 `BackendError`。
- 不得回退到全 keyspace `SCAN`。
- scope registry 是派生数据；迁移和修复工具可以从业务 key 重建。
- 当前竞赛 Redis 没有 TTL key。未来如出现 TTL key，`scan()` 的条件清理会逐步删除过期 member；
  registry 可能在所有 key 都过期后暂时保留空 scope，下一次 `scopes()` 对该 scope 执行 `ZCARD == 0`
  清理。

### 4.6 索引状态、事务和恢复

- payload 与索引更新必须在同一个 Lua script 中完成。
- 迁移采用维护窗口，停止 API 写入后从当前 keyspace 一次性 backfill。
- 建索引分页使用 `SCAN COUNT 1000`，只用于迁移，不属于运行查询路径。
- 迁移按 batch pipeline 写入各 scope 的 `ZADD` 和全局 `SADD`。
- 所有 payload key 处理完成且校验通过后，最后写 `state=complete` 标记。
- 迁移失败时不写 complete 标记；重跑时允许重建保留索引 key，但绝不删除业务 key。
- `payload_key_count` 表示迁移时发现并已索引的业务 payload key 总数。
- API 切换后发生的新增和删除不修改迁移基线；`verify` 以当前 keyspace 重建期望集合并检查实际
  index/registry 是否完整，同时单独返回 `state_payload_key_count`。

### 4.7 身份、fingerprint 和配置

- 不改变 LongMemEval method manifest、method fingerprint 或 run store schema。
- 不新增 API、Gateway 或 memory.yml 配置字段。
- Redis 索引版本只固化在镜像代码和索引状态 key 中。
- `AML_API_IMAGE`、镜像 ID、overlay hash 和索引版本写入发布记录，不进入业务响应。
- Redis KV 实现不能在运行中热替换；必须重建 API 容器。
- 新镜像必须保留当前 API 的 `server.env`、`runtime/memory.yml`、state volume、端口、日志轮转、
  healthcheck、stop grace period 和单 worker 设置。
- 不修改 `Mem2Backend.__init__()` 的 fingerprint 输入、canonical JSON 构造顺序、`adapter=1` contract
  或 `Mem2Backend.fingerprint`。
- 不修改 `Mem2Backend.scope()`、ledger schema、现有 generation、`AML_NAMESPACE`、ES index name 或
  Milvus collection name。
- `prefix_index.py fingerprint-audit` 必须调用与 API 相同的 fingerprint 实现，不能复制一套容易漂移的
  公式。输出只允许包含 `computed_fingerprint`、`ledger_fingerprint`、`match` 和脱敏 settings hash，
  不得打印 API key、模型 key 或完整配置。
- `fingerprint-audit` 以只读模式打开 `requests.sqlite3`。退出码 `0` 只在 ledger 已存在 fingerprint 且与
  当前配置计算值完全相等时返回；任一不相等、ledger 不存在或读取失败都必须 fail closed。
- 发布前必须在旧 API 仍在运行时记录 ledger fingerprint；发布前用新镜像对同一 state volume 运行
  `fingerprint-audit`。发布后再次运行 `fingerprint-audit`。三处值必须完全相同。
- 发布前后还要比较 ledger 逻辑 manifest，包括 `settings`、`users` 和 `requests` 三张表的 canonical rows；
  历史 `done=0` 恢复记录必须保留，不得为了让校验通过而清空或改写。
- 发布前后必须比较 `<service>_api-state`、`<service>_elasticsearch-data`、`<service>_milvus-data` 和
  `<service>_redis-data` 的 volume identity；本 Phase 不得替换、删除或重新挂载这些 volume。

### 4.8 错误和重试

- 不增加 Redis 业务 retry。
- Lua script 失败直接抛 `BackendError`，由竞赛 API 现有错误收口处理。
- 索引状态不完整属于部署错误，不映射成空搜索结果。
- 迁移脚本任一校验失败返回非零退出码，不启动新 API。
- 迁移和切换过程不修改 API ledger；已有 request 的重试和幂等语义保持原实现。

### 4.9 基于现行配置的安全重启

商业服务固定目录：`/home/agent-memory/services/aml-commercial-v1`。

开源服务固定目录：`/home/agent-memory/services/aml-open-source-v1`。

发布时只在对应 `server.env` 修改 `AML_API_IMAGE`。执行前必须完成以下检查：

1. 备份对应 `server.env`，备份名包含时间戳。
2. 对比修改前后配置，除 `AML_API_IMAGE` 外不能有差异。
3. `docker compose --env-file server.env config --quiet` 必须成功。
4. 新镜像已经通过 image ID 和模块 hash 校验。
5. Redis backfill、verify 和 payload audit 已通过。
6. 对应 API 没有正在写入或持有 SQLite 写事务的 Add；历史 `done=0` 记录可以存在，但 ledger 逻辑 manifest
   在预检、迁移和切换过程中必须保持不变。
7. 旧 API 的 ledger fingerprint、新镜像 `fingerprint-audit` 结果和预检记录三者完全一致。
8. 临时 Redis 上已记录索引增加后的 `used_memory`、`DBSIZE`、`aof_current_size` 和 volume 使用量；目标
   生产 Redis volume 有足够剩余空间，且 no-eviction 约束不会被触发。

商业发布命令：

```bash
cd /home/agent-memory/services/aml-commercial-v1
docker compose --env-file server.env config --quiet
docker compose --env-file server.env up -d --no-deps --force-recreate api
```

开源发布命令：

```bash
cd /home/agent-memory/services/aml-open-source-v1
docker compose --env-file server.env config --quiet
docker compose --env-file server.env up -d --no-deps --force-recreate api
```

禁止使用 `docker compose down`、`docker compose restart`、删除 volume、`docker system prune` 或重建
整个 Compose project。`restart` 会继续使用旧容器镜像；`down` 和全项目 `up` 会扩大变更范围。
只重建目标 `api` 服务，其他容器保持原容器 ID 和配置。


### 4.10 镜像派生契约

商业 Dockerfile 必须使用以下结构：

```dockerfile
ARG COMPETITION_BASE_IMAGE=ghcr.io/chin-alt/aml-memory-api:schema-temporal-98ac517-r4
FROM ${COMPETITION_BASE_IMAGE}

USER root
COPY redis_kv.py /usr/local/lib/python3.11/site-packages/jiuwen_memory/storage/kv_impl/redis_kv.py
COPY prefix_index.py /app/competition-tools/prefix_index.py
RUN python -m compileall -q \
      /usr/local/lib/python3.11/site-packages/jiuwen_memory/storage/kv_impl/redis_kv.py \
      /app/competition-tools/prefix_index.py
USER appuser
```

开源 Dockerfile 必须使用以下结构，并且不得再次复制或覆盖 `openai_llm.py`：

```dockerfile
ARG COMPETITION_BASE_IMAGE=aml-open-source-v1-api:20261031-r5-temp0-nomax
FROM ${COMPETITION_BASE_IMAGE}

USER root
COPY redis_kv.py /usr/local/lib/python3.11/site-packages/jiuwen_memory/storage/kv_impl/redis_kv.py
COPY prefix_index.py /app/competition-tools/prefix_index.py
RUN python -m compileall -q \
      /usr/local/lib/python3.11/site-packages/jiuwen_memory/storage/kv_impl/redis_kv.py \
      /app/competition-tools/prefix_index.py
USER appuser
```

构建命令固定从 `infra/competition_redis_index` 目录执行，并使用 `--pull=false`，防止同名 tag 被远程
内容替换：

```bash
docker build --pull=false -f Dockerfile.commercial \
  -t aml-commercial-v1-api:20261102-r4-redis-index-v1 .
docker build --pull=false -f Dockerfile.open-source \
  -t aml-open-source-v1-api:20261102-r5-redis-index-v1 .
```

`redis_kv.py` 保持当前 r4 实现，只把原来的相对 import 改为等价的绝对 package import，例如
`from jiuwen_memory.storage._support import ...`。这使仓库测试可以直接导入 overlay 模块；文件复制到
site-packages 后运行时依赖和类继承关系不变。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `infra/competition_redis_index/AGENTS.md` | overlay、迁移工具和测试边界 |
| 新增 | `infra/competition_redis_index/__init__.py` | 允许测试通过主机 `uv_test` 导入 overlay 模块 |
| 新增 | `infra/competition_redis_index/redis_kv.py` | 基于当前 r4 `redis_kv.py` 修改后的运行源码 |
| 新增 | `infra/competition_redis_index/prefix_index.py` | backfill、verify、payload/storage/ledger/fingerprint audit 和保留索引清理 CLI |
| 新增 | `infra/competition_redis_index/Dockerfile.commercial` | 基于当前商业 API 镜像派生 |
| 新增 | `infra/competition_redis_index/Dockerfile.open-source` | 基于当前开源 API 镜像派生 |
| 新增 | `infra/competition_redis_index/README.md` | 构建、迁移、切换、回滚和配置校验命令 |
| 新增 | `tests/unit/competition_memory/__init__.py` | unit test package |
| 新增 | `tests/unit/competition_memory/test_redis_kv_prefix_index.py` | 参数、scope key、状态和错误路径单元测试 |
| 新增 | `tests/integration/competition_memory/__init__.py` | integration test package |
| 新增 | `tests/integration/competition_memory/test_redis_prefix_index.py` | 真实 Redis 7.4 上的 Lua、CRUD、前缀、迁移和 fail-closed 测试 |
| 新增 | `tests/integration/competition_memory/test_redis_payload_parity.py` | 旧集合语义、scope 隔离和 payload audit 对照 |
| 修改 | `infra/AGENTS.md` | 增加竞赛镜像派生和保留索引 key 的边界说明 |

不修改：

- `template/evaluation/`
- `template/gateway/`
- `test` 以外的竞赛 API adapter 源码
- 远端 `compose.yml`
- `runtime/memory.yml`
- `server.env` 中除 `AML_API_IMAGE` 以外的任何字段
- Redis、ES、Milvus、MinIO、etcd 和代理容器

## 6. 实施步骤

1. 从商业当前镜像导出
   `/usr/local/lib/python3.11/site-packages/jiuwen_memory/storage/kv_impl/redis_kv.py`，
   校验 hash 为 `cb23f86b...`，作为 `infra/competition_redis_index/redis_kv.py` 的唯一基线。
2. 先写真实 Redis 失败测试：
   - 当存在大量无关 scope key 时，一次 `scan()` 不应增加 `cmdstat_scan`。
   - 当前实现应因此失败。
3. 实现保留 key、scope hash、状态校验、Lua insert/update/delete、`ZRANGEBYLEX` scan 和 registry scopes。
4. 实现迁移 CLI：
   - `backfill`：建立 scope index、scope registry 和 complete marker。
   - `verify`：逐 key 检查索引成员、scope 和数量，检查 registry 无多余 scope。
     同时报告当前 payload 数与 backfill 时的 `state_payload_key_count`，两者不要求相等。
   - `payload-audit`：输出业务 payload key 数量、key manifest SHA-256 和 value manifest SHA-256。
   - `reset-index`：只删除三个保留命名空间，必须显式传入 `--confirm-reserved-index-only`。
   - `fingerprint-audit`：用 API 同一实现计算 fingerprint，只读比较 ledger 中的值；不一致返回非零。
   - `storage-audit`：输出 `used_memory`、`DBSIZE`、`aof_current_size`、保留索引 key 数量和 `/data`
     volume 使用量；同时单独输出排除保留索引 key 后的 payload key 数量。
   - `ledger-audit`：只读输出 `settings`、`users`、`requests` 三张表的 canonical manifest SHA-256，以及
     `requests` 总数和 `done=0` 数量。
5. 为所有会使用 `scan()` 的 Schema 路径补集合语义回归，重点检查
   `SchemaEntityRegistry.list()` 的先截断后过滤行为；如顺序变化导致结果集合变化，在同一 Phase 中把
   过滤移到截断前并测试。
6. 分别构建两个派生镜像：
   - `aml-commercial-v1-api:20261102-r4-redis-index-v1`
   - `aml-open-source-v1-api:20261102-r5-redis-index-v1`
7. 校验开源镜像保留原 `openai_llm.py` hash；商业镜像保留商业 hash；两个新镜像的
   `redis_kv.py` 使用同一新 hash。
8. 使用 `BGSAVE` 快照启动临时 Redis，在临时 Redis 上完成 backfill、verify、API Add/Search smoke 和
   历史 payload parity。临时 Redis 与生产 volume 完全隔离。
9. 商业维护窗口：
   - 在任何停止动作前记录 ledger fingerprint、ledger manifest、payload manifest 和 Redis
     storage metrics；历史 `done=0` 只记录为基线，不得清理。
   - 用商业新镜像对现有 state volume 运行 `fingerprint-audit`，要求与当前 ledger 完全一致。
   - 暂停官网到商业 API 的新请求。
   - 等待在飞 Add 完成，确认没有 API 请求仍持有 SQLite 写事务或后端写入。
   - 停止商业 API，仅保持 Redis/ES/Milvus/proxy 运行。
   - 执行 `BGSAVE` 并记录当前业务 payload audit 和 storage audit。
   - 用商业新镜像执行 backfill 和 verify。
   - 再执行 payload audit，要求与迁移前完全一致；再执行 storage audit，记录仅由索引引入的增量。
   - 重新执行 `fingerprint-audit` 和 `ledger-audit`，值与停止流量前完全相同。
   - 在 `server.env` 只更新 `AML_API_IMAGE` 并重建 `api`。
   - 新容器进入 healthy 后再次执行 `fingerprint-audit`、`ledger-audit` 和 `payload-audit`。
   - 运行 health、历史 Search、新 Add/Search 和 Add replay smoke。
   - 恢复商业流量并观察 `SCAN`、`ZRANGEBYLEX`、429、499、5xx 和 Add 延迟。
10. 商业稳定后，再对开源执行同样流程；不得并行操作两个 Redis volume，也不得复用商业迁移输出。
11. 更新本指南第 10 节，记录镜像 ID、overlay hash、迁移数量、audit hash、测试结果和实际切换时间。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| scope key、prefix 上界和状态 JSON 纯逻辑正确 | unit | `uv_test python -m unittest tests.unit.competition_memory.test_redis_kv_prefix_index -v` | 不依赖外部服务，能精确覆盖边界 |
| insert/update/delete 与索引同事务；冲突和缺失错误不变 | integration | `uv_test python -m unittest tests.integration.competition_memory.test_redis_prefix_index -v` | 必须使用真实 Redis Lua 验证 |
| 大量无关 key 存在时 scan 不执行全 keyspace SCAN | integration | 同上，比较 `INFO commandstats cmdstat_scan` 前后值 | 只有真实 Redis 能证明命令模式 |
| 旧 payload 集合、value 和 scope 隔离不变 | integration | `uv_test python -m unittest tests.integration.competition_memory.test_redis_payload_parity -v` | 直接比较旧 payload key 与新索引 scan 结果 |
| 索引缺失/不完整时 fail closed | integration | `test_redis_prefix_index.py` | 防止静默漏数据 |
| scope registry 不包含保留 key，删除最后一个 key 后 scope 消失 | integration | `test_redis_prefix_index.py` | 覆盖旧 `scopes()` 语义 |
| TTL key 过期后 scan 不返回；条件清理不误删重写 key | integration | `test_redis_prefix_index.py` | 覆盖通用 KV 契约和清理竞态 |
| 迁移可重复执行且 complete marker 最后写入 | integration | `test_redis_prefix_index.py` | 证明中断恢复不会把半成品标记为完成 |
| Schema 消费方不因 scan 顺序改变漏结果 | integration | `test_redis_payload_parity.py` | 直接验证历史 scope 上的过滤和截断集合 |
| 新镜像保留各服务现有模型覆盖和启动入口 | image smoke | `docker run --rm <image> python -c ...` | 证明镜像 lineage 和实际 import 文件 |
| 新镜像计算出的 fingerprint 与现有 ledger 完全一致 | image smoke / migration CLI | `prefix_index.py fingerprint-audit --state-dir ... --config ...` | 使用 API 同一实现，直接证明升级不会触发 fingerprint 门禁 |
| 升级只增加保留索引，不改变 payload key/value/TTL | integration | `test_redis_payload_parity.py` | 隔离保留命名空间后逐 key 和 value 对比 |
| ledger schema 和逻辑内容不被迁移工具修改 | integration | `test_redis_payload_parity.py` + `ledger-audit` | 前后 canonical manifest 和 `done=0` 记录完全一致 |

针对性测试命令：

```bash
uv_test python -m unittest tests.unit.competition_memory.test_redis_kv_prefix_index -v
uv_test python -m unittest tests.integration.competition_memory.test_redis_prefix_index -v
uv_test python -m unittest tests.integration.competition_memory.test_redis_payload_parity -v
```

当前 API 镜像没有安装 pytest。最终镜像验证使用标准库 unittest，并在从当前镜像派生的新镜像内执行，
保证 `jiuwen_memory==0.2.0`、`redis==8.1.0` 和实际 site-packages 文件与生产一致：

```bash
docker network create aml-redis-index-test
docker run -d --rm --name aml-redis-index-test \
  --network aml-redis-index-test redis:7-alpine

docker run --rm --network aml-redis-index-test \
  -e COMPETITION_TEST_REDIS_URL=redis://aml-redis-index-test:6379/0 \
  -v "$PWD:/repo:ro" -w /repo \
  aml-commercial-v1-api:20261102-r4-redis-index-v1 \
  python -m unittest tests.integration.competition_memory.test_redis_prefix_index -v
```

同一命令对开源新镜像重复执行。测试 URL 只能指向临时 Redis，测试代码必须拒绝生产 Redis host/port，
并在开始前清理仅用于测试的 DB 0。

镜像内容校验：

```bash
docker run --rm --entrypoint python \
  aml-commercial-v1-api:20261102-r4-redis-index-v1 -c \
  "import hashlib,inspect; from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore; p=inspect.getfile(RedisKVStore); print(p); print(hashlib.sha256(open(p,'rb').read()).hexdigest())"

docker run --rm --entrypoint python \
  aml-open-source-v1-api:20261102-r5-redis-index-v1 -c \
  "import hashlib,inspect; from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore; from jiuwen_memory.common.llm.llm_impl.openai_llm import OpenAILLM; print(inspect.getfile(RedisKVStore)); print(hashlib.sha256(open(inspect.getfile(OpenAILLM),'rb').read()).hexdigest())"
```

指纹、ledger 和存储审计使用以下固定 CLI。实现时三个命令必须支持只读运行，并拒绝在 ledger 或 state
目录不存在时自动创建新文件：

```bash
python /app/competition-tools/prefix_index.py fingerprint-audit \
  --state-dir "$AML_STATE_DIR" \
  --config "$AML_MEMORY_CONFIG"

python /app/competition-tools/prefix_index.py ledger-audit \
  --state-dir "$AML_STATE_DIR"

python /app/competition-tools/prefix_index.py storage-audit \
  --redis-url "$AML_REDIS_URL"
```

命令必须在目标 API 容器环境中执行，以继承同一 `AML_NAMESPACE`、`AML_EXTRACTION_FIDELITY`、
`AML_LOCAL_SMOKE` 和 `AML_REPO_EVAL`。不得把这些值改写成测试值；任何改写都会造成 fingerprint 不一致。

Phase 收尾验证：

```bash
uv_test python -m unittest discover -s tests/unit/competition_memory -v
uv_test python -m unittest discover -s tests/integration/competition_memory -v
uv_test python -m unittest discover -s tests -v
```

真实 API smoke 使用现有竞赛 smoke 路径，分别覆盖商业和开源：

```text
GET  /health
POST /add
POST /add 同 request replay
POST /search
不同 user_id 隔离
```

smoke 使用唯一临时 user 和 request id，不清理已有用户数据，不重建 ledger。

## 8. 验收与回滚

行为验收：

- 正常流量下 `RedisKVStore.scan()` 不再产生全 keyspace `SCAN`。
- `SCAN` command count 只在迁移或显式管理操作时增长。
- `/add`、`/search`、`/health`、鉴权和响应 schema 与当前一致。
- 历史 Search 返回集合与新实现索引查询一致。
- 新 Add 写入后立即可被同 scope Search 和后续 Add 流程读取。
- 商业与开源 Redis 的 index/state/scope registry 各自独立。

数据验收：

- 迁移前后业务 payload key 数量和 key manifest SHA-256 完全一致。
- 迁移前后业务 payload value manifest SHA-256 完全一致。
- 索引 verify 为 0 缺失、0 额外、0 scope 错误。
- 迁移前后 ledger 数量和内容不变。
- 新镜像不修改 Redis、ES 或 Milvus 的业务数据布局。
- 迁移前、backfill 后、API 切换后三次 `fingerprint-audit` 都等于 ledger 当前基线；商业和开源分别
  为 `ac39093bae67924ed14e133a29ad6e79e326bdf26df103e7202caf125e0f418f` 和
  `43cd04d43aaa4f0fb270e4dae1c5ef24f58f3959f11a6f1697f4d21b8251a5f9`。
- 迁移前后 `AML_NAMESPACE`、所有已有 generation、ES index、Milvus collection 和 volume identity
  完全一致。
- 迁移前后 ledger `settings`、`users`、`requests` canonical manifest SHA-256 完全一致；历史 `done=0`
  记录数量和内容不得变化。
- 业务 payload 的完整 key、value、TTL、key 数量和 value manifest 完全一致；索引 member、scope registry
  和状态 key 必须被审计工具排除在 payload manifest 外。
- Redis `DBSIZE`、`used_memory` 和 `aof_current_size` 的增加量已记录，且可由保留索引 key 解释；没有
  无法解释的 payload key 增长、eviction 或 AOF 写入失败。

镜像验收：

- 商业镜像的 parent/base 可追溯到
  `ghcr.io/chin-alt/aml-memory-api:schema-temporal-98ac517-r4`。
- 开源镜像的 parent/base 可追溯到
  `aml-open-source-v1-api:20261031-r5-temp0-nomax`。
- 两个镜像实际 import 的 `redis_kv.py` hash 相同且等于新构建产物。
- 开源镜像保留原 `openai_llm.py` hash，商业镜像保留商业 `openai_llm.py` hash。
- 新镜像启动命令仍为 `uvicorn aml_adapter.app:create_app --factory --workers 1`。
- 新镜像的 `aml_adapter/backend.py`、`aml_adapter/state.py`、`runtime/memory.yml` 和所有 fingerprint
  输入文件的 SHA-256 必须与切换前运行镜像内的对应文件完全相同。

性能验收：

- 对一个包含至少 10,000 个无关 key 的测试 keyspace，执行带前缀 `scan()` 时 `cmdstat_scan` 增量必须为 0。
- 同一测试中 `cmdstat_zrangebylex` 增加，`mget` 只请求匹配前缀的结果。
- 线上不设置不经验证的固定延迟承诺；观察 Add p95、499、5xx 和 Redis ops/sec 的下降趋势。
- 商业和开源必须分别在各自的生产规模快照上记录索引增量；生产 volume 的剩余空间必须覆盖预估
  增量并保留迁移期间 AOF/RDB 临时峰值，容量不足时不得切换。

回滚：

- 停止新 API 新请求，等待当前 Add 完成。
- 将对应 `server.env` 的 `AML_API_IMAGE` 恢复为第 3.1 节旧镜像 tag。
- 仅执行 `docker compose --env-file server.env up -d --no-deps --force-recreate api`。
- 保留业务 payload、ledger、ES 和 Milvus 数据。
- 保留新增索引 key；旧镜像会忽略这些 key，不需要立即删除。
- 如确认不再回滚，可用 `reset-index` 只删除保留索引 key；该操作不得触碰任何业务 key。

## 9. 风险与未决事项

风险：

- `scan` 顺序由旧 SCAN 顺序变为逻辑 key 字典序。虽然顺序不属于 API 契约，但部分 Schema 代码会先
  `[:limit]` 再过滤；实现必须用消费者测试证明结果集合不变，必要时把过滤移到截断前。
- 如果存在绕过 `RedisKVStore` 的直接 Redis 写入，索引会遗漏。竞赛场景要求所有业务写入只走服务 API；
  迁移 verify 不通过时禁止上线。
- 索引增加 Redis 内存和 AOF 体积。上线前记录内存增量，容量不足时不得启动迁移。
- fingerprint 不包含代码和镜像，因此本 Phase 不会因 `redis_kv.py` 改变产生新 fingerprint，但这也意味着
  不能仅靠该值证明 payload 未被修改。必须同时依赖 payload manifest、ledger manifest 和 `storage-audit`。
- 物理空间会增长，不能把“逻辑存储不变”误解为 Redis 内存、AOF 或 volume 使用量完全不变。
- 当前 Redis 为 standalone。Lua 一次操作多个保留 key 和 payload key，不适用于 Redis Cluster；
  本 Phase 明确不引入 Cluster。
- TTL key 的过期不会主动更新 scope registry；`scan` 条件清理和 `scopes()` 空索引清理负责最终收敛。
  当前竞赛业务 payload 为永久 key。
- 暂停 API 时官网可能超时并重试。不得清空 ledger 或更换 request_id，恢复后由现有幂等和
  dirty recovery 处理。
- 开源和商业镜像存在不同 LLM overlay，任何错误复用镜像都会改变模型行为。发布验收必须比较
  `openai_llm.py` hash 和容器启动参数。

未决事项：无。

## 10. 实施结果

状态：`deployed`。代码、两套派生镜像、生产规模快照验证、隔离完整链路和商业/开源生产切换均已
完成；没有修改 Redis、ES、Milvus、MinIO、etcd 业务 volume、`runtime/memory.yml` 或模型配置。

### 10.1 镜像与源码

| 服务 | 新镜像 | image ID | 大小 |
| --- | --- | --- | ---: |
| 商业 | `aml-commercial-v1-api:20261102-r4-redis-index-v1` | `sha256:7fc45d592e58d4daabe351388b1ecc26da082a6b2dc3be7faa821d6b8fc8bc98` | 595,533,124 bytes |
| 开源 | `aml-open-source-v1-api:20261102-r5-redis-index-v1` | `sha256:174a95ae43ae602a4139ba3c9a280e58335809e43e6d431266e72d6e6c085ca5` | 595,556,719 bytes |

镜像 lineage：

- 商业 `FROM ghcr.io/chin-alt/aml-memory-api:schema-temporal-98ac517-r4`。
- 开源 `FROM aml-open-source-v1-api:20261031-r5-temp0-nomax`。
- 两套实际 import 的 `redis_kv.py` 均为
  `0e8d50443ce24e4f35c9b1149a357695c31ee82f0aa8d97c0515520ed822edad`。
- `prefix_index.py` SHA-256 为
  `97322a74e047684d8e3be5e0173d4045d4fee92f2c2bd3fd25156e57a587daef`。
- 商业 `openai_llm.py` 保持
  `a9b523de3544d49a66a7760d38af764fe3d36875202594cae164fbe49a9ff0e1`。
- 开源 `openai_llm.py` 保持
  `e73638f38c0fd3e0fd6704934de9fcc7b6808ce266d896bc474357f6a2fd0aeb`。

### 10.2 生产规模快照

| 项目 | 商业 | 开源 |
| --- | ---: | ---: |
| payload key | 353,511 | 357,494 |
| scope | 95 | 99 |
| 保留索引 key | 97 | 101 |
| 索引 verify | 0 缺失 / 0 额外 | 0 缺失 / 0 额外 |
| key manifest SHA-256 | `6f9efee4af7d26585ef493fd5759dd34c1b1c48d7d71b2bfd5353b98c51111d3` | `449d3a53f6947c70648b123db71dba54f451f326d1937a1c3f19e17c13e58db0` |
| value manifest SHA-256 | `10cf1fd640dc032fc0af760e4f1373341edad50f5e60c9c4dad8bfaa5bd270bf` | `1e6a0ec5e4af5eb0cf363082718eec2b4a075ae55bf895d9c716c22ba69babd7` |
| expiry manifest SHA-256 | `678a84f1ff58420afd8cd5d915028c8ff02424d4d8dbd5f64fc0449f932c4792` | `cedaac7841e96b8d2335a175b84c5091c5e903d79abb034975763c8d21715839` |
| `DBSIZE` | 353,608 | 357,595 |
| `used_memory` | 434,152,592 bytes | 433,701,400 bytes |

相对第 3.4 节迁移前基线，快照 `used_memory` 分别增加 62,197,216 bytes 和
62,484,376 bytes；`DBSIZE` 增量分别为 97 和 101，全部由保留索引 key 解释。快照 Redis 未启用
AOF，因此本阶段没有可比的 `aof_current_size`；生产切换时必须在维护窗口重新采集 AOF 和 volume
增量。

历史 payload parity 由升级前后 manifest 直接证明：索引只增加派生 key，没有重新分配或改写
业务 scope、payload key、value、TTL、ES index 或 Milvus collection。

### 10.3 身份和 ledger

- 商业 ledger fingerprint：
  `ac39093bae67924ed14e133a29ad6e79e326bdf26df103e7202caf125e0f418f`，`fingerprint-audit` match。
- 开源 ledger fingerprint：
  `43cd04d43aaa4f0fb270e4dae1c5ef24f58f3959f11a6f1697f4d21b8251a5f9`，`fingerprint-audit` match。
- 迁移预检时两套 ledger 均记录到 48 条 `done=0` 恢复记录；迁移工具只读，没有清空或改写这些记录。
- 隔离完整链路中 `fingerprint-audit` 返回 computed/ledger 完全一致，match=true。
- 生产服务仍在持续处理请求，ledger 是运行中数据；本阶段没有切流，因此不把当前瞬时 manifest 当作
  切换前/后验收基线。

### 10.4 测试结果

- 单元测试：4/4 通过。
- 商业最终镜像真实 Redis 集成：8/8 通过。
- 开源最终镜像真实 Redis 集成：8/8 通过。
- 商业生产规模快照集合语义对照：1/1 通过。
- 开源生产规模快照集合语义对照：1/1 通过。
- 商业最终镜像 payload/ledger parity：2/2 通过。
- 开源最终镜像 payload/ledger parity：2/2 通过。
- 10,000 个无关 key 的前缀查询未增加 `cmdstat_scan`，`cmdstat_zrangebylex` 增加。

隔离完整链路使用独立 Compose project、namespace、state slug 和 Redis volume；真实组件包括竞赛 API、LLM
Gateway、Embedding Gateway、Rerank Gateway、Redis、Elasticsearch、Milvus、MinIO 和 etcd。由于外部 LLM
与 SiliconFlow rerank 上游不可用，只把这两个外部上游替换为本地契约 mock；mock 不是镜像或部署配置的一部分。

- `GET /health`：200。
- `POST /add`：200；Schema selection 和 Schema extraction 均实际调用。
- `POST /add` 同 request replay：200，没有重复处理。
- 同用户 `POST /search`：200，命中 `In 2025, Mia moved from Beijing to Hangzhou`。
- 跨用户 `POST /search`：200，返回 `{"data":[]}`。
- query rewrite 和真实 Rerank Gateway 均被调用。
- Search 后 Redis commandstats 为 `zrangebylex=1`、`mget=5`、`scan=0`。
- Redis verify：23 payload、4 scope、0 missing/extra；payload/storage/ledger/fingerprint audit 全部成功。

收尾复验使用全新的 request ID 和独立 user scope，结果如下：

- 全量回归共运行 334 项，0 failure、0 error、13 skip；未配置集成 Redis 时三份 competition integration 均正确 Skip。
- `health/add/add replay/search/cross-user search` 均为 HTTP 200；Add 重放前后 `DBSIZE` 均为 44。
- Search 期间 `zrangebylex=1`、`mget=5`、`scan=0`；LLM 和 Rerank Gateway audit 各新增 1 条。
- Redis verify：37 payload、5 scope、0 missing/extra；ledger 与 computed fingerprint 完全一致。

### 10.5 偏离、遗留和回滚

- 外部 LLM 与 rerank 的代理由隔离 mock 验证；正式切换仍使用各服务当前生产上游和 key。
- 生产切换已于 2026-11-02 完成；迁移前后 payload、ledger 和 fingerprint 均保持一致。
- 发布后完整 Search 验收受现有外部 SiliconFlow 余额 402 阻塞，见 10.6。
- 未执行生产回滚演练；回滚路径和保留索引 key 的命令已固化在模块 README。
- 无代码或设计未决事项。

### 10.6 生产部署记录（2026-11-02）

商业和开源均按“Gateway → Redis backfill → API”顺序逐套切换，没有同时重建两套 API。

| 项目 | 商业 | 开源 |
| --- | ---: | ---: |
| API 镜像 | `aml-commercial-v1-api:20261102-schema-cache-redis-v1` | `aml-open-source-v1-api:20261102-schema-cache-redis-v1` |
| image ID | `sha256:96c0bb827fa34500b7413c4b0c986a4190829bbd3854142a8694c9332fb7d03e` | `sha256:94a9b1339f435ad7268204faf52d706a8b951b64d2bd6d07b027e668e736cf83` |
| 迁移时 payload | 358,997 | 366,975 |
| 迁移时 scope | 96 | 99 |
| 保留索引 key 增量 | 98 | 101 |
| verify | 0 missing / 0 extra | 0 missing / 0 extra |
| payload manifest | 迁移前后完全一致 | 迁移前后完全一致 |
| ledger manifest | 迁移前后完全一致 | 迁移前后完全一致 |
| fingerprint | `ac39093b...0f418f`，match | `43cd04d4...51a5f9`，match |

Redis 物理增量：

- 商业 `used_memory` 由 378,994,544 增至 441,861,496 bytes（+62,866,952）；
  `DBSIZE` 由 358,997 增至 359,095。
- 开源 `used_memory` 由 380,727,408 增至 445,108,728 bytes（+64,381,320）；
  `DBSIZE` 由 366,975 增至 367,076，AOF 增加 72,828,311 bytes。
- 增量和保留 key 数完全吻合，业务 payload key/value/TTL、scope 和持久化身份未变。

发布后生产直测 `RedisKVStore.scopes()` + `scan()`：两套均只执行 `SMEMBERS` 和
`ZRANGEBYLEX`，`cmdstat_scan` 为 0。开源活库并发读取时 verify 曾观察到一次瞬时 extra
成员；短暂停写后复验为 0 missing / 0 extra，API 随即恢复 healthy。

商业和开源配置只改变了 `AML_API_IMAGE`、Gateway revision（3→4）、`cache_mode`（`bypass`→
`read-write`）及服务本地 `cache_path`；模型、温度、上游 URL、key pool、并发、RPM 和冷却配置不变。
发布备份位于各自服务的 `release-backup-20261102-schema-cache-redis-v1/`。

完整 Search 验收被现有外部 SiliconFlow 余额错误阻塞：商业 Embedding 与两套 Rerank 均返回
HTTP 402 `account balance insufficient`。该错误在本次发布前已经持续出现，和 Redis/Gateway/API
改动无关；API 保持 healthy，Redis 局部索引和 Schema cache 已分别通过直测与真实 miss/hit 验证。
