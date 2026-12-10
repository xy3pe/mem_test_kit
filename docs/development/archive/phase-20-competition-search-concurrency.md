# Phase 20: 竞赛 Search 同用户并发

状态：implemented

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.3、4.1、
  12.2、12.3 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 3、12 节。
- 工程结构：`docs/architecture/engineering-structure.md` 中 Gateway、evaluation
  model access 与基础设施边界。
- 前置 Phase：
  - `docs/development/competition-memory-add-idempotency.md`
  - `docs/development/phase-17-competition-redis-prefix-index.md`
  - `docs/development/phase-18-schema-extract-gateway-cache.md`
  - `docs/development/phase-19-competition-query-rewrite-prompt.md`
- 当前问题证据来自两套正在运行的 API 容器只读检查，不以旧镜像标签或历史文档推断代码。

本 Phase 只改变竞赛 API 容器内的同一用户 Add/Search 协调方式。LongMemEval 的
run、method fingerprint、Gateway、模型缓存和存储实现都不在本 Phase 范围内。

## 2. 当前运行事实

### 2.1 商业竞赛 API

- 容器：`aml-commercial-v1-api-1`
- 当前镜像：`aml-commercial-v1-api:20261102-schema-cache-redis-v1`
- 当前 image ID：`sha256:96c0bb827fa34500b7413c4b0c986a4190829bbd3854142a8694c9332fb7d03e`
- API 监听：容器内 `8000`，宿主机仅绑定 `127.0.0.1:8011`
- 启动方式：单进程 Uvicorn，`workers=1`
- 状态目录：`/app/state/commercial-qwen38max-schema-temporal-rw-off-v1`
- `AML_MAX_CONCURRENCY=64`
- `AML_MAX_WAITING_REQUESTS=256`
- LLM：`qwen3.8-max-0902`
- Embedding：`BAAI/bge-m3`
- Rerank：`BAAI/bge-reranker-v2-m3`
- Query rewrite：关闭
- `memory.yml` SHA-256：
  `64693b1fca835dc2f96b164541581208da8f0d71571c81ef105d7dabc4e63df6`

### 2.2 开源竞赛 API

- 容器：`aml-open-source-v1-api-1`
- 当前镜像：`aml-open-source-v1-api:20261104-query-rewrite-prompt-v1`
- 当前 image ID：`sha256:1a1f25addc22f98a448f83f777624943a7675ca9ff780a1d4f2e40281f031808`
- API 监听：容器内 `8000`，宿主机仅绑定 `127.0.0.1:8012`
- 启动方式：单进程 Uvicorn，`workers=1`
- 状态目录：`/app/state/open-source-gpt4omini-schema-temporal-rw-on-embedv4-v1`
- `AML_MAX_CONCURRENCY=64`
- `AML_MAX_WAITING_REQUESTS=256`
- LLM：`gpt-4o-mini`
- Embedding：`text-embedding-v4`
- Rerank：`BAAI/bge-reranker-v2-m3`
- Query rewrite：开启
- `memory.yml` SHA-256：
  `e8f7f1481a201d527ba5e19703fd7298365075146492ceb65fec474a69649489`

### 2.3 两套容器共同代码基线

以下文件在两套容器中的 SHA-256 完全相同：

| 文件 | SHA-256 |
| --- | --- |
| `/app/adapter/aml_adapter/admission.py` | `fe6f61c15bb706ecda8ac793f4348561b07ff4c6df544897b6425f39ece3b677` |
| `/app/adapter/aml_adapter/service.py` | `bcac15dd7abfec0e2e291407aa9036ec699bcad7a70d5914c5ac44657b6a0def` |
| `/app/adapter/aml_adapter/app.py` | `5f37b6579eaf2600665bcf464165c99a5408e78e608ea13db903ab7df85a30f8` |
| `/app/adapter/aml_adapter/state.py` | `68ce9fae1da9ad4337b4ad22956782f41eb21c1979dc9ffca44912835f7457c9` |

因此并发实现可以共用一份源码，但商业和开源生产镜像必须分别从上述两个当前运行镜像派生，
不得合并成一个运行镜像。

### 2.4 故障基线

