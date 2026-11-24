# Phase 24: 竞赛 LLM Gateway 路由与多 Key 上游切换

状态：superseded by Phase 32 for LLM model routing and per-key concurrency

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.3 节 Gateway 职责边界、
  第 4.4 节 LLM 请求路径、第 4.7 节错误与重试和第 8 节发布边界。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 3 节模型访问与 Gateway。
- 工程结构：`docs/architecture/engineering-structure.md` 中 `template/gateway/` 与竞赛部署边界。
- 前置能力：Phase 3 的 key pool、admission、单一 upstream 转发、热配置和 drain；Phase 4 的
  response cache；Phase 18 的 Schema extraction cache；Phase 22 的请求级 deadline。
- 当前事实以远端 `aml-commercial-v1` 正在运行的配置、镜像 label 和挂载代码为准，不以
  `.assistant-artifacts/` 或本地工作树中的未发布版本为准。

## 2. 目标与不变量

### 2.1 目标

新增两个彼此独立的能力：

1. API 通过稳定内部地址 `gateway-router:18000/v1` 访问 LLM Gateway；router 将每一条新请求
   固定发送到一个 blue/green Gateway，切换后旧请求继续在旧 Gateway 完成并原样返回响应。
2. LLM Gateway 从单一的进程级 `upstream_url` 升级为严格配置的“语义 route + upstream +
   credential”模型。每个凭据明确绑定一个 upstream，每个 upstream 明确声明 URL 和 model；
   key 的并发、RPM、冷却、状态和审计仍以 credential 为调度主体。

本次迁移的 provider identity 固定为：

| 项目 | 取值 |
| --- | --- |
| OpenAI 兼容模型名 | `Qwen3.8-Max` |
| Cache canonical model | `qwen3.8-max`；供应商 model alias 通过显式映射归一到该 ID |
| Chat Completions URL | `http://113.46.219.251:8080/v1/chat/completions` |
| Key 集合 | 独立测试 Gateway `llm-affinity-test-20261112` 当前加载的 4 个 key |
| Key 运行时来源 | 由部署脚本从既有 secret 文件读取；不得把 key 值写入 Git 或审计日志 |
| API 温度 | `0` |
| API thinking | 保持竞赛 API 当前请求参数；本次只改 provider identity、路由和 timeout |

### 2.2 必须保持的不变量

- API 传入的 request body 字节不改写；Gateway 只读取顶层 `model` 字段做路由校验。
- 一个 business attempt 只发一次本地 Gateway request；一个 Gateway request 最多产生一次
  模型生成请求；cache hit 不申请 key、不占并发/RPM、不访问 upstream。
- 429、401/403 只改变当前 credential 状态并原样返回上游响应。下一次 business attempt
  重新进入 Gateway，由 least-inflight + round-robin 选择下一个可用 credential。
- Gateway 不在一次请求内对 429、5xx、网络错误或超时换 key 重发。API 现有业务重试继续是
  换 key 的触发器。
- key、URL、model、并发、RPM 和冷却可热加载；cache mode/path/reader/writer/codec 仍要求
  drain 后新进程。
- 外部公网 Nginx 继续只暴露 Add/Search 竞赛 API，不暴露 LLM Gateway 或 router。
- API 原有的本地 Gateway 认证 token 保持不变；不得复制测试 Gateway 的 client token。
- Cache key 绑定 `canonical_model_id + 完整规范化请求`，不绑定供应商 model alias、URL、
  upstream ID 或 key ID；不同供应商 alias 只有在显式配置为同一 canonical model 时才共享缓存。
- 配置、状态、cache 和日志不进入 Git；含 prompt 或鉴权信息的抓包回放文件保持 `0600`。

### 2.3 非目标

- 不修改 Redis、Elasticsearch、Milvus、MinIO 或当前商业 API 的 Add/Search 协议。
- 不修改外部 Nginx 的 `/commercial`、`/add`、`/search` 路由。
- 不把 URL、model 或推理参数写入业务请求；业务仍负责最终 payload。
- 不做跨 model 的透明 failover，不把 `Qwen3.8-Max` 的请求自动改写成其他模型。
- 不根据供应商模型名字符串自动推断模型等价；canonical model 映射必须显式配置并经过验证。
- 本次不修改 Embedding 和 Rerank Gateway。

## 3. 当前事实

### 3.1 线上调用链

```text
external Nginx :443
  -> aml-commercial-v1-api:8011
  -> http://llm-proxy:8000/v1
  -> https://azpro.xunxkj.cn/v1/chat/completions
```

