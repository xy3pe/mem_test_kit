# Evaluation SUT

`evaluation.sut` 是记忆引擎的 adapter/observer 边界，支持 JiuwenMemory、Resurface、Mnemotree、starwingMem。

## 边界

- `harness.py` 调用公共 `MemoryAPI.add/search/list/inspect`，集中锁定 SUT 的私有 observer hook。
- 当前锁定边界除 extract/retrieval 外，还包括 `_dedup_batch` 和 `_persist`；新增边界必须保持 observer-only。
- 私有 hook 只能读取并生成 JSON-safe snapshot，不得修改 candidates、MemoryUnits、检索结果、
  prompt、timing 或控制流。
- 来源保留由被测 SUT 自身决定；评测不得替换写入逻辑或清除来源。
- SUT commit、adapter contract 和 private boundary 必须进入 attempt 证明。
- inventory 只读测量 backend，不建立第二状态源，不自动删除资源。

## 文件

- `harness.py`：薄 MemoryAPI adapter。
- `message_visibility.py` 将共享时间线数据集的提问时刻转换成 SDK 与 MCP 共用的消息时间过滤条件；LoCoMo Refined 与 LongMemEval 的提问日期仅作提示词参考，不施加 `t_message` 上界过滤。
- `observer.py`：observer protocol、snapshot 和 artifact observer。
- `backend_clients.py`：按 allocation 装配并关闭 Redis/ES/Milvus 客户端，只用于测量和人工删除。
- `memory_store_inventory.py`：Redis/ES/Milvus 只读测量。
- `explorer_backends.py`：按单个任务的五维范围和存储分配浏览 Redis 记录、ES 文档与 Milvus 向量。
- `service_backend.py`：第三方服务的持久生命周期、来源映射和 operation 观测，不修改原生算法。
- `third_party.py`：固定上游源码的三个原生实现；仅输入/输出、模型 provider seam 和 completion barrier。
- `http_client.py`、`http_service.py`：鉴权、identity、receipt 和完整 observation watermark 协议。
- 第三方 source checkout 必须零差异且匹配固定 commit；每个服务进程只装配一个 kind。
- 原生 span 与模型 attempt 分开，内存缓存命中不能当 provider usage；恢复 uncertain Add 不自动重发。
- 同一 store 的 Add/seal/Search/lifecycle 使用 store 级互斥；不同 store 可并行。registry lock 只保护
  engine/lock 注册表，不得包住原生计算、模型 I/O、engine.close 或目录删除。
- operation scope 由 ContextVar 隔离；provider 回调必须来自该 operation 的 task/thread，禁止共享
  “当前 scope”字段。原生任务、provider attempt、observation 和最终 span 都持久化后才可返回完成。
- 线程服务的 listen backlog 固定容纳至少 128 个连接；同 store 输入顺序仍由 canonical worker
  顺序发送 Add 保证，不由 lock 实现任意客户端并发请求的重排。

## 测试

使用 fake API/backend，不放宽到真实网络。observer-only 测试必须比较调用参数和返回结果前后
完全一致；私有边界变化必须同步 adapter contract 和 Phase 记录。

`mcp_client.py` 从上游原生 Streamable HTTP 服务发现并调用记忆工具，保留公开 ID、分页数量和检索轨迹。工具失败终止该阶段。私有存储耗时只在可观测时报告。