当前 `AdmissionController.search()` 和 `Add` 一样获取 `_user_gate(user_id)`：

```text
Search
-> _capacity()
-> _user_gate(user_id)
-> _running_slot()
-> backend.search()
```

这使同一用户的所有 Search 串行执行。竞赛流量集中到单一 `user_id` 时，24 个并发 Search
会在 API 层排队，即使全局还有执行槽也不能使用。

现有相关不变量必须保留：

- 同一用户的 Add 串行。
- Add 成功后，后续 Search 必须看到已发布的新 generation。
- Search 不能读取 Add 正在构造的半完成 generation。
- 不同用户互不阻塞。
- `AML_MAX_CONCURRENCY=64` 和 `AML_MAX_WAITING_REQUESTS=256` 继续生效。
- 超过总准入容量仍返回 `429 capacity_exceeded`。
- API JSON、鉴权、错误格式、ledger schema 和 backend fingerprint 不变。

## 3. 目标与不变量

目标：

- 同一用户已经提交的多个 Search 可以并发执行。
- Add 仍是独占写入；Search 与 Add 不并行访问同一用户 generation。
- 新 Search 不会因为持续读流量而无限延迟后续 Add。
- `dirty` 用户的恢复性重建在同一时刻最多执行一次。

必须保持的不变量：

- 一个用户的 Add 在整个执行期间独占该用户 gate。
- 同一用户的多个 Search 可以共享 gate，但执行总并发不超过
  `AML_MAX_CONCURRENCY`。
- 同一用户 Add 到达后，后续 Search 必须排在 Add 后；Add 完成后 Search 才能读取新
  generation。
- 同一用户 Search 运行期间到达的 Add 等待全部已进入 gate 的 Search 完成。
- `dirty=1` 时只能有一个返回路径执行 `rebuild()`。
- 命中已提交 generation 的 Search 不写 ledger、不改 Redis/ES/Milvus、不触发 rebuild。
- `/health` 不等待用户 gate 或 backend 执行槽。
- 接口路径、请求/响应 schema、鉴权方式、模型参数、Embedding、Rerank 和缓存配置不变。

非目标：

- 不修改 Gateway 的 key 池、RPM、全局并发、冷却或缓存逻辑。
- 不修改 Redis prefix index、Elasticsearch、Milvus、MinIO 或数据目录。
- 不增加多 API worker 或多实例共享状态。
- 不实现跨进程读写锁。
- 不修改 `request_id`、ledger 内容、generation 规则或 fingerprint。
- 不新增对外异步 Search、callback、SSE 或轮询接口。
- 不为 Search 增加独立的前端请求上限、per-user 并发配置或新热加载项。
- 不删除或重建现有竞赛 memory store。

## 4. 设计与契约

### 4.1 对外接口

以下接口保持不变：

- `GET /health`
- `POST /add`
- `POST /search`
- `Authorization: Bearer <key>` / `Authorization: Token <key>` / `X-API-Key`

Search 请求和成功响应不变：

```json
{
  "query": "Which answer best matches the memory?",
  "options": ["A. First answer", "B. Second answer"],
  "user_id": "eval:<run_id>:locomo:conv-0",
  "top_k": 100
}
```

```json
{
  "data": [
    {
      "id": "mem_123",
      "content": "remembered fact text",
      "score": 0.87,
      "created_at": "2026-07-01T12:00:00Z"
    }
  ]
}
```

`options` 仍只接受但不参与构造答案或筛选 recall。

### 4.2 用户级读写协调

删除现有 `_user_gate()` 的单锁实现，替换为单个按用户引用计数的公平读写 gate。

每个用户 gate 维护：

- 当前 Search reader 数量。
- 当前 Add writer 是否运行。
- FIFO waiter 队列。
- 等待中的 writer 和 reader future。
- gate 引用计数；最后一个 holder/waiter 离开后从字典删除。

调度规则：

1. 无 writer、无 waiter 时，新 Search 立即进入 reader 集合。
2. 有 active writer 或存在排队 waiter 时，新 Search 进入 FIFO 队列。
3. 只在没有 active writer 且没有 active Search 时启动 Add writer。
4. writer 释放后，先执行队列头部连续的 Search reader；遇到下一个 Add writer 停止。
5. Add 到达后，后到 Search 不得越过 Add。
6. 每个 waiter 被取消时必须从队列删除并调用 `task_done` 等价的容量清理逻辑，
   不能泄漏 gate 引用或永久阻塞后续请求。