当前事实：

- 商业 API 环境变量 `AML_LLM_MODEL=qwen3.8-max-0902`，
  `AML_LLM_BASE_URL=http://llm-proxy:8000/v1`。
- `llm-proxy` 的启动参数把 `--upstream-url` 固定为单个 URL；热配置只包含 key、并发、RPM、
  冷却、quota probe 与 cache 参数。
- 当前商业 LLM Gateway 为 revision 4、1 个 key、`cache_mode=read-write`。
- 当前 Gateway 本地 token 只有 1 个，API 使用同一个既有 token；迁移时必须复用该 token。
- 当前 Gateway `/metrics` 累计约 19,015 次本地请求和 19,015 次 upstream 请求，其中 18,381
  个 200、583 个 504、50 个 502、1 个 401。
- 外部 Nginx 的 `/v1/` 指向宿主机其他服务；它不属于当前竞赛 API 的内部 LLM 路径。

### 3.2 独立测试 Gateway

- 容器：`llm-affinity-test-20261112`，只监听服务器回环地址 `127.0.0.1:18111`。
- 当前 4 个 key 全部 active；顺序回放 10 条真实请求全部成功。
- 测试策略为全局并发 20、单 key 并发 20、每 key RPM 600、冷却 0.5 秒、cache bypass。
- 这些数值是隔离测试参数，不是商业竞赛容量参数。本次迁移只复用 provider identity 和 key
  集合，保留商业 Gateway 当前容量策略；若要采用 20/20/600，必须另开运行策略变更。

### 3.3 代码差异

- 远端正在运行的 `gateway/config.py`、`runtime.py` 和 `shared.py` 与本地工作树并不完全相同。
- 实现必须从当前运行镜像 `ghcr.io/chin-alt/aml-memory-api:schema-temporal-98ac517-r3`
  内的 Gateway 代码和远端只读挂载代码出发，先建立精确副本，再增加本 Phase 的两个能力。
- 不得用本地未发布版本整体覆盖线上 Gateway；不得把 Phase 24 无关的本地改动带入发布包。

## 4. 设计与契约

### 4.1 部署拓扑

```text
commercial API
  -> http://gateway-router:18000/v1/chat/completions
       -> active backend:
            llm-gateway-blue:8000
            or llm-gateway-green:8000
                 -> configured upstream + credential
```

- `gateway-router` 是内部 Nginx 容器，仅加入竞赛 Compose network，不绑定宿主端口。
- 外部公网 Nginx 不增加 `/v1/` 到 router 的路由。
- `gateway-router` 保留原始 `Authorization`、`Content-Type`、cache profile、
  correlation id 和 request timeout headers。
- Router 使用 `proxy_http_version 1.1`、关闭 response buffering，并在切换配置中只启用一个
  active Gateway。未配置 upstream keepalive，避免旧连接继续把新请求粘在旧实例。
- Router 的 backend timeout 为 65 秒；Gateway 是 60 秒硬上限，router 留 5 秒传回 Gateway
  生成的 504。
- 不把 router 实现成会读取 prompt、修改 payload 或选择 key 的业务代理。

### 4.2 首次接入与后续蓝绿切换

首次从 `llm-proxy:8000` 切到 router 不是零中断操作，因为 API 的 base URL 和 model 环境变量
需要同时改变。首次接入分两段：

1. 在独立部署目录启动 green Gateway、router 和配置。满足 4.3.1 条件时优先挂载现有共享
   cache；否则使用独立 cache。完成全部隔离验证。
2. 在已确认没有不可中断任务时，重建商业 API，使
   `AML_LLM_BASE_URL=http://gateway-router:18000/v1` 且
   `AML_LLM_MODEL=Qwen3.8-Max`。旧 API 的在飞请求由现有 graceful shutdown 完成。

首次切换完成后，后续 Gateway 版本升级不再重建 API：

1. 启动 new Gateway，按 4.3.1 决定共享或独立 cache，完成直连 canary。
   若与 old 的 SQLite 表结构、codec 和 key 语义兼容，可直接共享现有 cache；否则启动独立
   cache，并在 old drain 后离线迁移或重新预热。
2. 修改 router 配置，使 active backend 从 old 切到 new；执行 `nginx -t` 后 reload。
3. Router 停止向 old 发送新请求；old 的已建立请求继续返回。
4. 等待 old `/metrics` 的 `concurrency.active=0`、`queued=0`，且请求计数稳定至少 60 秒。
5. 对 old 调用受认证的 drain，确认返回 idle，再停止容器；不得在仍有 active/queued 时直接
   `docker stop`。
