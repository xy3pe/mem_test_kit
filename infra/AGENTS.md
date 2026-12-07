# Mem2 Infra

本目录只保存本地/远程辅助基础设施的编排定义，不承载评测业务语义。

## 规则

- Docker Compose、存储端口和健康检查修改不得隐式改变评测方法、模型参数或 fingerprint。
- 基础设施配置只从环境变量/运行时配置读取 secret，不提交真实密码或 key。
- 不把 Redis、Elasticsearch、Milvus 的状态当作评测 checkpoint；RunStore 和 artifact 才是控制面事实源。
- 修改网络、卷、端口或数据路径时，同时检查部署脚本、README 和远程迁移步骤。
- 不在本目录执行会停止主线程测评服务的命令；运维动作必须由用户明确请求并在独立发布流程中执行。
- 内置 Compose 的 Redis 必须启用 AOF、`appendfsync everysec` 并支持 canonical 使用的
  database 0–15；Elasticsearch 默认必须是 1 个主分片、0 个副本，索引模板不得留下额外副本。

## 竞赛 Redis 前缀索引 Overlay

- `competition_redis_index/` 只承载竞赛 API 镜像的 KV 局部索引实现、迁移/审计 CLI 和测试夹具。
- 商业和开源镜像必须分别从各自当前 API 镜像派生；不得共享一个公共运行镜像。
- 保留索引 key 是可重建派生数据；业务 payload key/value/TTL、API 契约、Gateway 和 `memory.yml` 不变。
- 索引未 complete 时运行查询必须 fail closed，不得回退全量 `SCAN`。
- 生产迁移前必须做隔离快照验证；生产动作只能替换目标 `AML_API_IMAGE` 并重建 `api`。
- `mock_upstream_server.py` 只用于隔离 E2E，不得作为生产模型或 rerank 上游部署。

## 竞赛 Schema 抽取缓存 Overlay

- `competition_schema_cache/` 只修改 `llm_extractor.py` 的 options 透传和 Schema 属性抽取的
  `exact-chat-v1` profile 头。
- Schema selection、普通抽取、dedup、merge、prompt、模型参数、API 契约、存储和 Gateway 不变。
- 商业和开源 API 必须分别从各自当前镜像派生，不得共用一个新运行镜像。
- API overlay 不启用缓存；cache mode 仍由各目标 Gateway 的不可变运行时配置控制。
- 端到端测试只能使用 fake provider 和临时 SQLite，不得访问生产模型或共享缓存。

## 竞赛 Search 并发 Overlay
## 竞赛 Gateway Router

- `competition_gateway_router/` 只负责内部 LLM Gateway 的 blue/green 流量切换；不得读取 prompt、
  修改 payload、选择 key 或执行模型重试。
- Router 只监听内部端口 `18000`，不得绑定宿主端口或加入公网 Nginx 路由。
- 切换前必须校验目标 Gateway `/health`；切换使用 `nginx -t` 后 reload，并在旧 Gateway
  `active=0`、`queued=0` 后才允许停止旧实例。
- Router 配置目录必须作为目录挂载，不能只挂载单个文件，否则原子替换后容器看不到新配置。
- 固定主配置和可切换 fragment 必须分层；`nginx.main.conf` 挂到 `/etc/nginx/nginx.conf`，可变配置目录挂到 `/etc/nginx/router.d`。
- 主配置必须放在 fragment 目录之外，避免 `/etc/nginx/router.d/*.conf` 再次加载 main 指令。

## Public LLM Relay

- `llm_relay/` 只部署固定上游的公开 caller-key relay，不接入正式评测 Gateway、scheduler 或
  RunStore。
- 调用方 `Authorization` 原值就是上游 key；不得读取 token 文件、校验 key、替换 key 或维护
  key pool。
- Relay 只允许配置一个 HTTP(S) `upstream_base_url`，不得变成任意 URL proxy。
- API key、Authorization 和 key 摘要不得进入 Nginx access log、relay audit 或 metrics。
- 发布先在隔离端口完成 mock 与真实 key smoke，再 `nginx -t` 后 reload 切换；失败时切回旧
  release。


- `competition_search_concurrency/` 只替换竞赛 API 内的 `admission.py` 和 `service.py`：同用户 Search
  reader 可并发，Add writer 独占且按 FIFO 阻止后到 reader 越过。
- 商业和开源候选镜像必须分别从各自当前 API 镜像派生，不得共享一个运行镜像。
- 不修改 API schema、鉴权、ledger、Gateway、`memory.yml`、模型参数、指纹、存储或状态卷。
- Uvicorn 必须保持单 worker；进程外不承诺跨实例协调。
- 完整仿真只能使用独立 Redis/ES/Milvus/MinIO、Gateway 和 mock upstream；验证后必须删除隔离资源。

## 竞赛长 Query Chunk Fusion Overlay

- `competition_query_chunk_fusion/` 只替换竞赛 API 的 query chunker、Query Parser 和
  `PipelineRetriever`，为长 query 提供确定性的分块召回和跨块融合。
- 最多处理前 32 块；第 33 块及之后只截断尾部，不得因块数超限拒绝请求或返回
  `query_too_large`。
- Embedding 每批最多 8 块；Embedding 或 Rerank 上游失败时降级并返回已有召回结果。
- 不修改 Add、API schema、鉴权、Gateway、模型配置、key 池、存储、索引、namespace、并发或
  持久化 fingerprint。
- 商业和开源镜像分别从各自当前 API 镜像派生；发布只替换目标服务 `AML_API_IMAGE` 并重建