不得保留旧 `_user_gate()` 作为兼容路径。`add()` 使用 writer context，`search()` 使用
reader context，旧单锁代码和对应测试同次删除。

### 4.3 Search 执行路径

正常 Search：

```text
POST /search
-> authenticate/schema validation
-> _capacity()
-> user read gate
-> _running_slot()
-> to_thread.run_sync(MemoryService._search)
-> ledger.user()
-> committed generation
-> backend.search()
-> release globally and per-user
```

同一用户的 16 至 64 个正常 Search 可以同时进入 `_running_slot()`，实际并发数仍由
`AML_MAX_CONCURRENCY` 控制。

### 4.4 Add 执行路径

Add：

```text
POST /add
-> digest/classify/flight coalescing
-> _capacity()
-> same-user FIFO waiter
-> user write gate
-> _running_slot()
-> to_thread.run_sync(MemoryService._add)
-> Ledger.prepare()
-> backend.add() / rebuild()
-> Ledger.finish()
-> release
```

`AddFlight`、digest conflict、同 request 合并和 `request_id_payload_conflict` 语义不变。

### 4.5 Dirty 用户恢复

正常 clean 用户的 Search 只读，不获取任何写锁。

`MemoryService` 增加按用户引用计数的同步 rebuild gate，只在
`ledger.user(user_id)["dirty"] == True` 时进入：

```text
_search()
-> user = ledger.user()
-> user is None       => {"data": []}
-> user dirty == false => backend.search(committed generation)
-> user dirty == true
   -> acquire per-user rebuild gate
   -> re-read user
   -> still dirty      => rebuild()
   -> not dirty        => use newly committed generation
   -> release rebuild gate
   -> backend.search()
```

这样多个 Search 同时命中一个崩溃后遗留的 dirty 用户时，只有第一个执行历史重放，其余请求在
重新读取后使用同一个 committed generation。该锁只在 dirty recovery 路径使用，不串行正常
Search。

Add active 时 Search 根本无法进入 reader gate，因此 Add 处理中不会被多个 Search 误判为
stale dirty 并并发 rebuild。

### 4.6 准入、错误和超时

- `_capacity()` 继续统计唯一请求；达到 64 + 256 上限返回 429。
- 等待用户 gate 不占用 AnyIO worker thread。
- 只有获得 reader/writer gate 和全局执行槽后才调用 `to_thread.run_sync()`。
- backend 异常仍返回 `503 backend_unavailable` 和 `Retry-After: 30`。
- 409 仍只表示同一 `(user_id, request_id)` 的 payload digest 冲突。
- 不改 API、Gateway 或上游模型 timeout。
- Search 取消时不得释放仍被其他 reader 使用的 generation。

### 4.7 身份、fingerprint 和数据

- API 行为改动不进入 `Mem2Backend.fingerprint`。
- `memory.yml`、模型名、namespace、存储地址、维度、rerank 配置和 embedding 配置不变。
- ledger schema、`done`、`dirty`、`generation` 和 `(user_id, request_id)` 唯一约束不变。
- 不新增持久化字段，不迁移、不清理、不清空 ledger。
- 容器切换后继续使用原 state volume。
- 发布前后 `memory.yml` SHA-256 必须等于第 2 节记录值。
- 两套服务的 state volume、namespace、模型和存储继续隔离。

### 4.8 配置和热更新

本 Phase 不新增配置字段。

- `AML_MAX_CONCURRENCY=64`：Add/Search 共用 backend 执行槽上限。
- `AML_MAX_WAITING_REQUESTS=256`：唯一请求等待上限。
- API 镜像和上述值通过容器环境提供；API 进程不热加载。
- 切换并发实现必须使用不可变新 API 镜像并重建 API 容器。
- Gateway、Embedding、Rerank 和存储配置不因本 Phase 重启。

### 4.9 迁移和删除

同一次发布必须完成：