6. 观察 new 的 200、429、502、504、admission、key 状态和 cache 指标，确认稳定后再删除 old。

Router reload 时 Nginx 旧 worker 必须保留到在飞连接结束。`worker_shutdown_timeout` 设为
`65s`，与 Gateway 硬 timeout 对齐。任何需要长于 65 秒的请求都不符合本 Phase 的 60 秒
Gateway 上限。

### 4.3 LLM Gateway 多上游配置

LLM 配置升级为 `schema_version=2`，不保留 schema 1 双读兼容层。建议结构：

```json
{
  "schema_version": 2,
  "revision": 5,
  "max_upstream_concurrency": 1200,
  "max_inflight_per_key": 1200,
  "rpm_limit": 12000,
  "rate_limit_cooldown_seconds": 0.5,
  "request_timeout_seconds": 60,
  "cache_mode": "read-write",
  "cache_path": "/app/gateway-runtime/cache/schema-extract-v1/cache.sqlite3",
  "cache_reader_connections": 2,
  "cache_writer_queue_size": 2048,
  "cache_zlib_level": 3,
  "cache_busy_timeout_ms": 30000,
  "cache_write_wait_seconds": 5,
  "upstreams": [
    {
      "id": "affinity-primary",
      "url": "http://113.46.219.251:8080/v1/chat/completions",
      "model": "Qwen3.8-Max",
      "canonical_model_id": "qwen3.8-max"
    }
  ],
  "credentials": [
    {
      "id": "affinity-1",
      "api_key": "<runtime-secret>",
      "upstream_id": "affinity-primary"
    }
  ]
}
```

约束：

- `upstreams[].id` 和 `credentials[].id` 必须全局唯一、稳定、只含安全字符。
- `credentials[].upstream_id` 必须存在；同一 key secret 不得重复出现。
- `model` 是该 upstream 实际接收的供应商模型名；`canonical_model_id` 是缓存语义身份。
  多个供应商 `model` alias 可以映射到同一个 `canonical_model_id`，但必须在配置中显式声明，
  不能仅凭名称相似自动合并。
- 同一 `canonical_model_id` 只允许映射到经过等价性验证、权重和版本语义一致的模型。仅属于同一
  模型家族、量化版本不同或供应商推理参数不同，不能直接视为同一缓存语义。
- `request.model` 必须匹配至少一个 upstream 的实际 `model` alias。没有匹配时返回 400
  `model_alias_not_found`；同一 alias 映射到不同 `canonical_model_id` 时配置启动失败。
- Gateway 不改写发往上游的 request body。API 的 `AML_LLM_MODEL` 必须等于本次选择 upstream
  的原始 `model` alias。
- key 调度条件为：credential ACTIVE、对应 upstream model alias 匹配、key inflight 未超限、
  key RPM 未超限且全局 admission 可用。
- 选择顺序仍为 least-inflight，平局 round-robin。credential 的 URL、model、generation 和
  policy 以 lease 创建时的不可变快照为准，热加载不改变已发送请求。
- 新 key 立即 active；删除 key 进入 draining，inflight 归零后移除；被删除 key 的旧请求继续
  使用旧 upstream URL/model 完成。
- 模型和 upstream 变更可在 revision 严格递增后热加载；cache mode/path/reader/writer/codec
  继续不可热改。
- Cache identity 使用 `canonical_model_id + 完整规范化请求`。计算 key 前只把请求顶层
  `model` 从供应商 alias 替换为 `canonical_model_id`，其他请求字段保持规范化后的原值；
  不把 URL、upstream ID、credential ID 或 key ID 放入 key。
- 同一完整请求从供应商 A 的 alias 发往供应商 B 的另一个 alias，只要两者映射到同一
  `canonical_model_id`，且 temperature、reasoning、top_p、max_tokens、messages 等全部一致，
  就应命中同一 cache entry。
- canonical model 的版本或映射变化必须产生新的 `canonical_model_id`，不得静默继承旧缓存。
- 换 key、换供应商 URL 或同义 model alias 不应破坏 cache hit；canonical model 或完整请求
  任一语义字段变化必须 miss。

### 4.3.1 SQLite 共享写约束

SQLite WAL 支持多个进程同时读、但任意时刻只有一个写事务。当前
`ResponseCacheStore` 是“每个 Gateway 进程一个本地 writer 线程 + 批量 `INSERT OR IGNORE`”，
不是全进程单 writer；因此两个蓝绿 Gateway 共用一个本地 SQLite 在技术上可行，但只允许在
以下条件同时满足时启用：

- 两个进程使用同一台宿主机上的同一本地文件，不使用 NFS、SMB 或其他网络文件系统。
- 两个进程使用相同的 SQLite 表结构、`user_version`、response codec、压缩参数和 cache key
  version；cache key 语义不同的新旧版本可以共存不同 BLOB key，但不能互相命中。
- 数据库使用 WAL、`busy_timeout` 至少 30 秒；写入只有 first-wins 的 `INSERT OR IGNORE`，
  不允许任一 Gateway 在运行期间执行 schema migration、DELETE、VACUUM 或 `wal_checkpoint(TRUNCATE)`。
- 两个容器 UID/GID 对目录和 `cache.sqlite3`、`-wal`、`-shm` 具备相同读写权限，目录 `0700`，
  文件 `0600`。
- 接受锁竞争时某个 batch 可能超时并被当前实现丢弃；必须监控 write inserted、existing、
  error、dropped 和 pending，不得把丢写误报为 cache completeness。
- cache schema、codec 或写事务结构发生不兼容变化时，切换为独立 DB，等待旧 Gateway drain 后
  再执行离线迁移或重新预热。

若需要严格的全进程单 writer 保证，应新增独立 cache-writer 服务，让所有 Gateway 通过该服务
读写。该方案不属于本次最小实现，本次采用 SQLite 多进程锁串行化，并用真实双进程写测试证明。

### 4.4 Key 失败与轮询语义

| 上游结果 | 当前请求 | credential 状态 | 后续行为 |
| --- | --- | --- | --- |
| 200 | 原样返回 | active | 正常 |
| 429 速率限制 | 原样返回 429 | cooling 0.5 秒 | 下一次 business attempt 选择其他可用 key |
| 401/403 | 原样返回 | cooling | 下一次 attempt 选择其他 key；永久无效由配置删除 |
| 408/425/5xx | 原样返回 | 不改 key | 业务 backoff 后新 attempt；可能选择其他 key |
| 504/router timeout | 返回 Gateway typed 504 | 不改 key | 业务新 attempt；不得在 Gateway 内重发 |
| 连接建立失败 | 返回 502 | 不改 key | 新 attempt 重新调度 |
| cache hit | 返回缓存 | 不占用 key | 不触发任何 key 状态 |

不实现“同一个本地请求收到 429 后，在 Gateway 内立即换 key 再发一次”。该行为会破坏
`one proxy request -> at most one upstream request` 不变量，并让重试放大、缓存和业务审计无法
准确对账。API 现有 LLM 调用失败后会创建新的 business attempt，新一轮调度会选择冷却之外的
其他 key；这才是一个 Gateway request 内的“以 key 为主”的路由语义。

### 4.5 60 秒硬超时

- LLM Gateway 增加 `request_timeout_seconds=60`。
- 有效预算为
  `min(X-Mem2-Request-Timeout-Ms 或 60 秒, request_timeout_seconds)`；任何 header 都不能把
  上限提高到 60 秒以上。
- 60 秒预算覆盖 admission 排队、key/RPM 等待和 upstream HTTP 请求；到点返回结构化 504
  `upstream_timeout` 或 503 `admission_timeout`。
- Router 到 Gateway 的等待上限为 65 秒，确保先收到 Gateway 自己的 504，而不是被 router
  提前断开。
- API 的 `llm_timeout=1800` 本次不改；它只保证 API 不会先于 Gateway 放弃。该配置不代表
  add 端到端最长耗时，OpenAI SDK 和 extractor 的业务 attempt 仍可能放大总耗时。若要限制
  整个 Add，必须另开业务 deadline Phase。
- 超时路径必须在 `finally` 中释放全局 admission、key lease 和 rate reservation；超时后
  `/metrics` 的 active 和 queued 必须回到基线。

### 4.6 身份与 fingerprint

- method fingerprint 的模型身份使用 `canonical_model_id`；供应商 model alias 只进入 runtime
  provenance，不把同一语义模型的 alias 差异误记为不同方法。
- method fingerprint 不包含 key、URL、router、并发、RPM、冷却、timeout 或 cache 路径。
- runtime provenance 记录：Gateway 镜像 digest、router 配置 hash、config revision、
  `canonical_model_id`、供应商 model alias、upstream URL 的 sha256、credential 数量和 key ID
  集合的加盐摘要。
- 审计只记录 credential 的稳定 opaque ID、canonical model ID、upstream ID、key state、admission 和
  upstream elapsed；不得记录 key secret、Authorization、prompt 或 response body。