- 新镜像中的 `admission.py` 不再包含 `_user_gate()`。
- `MemoryService` 不再对正常 Search 使用独占用户锁。
- 旧“同用户 Search 等待且最大并行度为 1”的测试断言删除，替换为共享 reader 断言。
- 不保留环境变量开关或双路径；容器启动后只运行新并发语义。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `infra/competition_search_concurrency/AGENTS.md` | Overlay 边界、两镜像隔离和测试约束 |
| 新增 | `infra/competition_search_concurrency/README.md` | 构建、验证、发布和回滚命令 |
| 新增 | `infra/competition_search_concurrency/admission.py` | 公平用户读写 gate、Add writer、Search reader |
| 新增 | `infra/competition_search_concurrency/service.py` | dirty recovery gate 和 committed-generation Search |
| 新增 | `infra/competition_search_concurrency/Dockerfile.commercial` | 从当前商业 API 镜像派生新镜像 |
| 新增 | `infra/competition_search_concurrency/Dockerfile.open-source` | 从当前开源 API 镜像派生新镜像 |
| 新增 | `tests/unit/competition_memory/test_search_concurrency.py` | gate 调度、取消、dirty rebuild 和 Add 语义 |
| 新增 | `tests/integration/competition_memory/test_search_concurrency.py` | ASGI 并发、Add/Search 顺序、错误和 schema |
| 新增 | `infra/competition_search_concurrency/simulation/compose.yml` | 隔离 API、Gateway、存储和 mock upstream 的完整链路 |
| 新增 | `infra/competition_search_concurrency/simulation/commercial.env` | 商业仿真镜像、端口和隔离资源参数 |
| 新增 | `infra/competition_search_concurrency/simulation/open-source.env` | 开源仿真镜像、端口和隔离资源参数 |
| 新增 | `infra/competition_search_concurrency/simulation/runtime/memory.commercial.yml` | 当前商业 `memory.yml` 的脱敏仿真副本 |
| 新增 | `infra/competition_search_concurrency/simulation/runtime/memory.open-source.yml` | 当前开源 `memory.yml` 的脱敏仿真副本 |
| 新增 | `infra/competition_search_concurrency/simulation/mock_upstream.py` | 隔离 LLM、Embedding、Rerank 与并发统计 upstream |
| 新增 | `tests/e2e/competition_memory/__init__.py` | E2E test package |
| 新增 | `tests/e2e/competition_memory/test_search_concurrency_e2e.py` | 隔离完整 Search 链路和两套配置差异 |
| 修改 | `infra/AGENTS.md` | 登记新 overlay 的边界和发布规则 |
| 修改 | 两个竞赛服务 `server.env` | 发布时仅替换各自 `AML_API_IMAGE` |
| 修改 | 两个竞赛服务 `README.md` | 记录新镜像、并发语义和回滚标签 |

Dockerfile 只覆盖：

- `/app/adapter/aml_adapter/admission.py`
- `/app/adapter/aml_adapter/service.py`

不得复制或覆盖 `app.py`、`state.py`、`memory.yml`、Gateway 源码、JiuwenMemory 包或存储实现。

## 6. 实施步骤

1. 从两套运行中容器重新读取并核对第 2.3 节文件哈希；任一哈希变化则先更新本指南，不能直接
   覆盖未知基线。
2. 先补单元/integration 失败测试，证明基线中同一用户两个 Search 的最大并发为 1。
3. 在 overlay 中实现引用计数公平读写 gate，按用户维护 FIFO waiter，删除 `_user_gate()`。
4. 将 Add 接入 writer gate，保证同一用户 Add 仍按到达顺序串行。
5. 将 Search 接入 reader gate，保证同一用户 Search 并行、不同用户不互相阻塞。
6. 在 `MemoryService` 实现 dirty recovery 单飞；重读 ledger 后只允许一个 rebuild。
7. 保留 `AddFlight`、digest conflict、ledger、capacity、health 和错误映射不变。
8. 运行单元测试和 ASGI integration；确认响应 schema、鉴权和状态文件 fingerprint 未变。
9. 在两套镜像内分别执行完整回归，证明 only-copy 文件清单只包含 `admission.py` 和
   `service.py`。