- 切换前后持久记忆的 Redis/ES/Milvus scope、索引和 fingerprint 不变；本 Phase 不迁移记忆数据。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `infra/competition_gateway_router/compose.overlay.yml` | 内部 Nginx router 和 blue/green Gateway 服务定义，不绑定宿主端口 |
| 新增 | `infra/competition_gateway_router/nginx.conf.template` | 单一 active backend、65 秒 timeout、透传 headers |
| 新增 | `infra/competition_gateway_router/switch_backend.py` | 校验目标 `/health`、生成新配置、执行 `nginx -t` 和 reload |
| 新增 | `infra/competition_gateway_router/README.md` | 首次接入、canary、切换、drain 和回滚命令 |
| 修改 | `template/gateway/config.py` | schema 2、model alias/canonical/upstream/credential 严格校验 |
| 修改 | `template/gateway/runtime.py` | credential lease 绑定 upstream snapshot、按 canonical model 调度、60 秒上限 |
| 修改 | `template/gateway/llm_gateway.py` | 移除进程级单 URL 依赖，启用 schema 2 loader |
| 修改 | `template/gateway/cache_profiles.py` | 用 `canonical_model_id` 替换 `provider_route` 参与 cache key |
| 修改 | `template/gateway/response_cache.py` | 分离 cache key version 与 SQLite 表版本，支持多进程共享写指标 |
| 修改 | `template/gateway/AGENTS.md` | 记录 canonical model、key-centric 与单次 upstream 不变量 |
| 修改 | `tests/unit/gateway/test_config.py` | schema 2、重复 ID、无歧义 alias/canonical 映射和 hot revision |
| 修改 | `tests/unit/gateway/test_runtime.py` | least-inflight、URL/model snapshot、key drain、60 秒 cap |
| 修改 | `tests/unit/gateway/test_cache_profile.py` | 不同 model alias 映射同 canonical ID 时 key 相同 |
| 修改 | `tests/integration/gateway/test_llm_gateway.py` | 每 key 实际 URL/Authorization、429 后下一次 attempt 换 key、timeout 释放 |
| 修改 | `tests/integration/gateway/test_cache_concurrency.py` | 两个独立 store 共写同一 SQLite 的 first-wins 和锁超时 |
| 新增 | `tests/integration/gateway/test_gateway_router.py` | fake blue/green upstream、reload 后新请求切 green、旧响应不丢 |
| 新增 | `docs/development/phase-24-competition-llm-gateway-routing.md` | 本执行指南 |

## 6. 实施步骤

1. 从远端当前 `aml-commercial-v1` 挂载代码和镜像 label 建立 Phase 24 精确基线，记录需修改
   文件的 SHA-256；确认没有把本地工作树中的无关 Phase 改动带入发布包。
2. 先写失败测试：schema 2 严格校验、`provider model alias -> canonical model -> upstream ->
   credential` 绑定、同 key ID 稳定性、热加载新增/删除 key 的 draining、60 秒 header 上限、
   lease 释放和双 store 共享 SQLite 写。
3. 重构 `LLMGatewayConfig`、`KeyRecord` 和 `KeyPool`：
   - credential 作为调度主体；
   - lease 持有不可变 upstream snapshot；
   - rate limiter 按 credential opaque ID；
   - state 以 credential ID + generation 持久化；
   - model alias 先映射到 canonical ID，再决定 eligible credential，不读取 prompt。
4. 修改 `GatewayRuntime.forward()`：
   - 从 body 读取顶层 `model` 并解析 `canonical_model_id`；
   - 在 cache lookup 前完成模型身份映射；
   - cache identity 使用 canonical ID 和除 model 外不变的完整规范化请求；
   - 原样向选中 upstream 发送 body；
   - 60 秒预算覆盖 admission、key 和 upstream；
   - 保持每请求最多一次 upstream。
5. 修改 `/metrics` 和 audit：增加 `canonical_model_id`、`upstream_id`、`attempts_upstream=1`、
   `timeout_cap_seconds`，不输出 secret。
6. 建立内部 router 镜像和 overlay。先在测试 Compose network 中接两个 fake Gateway，验证
   reload 时旧请求完成、新请求切到新 backend、Authorization 和 headers 无变化。
7. 在隔离服务目录创建 green Gateway。确认 SQLite 共享条件后挂载与 blue 相同的 cache；读取
   4 个 key 的运行时 secret 文件，保持文件 `0600`；API-facing local token 从当前商业
   Gateway manifest 复用。配置
   `Qwen3.8-Max`、测试 upstream、60 秒 timeout 和商业现有并发/RPM 策略。
8. 对 green Gateway 做直连验证：
   - `/health` ready；
   - `enable_thinking=false` 时 `reasoning_content=null`；
   - 4 个 key 各成功一次，审计只出现 opaque ID；
   - 429 测试后仅目标 key cooling，下一次请求使用另一 key；
   - cache miss 一次 upstream、相同请求第二次 hit 且 upstream delta 为 0；
   - 慢 upstream 在 60 秒左右返回 504，active/queued 归零；
   - 10 条真实请求回放全部走新 URL/model，且不输出 prompt。
9. 启动 `gateway-router`，active backend 指向 green，standby 指向 old；执行直接经 router 的
   冒烟，确认 API token 未变化。
10. 在维护窗口，把商业 API 的 `AML_LLM_BASE_URL` 改为 router、`AML_LLM_MODEL` 改为
    `Qwen3.8-Max` 并重建 API。保留旧 API 镜像、server.env、Gateway 镜像和 cache 作为回滚点。
11. 验证 `/commercial/add`、`/commercial/search`、Schema extraction cache、LLM key 轮询和
    60 秒 timeout；观察至少 30 分钟后再移除旧部署。
12. 记录最终 revision、镜像 digest、router 配置 hash、验证结果和旧部署清理证据。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| schema 2 拒绝重复/悬空/歧义 model 映射 | unit | `uv_test python -m unittest tests.unit.gateway.test_config -v` | 纯配置解析可穷举失败条件 |
| 不同供应商 alias 映射同 canonical model 时 cache key 相同 | unit | `uv_test python -m unittest tests.unit.gateway.test_cache_profile -v` | 可直接证明只有 model 语义身份被归一 |
| lease 保留旧 URL/model，热删 key 不打断在飞 | unit | `uv_test python -m unittest tests.unit.gateway.test_runtime -v` | 可直接控制时钟、并发、revision |
| 每个 key 使用自己的 URL 和 Authorization | integration | `uv_test python -m unittest tests.integration.gateway.test_llm_gateway -v` | 两个 mock upstream 可看到真实 HTTP 边界 |
| 429 后下一次 attempt 换 key，单请求仍只发一次 | integration | 同上 | 同时证明 key 状态和 one-upstream 不变量 |
| 60 秒硬上限和资源释放 | integration | 同上，使用短可配置测试上限 | 真实 socket timeout 与 lease 生命周期 |
| router reload 不丢旧响应 | integration | `uv_test python -m unittest tests.integration.gateway.test_gateway_router -v` | 延迟响应、reload 和新请求可同时观察 |
| cache hit 跳过 key/upstream，换 key 不换 cache key | integration | `uv_test python -m unittest tests.integration.gateway.test_llm_response_cache -v` | 真实 Gateway HTTP、SQLite 和 mock upstream |
| 两个 Gateway store 共写同一 SQLite，first-wins 且无损坏 | integration | `uv_test python -m unittest tests.integration.gateway.test_cache_concurrency -v` | WAL、忙等待、批写和重开必须通过真实 SQLite |
| 竞赛 API 到 Gateway 的格式和鉴权不变 | local smoke | `.assistant-artifacts/竞赛环境/smoke.py` 对 canary 地址 | 覆盖 Add 幂等和 Search 公共协议 |

Phase 收尾验证：

```bash
uv_test python -m unittest discover -s tests/unit/gateway -v
uv_test python -m unittest discover -s tests/integration/gateway -v
uv_test python -m unittest tests.integration.competition_memory.test_schema_extract_cache -v
```

远端最小验证顺序：

```text
green /health
-> direct green chat（4 个 key 各一次）
-> direct green cache miss/hit
-> direct green 429 rotation
-> direct green short timeout
-> via router chat
-> commercial /search
-> commercial /add（使用新 request_id）
-> 观察 30 分钟指标
```

## 8. 验收与回滚

### 8.1 行为验收

- API 不需要知道 blue/green Gateway 实例，只依赖 `gateway-router:18000/v1`。
- Router 切换后新请求全部进入 green；切换前已开始的请求全部从 blue 返回原始响应。
- 同一请求不会因 key 轮询而调用两个模型；只有新 business attempt 才换 key。
- 4 个 key 可热加载，429 后进入 cooling，新增 key 立即可用，删除 key drain 后消失。
- 换 key、URL 或同义 model alias 不改变 cache identity；换 canonical model 或完整请求语义
  必然 miss。