10. 构建两个独立候选镜像，不覆盖当前生产标签：
    - `aml-commercial-v1-api:20261106-search-concurrency-v2`
    - `aml-open-source-v1-api:20261106-search-concurrency-v3`（在 v2 上叠加 Query rewrite 4 秒超时）
11. 对每个候选镜像运行容器内测试和 OCI label/文件哈希检查。
12. 启动隔离的两套完整链路仿真。不得挂载生产 state volume，不得接生产 Gateway key 或模型
    upstream。
13. 两套仿真都通过后，记录生产发布前容器 image ID、env、ledger counts、dirty/pending 用户数和
    `memory.yml` hash。
14. 在允许切换的时间窗内先发布商业 API；只替换 `AML_API_IMAGE` 并重建 `api`。验证后发布开源
    API，同样只重建 `api`。
15. 观察官方请求的 HTTP 状态、Search p50/p95、同用户在飞数、Gateway 队列/429、ledger dirty
    和存储错误，再完成本指南第 10 节。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| 同一用户 Search 能并行 | unit | `test_search_concurrency.py` gate 测试 | 精确证明 gate 允许多个 reader 同时进入 |
| 不同用户不互相阻塞 | unit | 同上 | 独立用户 gate 状态可确定验证 |
| Add 仍独占且有序 | unit | 同上 | 直接观察最大 active writer 和完成顺序 |
| Search 等待 active Add，Add 等待 active Search | unit/integration | 同上 | 覆盖两种方向的 generation 可见性 |
| 后到 Search 不越过 queued Add | unit | 同上 | 覆盖 writer 排队和 reader 放行顺序 |
| waiter 取消不泄漏 | unit | 同上 | 取消后再提交请求，证明 gate 不永久阻塞 |
| 409/429/503 和 API schema 不变 | integration | ASGI 测试 | 在真实 FastAPI admission 边界验证 |
| 24 个同用户 Search 不排队且不超过 64 | integration | ASGI 测试 | 证明引擎级并发和全局 semaphore 共同生效 |
| dirty 用户只 rebuild 一次 | unit | `MemoryService` fixture | 可精确计数 backend Add 和 generation |
| 正常 Search 无额外写入 | unit/integration | fake backend + temp SQLite | 证明不触发 ledger 或 backend 写路径 |
| 两镜像保留各自现有配置和文件 | container | SHA-256 检查 | 证明派生镜像未覆盖未知代码和配置 |
| Search 完整链路、两套模型差异和隔离 | e2e | 隔离 Compose 仿真 | 只有完整 API/Gateway/storage 链路能证明 |

### 7.1 单元测试必须覆盖

- 两个、16 个和 64 个同用户 Search 可同时进入。
- 64 个 reader 受 `max_concurrency=64` 限制，不越过全局执行槽。
- 同用户 A/B/C Add 最大并发为 1，按 A/B/C 完成。
- Add 运行时新 Search 等待；Add 完成后 Search 看到新 generation。
- Search 运行时 Add 等待；最后一个 Search 完成后 Add 才执行。
- Search1、Add2、Search3 的到达顺序为 Search1 -> Add2 -> Search3。
- gate waiter 被取消后引用计数归零并可重新创建。
- dirty 用户 16 个 Search 并发时 `rebuild()` 只执行 1 次。
- clean 用户 Search 不调用 `rebuild()`，不修改 ledger。
- capacity 满时返回成功前不增加 active backend 数。

### 7.2 Integration 测试必须覆盖

- `POST /search` 请求、响应 schema 和鉴权行为不变。
- 24 个同用户 Search 同时阻塞在 fake backend，证明 backend 最大 active 可达 24。
- `/health` 在 Search queue 和 Add 执行期间保持响应。
- Add active 时 Search 等待，Add 完成后的 Search 包含新内容。
- Search active 时 Add 等待，不产生同用户 Add/Search 并行。
- 同一 `request_id` 不同 payload 仍返回 409。
- 超过等待容量仍返回 429 `capacity_exceeded`。
- backend 异常仍返回 503 `backend_unavailable`。
- `workers=1` 和 state directory 的 `ProcessLock` 不改变。

### 7.3 容器内测试命令