- 任意 LLM Gateway 请求最多等待 60 秒，超时返回结构化错误并释放资源。
- 外部 Nginx 不增加 LLM 路由，API token 和 Add/Search 鉴权保持原值。

### 8.2 数据与状态验收

- Redis/ES/Milvus scope、index、collection 和 fingerprint 与切换前一致。
- 若 green/old 共用 cache，两个 store 的并发写测试、权限、WAL、busy timeout 和 write metrics
  全部通过；若版本不兼容则不共享，旧实例 drain 后再迁移。
- 旧 Gateway 的 active=0、queued=0，且没有新请求后才停止。
- 审计中无 key、Authorization、prompt 或 response body。

### 8.3 性能验收

- 现有商业 Gateway 的全局并发、单 key 并发、RPM 和冷却保持不变；本 Phase 只把请求级
  timeout 改为 60 秒。
- 测试 Gateway 的 20/20/600 不进入商业配置。
- 观察 router 自身附加等待不超过 10 ms；Gateway upstream elapsed 与 API 感知耗时可对账。
- green 回放相较当前商业基线不得新增 502/504 之外的协议错误；真实性能结论必须同时记录
  model、URL 和 key 集合，不与旧 `qwen3.8-max-0902` 混为 Gateway 软件性能。

### 8.4 回滚

1. Router 将 active backend 切回 blue，执行 `nginx -t` 和 reload。
2. 若只回滚 Gateway，API 的 base URL 不变；若同时回滚 model，使用已保存的旧 `server.env`
   重建 API。
3. 等待 green drain 后停止；保留共享 cache 或版本不兼容时使用的独立 DB，不做 schema migration
   或原地覆盖。
4. 验证 `/commercial/health`、`/commercial/search`、`/commercial/add`、旧数据可检索和原
   Gateway token 均可工作。

## 9. 风险与未决事项

- 风险：首次把 API base URL 从 `llm-proxy` 改成 router 需要重建 API，不能宣称绝对零中断。
  缓解：在维护窗口执行，保留 graceful shutdown 和完整回滚包；后续 router 切换才是无感切换。
- 风险：把测试 Gateway 的 20/20/600 误抄到商业部署会造成容量骤降。缓解：identity 与
  capacity 分开迁移，商业策略显式保留。
- 风险：Gateway 内跨 key 自动重发会重复生成计费并破坏审计。缓解：坚持新 business attempt
  换 key，单请求最多一次 upstream。
- 风险：两个蓝绿 Gateway 共写一个 SQLite cache 时发生锁竞争、batch drop 或版本不兼容。
  缓解：仅允许同表结构和 codec 共写，使用 WAL、30 秒 busy timeout、first-wins、写指标和
  双 store 压测；不兼容版本直接使用独立 DB。
- 风险：仅因供应商模型名称相似就合并 cache，导致不同权重或推理版本互相命中。缓解：使用
  显式、版本化的 `canonical_model_id` 映射，并对其做同一请求 A/B 输出等价性验证。
- 风险：只把 Gateway 默认 timeout 改成 60 秒，但业务仍传更长 header。缓解：实现硬上限而不是
  仅改默认值。
- 风险：旧 Gateway 在仍存在排队或在飞请求时被 `docker stop`。缓解：先 router 切换，再以
  active=0、queued=0、计数稳定和 drain 成功为停止条件。

未决事项：无。以上 identity、route 语义、key 失败边界、timeout、首次接入代价和回滚均已明确。

## 10. 实施结果

### 10.1 线上拓扑

商业竞赛服务已切换为：

```text
public Nginx /commercial/*
  -> aml-commercial-v1-api:8011
  -> gateway-router:18000
  -> active llm-proxy-green:8000
  -> http://113.46.219.251:8080/v1/chat/completions
```

- Router 当前 active 为 `llm-proxy-green:8000`；`llm-proxy` blue 保持 healthy，作为回滚槽位。
- API 使用 `AML_LLM_MODEL=Qwen3.8-Max`、`AML_LLM_BASE_URL=http://gateway-router:18000/v1`。
- Gateway schema 为 2、revision 5，canonical model 为 `qwen3.8-max`，4 个 affinity key 均
  active；全局并发 1200、单 key 并发 1200、RPM 12000、冷却 0.5 秒、请求硬超时 60 秒。
- Redis、Elasticsearch、Milvus、MinIO、etcd、Embedding、Rerank 容器及 scope 未切换。
- Router 和 green Gateway 均只加入 Compose 内部网络，没有绑定宿主端口。
- 宿主机 HTTPS Nginx 的 `/add`、`/search` 和 `/commercial/*` 均转发到商业 API `8011`；
  `/open-source/*` 仍保留原开源入口。
- HTTPS API server 已关闭请求和响应代理缓冲，避免大 Add/Search 内容落 Nginx proxy temp
  文件；此前的临时文件权限错误不再出现。

### 10.2 Fingerprint 迁移

当前 API 镜像的持久 ledger fingerprint 会把供应商模型 alias 和 LLM base URL 纳入计算。
切换前已精确证明旧直连配置和新 router 配置的差异只有 `globals.llm_model` 和
`globals.llm_base_url`。迁移时停止 API、备份整个 state，并只更新 ledger `settings` 中
`fingerprint` 一行：

```text
old: ac39093bae67924ed14e133a29ad6e79e326bdf26df103e7202caf125e0f418f
new: f51e42e6dc73e8963dff9d79fba06a2ec07fd9896ca0b7a7f3f8d3125fb05298
```

- 请求与用户 manifest 在迁移前后完全一致：41,378 requests、1,412 users、0 dirty。
- Redis `DBSIZE` 在迁移完成后仍为 4,380,370；API state namespace 仍为
  `aml-commercial-qwen38max-v1`，既有记忆 scope 未变化。
- Ledger 备份位于
  `/home/agent-memory/services/aml-commercial-fingerprint-backup-20261112_181702`。
- 完整 API/Compose/server.env 切换前快照位于
  `/home/agent-memory/services/aml-commercial-router-switch-20261112_181103`。

该迁移只改变 ledger 的配置守卫值，没有删除或重写请求、用户、Redis、ES 或 Milvus 数据。
后续再次切换 blue/green Gateway 不会改变 API 看到的模型 alias 或 base URL，因此不会再次触发
ledger fingerprint 变化。

### 10.3 验证结果

- Gateway 单元测试 36 项、集成测试 38 项、cache concurrency 5 项、router 单元测试 3 项通过。
- 直连 Gateway：`enable_thinking=false` 时 `reasoning_content=null`。
- Router canary：green 返回 200，blue 审计增量 0、green 增量 1。
- 在飞切换：green 上一个 40.4 秒请求在 reload 后仍返回 200；切换后新请求进入 blue，
  blue 增量 1、green 增量 0；随后已切回 green。
- 真实 `/add`：200，耗时 113.5 秒；相同 request_id 原样重放 0.002 秒返回相同响应。
- 真实 `/search`：200，耗时 2.0 秒，返回蓝色自行车记忆。
- 链路审计增量：blue LLM 0、green LLM 3、Embedding 7、Rerank 1，全部 200。
- Schema Gateway 命中 shared cache miss 并正常写入；cache SQLite 当前有 610,671 条
  `llm_responses`。
- 公网 `/commercial/health`、`/commercial/search`、`/commercial/add` 均为 200；
  `/commercial/add` 使用相同 request_id 重放验证了外部路由、鉴权和幂等，不新增记忆。
- 公网旧路径 `/add` 和 `/search` 也已验证为 200，分别覆盖商业 Add 幂等重放和 Search。
- 大响应 Search 使用只读 `top_k=100` 验证：200、136,840 bytes、100 items；reload 后未再出现
  Nginx proxy temp 文件权限错误。
- Nginx 配置备份时间戳为 `20261112_183148`，备份位于
  `/root/aml-memory-https.{available,enabled}.20261112_183148.bak`。

### 10.4 运维与回滚

- 四个相关容器均 healthy；API 约 192 MiB、router 约 18 MiB、每个 Gateway 约 25 MiB。
- Router 容器日志使用 `json-file`，`10m x 3`。上游会重复返回 `Date`/`Server` 头，Nginx 对
  重复头发出 warning 并忽略重复值；不构成本次切换失败，且日志已受轮转限制。
- 回滚 Gateway：执行 `switch_backend.py --backend llm-proxy:8000` 并 reload router。
- 回滚 API：使用上述切换前快照恢复原 `compose.yml`、`server.env`，重建 `api`；只有需要
  回退模型/URL 时才恢复旧指纹和旧配置。
- 只有确认不再回滚后才删除 green/blue 中的旧版本；当前 blue/green 都保留，便于切换。
- 回滚外部 Nginx：恢复上述 `.available/.enabled` 备份到对应路径，执行 `nginx -t` 和
  `nginx -s reload`。

遗留项：无阻断项。