以下命令在候选镜像内执行，不直接使用宿主机 Python：

```bash
docker run --rm --network none \
  -v "$PWD:/workspace:ro" \
  -w /workspace \
  -e PYTHONPATH=/app/adapter:/workspace \
  aml-commercial-v1-api:20261106-search-concurrency-v2 \
  python -m unittest tests.unit.competition_memory.test_search_concurrency -v

docker run --rm --network none \
  -v "$PWD:/workspace:ro" \
  -w /workspace \
  -e PYTHONPATH=/app/adapter:/workspace \
  aml-commercial-v1-api:20261106-search-concurrency-v2 \
  python -m unittest tests.integration.competition_memory.test_search_concurrency -v
```

开源镜像重复同一命令。若镜像内缺少某个测试依赖，只能扩充测试镜像构建阶段，不能在宿主机
`pip install`。

验证 overlay 只覆盖两个目标文件：

```bash
docker run --rm --entrypoint sh \
  aml-commercial-v1-api:20261106-search-concurrency-v2 -c \
  'sha256sum /app/adapter/aml_adapter/admission.py \
             /app/adapter/aml_adapter/service.py \
             /app/adapter/aml_adapter/app.py \
             /app/adapter/aml_adapter/state.py \
             /app/runtime/memory.yml'
```

商业和开源镜像中的 `app.py`、`state.py` 与第 2.3 节基线一致。`memory.yml` 的运行时权威来源
是各生产 Compose 的只读挂载；候选镜像不覆盖该挂载。生产发布前后必须复核第 2.2 节记录的
两个运行中 hash 不变。

### 7.4 Search 完整链路仿真

新增隔离 Compose 项目，每个候选镜像单独运行，项目名分别为：

```text
search-concurrency-e2e-commercial
search-concurrency-e2e-open-source
```

仿真必须包含：

- 候选 API 容器。
- 隔离 Redis、Elasticsearch、etcd、MinIO、Milvus。
- 隔离 LLM、Embedding、Rerank Gateway。
- 只监听容器网络的 mock LLM/Embedding/Rerank upstream。
- 独立 state volume、Redis volume、ES volume、Milvus volume 和 Gateway cache。
- 使用当前运行 `memory.yml` 的脱敏副本，只允许通过环境变量替换 endpoint。
- 商业使用当前 `rewrite_enabled=false`、dashscope 与 `enable_thinking=false` 配置。
- 开源使用当前 `rewrite_enabled=true`、openai 与 reasoning 配置。
- 禁止挂载两套生产的 API state、Redis、ES、Milvus、MinIO 或生产 Gateway key。

mock upstream 必须支持：

- `/v1/chat/completions`
- `/v1/embeddings`
- `/v1/rerank`
- `/stats`，返回各路径调用数、失败数和最大并发数

仿真场景：

1. 分别 Add 用户 `e2e-u1`、`e2e-u2`，内容包含可确定性召回的日期、地点和偏好。
2. 等待 Add 完成，确认两个用户数据隔离。
3. 对 `e2e-u1` 同时发送 24 个 Search，确认 24 个请求都能进入 backend 并发，全部返回 200。
4. 对两个用户交错发送 Search，确认用户之间没有相互阻塞。
5. Add `e2e-u3` 期间发送 Search，确认 Search 等待 Add，并在 Add 完成后看到新内容。
6. 连续 Search 期间发送同用户 Add，确认 Add 在有限时间内获得 writer，不被 reader 饿死。
7. 制造一个 stale `dirty=1` 用户，发送 16 个并发 Search，确认历史只 rebuild 一次。
8. 开源链路确认 mock 收到 query rewrite 请求，改写后的文本进入下游 recall；改写失败时回退
   原 query。
9. 商业链路确认没有 query rewrite 请求。
10. 两套链路都确认 LLM、Embedding、Rerank 调用成功，没有 429、503 或未处理异常。
11. 两套仿真结束后删除临时 container、network 和 volume；不得触碰生产资源。

运行命令示例：

```bash
docker compose \
  --project-name search-concurrency-e2e-commercial \
  -f infra/competition_search_concurrency/simulation/compose.yml \
  --env-file infra/competition_search_concurrency/simulation/commercial.env \
  up -d --wait

```

测试容器必须加入对应 Compose network；Mock 和 state-control 不向宿主机发布端口：

```bash
docker run --rm --network search-concurrency-e2e-commercial_default \
  -v "$PWD:/workspace:ro" -w /workspace -e PYTHONPATH=/workspace \
  -e COMPETITION_E2E_API_KEY=e2e-commercial-memory-key \
  -e COMPETITION_E2E_KIND=commercial \
  -e COMPETITION_E2E_EXPECTED_LLM_MODEL=qwen3.8-max-0902 \
  --entrypoint python aml-commercial-v1-api:20261106-search-concurrency-v2 \
  -m unittest tests.e2e.competition_memory.test_search_concurrency_e2e -v
```

开源项目使用 `search-concurrency-e2e-open-source_default`、`open-source` profile、对应 env、
`e2e-open-source-memory-key` 和 `gpt-4o-mini` 期望模型。两套仿真项目一次只启动一套。

### 7.5 Phase 收尾验证

```bash
uv_test python -m unittest discover -s tests/unit/competition_memory -v
uv_test python -m unittest discover -s tests/integration/competition_memory -v

docker run --rm --network none -v "$PWD:/workspace:ro" -w /workspace \
  -e PYTHONPATH=/app/adapter:/workspace \
  aml-commercial-v1-api:20261106-search-concurrency-v2 \
  python -m unittest tests.unit.competition_memory.test_search_concurrency \
                   tests.integration.competition_memory.test_search_concurrency -v

docker run --rm --network none -v "$PWD:/workspace:ro" -w /workspace \
  -e PYTHONPATH=/app/adapter:/workspace \
  aml-open-source-v1-api:20261106-search-concurrency-v3 \
  python -m unittest tests.unit.competition_memory.test_search_concurrency \
                   tests.integration.competition_memory.test_search_concurrency -v
```

跨模块发布前再执行仓库全量回归：

```bash
uv_test python -m unittest discover -s tests -v
```

## 8. 发布验收与回滚

### 8.1 发布前门禁

- 两个候选镜像的容器内测试和完整链路仿真全部通过。
- 两套生产 API 当前 image ID、`server.env`、ledger summary 已记录。
- 商业和开源 API 的 `memory.yml` hash 未变化。
- 检查 ledger 中 dirty/pending 用户。不得清空、不得修改 dirty 标记。
- 若有 pending Add，暂停新请求并等待其完成；失败留下的 dirty 由新代码恢复路径处理。
- 确认无 LongMemEval 或其他发布流程正在重启同一容器。
- 备份当前 `server.env`、Compose 文件和发布 README。

### 8.2 发布动作

每套服务独立执行：

1. 只修改该服务 `server.env` 的 `AML_API_IMAGE`。
2. 保持 `AML_PROXY_IMAGE`、模型、Embedding、Rerank、状态目录、存储和 Gateway 配置不变。
3. 只重建 API：

```bash
docker compose --env-file server.env up -d --no-deps --force-recreate api
```

4. 容器 healthy 后检查 `/health`。
5. 确认鉴权仍接受原来的竞赛 token。
6. 用清洁用户的只读 Search 验证 API schema；完整 Add/Search 写入验证只在隔离仿真执行。
7. 观察至少一个完整业务批次，再处理另一套服务。

### 8.3 行为验收

- 同一用户 16 至 24 个 Search 不再按单个请求串行排队。
- 官方 Search 全部成功时 p50/p95 显著下降，具体阈值按发布时负载记录，不伪造固定数值。
- 同一用户 Add 仍串行，Add 后的 Search 能看到新 generation。
- 无新增 409 `user_busy`、429 `capacity_exceeded` 或 503 `backend_unavailable`。
- Gateway active 数随 Search 并发上升，但 queued/429 不出现持续增长。
- Redis/ES/Milvus 无拒绝、超时或查询积压。
- `/health` 在 Search 高并发期间正常。

### 8.4 数据和状态验收

- API state volume 路径未改变。
- ledger schema 未改变，没有新增表或列。
- `memory.yml` hash 未改变。
- 现有 Add replay、request digest conflict、dirty recovery 仍通过。
- 不出现无依据的 rebuild：clean 用户 Search 前后 requests 行数不变。
- 发布前后只应因正常新增请求增加 ledger 行，不应出现批量删除或重建记录。

### 8.5 回滚

- 恢复该服务 `server.env` 中原 `AML_API_IMAGE`。
- 只重建 `api`，保留原 state volume、Redis、ES、Milvus 和 Gateway。
- 不需要回滚 ledger 或 memory store。
- 回滚后检查 `/health`、原 token、最近请求状态和 dirty/pending 用户。
- 商业与开源回滚相互独立，不执行整套 Compose 重建。

## 9. 风险与未决事项

风险：

- 释放同用户 Search 并发后，API 会同时向上游发出更多 Embedding、Rerank 和 LLM 请求；
  Gateway 的 429、queue 和 p95 必须重点观察。
- 单个 API 进程仍是唯一协调者；多 worker 或多实例会破坏进程内 gate，因此 `workers=1`
  和 `ProcessLock` 是硬约束。
- 自定义读写 gate 必须正确处理 waiter 取消，否则可能永久阻塞用户。
- dirty recovery 使用线程锁时，极端情况下多个 Search 会短暂占用 AnyIO worker 等待 rebuild；
  该路径只用于异常恢复，不应出现在正常 clean 用户上。
- 完整仿真使用 mock upstream，无法证明真实供应商容量；真实上游容量只能在发布后灰度观察。
- 商业发布时 ledger 可能已有 dirty/pending；新代码必须靠恢复语义处理，不允许人工清理。

未决事项：无。

## 10. 实施结果

- 状态：implemented；仅完成候选镜像和隔离验证，生产 API 未切换。
- 实际偏离：最终把 E2E 的并发屏障改为先登记 24 个任务、等待 16 个进入 Embedding 后再释放；
  这是夹具修复，`admission.py` 和 `service.py` 在 v2 镜像构建后未再修改。
- 测试结果：商业 v2 和开源 v2 的 11 项聚焦 unit/ASGI integration 门禁均通过；开源 v3 继续通过
  Query rewrite 9 项 parser 单测和完整 E2E。本地回归为 unit
  198/198、Gateway integration 34/34、evaluation integration 84/84、顶层 33/33（10 项 Linux
  nightly 在 macOS 跳过）。
- 全链路仿真结果：同一最终夹具下，开源 v2 1/1 通过（62.081s），开源 v3 1/1 通过（67.247s，
  含真实 Query rewrite prompt、4 秒调用策略和失败回退）；
  商业 1/1 通过（51.801s，query rewrite 为 0）。两套都完成同用户并发、Add/Search 顺序、dirty
  单飞、LLM/Embedding/Rerank 调用和响应 schema 验证。
- 候选镜像（未发布）：
  - `aml-commercial-v1-api:20261106-search-concurrency-v2`，ID
    `sha256:3620c4eebee00976d9451921a81d274e6b49a61e65f1c802ec8551c1e2367ca7`。
  - `aml-open-source-v1-api:20261106-search-concurrency-v3`，ID
    `sha256:8d7134b434db11bc22bd53927575970f7350536688a18c86a6d8d7a3839b4e48`。
  - 两者 `admission.py` 为 `6235cb2641077c77d858b249a3a0e0414220fa77c1fec1a01a170dd4aa7f7aa5`，
    `service.py` 为 `0a77fca56df7efdd7829425eb19bf1679f1f48ab5ea3bb32c4fa591b39f314ae`；
    `app.py`、`state.py` 与生产基线一致。
- 数据边界：生产容器仍运行旧镜像；运行中的商业/开源 `memory.yml` 仍由各自 Compose 挂载，
  SHA-256 分别为 `64693b1f...e63df6` 和 `e8f7f148...649489`。候选镜像未修改宿主机状态卷或 ledger。
- 仿真清理：两个隔离项目的 container、network、volume 已全部删除，无 `search-concurrency-e2e-*`
  残留。
- 遗留项：尚未发布两套生产 API；需用户另行确定切换窗口，发布时只替换各自 `AML_API_IMAGE` 并重建
  `api`。
